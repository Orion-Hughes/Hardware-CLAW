"""Bounded tool-facing engineering review inputs. No model-authored scores or hashes."""
import json
from typing import Literal
from pydantic import Field, model_validator
from ..coordinator.contracts import StrictModel

CATEGORIES = ("requirements", "hardware_interfaces", "firmware_logic",
              "engineering_delivery", "runtime_quality", "usability_maintenance")
REVIEW_MAX_ITEMS = 40
REVIEW_MAX_REQUESTS = 40
REVIEW_BATCH_MAX_BYTES = 128 * 1024


class ReviewBatchInput(StrictModel):
    @model_validator(mode="after")
    def bounded_payload(self):
        size = len(json.dumps(self.model_dump(mode="json"), ensure_ascii=False,
                              separators=(",", ":")).encode("utf8"))
        if size > REVIEW_BATCH_MAX_BYTES:
            raise ValueError(f"参数正文为{size}字节，超过{REVIEW_BATCH_MAX_BYTES}字节保护上限；"
                             "精简重复文字或按内容大小分批，不按固定8项拆分。")
        return self


class ReviewInspectInput(StrictModel):
    section: Literal["overview", "draft"] = "overview"


class CitationDraft(StrictModel):
    ref: str = Field(min_length=1, max_length=240,
        description="Registered, delivered resource ref. Runtime uses the exact evidence_ref returned by simulation.")
    start_line: int | None = Field(default=None, ge=1)
    end_line: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def valid_range(self):
        if (self.start_line is None) != (self.end_line is None):
            raise ValueError("引用范围同时填写start_line和end_line，或都省略以引用已交付范围。")
        if self.start_line is not None and self.start_line > self.end_line:
            raise ValueError("引用末行不能小于起始行。")
        return self


class ReviewBehavior(StrictModel):
    requirement_lines: list[int] = Field(min_length=1, max_length=32)
    precondition: str = Field(min_length=1, max_length=400)
    expected: str = Field(min_length=1, max_length=800, description="One independently falsifiable observable behavior, not an implementation step.")
    observable: Literal["serial", "logic", "waveform", "visible", "physical", "controller"] = Field(
        description="controller=portable software decision under injected time/inputs only; serial=firmware text, logic=digital GPIO level only, waveform=VCD timing, visible=simulated appearance, physical=real hardware only.")
    firmware_interval: list[str] | None = Field(default=None, min_length=2, max_length=2,
        description="For a duration/threshold measured by firmware: [start_event_id,end_event_id] from observability; "
                    "use '?' for an unlogged edge. Not for state/order, periodic rate, or VCD. Split these claims.")


class BehaviorsInput(ReviewBatchInput):
    behaviors: list[ReviewBehavior] = Field(min_length=1, max_length=REVIEW_MAX_ITEMS)


class ControllerTestInput(ReviewBatchInput):
    behavior_ids: list[str] = Field(min_length=1, max_length=REVIEW_MAX_ITEMS)
    harness: str = Field(min_length=1, max_length=32768,
        description="C++11 main including actual project header. hw_check(\"B1\", \"label\", actual, expected) for integer comparisons. Return 0 even on mismatches.")
    units: list[str] = Field(default_factory=list, max_length=12,
        description="Extra portable .cpp units only, e.g. src/control.cpp. Empty for header-only.")


class ObservationBasis(StrictModel):
    trigger: Literal["confirmed", "unconfirmed"]
    window: Literal["adequate", "inadequate"]
    comparison: str = Field(min_length=1, max_length=800, description="Actual readiness/input evidence, observation interval and discriminating result; not the planned steps.")


