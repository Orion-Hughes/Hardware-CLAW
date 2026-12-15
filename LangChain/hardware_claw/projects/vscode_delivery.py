"""Immutable, relocatable simulator folder containing actual checked firmware."""
import hashlib
import json
import os
import shutil
import uuid
import time
import zipfile
from pathlib import Path
from .service import atomic_json, fail, delivery_owned_path
from .scaffold import baseline
from .acceptance_handoff import assemble
from ..adapters.compiler import fingerprint
from ..validation.files import check
from ..catalog.driver_bundles import bundle_bytes, project_driver_bundles


def sha(data):
    return hashlib.sha256(data).hexdigest()


def publish_directory(stage, target):
    """Bounded retries for Windows transient directory access/sharing failures."""
    for attempt in range(5):
        if target.exists():
            fail("EXPORT_CONFLICT", "交付目录已存在，不覆盖。")
        try:
            os.replace(stage, target)
            return
        except PermissionError as exc:
            if getattr(exc, "winerror", None) not in {5, 32} or attempt == 4:
                raise
            time.sleep(0.05 * 2 ** attempt)


def verified_build(project, state):
    build = project.build_status(state)
    if not isinstance(build, dict) or build.get("verdict") != "pass" or build.get("source_sha256") != fingerprint(state):
        fail("BUILD_REQUIRED", "当前版本尚无匹配的真实编译固件，先compile_project。")
    blobs = {}
    for name in ("firmware.bin", "firmware.elf"):
        artifact = build.get("artifacts", {}).get(name, {})
        path = project.meta / "builds" / build["attempt"] / name
        if not path.is_file() or sha(path.read_bytes()) != artifact.get("sha256"):
            fail("BUILD_CHANGED", "固件缺失或哈希不一致，不能交付。")
        blobs["firmware/" + name] = path.read_bytes()
    for bundle in project_driver_bundles(state):
        for name, data in bundle_bytes(bundle).items():
            if name in blobs:
                fail("HOST_MANAGED_DEPENDENCY", f"本地驱动包输出路径冲突：{name}。")
            blobs[name] = data
    return build, blobs


def verify_folder(folder, hashes):
    actual = {p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file()}
    return actual == set(hashes) and all(sha((folder / name).read_bytes()) == value for name, value in hashes.items())


