"""Read-only, version-bound acceptance input checks. Never compile or simulate."""
import hashlib
import json
from pathlib import PurePosixPath

from ..coordinator.store import WorkflowError
from ..projects.service import digest, ProjectError, safe_path
from ..validation.files import check


def _sha_file(path):
    checksum = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            checksum.update(block)
    return checksum.hexdigest()


def _export_snapshot(project, state, exported):
    """Check legacy/new deliveries without rebuilding or rewriting old projects."""
    if not exported:
        return {"status": "absent", "schema_version": None, "handoff": None}
    folder = project.root / "exports" / f"v{state['version']:06d}"
    archive = folder / "project.zip"
    try:
        manifest = json.loads((folder / "manifest.json").read_text("utf-8"))
        embedded = json.loads((folder / "simulation/_hwclaw_manifest.json").read_text("utf-8"))
        if (manifest != embedded or manifest["project_id"] != project.id
                or manifest["version"] != state["version"]
                or not archive.is_file() or _sha_file(archive) != exported["sha256"]):
            raise ValueError("交付索引、归属、版本或压缩包不一致")
        hashes = manifest["files"]
        if not isinstance(hashes, dict):
            raise ValueError("交付文件索引无效")
        for name, checksum in hashes.items():
            path = PurePosixPath(name)
            if (not isinstance(name, str) or "\\" in name or ":" in name
                    or path.is_absolute() or any(p in {".", ".."} for p in name.split("/"))):
                raise ValueError("交付路径越界")
            actual = folder / "simulation" / name
            if not actual.is_file() or _sha_file(actual) != checksum:
                raise ValueError("交付文件哈希不一致")
        actual_files = {p.relative_to(folder / "simulation").as_posix()
                        for p in (folder / "simulation").rglob("*") if p.is_file()}
        if actual_files != set(hashes) | {"_hwclaw_manifest.json"}:
            raise ValueError("交付文件集合不一致")
        for name, text in state["files"].items():
            if hashes.get(name) != digest(text):
                raise ValueError("交付未对应当前源文件快照")
        if manifest.get("schema_version") == 3:
            handoff = manifest["handoff"]
            refs = [v for k, v in handoff.items() if k.endswith("_ref")]
            refs.append(handoff["behavior_description"]["ref"])
            if any(ref not in hashes for ref in refs):
                raise ValueError("交接引用未被交付哈希覆盖")
        return {
            "status": "verified", "schema_version": manifest["schema_version"],
            "handoff": manifest.get("handoff"), "source_sha256": manifest.get("source_sha256"),
            "manifest_ref": f"exports/v{state['version']:06d}/manifest.json",
            "archive_sha256": exported["sha256"],
        }
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise WorkflowError("VERIFICATION_DELIVERY_CHANGED", "交付文件校验失败；不修改原工程或旧导出。") from exc


