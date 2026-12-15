"""Host-derived delivery evidence. Implementation prose is not an acceptance oracle."""
import configparser
import hashlib
import json

from .gpio_map import build_gpio_map, render_markdown
from .observability import observability
from .scaffold import baseline
from .service import fail, safe_path

PREFIX = "_hwclaw/"


def json_bytes(value):
    return json.dumps(value, ensure_ascii=False, indent=2).encode("utf-8")


def assemble(project, state, check_report, build):
    """Produce relocatable facts from the exact checked/compiled snapshot.

    No model call, source-code inference, test expectations, or acceptance score.
    Old builds without retained logs remain usable, with an explicit evidence gap.
    """
    diagram = json.loads(state["files"]["diagram.json"])
    config = configparser.ConfigParser(interpolation=None)
    config.read_string(state["files"]["platformio.ini"])
    template = baseline()
    from ..deployment.images import require_simulation_profile
    target = {
        "kind": "simulation",
        "template_id": template["template_id"],
        "template_version": template["version"],
        "template_scope": template["scope"],
        "environment": "esp32s3",
        "settings": dict(config["env:esp32s3"]),
        "profile": require_simulation_profile(state),
        "physical_validation": "not_performed",
    }
    gpio = build_gpio_map(state)
    hardware = []
    for part in diagram["parts"]:
        info = state["hardware"][part["id"]]
        profile = info.get("profile", {})
        hardware.append({
            "instance_id": part["id"], "hardware_id": info["summary"]["id"],
            "part_type": part["type"], "attrs": part.get("attrs", {}),
            "summary": info["summary"],
            "simulation": profile.get("simulation", {}),
            "driver_profile": profile.get("driver_profile", {}),
            "source_refs": profile.get("source_refs", []),
        })

    files = {
        PREFIX + "requirements.json": json_bytes({
            "scope": "saved_original_requirement_not_complete_conversation_or_acceptance_baseline",
            "requirements": state["requirements"],
        }),
        PREFIX + "design.json": json_bytes(state["design"]),
        PREFIX + "hardware.json": json_bytes({"instances": hardware}),
        PREFIX + "gpio-map.json": json_bytes(gpio),
        PREFIX + "observability.json": json_bytes(observability(state)),
        PREFIX + "gpio-map.md": render_markdown(gpio).encode("utf-8"),
        PREFIX + "static-check.json": json_bytes(check_report),
    }
    gaps = []
    log = {"status": "unavailable", "ref": None}
    checksum = build.get("log_sha256")
    if checksum:
        path = safe_path(project.meta / "builds", build["attempt"] + "/build.log")
        if not path.is_file():
            fail("BUILD_LOG_CHANGED", "已登记的编译日志缺失，不能导出不一致的验收资料。")
        content = path.read_bytes()
        if hashlib.sha256(content).hexdigest() != checksum:
            fail("BUILD_LOG_CHANGED", "已登记的编译日志哈希不一致，保留原证据并停止导出。")
        files[PREFIX + "build.log"] = content
        log = {"status": "retained", "ref": PREFIX + "build.log", "sha256": checksum}
    else:
        gaps.append("BUILD_LOG_UNAVAILABLE: 此编译记录没有带哈希的持久化日志。")
    if gpio["status"] != "ready":
        gaps.append("GPIO_MAP_INCOMPLETE: 接线表存在缺口，不能视为固件或电气验证。")
    # Deliberately omit machine-specific work directories and artifact paths.
    files[PREFIX + "build.json"] = json_bytes({
        "version": state["version"], "attempt": build["attempt"],
        "source_sha256": build["source_sha256"], "verdict": build["verdict"],
        "exit_code": build.get("exit_code"), "elapsed_seconds": build.get("elapsed_seconds"),
        "compiler_policy": build.get("compiler_policy"),
        "quality_errors": build.get("quality_errors", []),
        "target": target, "diagnostics": build.get("diagnostics", []),
        "artifacts": {
            name: {"ref": "firmware/" + name, "sha256": build["artifacts"][name]["sha256"]}
            for name in ("firmware.bin", "firmware.elf")
        },
        "log": log,
    })
    handoff = {
        "schema_version": 1,
        "producer": "host_program",
        "target": target,
        "requirements_ref": PREFIX + "requirements.json",
        "design_ref": PREFIX + "design.json",
        "hardware_ref": PREFIX + "hardware.json",
        "gpio_map_ref": PREFIX + "gpio-map.json",
        "observability_ref": PREFIX + "observability.json",
        "gpio_markdown_ref": PREFIX + "gpio-map.md",
        "static_check_ref": PREFIX + "static-check.json",
        "build_ref": PREFIX + "build.json",
        "behavior_description": {
            "ref": "README.md",
            "authority": "agent2_implementation_claim_not_acceptance_criteria",
            "completeness": "not_checked",
        },
        "gaps": gaps,
        "boundaries": [
            "Compile/static success is not functional acceptance.",
            "GPIO map describes diagram connectivity, not firmware configuration or electrical safety.",
            "Use confirmed user requirements for acceptance; do not derive correctness from implementation claims.",
            "Original requirement snapshot may omit follow-up requests; coordinator must supply current confirmed requirements.",
            "This delivery uses the simulation build, not the separate physical upload build.",
        ],
    }
    return files, handoff
