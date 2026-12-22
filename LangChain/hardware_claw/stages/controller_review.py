"""Separate, revision-bound PC observations. Never a simulator session."""
import json
import re
from functools import cached_property

from ..adapters import controller_runner as runner
from ..coordinator.store import WorkflowError
from ..projects.service import atomic_json

HEADER = r'''#include <cstdio>
#include <stdint.h>
#include <type_traits>
template<class Tick>
void hw_hold(uint32_t& now, uint32_t ms, Tick tick) {
    uint32_t start = now;
    tick(now);
    while (ms) { --ms; tick(++now); }
    std::printf("HW_HOLD\t%u\t%u\n", unsigned(start), unsigned(now));
}
template<class Tick>
int64_t hw_first(uint32_t& now, uint32_t limit, Tick tick) {
    const uint32_t start = now;
    while (!tick(now)) {
        if (now - start >= limit) return -1;
        ++now;
    }
    return now - start;
}
inline bool hw_require(const char *id, const char *label, bool met) {
    std::printf("HW_SETUP\t%s\t%s\t%d\n", id, label, int(met));
    return met;
}
template<class A, class E>
void hw_check(const char *id, const char *label, A actual, E expected) {
    static_assert((std::is_integral<A>::value || std::is_enum<A>::value) &&
                  (std::is_integral<E>::value || std::is_enum<E>::value), "use integer or bool comparisons");
    std::printf("HW_CHECK\t%s\t%s\t%lld\t%lld\n", id, label,
                static_cast<long long>(actual), static_cast<long long>(expected));
}
#line 1 "experiment.cpp"
'''


def comparisons(result, bids):
    """Parse only complete experiments. The model still owns the test oracle."""
    if result["status"] != "completed" or result["truncated"]:
        return {}
    rows, invalid = {}, set()
    for line in result["output"].splitlines():
        if line.startswith("HW_SETUP\t"):
            setup = re.fullmatch(r"HW_SETUP\t(B[1-9]\d*)\t[^\t]{1,160}\t([01])", line)
            if not setup or setup[1] not in bids:
                return {}
            if setup[2] == "0":
                invalid.add(setup[1])
            continue
        if not line.startswith("HW_CHECK\t"):
            continue
        match = re.fullmatch(r"HW_CHECK\t(B[1-9]\d*)\t([^\t]{1,160})\t(-?\d{1,20})\t(-?\d{1,20})", line)
        if not match or match[1] not in bids:
            return {}
        bid, label, actual, expected = match.groups()
        rows.setdefault(bid, []).append(dict(label=label, actual=int(actual), expected=int(expected)))
    return {b: values for b, values in rows.items() if b not in invalid}


def read_test(folder, binding):
    name = binding["id"]
    if not re.fullmatch(r"C[1-9]\d*", name):
        raise WorkflowError("UNPROVEN_REVIEW", "无效控制实验编号。")
    try:
        data = (folder / "controller" / (name + ".json")).read_text("utf8")
        if runner.sha(data) == binding["sha256"]:
            return json.loads(data)
    except (OSError, ValueError):
        pass
    raise WorkflowError("STALE_REVIEW", "控制实验源码或运行证据缺失或变化。")


class ControllerReview:
    def __init__(self, bench):
        self.bench = bench
        self.tests = {}

    @cached_property
    def capabilities(self):
        return runner.capabilities(self.bench.context["project_files"])

    def run(self, behavior_ids, harness, units=()):
        bench = self.bench
        bench.guard(writing=True)
        bids = sorted(set(behavior_ids))
        if bench.static_screening or not bids or any(
                bench.behaviors.get(b, {}).get("observable") != "controller" for b in bids):
            raise ValueError("仅功能节点可测试已登记的 observable=controller 行为。外设输出请另列。")
        if not self.capabilities["available"] or len(self.tests) >= 8:
            raise ValueError("隔离执行器不可用或本次审查已用完8次实验；不能改为直接执行。")
        files = bench.context["project_files"]
        result = runner.run_controller(files, HEADER + harness, units)
        bench.guard(writing=True)
        ident = f"C{len(self.tests)+1}"
        rows = comparisons(result, bids)
        mismatches = {b: [v for v in values if v["actual"] != v["expected"]] for b, values in rows.items()}
        verdicts = {b: "fail" if bad else "pass" for b, bad in mismatches.items()}
        record = dict(id=ident, project_identity=bench.context["project_identity"],
                      behaviors={b: bench.behaviors[b] for b in bids}, harness=HEADER + harness,
                      result=result, comparisons=rows, matches=verdicts)
        path = bench.folder / "controller" / (ident + ".json")
        path.parent.mkdir(exist_ok=True)
        atomic_json(path, record)
        self.tests[ident] = {"id": ident, "sha256": runner.sha(path.read_text("utf8")),
                             "status": result["status"], "matches": verdicts}
        return {"controller_test_id": ident, "status": result["status"], "matches": verdicts,
                "output": result.get("output", result.get("detail")), "truncated": result.get("truncated"),
                "missing": sorted(set(bids) - rows.keys()),
                "mismatches_only": {b: bad[:6] for b, bad in mismatches.items() if bad},
                "remaining": 8 - len(self.tests),
                "note": "HW_HOLD 为起止时刻；HW_SETUP=0 的行为无结论。不符只限列出的比较（每B最多展示6项），"
                        "其他相符读数不可描述为失败。采样序号不是持续时间；首个事件用 hw_first 返回时差复测。"
                        "中间另有 tick 则不能当作入口值。无法排除驱动错误则未验证。"}

    def bind(self, item, bids):
        ident = item["controller_test_id"]
        binding = self.tests.get(ident)
        if not binding or not bids or any(binding["matches"].get(b) != item["verdict"] for b in bids):
            details = []
            rows = read_test(self.bench.folder, binding)["comparisons"] if binding else {}
            for b in sorted(bids):
                found = [(k, t["matches"][b]) for k, t in self.tests.items() if b in t["matches"]]
                bad = [v for v in rows.get(b, []) if v["actual"] != v["expected"]]
                details.append(f"{b} 已有比较 {found}；{ident} 不符示例 {bad[:2]}")
            raise ValueError("控制实验与申报不一致：" + "；".join(details[:5]) +
                             "。不能只取部分成功读数。没有可信同向实验就保留原项或改 verdict=unverified，"
                             "去掉 controller_test_id，next_action=collect_evidence 并写 recommendation。")
        basis = item.get("observation_basis") or {}
        if basis.get("trigger") != "confirmed" or basis.get("window") != "adequate":
            raise ValueError("请核对虚拟输入和时窗并填写 observation_basis；条件不足则未验证。")
        record = read_test(self.bench.folder, binding)
        if record["project_identity"] != self.bench.context["project_identity"]:
            raise ValueError("控制实验版本不一致。")
        if item["verdict"] == "fail":
            item["controller_mismatches"] = {
                b: [v for v in record["comparisons"][b] if v["actual"] != v["expected"]][:6]
                for b in sorted(bids)}
        item["evidence"].append({"kind": "controller", "ref": "controller:" + ident,
                                 "sha256": binding["sha256"]})
