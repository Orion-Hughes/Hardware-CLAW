"""Acceptance result vocabulary; aggregation is host-owned, never a model score."""
from typing import Literal
from pydantic import Field, model_validator
from ..coordinator.contracts import StrictModel


class EvidenceRef(StrictModel):
    kind: Literal["static", "build", "source", "document", "serial", "digital", "vcd", "image"]
    ref: str = Field(min_length=1, max_length=240)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class AcceptanceItem(StrictModel):
    requirement_id: str = Field(pattern=r"^R[1-9][0-9]*$")
    verdict: Literal["pass", "fail", "unverified", "not_applicable"]
    scope: Literal["static", "runtime"] = "runtime"
    expected: str = Field(min_length=1, max_length=1500)
    actual: str | None = Field(default=None, max_length=1500)
    reason: str = Field(min_length=1, max_length=1500)
    evidence: list[EvidenceRef] = Field(default_factory=list, max_length=16)

    @model_validator(mode="after")
    def evidence_required(self):
        if self.verdict in {"pass", "fail"}:
            allowed = ({"serial", "digital", "vcd", "image"} if self.scope == "runtime"
                       else {"static", "build", "source", "document"})
            if not self.actual or not any(e.kind in allowed for e in self.evidence):
                raise ValueError("运行通过/失败需要实际观测；静态检查或编译不能替代功能证据"
                                 if self.scope == "runtime" else
                                 "静态通过/失败需要源码、文档、检查或构建依据和实际情况说明")
        return self


def initial_report(context, requirements):
    """Planning creates only unverified items; no path to functional acceptance."""
    items = [AcceptanceItem(requirement_id=r.id, verdict="unverified",
                           expected=r.description, reason="仅完成规划和程序检查，尚未执行采证。").model_dump()
             for r in requirements.requirements]
    return {
        "schema_version": 1, "producer": "host_program",
        "project_id": context["project_id"], "project_version": context["project_version"],
        "project_identity": context["project_identity"], "execution_performed": False,
        "overall": "unverified", "items": items,
        "counts": {"pass": 0, "fail": 0, "unverified": len(items), "not_applicable": 0},
        "note": "阶段完成不等于工程验收通过；未来采证还需校验引用归属及哈希。",
    }