class ReviewItemDraft(StrictModel):
    item_id: str | None = Field(default=None, pattern=r"^A[1-9][0-9]*$",
        description="Omit to create; returned A ID replaces one model assessment. H checks are host-owned.")
    previous_item_ids: list[str] = Field(default_factory=list, max_length=REVIEW_MAX_ITEMS,
        description="IDs from inspect_project.review_history.items reassessed by this current item. "
                    "Cover every previous model item; multiple old IDs may share one current assessment. "
                    "Historical findings are not current evidence; cite current sources/observations.")
    category: Literal["requirements", "hardware_interfaces", "firmware_logic",
                      "engineering_delivery", "runtime_quality", "usability_maintenance"]
    scope: Literal["static", "runtime"]
    requirement_lines: list[int] = Field(default_factory=list, max_length=32,
        description="Original requirement line numbers this claim addresses; never a claim of full runtime verification.")
    criterion: str = Field(min_length=1, max_length=800)
    behavior_ids: list[str] = Field(default_factory=list, max_length=REVIEW_MAX_ITEMS)
    observation_basis: ObservationBasis | None = None
    controller_test_id: str | None = Field(default=None, pattern=r"^C[1-9][0-9]*$",
        description="For a controller-only runtime verdict use the returned C ID instead of experiment_observation_id.")
    experiment_observation_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$",
        description="Wokwi only: observation_id returned by run. Host attaches preregistered reads for your B IDs. Omit for PC experiments.")
    alternative_check: str | None = Field(default=None, min_length=1, max_length=800,
        description="For runtime repair: counter-explanation or API semantics actually checked, result and cited basis.")
    priority: Literal["required", "advisory"] = "required"
    verdict: Literal["pass", "fail", "unverified", "not_applicable"]
    actual: str = Field(min_length=1, max_length=1200)
    reason: str = Field(min_length=1, max_length=1200)
    evidence: list[CitationDraft] = Field(default_factory=list, max_length=72,
        description="Registered refs actually read in this review; host binds hash and delivered ranges. "
                    "Runtime evidence is bound automatically by controller_test_id (PC) or experiment_observation_id (Wokwi).")
    severity: Literal["none", "blocking", "major", "minor", "suggestion"] = Field(default="none",
        description="Confirmed defect severity, NOT potential risk. For unverified/pass/not_applicable use none or suggestion.")
    next_action: Literal["none", "modify_project", "collect_evidence", "clarify_requirement", "fix_environment"] = "none"
    recommendation: str | None = Field(default=None, min_length=1, max_length=1200)
    root_cause: str | None = Field(default=None, min_length=1, max_length=800,
        description="For a runtime failure sent to modify_project, explain the mechanism linking a "
                    "cited current project source/config line range to the observed mismatch. "
                    "When the mechanism is unresolved, keep the observed verdict and choose collect_evidence.")


class ReviewItemsInput(ReviewBatchInput):
    items: list[ReviewItemDraft] = Field(min_length=1, max_length=REVIEW_MAX_ITEMS,
        description="No eight-item batch restriction; all currently needed items may be submitted together. "
                    "The review has at most 40 saved assessments and each payload at most 128KiB UTF-8 JSON. "
                    "Combine overlapping claims; all validate before commit.")


class ReviewItemIdInput(StrictModel):
    item_id: str = Field(pattern=r"^A[1-9][0-9]*$")


class EvidenceRequestDraft(StrictModel):
    request_id: str | None = Field(default=None, pattern=r"^Q[1-9][0-9]*$")
    item_ids: list[str] = Field(min_length=1, max_length=24)
    method: Literal["static_analysis", "compile", "simulation", "manual_observation", "user_clarification", "environment_check"]
    objective: str = Field(min_length=1, max_length=1200,
        description="What question to resolve and what observation would suffice; not a giant timeline or fake execution result.")


class EvidenceRequestsInput(ReviewBatchInput):
    items: list[EvidenceRequestDraft] = Field(min_length=1, max_length=REVIEW_MAX_REQUESTS,
        description="No eight-item batch restriction; at most 40 saved evidence requests, payload at most 128KiB.")


class SubmitProjectReviewInput(StrictModel):
    summary: str = Field(min_length=1, max_length=2000)
