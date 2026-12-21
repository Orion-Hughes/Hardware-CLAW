"""Host-bound MCP actions. Never expose server filesystem arguments to the model."""
from typing import Literal
from pydantic import Field, model_validator
from .project import StrictModel

MCP_ACTION_LIMIT = 64
MCP_COMBINED_WAIT_MS = 150000
CI_QUOTA_EXHAUSTED = "WOKWI_CI_QUOTA_EXHAUSTED"
CI_QUOTA_NOTICE = "Wokwi 本月 CI 分钟已用尽，本轮停止仿真。"


def quota_exhausted(observations):
    return any(o.get("error_code") == CI_QUOTA_EXHAUSTED for o in observations)


OPERATIONS = ("wokwi_start_simulation", "wokwi_stop_simulation", "wokwi_resume_simulation",
              "wokwi_restart_simulation", "wokwi_get_status", "wokwi_write_serial",
              "wokwi_read_serial", "wokwi_read_pin", "wokwi_set_control",
              "wokwi_take_screenshot", "wokwi_export_vcd", "wait", "read_resource",
              "list_tools", "list_resources", "wait_serial", "sample_serial")


class MCPAction(StrictModel):
    offset_ms: int | None = Field(None, ge=0, le=90000,
        description="Read-only background offset from preceding foreground action completion; omit for sequential execution.")
    operation: Literal[*OPERATIONS] = Field(description="wokwi_read_pin只读取数字高低电平，不能读取电压值或ADC数值。")
    arguments: dict = Field(default_factory=dict, description="read_pin: partId/string, pin/string；set_control: partId/string, control/string, value/number；take_screenshot: partId/string；write_serial: text/string；read_serial: clear/bool可选；wait: milliseconds/int；wait_serial: contains/string(新完整行字面子串), timeout_ms/int；sample_serial: duration_ms/int；两窗口可选interval_ms/int(250..5000)、clock_prefix/string(紧接数字的固件毫秒前缀)，时限1..90000宿主ms；read_resource: name=diagram.json或wokwi.toml。其他操作传{}，路径由宿主绑定。")

    @model_validator(mode="after")
    def validate_arguments(self):
        fields = {
            "wait_serial": {"contains": str, "timeout_ms": int, "interval_ms": int, "clock_prefix": str, "since_action": int},
            "sample_serial": {"duration_ms": int, "interval_ms": int, "clock_prefix": str, "since_action": int},
            "wokwi_write_serial": {"text": str}, "wokwi_read_serial": {"clear": bool},
            "wokwi_read_pin": {"partId": str, "pin": str},
            "wokwi_set_control": {"partId": str, "control": str, "value": (int, float)},
            "wokwi_take_screenshot": {"partId": str}, "wait": {"milliseconds": int},
            "read_resource": {"name": str},
        }.get(self.operation, {})
        if set(self.arguments) - set(fields):
            raise ValueError("Unsupported arguments; filesystem paths are host-bound")
        required = set(fields) if self.operation != "wokwi_read_serial" else set()
        if self.operation in {"wait_serial", "sample_serial"}:
            required -= {"interval_ms", "clock_prefix", "since_action"}
            key = "timeout_ms" if self.operation == "wait_serial" else "duration_ms"
            if not (type(self.arguments.get(key)) is int and 1 <= self.arguments[key] <= 90000
                    and type(self.arguments.get("interval_ms", 500)) is int
                    and 250 <= self.arguments.get("interval_ms", 500) <= 5000):
                raise ValueError("Host window must be 1..90000ms; poll interval 250..5000ms")
            for key in ("contains", "clock_prefix"):
                if key in self.arguments and (not isinstance(self.arguments[key], str)
                        or not self.arguments[key].strip() or len(self.arguments[key]) > 128
                        or any(ord(c) < 32 for c in self.arguments[key])):
                    raise ValueError(f"{key} must be a nonblank printable single-line literal <=128 chars from actual firmware output; for generic fresh lines omit wait_serial and use sample_serial(duration_ms)")
        if required - set(self.arguments):
            raise ValueError("Missing required arguments")
        for key, value in self.arguments.items():
            allowed = fields[key] if isinstance(fields[key], tuple) else (fields[key],)
            if type(value) not in allowed:
                raise ValueError("Invalid argument type")
            if isinstance(value, str) and (len(value) > (4096 if key == "text" else 128) or "\x00" in value):
                raise ValueError("Argument too long or contains NUL")
        if self.operation == "wait" and not 0 <= self.arguments["milliseconds"] <= 10000:
            raise ValueError("wait must be 0..10000 milliseconds")
        if self.operation == "read_resource" and self.arguments["name"] not in {"diagram.json", "wokwi.toml"}:
            raise ValueError("Only registered project resources may be read")
        if self.operation == "wokwi_set_control":
            import math
            if not math.isfinite(self.arguments["value"]):
                raise ValueError("Control value must be finite")
        return self