def prepare_acceptance_input(project, request):
    """Inspect source, artifacts and targets; unavailable evidence is not a pass."""
    with project.locked():
        state = project._load()
        project._check_live_files(state)
        expected = request.get("expected_project_version")
        if expected is not None and expected != state["version"]:
            raise WorkflowError("VERIFICATION_VERSION_CONFLICT", "验收请求版本与当前工程不一致。")
        if not state.get("design") or "diagram.json" not in state["files"]:
            raise WorkflowError("PROJECT_INCOMPLETE", "执行前提检查需要已有设计和电路；可另行审核不完整工程。")
        identity = digest(json.dumps(state, ensure_ascii=False, sort_keys=True))
        # Read artifact facts directly: public project summaries may themselves
        # derive current review status through this prerequisite checker.
        export_path = project.meta / "export.json"
        exported = json.loads(export_path.read_text("utf8")) if export_path.exists() else None
        if exported and exported.get("version") != state["version"]:
            exported = None
        summary = {"build": project.build_status(state), "export": exported}
        static = check(state)
        gaps = []
        build = summary["build"]
        compiled = {"status": "unavailable", "artifacts": {}}
        if isinstance(build, dict) and build.get("verdict") == "pass":
            from ..projects.vscode_delivery import verified_build
            try:
                verified_build(project, state)
                for name in ("firmware.bin", "firmware.elf"):
                    compiled["artifacts"][name] = {"sha256": build["artifacts"][name]["sha256"],
                        "ref": f".hwclaw/builds/{build['attempt']}/{name}"}
                checksum = build.get("log_sha256")
                if checksum:
                    log = safe_path(project.meta / "builds", build["attempt"] + "/build.log")
                    if not log.is_file() or _sha_file(log) != checksum:
                        raise WorkflowError("VERIFICATION_BUILD_LOG_CHANGED", "编译日志缺失或被修改。")
                else:
                    gaps.append("BUILD_LOG_UNAVAILABLE: 旧构建没有持久化日志哈希。")
            except ProjectError as exc:
                if exc.code == "BUILD_REQUIRED":
                    raise WorkflowError("VERIFICATION_BUILD_STALE",
                                        "成功构建记录不再匹配当前源码/驱动包指纹；不能复用为当前验收证据。") from exc
                raise WorkflowError("VERIFICATION_FIRMWARE_CHANGED",
                                    f"固件缺失或哈希不一致（{exc.code}）；不自动重新编译或修补。") from exc
            compiled.update(status="verified", attempt=build["attempt"],
                            source_sha256=build["source_sha256"])
        else:
            gaps.append("BUILD_NOT_VERIFIED: 没有当前修订的成功编译证据；可审查或规划，但不能据此执行。")
        delivery = _export_snapshot(project, state, summary["export"])
        if delivery["status"] == "absent":
            gaps.append("DELIVERY_UNAVAILABLE: 从受管源文件准备资料，不生成或改写导出。")
        elif delivery["schema_version"] != 3:
            gaps.append("LEGACY_DELIVERY: 旧交付没有新handoff，程序直接派生现有事实。")
        if (compiled["status"] == "verified" and delivery["status"] == "verified"
                and delivery["source_sha256"] != compiled["source_sha256"]):
            raise WorkflowError("VERIFICATION_DELIVERY_CHANGED", "交付与编译源码身份不一致。")
        target = {"kind": "simulation", "status": "unavailable"}
        try:
            from ..deployment.images import require_simulation_profile
            target.update(status="registered", profile=require_simulation_profile(state))
        except ProjectError as exc:
            gaps.append(f"TARGET_UNCONFIRMED: {exc.code}；旧工程不强行套用当前仿真配置。")
        if static["verdict"] != "pass":
            gaps.append("STATIC_CHECK_FAILED: 当前基础检查存在问题；不是已就绪的执行工程。")
        original = state["requirements"]["original"]
        return {
            "schema_version": 1, "producer": "host_program",
            "project_id": project.id, "project_version": state["version"],
            "project_identity": identity,
            "source_files": {name: digest(text) for name, text in state["files"].items()},
            "static_check": static, "build": compiled, "delivery": delivery, "target": target,
            "execution_ready": (static["verdict"] == "pass" and compiled["status"] == "verified"
                                and target["status"] == "registered"),
            "requirements_basis": {
                "original": original,
                "task_original": request.get("original_request"),
                "planning_request": request.get("user_request"),
                "authority": "saved_user_requirement; implementation_prose_is_not_an_oracle",
                "followup_history": "not_reconstructed; caller_must_confirm_requirement_changes",
            },
            "implementation_description": {
                "ref": "README.md" if "README.md" in state["files"] else None,
                "authority": "implementation_claim_not_acceptance_criteria",
                "completeness": "not_checked",
            },
            "gaps": gaps, "simulation_execution_enabled": False,
            "capability_probe": "not_connected; channels_are_source_declared_not_runtime_verified",
            "functional_verdict": "unverified",
        }