def export(project, expected_version):
    with project.locked():
        state = project._load()
        project._check_version(state, expected_version)
        project._check_live_files(state)
        report = project._summary(state)["file_check"]
        if not report or report["verdict"] != "pass" or check(state)["verdict"] != "pass":
            fail("CHECK_REQUIRED", "先对当前版本运行基础检查。")
        build, blobs = verified_build(project, state)
        validation = project.validation_status(state)
        handoff_files, handoff = assemble(project, state, report, build)
        target = project.root / "exports" / f"v{expected_version:06d}"
        existing = project._summary(state)["export"]
        if target.exists() and existing:
            # Review happens AFTER export. Its live result is an overlay, not
            # permission to rewrite or invalidate the immutable artifact bundle.
            archive = target / "project.zip"
            if (not archive.is_file() or sha(archive.read_bytes()) != existing["sha256"]
                    or not verify_folder(target / "simulation", existing["folder_hashes"])):
                fail("EXPORT_CONFLICT", "已有交付已变化，不覆盖。")
            return existing | validation
        reserved = {"OPEN_IN_VSCODE.md", "_hwclaw_manifest.json"}
        reserved.update(f'{bundle["install"]["destination"]}/bundle.json' for bundle in project_driver_bundles(state))
        reserved.update(f'{bundle["install"]["destination"]}/{item["path"]}'
                        for bundle in project_driver_bundles(state) for item in bundle["files"])
        if set(state["files"]) & reserved or any(delivery_owned_path(name) for name in state["files"]):
            fail("RESERVED_FILE", "firmware、_hwclaw和交付说明保留给导出服务。")
        blobs.update({n: c.encode() for n, c in state["files"].items()})
        blobs.update(handoff_files)
        blobs[".vscode/extensions.json"] = json.dumps(baseline()["extensions"], indent=2).encode()
        blobs["OPEN_IN_VSCODE.md"] = (
            "# 运行仿真\n\n用VS Code打开本文件所在文件夹，安装Wokwi扩展并激活你自己的授权，"
            "按F1执行 `Wokwi: Start Simulator`。固件已编译；具体操作与预期行为见README.md（Agent2实现声明，非验收结果）。\n\n"
            f"编译通过；仿真执行：{validation['simulation']}；行为判定：{validation['behavior']}。这些状态不代表完整功能或真机验证。\n\n"
            f"平台范围（受控模板）：{handoff['target']['template_scope']}\n\n"
            "验收资料入口：_hwclaw_manifest.json中的handoff；_hwclaw内包含需求快照、设计、"
            "器件参数、GPIO表和检查/构建证据。资料由程序生成；缺口见handoff.gaps。"
            "验收仍需当前已确认需求，不能把README或源码当作正确性的独立依据。\n\n"
            "请在工程副本中修改。仿真命令不会重新编译；推荐回到Hardware-CLAW修改并重新导出。"
            "手动重建需安装PlatformIO，执行 `pio run -e esp32s3`，将.pio/build/esp32s3/下"
            "firmware.bin和firmware.elf复制至firmware/后再启动。\n"
        ).encode()
        manifest = {"schema_version": 3, "project_id": project.id, "version": expected_version,
                    "source_sha256": build["source_sha256"], "files": {n: sha(b) for n, b in blobs.items()},
                    "build": "pass", "simulation": validation['simulation'], "behavior": validation['behavior'],
                    "evaluation": validation['evaluation'], "handoff": handoff}
        blobs["_hwclaw_manifest.json"] = json.dumps(manifest, ensure_ascii=False, indent=2).encode()
        hashes = {n: sha(b) for n, b in blobs.items()}
        if target.exists():
            # Never silently replace a folder the user may have edited.
            if not verify_folder(target / "simulation", hashes):
                fail("EXPORT_CONFLICT", "交付文件夹已有变化，不覆盖；请创建新修订。")
            try:
                with zipfile.ZipFile(target / "project.zip") as z:
                    if set(z.namelist()) != set(blobs) or any(sha(z.read(n)) != hashes[n] for n in blobs):
                        fail("EXPORT_CONFLICT", "已有压缩包内容变化。")
            except (OSError, ValueError, zipfile.BadZipFile):
                fail("EXPORT_CONFLICT", "已有压缩包无法验证。")
        else:
            target.parent.mkdir(exist_ok=True)
            stage = target.parent / (".delivery-" + uuid.uuid4().hex + ".tmp")
            try:
                folder = stage / "simulation"
                folder.mkdir(parents=True)
                for name, data in blobs.items():
                    path = folder / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(data)
                with zipfile.ZipFile(stage / "project.zip", "x", zipfile.ZIP_DEFLATED) as z:
                    for name, data in blobs.items():
                        z.writestr(name, data)
                (stage / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
                publish_directory(stage, target)
            finally:
                if stage.exists():
                    shutil.rmtree(stage)
        data = {"version": expected_version, "archive": str(target / "project.zip"),
                "manifest": str(target / "manifest.json"), "simulation_folder": str(target / "simulation"),
                "sha256": sha((target / "project.zip").read_bytes()), "folder_hashes": hashes,
                "delivery_status": "ready_for_vscode", "build": "pass", **validation}
        atomic_json(project.meta / "export.json", data)
        return data


def delivery(project):
    with project.locked():
        state = project._load()
        project._check_live_files(state)
        summary = project._summary(state)
        exported = summary["export"]
        valid = bool(exported and summary["file_check"] and summary["file_check"]["verdict"] == "pass")
        if valid:
            from .service import ProjectError
            try:
                verified_build(project, state)
                target = project.root / "exports" / f"v{state['version']:06d}"
                archive = target / "project.zip"
                valid = archive.is_file() and sha(archive.read_bytes()) == exported["sha256"] and verify_folder(target / "simulation", exported["folder_hashes"])
            except (ProjectError, OSError, KeyError):
                valid = False
        build = summary["build"]
        return {"project_id": project.id, "version": state["version"],
                "delivery_status": "ready_for_vscode" if valid else "incomplete",
                "archive": exported["archive"] if valid else None,
                "simulation_folder": exported["simulation_folder"] if valid else None,
                "build": build.get("verdict") if isinstance(build, dict) else build,
                **project.validation_status(state), "evaluation_required": False,
                "simulation_execution_enabled": False,
                "simulation_owner": "verification"}
