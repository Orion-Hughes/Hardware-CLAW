"""Observation requests use project channel IDs, never MCP paths or free-form code."""
from typing import Annotated, Literal
from pydantic import Field
from .project_review import ReviewBatchInput
from .simulation_mcp import MCP_ACTION_LIMIT, MCPAction
from .verification_tools import StepBasis, SetStepDraft
from ..coordinator.contracts import StrictModel

StepName = Annotated[str, Field(pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,47}$")]


class NamedStep(StrictModel):
    id: StepName
    op: Literal["set", "pulse", "press", "delay", "wait_event", "observe", "snapshot"]
    channel: str | None = Field(None, min_length=1, max_length=128)
    value: int | float | str | None = None
    restore: int | float | None = None
    duration_ms: int | None = Field(None, ge=1, le=90000)
    event: StepName | None = None
    until_event: StepName | None = Field(None, description="wait_event only: skip the next input if this declared exit event has already followed the trigger.")
    timeout_ms: int | None = Field(None, ge=1, le=90000)
    part_id: str | None = Field(None, min_length=1, max_length=128)
    since: StepName | None = Field(None, description="Only an earlier set/press/pulse ID, NEVER a wait/read/event. Omit before first input or to use latest input.")


class NamedCheck(StrictModel):
    behavior_id: str = Field(pattern=r"^B[1-9][0-9]*$")
    stimulus: StepName | None = Field(None, description="Causal input ID. Omit only for independent baseline before inputs.")
    evidence: list[StepName] = Field(min_length=1, max_length=MCP_ACTION_LIMIT,
        description="ALL listed reads are mandatory. Only wait_event/observe/snapshot IDs. Omit optional probes.")
    comparison: str = Field(min_length=1, max_length=500)
    fixed_window: bool = Field(False, description="Only for deliberately bounded or interrupted timing probes. "
        "Otherwise a known firmware_interval needs a wait_event for its end, bound in evidence.")


class ScheduledRead(StrictModel):
    id: StepName
    op: Literal["observe", "snapshot"]
    during: StepName | None = Field(None, description="Center read inside a timed set, press, pulse or delay; replaces after and offset_ms.")
    after: StepName | None = Field(None, description="Input onset or delay/wait_event/inline snapshot completion.")
    offset_ms: int = Field(0, ge=0, le=90000)
    duration_ms: int | None = Field(None, ge=1, le=90000, description="observe only")
    channel: str | None = Field(None, min_length=1, max_length=128)
    part_id: str | None = Field(None, min_length=1, max_length=128)


class PrepareExperimentInput(ReviewBatchInput):
    objective: str = Field(min_length=1, max_length=1200)
    event_roles: dict[StepName, Literal["sample", "input_ack", "transition", "completion", "unknown"]] = Field(
        default_factory=dict, max_length=32,
        description="For a measured interval classify all timestamped events sharing its clock, including intervening samples. "
        "sample=periodic snapshot, input_ack=firmware detects input, transition=state changes, completion=operation finishes. "
        "unknown breaks continuity; never guess.")
    steps: list[NamedStep] = Field(min_length=1, max_length=MCP_ACTION_LIMIT)
    observations: list[ScheduledRead] = Field(default_factory=list, max_length=MCP_ACTION_LIMIT)
    checks: list[NamedCheck] = Field(min_length=1, max_length=40)
    evidence_request_ids: list[str] = Field(default_factory=list, max_length=40)


class ObservationWriteStep(StepBasis):
    action: Literal["write"]
    value: str = Field(min_length=1, max_length=4096)


class ObservationReadStep(StepBasis):
    action: Literal["read"]
    clear: bool | None = Field(default=None,
        description="Only for the serial channel. Omit to use the registered channel default. "
                    "A serial snapshot is collected once; this tool does not generate multiple assertions.")


ObservationStep = Annotated[SetStepDraft | ObservationWriteStep | ObservationReadStep,
                            Field(discriminator="action")]


class BehaviorExperiment(StrictModel):
    behavior_id: str = Field(pattern=r"^B[1-9][0-9]*$")
    passive: bool = Field(default=False, description="True only for an independent startup/baseline behavior, not a response to an input.")
    stimulus_index: int | None = Field(default=None, ge=0, lt=MCP_ACTION_LIMIT,
        description="Zero-based index of the causal set/write. Required for responses when there are multiple inputs. Omit for passive/boot experiments.")
    readiness: str = Field(min_length=1, max_length=500)
    stimulus: str = Field(min_length=1, max_length=500)
    window: str = Field(min_length=1, max_length=500)
    comparison: str = Field(min_length=1, max_length=500)
    read_indices: list[int] = Field(min_length=1, max_length=MCP_ACTION_LIMIT,
        description="Zero-based indices in YOUR steps/actions of required reads only (including wait_serial/sample_serial, never wait or set/write).")


class ExperimentInput(ReviewBatchInput):
    experiments: list[BehaviorExperiment] = Field(default_factory=list, max_length=40,
        description="For behavior verdicts bind each B ID to readiness, stimulus, window, comparison and relevant reads. Empty = diagnostic only.")


class PrepareObservationInput(ExperimentInput):
    objective: str = Field(min_length=1, max_length=1200,
        description="What uncertainty to observe. This is not an expected result or a functional pass rule.")
    evidence_request_ids: list[str] = Field(default_factory=list, max_length=40,
        description="Optional already returned Q IDs with method=simulation; omit for a new observation objective.")
    steps: list[ObservationStep] = Field(min_length=1, max_length=MCP_ACTION_LIMIT,
        description="Sequential set/write/read steps using inspect_project channel IDs. "
                    "Host supplies MCP arguments, waits and indices. Expanded actions <=64; total wait <=60000ms.")


class RunObservationInput(StrictModel):
    plan_id: str = Field(pattern=r"^[a-f0-9]{32}$",
        description="Returned by prepare_experiment or a compatible preparation tool. Host authorization is separate; "
                    "no force/enable flag, paths, token or changed steps are accepted.")


class PrepareMCPObservationInput(ExperimentInput):
    objective: str = Field(min_length=1, max_length=1200)
    evidence_request_ids: list[str] = Field(default_factory=list, max_length=40)
    actions: list[MCPAction] = Field(min_length=1, max_length=MCP_ACTION_LIMIT,
        description="All registered MCP operations plus wait/list_tools/list_resources/read_resource. "
                    "The host automatically starts and cleans up; explicit start must follow stop. "
                    "Only current diagram part IDs; never provide filesystem paths. "
                    "Screenshot returns a validated PNG artifact, not automatic visual understanding.")


class ReadObservationInput(StrictModel):
    observation_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    filename: str | None = Field(default=None, pattern=r"^[a-z0-9-]+\.(json|log|vcd|png)$",
        description="Omit for saved observation summary and evidence filenames. Use only a returned filename.")
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=4000, ge=1, le=16000)


class ViewObservationImageInput(StrictModel):
    observation_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    filename: str = Field(pattern=r"^screenshot-[0-9]+\.png$",
        description="An actual PNG filename returned by this review's observation. "
                    "Sends validated pixels to the model, not just an image path. No arbitrary files or URLs.")
