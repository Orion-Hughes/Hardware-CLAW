"""Small generation records bound to actual writes, not functional acceptance."""
from pathlib import PurePosixPath
from typing import Literal

from pydantic import Field

from ..coordinator.contracts import StrictModel
from ..coordinator.store import WorkflowError

SOURCE_SUFFIXES = {".c", ".cpp", ".h", ".hpp", ".ino"}


class RepairResponse(StrictModel):
    item_id: str = Field(min_length=1, max_length=80)
    disposition: Literal["changed", "not_changed", "blocked"]
    reason: str = Field(min_length=1, max_length=1200,
        description="What changed or why not; this explanation is not proof the defect is resolved.")
    files: list[str] = Field(default_factory=list, max_length=16,
        description="Existing project-relative files. changed requires actual changes in this generation run.")


def hashes(project):
    return {row["path"]: row["sha256"] for row in project["files"]}


class GenerationNotes:
    def __init__(self, project):
        self.project_id = project["project_id"]
        self.initial_version = project["version"]
        self.initial_files = hashes(project)
        self.outline = None
        self.first_source_change = None

    def require_outline(self, paths):
        if self.outline is None and any(
                PurePosixPath(path).suffix.lower() in SOURCE_SUFFIXES for path in paths):
            raise WorkflowError("IMPLEMENTATION_NOTES_REQUIRED",
                "写入业务源码前，先单独在README.md保存简短功能/状态计划；"
                "本批未写入。沿用现有工具，不需固定标题或额外文件，也不要把计划写成已实现。")

    def observe_write(self, before, after, paths):
        old, new = hashes(before), hashes(after)
        changed = sorted(path for path in paths if old.get(path) != new.get(path))
        source = [path for path in changed if PurePosixPath(path).suffix.lower() in SOURCE_SUFFIXES]
        # A README written in the same batch as source is not a prior plan.
        if "README.md" in changed and self.first_source_change is None and not source:
            self.outline = {
                "version": after["version"], "sha256": new["README.md"],
                "source_ref": f"project:{self.project_id}:v{after['version']}:file:README.md",
            }
        if source and self.first_source_change is None:
            self.first_source_change = {"version": after["version"], "files": source}

    def changes(self, project):
        current = hashes(project)
        return {
            "from_version": self.initial_version, "to_version": project["version"],
            "files": [
                {"path": path, "before_sha256": self.initial_files.get(path),
                 "after_sha256": current.get(path),
                 "change": "added" if path not in self.initial_files else
                           "removed" if path not in current else "modified"}
                for path in sorted(self.initial_files.keys() | current.keys())
                if self.initial_files.get(path) != current.get(path)
            ],
            "basis": "host_file_hash_difference_not_repair_acceptance",
        }

    def planning(self):
        return {
            "status": "recorded_before_source" if self.outline else "not_recorded",
            "readme": self.outline, "first_source_change": self.first_source_change,
            "basis": "artifact_write_order_not_plan_quality_or_functional_acceptance",
        }

    def validate_responses(self, responses, expected_ids, project, *, candidate):
        ids = [row.item_id for row in responses]
        if len(ids) != len(set(ids)) or set(ids) - expected_ids:
            raise WorkflowError("REPAIR_RESPONSE_INVALID", "修改处理记录有重复或未知问题编号；只使用本轮repair_requests编号。")
        if candidate and expected_ids - set(ids):
            raise WorkflowError("REPAIR_RESPONSE_INCOMPLETE",
                f"本轮修改清单尚有未说明的项目：{sorted(expected_ids - set(ids))}；逐项说明修改、未改原因或阻碍。")
        current = hashes(project)
        changed = {row["path"] for row in self.changes(project)["files"]}
        for row in responses:
            if set(row.files) - current.keys():
                raise WorkflowError("REPAIR_RESPONSE_INVALID", f"{row.item_id}引用了不存在的当前工程文件。")
            if row.disposition == "changed" and (
                    not row.files or not set(row.files) <= changed):
                raise WorkflowError("REPAIR_CHANGE_UNPROVEN",
                    f"{row.item_id}标记changed须关联本轮实际有差异的文件；不能只用版本增加或未变文件证明修改。")
            if candidate and row.disposition == "blocked":
                raise WorkflowError("REPAIR_RESPONSE_BLOCKED",
                    f"{row.item_id}仍有阻碍；保留文件并用blocked/needs_input报告，不能提交无阻碍候选。")
