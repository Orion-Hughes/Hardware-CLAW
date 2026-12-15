"""Small model-facing inputs; IDs, event indices and MCP parameters are host-owned."""
from typing import Annotated, Literal
from pydantic import Field
from ..coordinator.contracts import StrictModel


class InspectInput(StrictModel):
    section: Literal["overview", "draft"] = Field(default="overview",
        description="overview returns requirements, capabilities, readiness summary and resource index together; draft returns current progress.")


class ResourceInput(StrictModel):
    ref: str = Field(min_length=1, max_length=240)
    start_line: int = Field(default=1, ge=1)
    max_lines: int = Field(default=100, ge=1, le=200)
    reread: bool = Field(default=False,
        description="Only true when previously delivered lines are needed again; otherwise skip delivered content.")


class ResourcesInput(StrictModel):
    requests: list[ResourceInput] = Field(min_length=1, max_length=8,
        description="Batch registered source/document/report refs and ranges; results include explicit continuation.")


class RequirementDraft(StrictModel):
    description: str = Field(min_length=1, max_length=1000)
    source_line: int = Field(ge=1)
    ambiguous: bool = False


class RequirementsInput(StrictModel):
    items: list[RequirementDraft] = Field(min_length=1, max_length=24)


class RuleBasis(StrictModel):
    basis_type: Literal["requirement", "documentation", "assumption"] = Field(default="requirement",
        description="requirement uses a returned R ID; documentation uses a read specification ref, NOT source code.")
    basis_ref: str | None = Field(default=None, min_length=1, max_length=240,
        description="Omit only for requirement/assumption rules in a single-requirement case; host uses that sole ID. Otherwise supply explicit basis.")
    reason: str = Field(min_length=1, max_length=1000)


class NumericBasis(RuleBasis):
    kind: Literal["numeric"]
    pattern: str = Field(min_length=1, max_length=256,
        description="Extract exactly one named group (?P<value>...) from the actual firmware serial format.")
    unit: str | None = Field(default=None, max_length=40)


class CaptureRuleDraft(NumericBasis):
    operator: Literal["capture"]


class AbsoluteRuleDraft(NumericBasis):
    operator: Literal["eq", "ne", "lt", "le", "gt", "ge"]
    value: float = Field(allow_inf_nan=False)
    tolerance: float = Field(default=0, ge=0, allow_inf_nan=False)


class BetweenRuleDraft(NumericBasis):
    operator: Literal["between"]
    value: float = Field(allow_inf_nan=False, description="Lower bound, inclusive.")
    upper: float = Field(allow_inf_nan=False, description="Upper bound, inclusive.")
    tolerance: float = Field(default=0, ge=0, allow_inf_nan=False)


class RelativeRuleDraft(NumericBasis):
    operator: Literal["increases", "decreases", "unchanged"]
    tolerance: float = Field(default=0, ge=0, allow_inf_nan=False)


NumericRuleDraft = Annotated[
    CaptureRuleDraft | AbsoluteRuleDraft | BetweenRuleDraft | RelativeRuleDraft,
    Field(discriminator="operator")]


class TextRuleDraft(RuleBasis):
    kind: Literal["text"]
    operator: Literal["eq", "contains"]
    value: str = Field(min_length=1, max_length=1000,
        description="The exact text/subsequence to check. Text rules NEVER have a pattern field.")


class DigitalRuleDraft(RuleBasis):
    kind: Literal["digital"]
    operator: Literal["eq", "ne"]
    value: Literal[0, 1]


class ReviewRuleDraft(RuleBasis):
    kind: Literal["review"]


RuleDraft = Annotated[NumericRuleDraft | TextRuleDraft | DigitalRuleDraft | ReviewRuleDraft,
                      Field(discriminator="kind")]


class StepBasis(StrictModel):
    wait_before_ms: int = Field(default=0, ge=0, le=60000)
    channel: str = Field(min_length=1, max_length=160)


class SetStepDraft(StepBasis):
    action: Literal["set"]
    value: float = Field(allow_inf_nan=False)


class WriteStepDraft(StepBasis):
    action: Literal["write"]
    value: str


class ReadStepDraft(StepBasis):
    action: Literal["read"]
    expected: str = Field(min_length=1, max_length=1000)
    rule: RuleDraft | None = None


StepDraft = Annotated[SetStepDraft | WriteStepDraft | ReadStepDraft, Field(discriminator="action")]


class CaseInput(StrictModel):
    case_id: str | None = Field(default=None, pattern=r"^T[1-9][0-9]*$",
        description="Omit to create; use a returned ID to replace only this case.")
    requirement_ids: list[str] = Field(min_length=1, max_length=24,
        description="Returned R IDs covered by this case; include EVERY requirement basis_ref used by its rules.")
    reason: str = Field(min_length=1, max_length=1000)
    expected_observable: str = Field(min_length=1, max_length=1500)
    steps: list[StepDraft] = Field(min_length=1, max_length=32)


class CaseIdInput(StrictModel):
    case_id: str = Field(pattern=r"^T[1-9][0-9]*$")


class GapDraft(StrictModel):
    requirement_ids: list[str] = Field(min_length=1, max_length=24)
    reason: str = Field(min_length=1, max_length=1000)


class CheckInput(StrictModel):
    gaps: list[GapDraft] | None = Field(default=None, max_length=24,
        description="Optional explicit replacement for coverage gaps; omit to retain saved gaps.")


class ReviewInput(CheckInput):
    summary: str = Field(min_length=1, max_length=2000)
