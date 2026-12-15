"""Bounded, source-preserving batch reads with explicit delivery progress."""
import json
from ..coordinator.store import WorkflowError
from ..projects.service import atomic_json, digest

RESOURCE_CHARACTERS = 12000
BATCH_CHARACTERS = 24000


class VerificationResources:
    def __init__(self, context, folder, cases):
        self.context, self.folder, self.cases = context, folder, cases
        self.read_refs, self.delivered = set(), {}
        self.report_providers = {}
        self.text_providers = {}
        self.aliases = {}

    def canonical(self, ref):
        ref = self.aliases.get(ref, ref)
        return "file:" + ref if ref in self.context["project_files"] else ref

    def resolve(self, ref):
        if ref in self.text_providers:
            return self.text_providers[ref]()
        if ref.startswith("file:") and ref[5:] in self.context["project_files"]:
            return self.context["project_files"][ref[5:]]
        if ref.startswith("case:") and ref[5:] in self.cases:
            return json.dumps(self.cases[ref[5:]], ensure_ascii=False, indent=2)
        reports = {"report:wiring": self.context["io_map"]["wiring"],
                   "report:readiness": self.context["input_checks"]}
        if ref in reports:
            return json.dumps(reports[ref], ensure_ascii=False, indent=2)
        if ref in self.report_providers:
            return json.dumps(self.report_providers[ref](), ensure_ascii=False, indent=2)
        if ref in self.context["documents"]:
            return self.context["documents"][ref]["text"]
        raise WorkflowError("UNKNOWN_RESOURCE", "只接受概况中的登记引用或已保存的case引用，不接受任意路径。")

    def state(self, ref, text):
        signature = digest(text)
        state = self.delivered.get(ref)
        if state is None or state["sha256"] != signature:
            state = {"sha256": signature, "ranges": []}
            self.delivered[ref] = state
        return state

    @staticmethod
    def first_unread(line, ranges):
        for start, end in ranges:
            if start <= line <= end:
                line = end + 1
            elif start > line:
                break
        return line

    def read(self, ref, start_line=1, max_lines=100, reread=False, *, character_limit=RESOURCE_CHARACTERS):
        ref = self.canonical(ref)
        text = self.resolve(ref)
        lines = text.splitlines()
        total = len(lines)
        if start_line > max(1, total):
            raise WorkflowError("INVALID_RESOURCE_RANGE", f"start_line超出总行数{total}。")
        state = self.state(ref, text)
        if not total:
            self.read_refs.add(ref)
            return {"ref": ref, "sha256": state["sha256"], "total_lines": 0,
                    "status": "read", "text": "", "start_line": 1, "end_line": 0, "next_read": None}
        requested_end = min(start_line + max_lines - 1, total)
        start = start_line if reread else self.first_unread(start_line, state["ranges"])
        base = {"ref": ref, "sha256": state["sha256"], "total_lines": total,
                "requested_start_line": start_line}
        if start > requested_end:
            return base | {"status": "already_read", "text": None,
                "delivered_ranges": [list(r) for r in state["ranges"]],
                "next_read": {"ref": ref, "start_line": start, "max_lines": max_lines} if start <= total else None,
                "instruction": "本范围已提供，不重复返回；需要原文时明确reread=true。"}
        stop = requested_end
        if not reread:
            stop = min([stop, *[a - 1 for a, _ in state["ranges"] if a > start]])
        selected, size = [], 0
        for line in lines[start - 1:stop]:
            if size + len(line) + 1 > min(character_limit, RESOURCE_CHARACTERS):
                if not selected:
                    if len(line) + 1 > RESOURCE_CHARACTERS:
                        raise WorkflowError("RESOURCE_LINE_TOO_LONG", "单行超过12000字符；没有静默截断，请检查源文件的行结构。")
                    return base | {"status": "deferred", "text": None,
                        "next_read": {"ref": ref, "start_line": start, "max_lines": max_lines,
                                      **({"reread": True} if reread else {})},
                        "reason": "本批资料字符额度不足；剩余内容未标记已读，按next_read续读。"}
                break
            selected.append(line)
            size += len(line) + 1
        end = start + len(selected) - 1
        intervals = sorted([*[list(r) for r in state["ranges"]], [start, end]])
        merged = []
        for a, b in intervals:
            if merged and a <= merged[-1][1] + 1:
                merged[-1][1] = max(merged[-1][1], b)
            else:
                merged.append([a, b])
        state["ranges"] = merged
        self.read_refs.add(ref)
        atomic_json(self.folder / "resource-reads.json", self.delivered)
        next_line = end + 1 if reread else self.first_unread(end + 1, merged)
        return base | {"status": "read", "start_line": start, "end_line": end,
            "text": "\n".join(selected), "delivered_ranges": [list(r) for r in merged],
            "next_read": {"ref": ref, "start_line": next_line, "max_lines": max_lines,
                          **({"reread": True} if reread else {})}
                         if next_line <= total else None}

    def read_many(self, requests):
        results, characters = [], 0
        for item in requests:
            try:
                result = self.read(**item, character_limit=max(0, BATCH_CHARACTERS - characters))
            except WorkflowError as exc:
                result = {"ref": item["ref"], "status": "error", "error_code": exc.code, "message": str(exc)}
            characters += len(result.get("text") or "")
            results.append(result)
        return {"items": results, "text_characters": characters,
                "resources_complete": all(r["status"] in {"read", "already_read"}
                    and r.get("next_read") is None for r in results),
                "instruction": "保留已返回内容；仅续读确实需要的next_read或修正失败项，无需重读整个批次。"}
