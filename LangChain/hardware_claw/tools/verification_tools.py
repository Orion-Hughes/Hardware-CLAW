"""Narrow tools bound to a single verification workbench, not arbitrary projects."""
import json
from langchain_core.tools import StructuredTool
from pydantic import ValidationError
from ..contracts.verification_tools import (
    InspectInput, ResourcesInput, RequirementsInput, CaseInput, CaseIdInput, CheckInput, ReviewInput,
)
from ..coordinator.store import WorkflowError


def plain(value):
    if hasattr(value, "model_dump"):
        return value.model_dump()
    if isinstance(value, list):
        return [plain(v) for v in value]
    if isinstance(value, dict):
        return {k: plain(v) for k, v in value.items()}
    return value


def make_verification_tools(workbench, trace):
    repetitions = {}
    definitions = [
        ("inspect_project", InspectInput, workbench.inspect, False,
         "Start with overview ONCE: original requirement lines, all channel IDs/ranges/limits, readiness summary "
         "and purpose-tagged resource index together. draft returns current IDs and uncovered requirements. "
         "No firmware writes; detailed wiring/readiness remain registered report resources."),
        ("read_verification_resources", ResourcesInput, workbench.read_many, False,
         "Batch up to 8 registered file/document/report/case ranges in ONE call. Results show status, text and next_read. "
         "Previously delivered lines are not repeated unless reread=true; partial successes survive other item errors. "
         "Read only evidence needed for the next case, not every document. Source describes implementation, not correctness."),
        ("save_verification_requirements", RequirementsInput, workbench.save_requirements, True,
         "Save requirements derived from source_lines. Supply description and source_line; host assigns R IDs. "
         "No automatic correctness claim. Cannot replace the baseline while cases exist."),
        ("save_test_case", CaseInput, workbench.save_case, True,
         "Create or replace ONE test case; omit case_id to create, reuse returned ID to modify. "
         "Use allowed channels and sequential wait_before_ms; host creates timestamps, indices and MCP arguments. "
         "Host resolves relative numeric comparisons to the nearest prior compatible read; never supply compare_to or indices. "
         "Omitted rule means manual review. In single-requirement cases host may fill the omitted requirement basis_ref; "
         "ambiguous references remain errors and never expand requirement coverage. "
         "text requires value, never pattern; numeric requires a pattern with named group value. "
         "Validation is mandatory; failed saves do not replace existing cases."),
        ("remove_test_case", CaseIdInput, workbench.remove_case, True,
         "Explicitly delete one draft case by returned ID. Does not change requirements or firmware."),
        ("check_test_suite", CheckInput, workbench.check, True,
         "Check ALL saved cases, coverage, rules and conversion. Optional gaps replaces saved coverage gaps. "
         "Returns all detected errors. No simulation or functional pass."),
        ("submit_review", ReviewInput, workbench.submit, True,
         "Submit a short overall planning review. Host rechecks the full suite before saving plan/report. "
         "Optional gaps replaces gaps. Only successful submission completes planning; then stop. "
         "No scores, functional pass or simulation claims."),
    ]
    trace.business_tool_names = {name for name, *_ in definitions}
    tools = []
    for name, schema, operation, writing, description in definitions:
        def invoke(_name=name, _operation=operation, _writing=writing, **kwargs):
            args = plain(kwargs)
            try:
                with workbench.lock:
                    workbench.guard(writing=_writing)
                    stamp = (_name, json.dumps(args, ensure_ascii=False, sort_keys=True), workbench.revision)
                    repetitions[stamp] = repetitions.get(stamp, 0) + 1
                    if repetitions[stamp] > 3:
                        error = WorkflowError("VERIFICATION_NO_PROGRESS", "同一草稿状态下相同工具参数重复超过三次，停止本阶段并保留证据。")
                        workbench.coordinator.stop_model_calls(error)
                        raise error
                    data = _operation(**args)
                result = {"execution_status": "ok", "error_code": None, "data": data}
            except (WorkflowError, ValueError, TypeError) as exc:
                if workbench.coordinator.model_stop_reason is not None:
                    raise
                issues = (exc.errors(include_input=False, include_context=False, include_url=False)
                          if isinstance(exc, ValidationError) else getattr(exc, "issues", str(exc).splitlines()))
                issues = [issue.replace("events[", "steps[") if isinstance(issue, str) else issue
                          for issue in issues]
                for issue in issues:
                    if isinstance(issue, dict) and issue.get("loc", [None])[0] == "events":
                        issue["loc"] = ("steps", *issue["loc"][1:])
                result = {"execution_status": "error", "error_code": getattr(exc, "code", "INVALID_TEST_INPUT"),
                          "summary": "本次操作未完成；已有草稿不变。请一次修正issues中的相关字段。", "issues": issues,
                          "valid_requirement_ids": [r.id for r in workbench.requirements.requirements]
                                                   if workbench.requirements else [],
                          "draft_revision": workbench.revision,
                          "next_action": "修正本次参数；已有用例仍保留。必要时读取draft、case引用或能力，不重建整个计划。"}
            trace.events.append({"kind": "tool", "name": _name, "args": args, "result": result})
            return result
        tool = StructuredTool.from_function(func=invoke, name=name, description=description, args_schema=schema)
        def validation_feedback(exc, _name=name):
            result = {
                "execution_status": "error", "error_code": "INVALID_TOOL_ARGUMENT",
                "issues": exc.errors(include_input=False, include_context=False, include_url=False),
                "instruction": "参数尚未执行；按字段错误修正这个工具调用，不重写整个计划。"}
            trace.events.append({"kind": "tool_validation_feedback", "name": _name, "result": result})
            return json.dumps(result, ensure_ascii=False)
        tool.handle_validation_error = validation_feedback
        tools.append(tool)
    return tools
