"""Deterministic configuration, assembled from maintained templates and saved design."""
import json
import re
import copy
from .. import limits
from ..tools.templates import read_template
from .service import fail


def baseline():
    return json.loads(read_template("esp32s3_vscode"))


def normalize_design(design):
    if design["board_id"] != "esp32_s3_devkitc1_n32r16v":
        fail("UNSUPPORTED_BASELINE", "vscode当前仅支持登记的ESP32-S3 UART0仿真基线。")
    expected = {tuple(sorted(e[:2])) for e in baseline()["serial_connections"]}
    for edge in design["connections"]:
        pair = tuple(sorted((edge["a"], edge["b"])))
        if any(x.startswith("$serialMonitor:") or x in {"mcu:TX", "mcu:RX"} for x in pair) and pair not in expected:
            fail("SERIAL_CONFLICT", "当前UART0串口端点必须用于交叉连接的serialMonitor。")
    present = {tuple(sorted((e["a"], e["b"]))) for e in design["connections"]}
    for a, b, *_ in baseline()["serial_connections"]:
        if tuple(sorted((a, b))) not in present:
            design["connections"].append({"a": a, "b": b})


def registry_dependencies(hardware):
    return {(d["name"], d["version"]) for info in hardware.values()
            for d in info["profile"].get("driver_profile", {}).get("dependencies", [])
            if d.get("resolution") != "local_bundle"}


def _validate_registry_declaration(deps, known):
    for dep in deps:
        name, version = dep["name"], dep["version"]
        if ((name, version) not in known or not re.fullmatch(r"[A-Za-z0-9 _./+-]+", name)
                or not re.fullmatch(r"[0-9][0-9A-Za-z.+-]*", version)):
            fail("UNSUPPORTED_DEPENDENCY", f"{name}@{version}不是所选硬件快照登记的远程固定版本；"
                 "vscode可传入空dependencies，由程序解析；local_bundle不写入该字段。")


def pin_design_dependencies(design, hardware):
    """Complete and deduplicate a new VS Code design from the hardware snapshot."""
    known = registry_dependencies(hardware)
    _validate_registry_declaration(design["dependencies"], known)
    versions = {}
    for name, version in sorted(known):
        key = name.casefold()
        if key in versions and versions[key] != (name, version):
            other_name, other_version = versions[key]
            fail("DEPENDENCY_CONFLICT", f"所选硬件对同一构建库登记了不一致的标识或版本："
                 f"{other_name}@{other_version} 与 {name}@{version}。需要调整选型或修订硬件资料；此次未保存。")
        versions[key] = (name, version)
    resolved = [{"name": name, "version": version} for name, version in sorted(versions.values())]
    if len(resolved) > limits.DEPENDENCIES:
        fail("DEPENDENCY_LIMIT", "所选硬件的固定远程库总数超出工程限制；此次未保存。")
    _validate_registry_declaration(resolved, known)
    design["dependencies"] = resolved


def render(state):
    design = state["design"]
    if not design:
        fail("DESIGN_REQUIRED", "先保存设计。")
    if state["template"] != "vscode":
        fail("UNSUPPORTED_TEMPLATE", "scaffold仅用于vscode交付模式。")
    # Dependencies must come from the pinned hardware snapshot, not arbitrary URLs/scripts.
    _validate_registry_declaration(design["dependencies"], registry_dependencies(state["hardware"]))
    data = baseline()
    dependencies = "\n".join("    " + d["name"] + "@" + d["version"] for d in design["dependencies"])
    diagram = {"version": 1, "author": "Hardware-CLAW", "editor": "wokwi",
               "parts": [{"type": info["upstream_definition"]["type"], "id": name,
                          "top": i * 150, "left": i * 230, "rotate": 0,
                          "attrs": simulation_attrs(info)}
                         for i, (name, info) in enumerate(state["hardware"].items())],
               "connections": [[e["a"], e["b"], wire_color(e), []] for e in design["connections"]],
               "serialMonitor": data["serialMonitor"]}
    if any(p["type"].startswith("chip-") for p in diagram["parts"]):
        fail("UNSUPPORTED_CUSTOM_CHIP", "当前交付未包含自定义芯片wasm资源。")
    return {"platformio.ini": data["platformio"].replace("{{dependencies}}", dependencies),
            "wokwi.toml": data["wokwi"], "diagram.json": json.dumps(diagram, ensure_ascii=False, indent=2)}


def wire_color(edge):
    ends = (edge["a"], edge["b"])
    if any(x.startswith("$serialMonitor:") for x in ends):
        return ""
    if any(":GND" in x for x in ends):
        return "black"
    if any(":3V3" in x or ":VCC" in x or x.endswith(":5V") for x in ends):
        return "red"
    return "green"


def simulation_attrs(info):
    """Return catalog-owned Wokwi attributes, rather than relying on model defaults."""
    attrs = copy.deepcopy(info.get("profile", {}).get("simulation", {}).get("proposed_attrs", {}))
    if not isinstance(attrs, dict) or any(not isinstance(key, str) or not isinstance(value, str) for key, value in attrs.items()):
        hardware_id = info.get("summary", {}).get("id", "<unknown>")
        fail("INVALID_SIMULATION_ATTRS", f"硬件{hardware_id}的Wokwi属性配置必须是字符串映射。")
    return attrs
