"""Engineering audit tools, deliberately without compiler/simulator/firmware writes."""
import json
from langchain_core.tools import StructuredTool
from pydantic import ValidationError
from ..coordinator.contracts import StrictModel
from ..coordinator.store import WorkflowError
from ..contracts.project_review import (BehaviorsInput, ControllerTestInput, ReviewInspectInput, ReviewItemsInput, ReviewItemIdInput,
                                       EvidenceRequestsInput, SubmitProjectReviewInput)
from ..contracts.verification_tools import ResourcesInput
from .verification_tools import plain


class EmptyReviewInput(StrictModel):
    pass


def make_project_review_tools(workbench, trace):
    repetitions = {}
    definitions = [
        ("inspect_project", ReviewInspectInput, workbench.inspect, False,
         "Read overview for revision identity, host checks and basic wiring/configuration resources."
         if workbench.static_screening else
         "Read overview ONCE: original requirement lines, six audit categories, immutable host checks, "
         "resource index, prior review comparison checklist, changed files and declared observation capabilities. "
         "Reassess every previous A item via previous_item_ids; history/diffs are not current evidence. "
         "draft returns saved assessment IDs and missing coverage. "
         "The goal is engineering review, NOT a test plan."),
        ("save_review_behaviors", BehaviorsInput, workbench.save_behaviors, True,
         "After inspecting relevant source, register observable requirements and preconditions before preparing experiments. "
         "Use the original requirements, not implementation choices or optional discovery hints, as the acceptance standard. "
         "If a BOM or configuration alone decides a constraint, cover its requirement line with a static assessment, not a B ID. "
         "Do not infer runtime silence from a component exclusion. Explicit time- or state-dependent inhibitions are behaviors. "
         "For firmware duration/threshold claims set firmware_interval=[start_event_id,end_event_id], '?' for an unlogged edge. "
         "Register observable state/order separately so missing clocks do not hide useful results. "
         "Returns stable B IDs. Resending an identical behavior reuses its ID; later additions never overwrite the original baseline."),
        ("read_review_resources", ResourcesInput, workbench.read_many, False,
         "Batch 1–8 registered source, hardware/API document, report or saved review item requests. "
         "Omit max_lines for 100 lines per request; allowed range 1–200. "
         "Only delivered ranges may be cited; next_read is explicit. No arbitrary filesystem paths. "
         "Skip previously delivered text unless reread=true. Source can support static findings, not observed runtime success."),
        ("save_review_items", ReviewItemsInput, workbench.save_items, True,
         "Save engineering assessments, not test cases. Group by evidence source; save completed PC items before "
         "unverified external effects. Max 128KiB/batch. At most 40 assessments in the entire review. Host assigns A IDs; "
         "returned A ID replaces one item. Explicit pass/fail/N-A needs citations actually read; "
         "For runtime pass/fail set experiment_observation_id (or controller_test_id for PC checks), behavior_ids and observation_basis "
         "(trigger, window, comparison); host binds their read refs and requirement lines. "
         "A runtime fail sent to modify_project also needs root_cause, alternative_check and a source line range. "
         "If review_history exists, link current assessments using previous_item_ids; "
         "multiple previous IDs may map to one current item. All previous A items must be reassessed. "
         "No automatic pass from session completion. Unknowns need an evidence/clarification next step, "
         "not speculative firmware edits. Severity is confirmed defect severity; unknowns use none/suggestion. "
         "All items validate before commit; errors preserve previous draft."),
        ("remove_review_item", ReviewItemIdInput, workbench.remove_item, True,
         "Remove one model assessment by A ID. Host-generated H checks cannot be removed or changed."),
        ("request_additional_evidence", EvidenceRequestsInput, workbench.request_evidence, True,
         "Record missing-evidence objectives tied to returned A/H item IDs. Methods include static analysis, "
         "compile, simulation, manual observation or clarification. These are requests only, not executions, "
         "not mandatory simulation for every review, and not new subagents. No eight-item batch limit; "
         "at most 40 saved requests and 128KiB per payload."),
        ("check_project_review", EmptyReviewInput, workbench.check, False,
         "Host checks six-category and original requirement coverage, computes verdict counts and overall state. "
         "Reports missing coverage. No arbitrary score. A completed review may conclude fail or unverified."),
        ("submit_project_review", SubmitProjectReviewInput, workbench.submit, True,
         "Submit short overall engineering review. Host rechecks coverage and writes review plus separate "
         "project-repair and evidence requests. Successful submission ends this child automatically. "
         "Never call test-plan submission or equate review completion with engineering acceptance."),
    ]
    if not workbench.static_screening and workbench.controller.capabilities["available"]:
        definitions.append(("run_controller_test", ControllerTestInput, workbench.controller.run, True,
            "Isolated PC C++11 test of registered controller B IDs using real project source. "
            "Include the actual header and call it with virtual time/inputs. Each hw_check(\"B1\", \"label\", actual, expected) "
            "compares integers or booleans. hw_hold(uint32_t& now, ms, tick) calls tick(now) then every ms through end. "
            "hw_first(now, limit_ms, tickReturningBool) returns elapsed ms to first true, or -1. "
            "hw_require(\"B1\", \"setup\", bool) invalidates B1 if setup failed. No asserts, return 0; pass .cpp paths in units. "
            "Max 8 runs. Use returned controller_test_id with observation_basis; no Wokwi or peripheral claims."))
    trace.business_tool_names = {name for name, *_ in definitions}
    tools = []
    for name, schema, operation, writing, description in definitions:
        def invoke(_name=name, _operation=operation, _writing=writing, **kwargs):
            args = plain(kwargs)
            conflicts = []
            try:
                with workbench.lock:
                    workbench.guard(writing=_writing)
                    stamp = (_name, json.dumps(args, ensure_ascii=False, sort_keys=True), workbench.revision)
                    if _name == "save_review_items" and any(i.get("controller_test_id") for i in args["items"]):
                        # Changing prose cannot fix a rejected test/behavior/verdict binding.
                        for item in args["items"]:
                            cid = item.get("controller_test_id")
                            bids = sorted(set(item.get("behavior_ids", [])))
                            matches = workbench.controller.tests.get(cid, {}).get("matches", {})
                            if cid and (not bids or any(matches.get(b) != item["verdict"] for b in bids)):
                                conflicts.append((cid, tuple(bids), item["verdict"]))
                        if conflicts:
                            stamp = (_name, tuple(sorted(conflicts)), workbench.revision, len(workbench.controller.tests))
                    repetitions[stamp] = repetitions.get(stamp, 0) + 1
                    if repetitions[stamp] > 3:
                        error = WorkflowError("REVIEW_NO_PROGRESS", "相同审查状态下重复相同工具参数超过三次，停止并保留记录。")
                        workbench.coordinator.stop_model_calls(error)
                        raise error
                    result = {"execution_status": "ok", "error_code": None, "data": _operation(**args)}
            except (WorkflowError, ValueError, TypeError) as exc:
                if workbench.coordinator.model_stop_reason is not None:
                    raise
                issues = (exc.errors(include_input=False, include_context=False, include_url=False)
                          if isinstance(exc, ValidationError) else getattr(exc, "issues", [str(exc)]))
                result = {"execution_status": "error", "error_code": getattr(exc, "code", "INVALID_REVIEW_INPUT"),
                          "issues": issues, "revision": workbench.revision,
                          "next_action": "按字段清单修正被拒批次，保留已有A编号；不重查未变资料，不改工程。"}
                if _name == "save_review_items" and conflicts:
                    result["next_action"] = ("不要换措辞重复提交同一组 C/B/结论。无可靠证据时仅保存 unverified，"
                                             "删除两个实验 ID；已有记录未改变。查看 check_project_review，完成即可提交。")
            trace.events.append({"kind": "tool", "name": _name, "args": args, "result": result})
            return result
        tool = StructuredTool.from_function(func=invoke, name=name, description=description, args_schema=schema)
        def invalid(exc, _name=name):
            issues = exc.errors(include_input=False, include_context=False, include_url=False)
            result = {"execution_status": "error", "error_code": "INVALID_TOOL_ARGUMENT",
                      "issues": issues, "executed": False,
                      "instruction": ("整个审查的审查项/补证据请求各最多保存40项，本次整批未执行。"
                          "合并重叠内容或按已有编号替换；分批不能绕过总量保护。不重读未变资料。"
                          if any(i["type"] == "too_long" and i["loc"] == ("items",) for i in issues) else
                          "工具参数尚未执行；按issues集中修正字段。若正文超过128KiB，精简重复文字或按大小分批，"
                          "不按固定8项拆分，不重建整个审查。")}
            trace.events.append({"kind": "tool_validation_feedback", "name": _name, "result": result})
            return json.dumps(result, ensure_ascii=False)
        tool.handle_validation_error = invalid
        tools.append(tool)
    return tools
