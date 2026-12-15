"""Deterministic case normalization; never invents inputs, thresholds or coverage."""
import copy
from ..coordinator.store import WorkflowError


class VerificationInputError(WorkflowError):
    def __init__(self, code, issues):
        super().__init__(code, "用例存在多项待修正字段；原草稿未替换。")
        self.issues = issues


def prepare_steps(steps, requirement_ids, known_ids, io_map, documents, read_refs):
    issues, events, normalization, at = [], [], [], 0

    def issue(path, code, message, **extra):
        issues.append({"path": path, "code": code, "message": message, **extra})

    unknown = sorted(set(requirement_ids) - known_ids)
    if unknown:
        issue("requirement_ids", "UNKNOWN_REQUIREMENT", "只能使用已保存的需求ID。",
              unknown=unknown, allowed=sorted(known_ids))
    for number, step in enumerate(steps):
        item = copy.deepcopy(step)
        prefix = f"steps[{number}]"
        at += item.pop("wait_before_ms", 0)
        table = io_map["outputs"] if item["action"] == "read" else io_map["inputs"]
        binding = table.get(item["channel"])
        if not binding or binding["action"] != item["action"]:
            issue(prefix + ".channel", "UNKNOWN_CHANNEL", "操作与通道不匹配。",
                  allowed=[k for k, v in table.items() if v["action"] == item["action"]])
        rule = item.get("rule")
        if rule:
            basis_type = rule.get("basis_type", "requirement")
            rule["basis_type"] = basis_type
            ref = rule.get("basis_ref")
            if ref is None and basis_type in {"requirement", "assumption"} and len(requirement_ids) == 1:
                ref = rule["basis_ref"] = requirement_ids[0]
                normalization.append({"path": prefix + ".rule.basis_ref",
                                      "value": ref, "reason": "当前用例只有一个明确需求ID"})
            if rule["kind"] != "review" and not ref:
                issue(prefix + ".rule.basis_ref", "AMBIGUOUS_BASIS",
                      "多需求用例的机器规则需明确依据，程序不能猜测。",
                      case_requirement_ids=requirement_ids)
            if basis_type == "requirement" and ref and ref not in requirement_ids:
                issue(prefix + ".rule.basis_ref", "BASIS_OUTSIDE_CASE",
                      "依据不在本用例声明的需求范围内；明确规则依据或重新确认用例覆盖，不自动扩大覆盖。",
                      received=ref, case_requirement_ids=requirement_ids)
            if basis_type == "documentation":
                if ref not in documents:
                    issue(prefix + ".rule.basis_ref", "NOT_SPECIFICATION",
                          "不是规格资料引用。源码/README只能说明格式，不能作为预期正确性的依据。",
                          allowed=list(documents))
                elif ref not in read_refs:
                    issue(prefix + ".rule.basis_ref", "SPECIFICATION_NOT_READ",
                          "尚未读取该规格资料。",
                          read_request={"ref": ref, "start_line": 1, "max_lines": 100})
            if rule.get("operator") in {"increases", "decreases", "unchanged"}:
                matches = [i for i, prior in enumerate(events)
                           if prior["action"] == "read" and prior["channel"] == item["channel"]
                           and prior.get("rule") and prior["rule"]["kind"] == "numeric"
                           and prior["rule"].get("pattern") == rule.get("pattern")
                           and prior["rule"].get("unit") == rule.get("unit")]
                if not matches:
                    issue(prefix + ".rule", "MISSING_BASELINE",
                          "缺少此前同通道、同pattern/单位的numeric读取。增加capture基线，或修正不一致的提取字段；程序不插入新采样。",
                          channel=item["channel"], pattern=rule.get("pattern"), unit=rule.get("unit"))
                else:
                    rule["reference_event"] = matches[-1]
                    normalization.append({"path": prefix + ".rule.reference_event",
                                          "value": matches[-1], "reason": "匹配最近的兼容numeric读取"})
        events.append({"at_ms": at, **item})
    if issues:
        raise VerificationInputError("INVALID_TEST_INPUT", issues)
    return events, at, normalization