class InspectSimulationInput(StrictModel):
    expected_version: int = Field(ge=0)
    actions: list[MCPAction] = Field(min_length=1, max_length=MCP_ACTION_LIMIT, description="单次独立MCP会话：宿主自动启动，依次执行动作，最后关闭。跨调用不保留仿真状态。")

    @model_validator(mode="after")
    def wait_budget(self):
        explicit = sum(a.arguments["milliseconds"] for a in self.actions if a.operation == "wait")
        windows = [(i, a.arguments[k]) for i, a in enumerate(self.actions)
                   for k in ("timeout_ms", "duration_ms") if k in a.arguments]
        combined = explicit + sum(ms for _, ms in windows)
        issues = []
        anchor = None
        background = False
        foreground_ms = last_read_ms = 0
        for i, action in enumerate(self.actions):
            start = action.arguments.get("since_action")
            duration = sum(action.arguments.get(k, 0) for k in ("milliseconds", "timeout_ms", "duration_ms"))
            if action.offset_ms is not None:
                background = True
                if (anchor is None or self.actions[anchor].operation not in
                        {"wait", "wait_serial", "wokwi_set_control", "wokwi_write_serial",
                         "wokwi_take_screenshot", "wokwi_read_pin", "wokwi_read_serial", "wokwi_get_status"} or
                        action.operation not in {"sample_serial", "wokwi_read_serial", "wokwi_read_pin",
                                                 "wokwi_take_screenshot", "wokwi_get_status"} or
                        action.operation == "wokwi_read_serial" and action.arguments.get("clear") is not False or
                        start is not None and (start != anchor or action.offset_ms)):
                    issues.append(f"actions[{i}]: invalid background read, anchor or serial scope")
                last_read_ms = max(last_read_ms, foreground_ms + action.offset_ms + duration)
            else:
                foreground_ms += duration
                anchor = i
            if start is not None and (not 0 <= start < i or self.actions[start].operation not in
                    {"wokwi_set_control", "wokwi_write_serial"} or any(
                        a.operation in {"wokwi_restart_simulation", "wokwi_start_simulation", "wokwi_stop_simulation"}
                        or a.arguments.get("clear") for a in self.actions[start:i])):
                issues.append(f"actions[{i}]: since_action must reference an earlier input without reset or clear")
        if background:
            if any(a.operation in {"wokwi_restart_simulation", "wokwi_stop_simulation", "wokwi_start_simulation",
                                   "wokwi_resume_simulation"} or
                   a.operation == "wokwi_read_serial" and a.arguments.get("clear") is not False for a in self.actions):
                issues.append("Background reads require one continuous session without serial clear")
            if max(foreground_ms, last_read_ms) > MCP_COMBINED_WAIT_MS:
                issues.append("Background schedule exceeds 150000ms including offsets")
        if explicit > 60000:
            issues.append(f"Total explicit wait exceeds 60 seconds: {explicit}ms, reduce wait by at least {explicit-60000}ms")
        if combined > MCP_COMBINED_WAIT_MS:
            issues.append(f"Combined worst-case waits/windows exceed 150s host budget: {combined}ms, "
                          f"reduce combined total by at least {combined-MCP_COMBINED_WAIT_MS}ms")
            if windows:
                index, longest = max(windows, key=lambda row: row[1])
                available = longest - (combined - MCP_COMBINED_WAIT_MS)
                if available > 0 and explicit <= 60000:
                    issues.append(f"Keeping other actions unchanged leaves {available}ms for actions[{index}]. "
                                  "Rebalance instead if this would miss the target. Each window must stay <=90000ms")
        if issues:
            raise ValueError("; ".join(issues))
        return self


class ReadSimulationEvidenceInput(StrictModel):
    expected_version: int = Field(ge=0)
    attempt: str = Field(pattern=r"^[a-f0-9]{32}$")
    filename: str = Field(pattern=r"^[a-z0-9-]+\.(json|log|vcd|png)$", description="inspect_simulation.evidence_sha256中登记的文件名。PNG返回校验后的图片路径与尺寸，不返回Base64文本。")
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=4000, ge=1, le=16000)
