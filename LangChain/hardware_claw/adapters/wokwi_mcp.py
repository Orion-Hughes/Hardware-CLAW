"""Official MCP SDK + Wokwi CLI, one bounded, version-bound session per batch.

No simulator protocol reimplementation and no generated source modifications.
"""
import asyncio
import hashlib
import json
import os
import re
import time
import tomllib
import uuid
import traceback
from datetime import timedelta
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.shared.exceptions import McpError

from .compiler import compiler_env
from .simulator import CLI, read_token, subject
from ..contracts.simulation_mcp import CI_QUOTA_EXHAUSTED, InspectSimulationInput
from ..projects.service import ROOT, ProjectError, atomic_json, fail, safe_path
from ..projects.vscode_delivery import verified_build
from ..validation.files import check
from ..catalog import KnowledgeCatalog
from .. import limits
from .mcp_backend import select_backend
from .png_evidence import decode_png, png_info
from .vcd_evidence import vcd_info
from .serial_window import SerialCursor, SerialScopes, observe, window_summary
from .continuous_timeline import ContinuousTimeline

TESTED_CLI_VERSION = "0.29.0"
CALL_TIMEOUT = limits.MCP_CALL_SECONDS
SESSION_TIMEOUT = limits.MCP_SESSION_SECONDS
MAX_EVIDENCE_BYTES = limits.MCP_EVIDENCE_BYTES
PLAN = {"mode": "official_mcp_v1", "scope": "interactive observations; no functional acceptance"}
READ_OPERATIONS = {"wokwi_read_serial", "wokwi_read_pin", "wokwi_get_status",
                   "wokwi_take_screenshot", "wokwi_export_vcd", "read_resource",
                   "list_tools", "list_resources"}


def ci_quota_failure(records, stderr):
    """Require a failed launch and the CLI's own diagnostic, never firmware output."""
    return any(r.get("operation") in {"wokwi_start_simulation", "wokwi_restart_simulation"}
               and r.get("status") == "tool_error" for r in records) and bool(re.search(
        r"^Error: API Error: You have used up your [^\r\n]{1,80} monthly CI minute quota\.",
        stderr, re.MULTILINE | re.IGNORECASE))


def decode_result(raw, operation):
    """Interpret only the versioned official envelope, never business serial text."""
    texts = [c.get("text", "") for c in raw.get("content", []) if c.get("type") == "text"]
    text = "\n".join(texts)
    status = "ok"
    if raw.get("isError") or (operation != "wokwi_read_serial" and any(t.startswith("Error: ") for t in texts)):
        status = "tool_error"
    if operation == "wokwi_take_screenshot" and status == "ok" and text.startswith("Screenshot taken (base64): ") and text.endswith("..."):
        status = "unsupported"
    data = {"status": status, "text": text[-4000:], "text_characters": len(text), "text_truncated": len(text) > 4000}
    if operation == "wokwi_take_screenshot" and status == "unsupported":
        data["reason"] = "Official CLI 0.29.0 returns only the first 100 base64 characters; no complete image."
    if operation == "wokwi_get_status" and status == "ok":
        try:
            data["simulation_status"] = json.loads(text)
        except ValueError:
            data.update(status="tool_error", reason="Malformed official status response")
    if operation == "wokwi_read_pin" and status == "ok":
        data["scope"] = "digital_logic_only"
        data["limitation"] = "只能判断数字高低电平，不能读取电压值、ADC数值或PWM占空比。"
        structured = raw.get("structuredContent") or {}
        if structured.get("scope") == "digital_logic_only":
            value = structured.get("value")
            if type(value) is bool or type(value) in {int,float} and value in {0,1}:
                data["pin_state"] = {"value": bool(value), "voltage": None}
            else:
                data.update(status="partial", reason="Official response lacks a valid digital level")
            return data
        match = re.fullmatch(r"Pin .+ on .+: (true|false|[\d.+-]+) \(([^)]+)V\)", text)
        if match:
            value, voltage = match.groups()
            try:
                numeric_voltage = float(voltage)
            except ValueError:
                numeric_voltage = None
            data["pin_state"] = {"value": value == "true" if value in {"true", "false"} else float(value), "voltage": numeric_voltage}
            if numeric_voltage is None:
                data.update(status="partial", reason="Official MCP returned logical value but no numeric voltage.")
    if operation in {"wokwi_set_control", "wokwi_write_serial"}:
        data["effect_verified"] = False
        data["verification_note"] = "Acknowledgement alone does not prove the firmware received or acted on this input."
    return data


def validate_controls(state, actions):
    """Official controlSet may acknowledge unknown names; require local sourced metadata."""
    design = state["design"]
    ids = {"mcu": design["board_id"], **{c["instance_id"]: c["hardware_id"] for c in design["components"]}}
    catalog = KnowledgeCatalog()
    for action in actions:
        if action.operation != "wokwi_set_control":
            continue
        args = action.arguments
        if args["partId"] not in ids:
            fail("MCP_CONTROL_UNDOCUMENTED", "元件未在当前设计登记，不能确认控制接口。")
        profile = catalog.get(ids[args["partId"]])["profile"]
        controls = profile.get("generation_profile", {}).get("controls", [])
        control = next((c for c in controls if isinstance(c, dict) and c.get("name") == args["control"]), None)
        if not control or not control.get("source_ref"):
            fail("MCP_CONTROL_UNDOCUMENTED", "控制项缺少本地有来源的资料，不能凭官方确认文本推断有效。")
        bounds = control.get("range")
        if isinstance(bounds, list) and len(bounds) == 2 and not bounds[0] <= args["value"] <= bounds[1]:
            fail("INVALID_ARGUMENT", "控制值超出登记范围。")
        if control.get("type") == "int" and not float(args["value"]).is_integer():
            fail("INVALID_ARGUMENT", "该控制项需要整数。")


def validate_config(text):
    config = tomllib.loads(text)
    wokwi = config.get("wokwi", {})
    if (set(config) != {"wokwi"} or set(wokwi) - {"version", "firmware", "elf"}
            or wokwi.get("version") != 1 or wokwi.get("firmware") != "firmware/firmware.bin"
            or wokwi.get("elf") != "firmware/firmware.elf"):
        fail("UNSUPPORTED_MCP_CONFIG", "MCP当前仅支持受控固件路径的标准配置；外部路径、自定义芯片和SD卡暂不开放。")


async def run_session(work, actions, token, *, timeout=SESSION_TIMEOUT, timeline_spec=None):
    """Raw evidence is saved incrementally, including failures and cancellation."""
    started = time.monotonic()
    records = []
    stream = None
    result = {"mode": PLAN["mode"], "execution_status": "running", "records": records,
              "full_project_acceptance": "not_evaluated"}
    env = compiler_env(work)
    env["WOKWI_CLI_TOKEN"] = token
    backend = select_backend()
    result["backend"] = {k:v for k,v in backend.items() if k not in {"command", "prefix"}}
    params = StdioServerParameters(command=backend["command"], args=[*backend["prefix"], "mcp", "--quiet", str(work)], cwd=str(work), env=env)
    used_bytes = 0

    def persist(name, value):
        nonlocal used_bytes
        raw = json.dumps(value, ensure_ascii=False, indent=2).replace(token, "[REDACTED]").encode()
        if used_bytes + len(raw) > MAX_EVIDENCE_BYTES:
            if name == "error.json":
                return  # Preserve the original failure and any remaining timeline budget.
            fail("MCP_OUTPUT_LIMIT", "MCP证据超过输出预算，停止会话。")
        used_bytes += len(raw)
        (work / name).write_bytes(raw)

    try:
        async with asyncio.timeout(timeout):
            with (work / "server.log").open("w", encoding="utf-8") as err:
                async with stdio_client(params, errlog=err) as (reader, writer):
                    async with ClientSession(reader, writer, read_timeout_seconds=timedelta(seconds=CALL_TIMEOUT)) as session:
                        init = await session.initialize()
                        listing = await session.list_tools()
                        resources = await session.list_resources()
                        result["server"] = init.serverInfo.model_dump(mode="json")
                        result["tools"] = [t.name for t in listing.tools]
                        result["resources"] = [r.name for r in resources.resources]
                        persist("inventory.json", {"initialize": init.model_dump(mode="json"), "tools": listing.model_dump(mode="json"), "resources": resources.model_dump(mode="json")})
                        if init.serverInfo.version != backend["version"]:
                            fail("MCP_VERSION_UNTESTED", "Wokwi MCP版本变化，请重新验证接口后再启用。")
                        resource_uris = {r.name: str(r.uri) for r in resources.resources if r.name in {"diagram.json", "wokwi.toml"}}
                        reactive = any(a.operation in {"wait_serial", "sample_serial"} for a in actions)
                        scopes = SerialScopes(actions)

                        async def serial_snapshot():
                            response = await session.call_tool("wokwi_read_serial", {"clear": False})
                            blocks = response.content
                            if response.isError or len(blocks) != 1 or blocks[0].type != "text":
                                raise ValueError("invalid_serial_response")
                            return "" if blocks[0].text == "No serial output" else blocks[0].text

                        if timeline_spec:
                            if timeline_spec["version"] != 2 or len(timeline_spec["labels"]) != len(actions):
                                raise ValueError("invalid timeline metadata")
                            stream = ContinuousTimeline(timeline_spec, serial_snapshot, started)
                        restores = {int(k):v for k,v in (timeline_spec or {}).get("restores", {}).items()}
                        required = set((timeline_spec or {}).get("baseline", []))
                        armed = set()

                        async def call(operation, arguments, *, slot=None):
                            nonlocal used_bytes
                            number = len(records) if slot is None else slot
                            begin = time.monotonic()
                            record = {"operation": operation, "arguments": arguments,
                                      "elapsed_start_seconds": round(begin - started, 3), "status": "pending"}
                            if slot is None:
                                records.append(record)
                            else:
                                record.update(records[slot]["schedule"])
                                records[slot] = record
                            atomic_json(work / "progress.json", result)
                            index = number - 1
                            planned = stream and 0 <= index < len(actions) and operation != "wokwi_stop_simulation"
                            if planned:
                                record["step_id"] = timeline_spec["labels"][index]
                                if operation in {"wokwi_set_control", "wokwi_write_serial"}:
                                    if index not in armed:
                                        await stream.refresh()
                                        reason = stream.before_input(index)
                                        if reason:
                                            stream.log("skipped", index, reason=reason)
                                            record.update(status="skipped", reason=reason)
                                            return record
                                        record["serial_watermark"] = "before_stimulus"
                                else:
                                    stream.log("begin", index, due_seconds=record.get("due_seconds"))
                            if operation in {"wait_serial", "sample_serial"}:
                                if stream:
                                    window = await stream.window(index, operation, arguments)
                                else:
                                    cursor = (SerialCursor() if slot is not None and "since_action" not in arguments
                                              else scopes.cursor(operation, arguments))
                                    window = await observe(cursor, serial_snapshot, operation, arguments)
                                raw = {"structuredContent": window}
                            elif stream and operation == "wokwi_read_serial":
                                await stream.refresh()
                                raw = {"isError":bool(stream.error), "content":[{"type":"text",
                                       "text":stream.error or stream.cursor.previous}]}
                            elif operation == "wait":
                                await asyncio.sleep(arguments["milliseconds"] / 1000)
                                raw = {"content": [{"type": "text", "text": "Host wait completed; simulated time may differ."}]}
                            elif operation in {"list_tools", "list_resources"}:
                                listing_result = await (session.list_tools() if operation == "list_tools" else session.list_resources())
                                raw = {"structuredContent": listing_result.model_dump(mode="json"),
                                       "content": [{"type": "text", "text": "Live MCP inventory; not hardware behavior evidence."}]}
                            elif operation == "read_resource":
                                name = arguments["name"]
                                if name not in resource_uris:
                                    fail("MCP_RESOURCE_UNAVAILABLE", "官方服务未登记该资源。")
                                try:
                                    response = await session.read_resource(resource_uris[name])
                                    raw = response.model_dump(mode="json", by_alias=True)
                                    if (len(response.contents) != 1 or getattr(response.contents[0], "text", None)
                                            != (work/name).read_bytes().decode("utf-8")):
                                        fail("MCP_RESOURCE_MISMATCH", "资源内容与绑定快照不一致。")
                                    # Keep resource text in evidence, not reinsert entire diagram into context.
                                    raw["content"] = [{"type": "text", "text": f"Resource {name} saved to evidence."}]
                                except McpError as exc:
                                    original_error = str(exc).replace(token, "[REDACTED]")
                                    # Official Windows reader strips file:// instead of decoding a file URI.
                                    # Fixed relative URI stays within the server's host-selected cwd.
                                    if os.name == "nt":
                                        try:
                                            response = await session.read_resource(f"file://./{name}")
                                            raw = response.model_dump(mode="json", by_alias=True)
                                            if len(response.contents) != 1 or getattr(response.contents[0], "text", None) != (work/name).read_bytes().decode("utf-8"):
                                                fail("MCP_RESOURCE_MISMATCH", "资源内容与绑定快照不一致。")
                                            raw["advertised_uri_error"] = original_error
                                            raw["compatibility_uri"] = f"file://./{name}"
                                            raw["content"] = [{"type":"text", "text": f"Resource {name} saved and matched snapshot; Windows relative URI compatibility used."}]
                                        except McpError as retry_error:
                                            raw = {"isError": True, "advertised_uri_error": original_error,
                                                   "content": [{"type":"text", "text": str(retry_error).replace(token,"[REDACTED]")} ]}
                                    else:
                                        raw = {"isError": True, "content": [{"type": "text", "text": original_error}]}
                            else:
                                if operation not in result["tools"]:
                                    fail("MCP_TOOL_UNAVAILABLE", "官方服务未登记该工具。")
                                bound = dict(arguments)
                                if operation == "wokwi_start_simulation":
                                    bound = {"projectPath": str(work)}
                                if operation == "wokwi_export_vcd":
                                    bound = {"outputPath": str(work / f"waveform-{number:03d}.vcd")}
                                try:
                                    if not stream and number - 1 in scopes.watermarks and operation in {"wokwi_set_control", "wokwi_write_serial"}:
                                        scopes.mark_input(number - 1, await serial_snapshot())
                                        record["serial_watermark"] = "before_stimulus"
                                    if planned and operation in {"wokwi_set_control", "wokwi_write_serial"}:
                                        if index in restores:
                                            armed.add(restores[index])
                                        stream.log("release_sent" if index in armed else "input_sent",
                                                   index, arguments=arguments)
                                    response = await session.call_tool(operation, bound)
                                    if planned and operation in {"wokwi_set_control", "wokwi_write_serial"}:
                                        stream.log("input_reply", index, is_error=response.isError)
                                    raw = response.model_dump(mode="json", by_alias=True)
                                    if reactive and not response.isError and (operation in {
                                            "wokwi_restart_simulation", "wokwi_start_simulation"} or
                                            operation == "wokwi_read_serial" and arguments.get("clear")):
                                        scopes.latest.mark("")
                                except McpError as exc:
                                    if planned and operation in {"wokwi_set_control", "wokwi_write_serial"}:
                                        stream.log("input_reply", index, is_error=True)
                                    raw = {"isError": True, "content": [{"type": "text", "text": str(exc)}]}
                            evidence_name = f"response-{number:03d}.json"
                            persist(evidence_name, raw)
                            raw = json.loads(json.dumps(raw, ensure_ascii=False).replace(token, "[REDACTED]"))
                            record.update(decode_result(raw, operation))
                            if stream and operation == "wokwi_read_serial" and not record["text"]:
                                record["status"] = "no_data"
                            if operation in {"wait_serial", "sample_serial"}:
                                record["window_outcome"] = window["outcome"]
                                record["window_summary"] = window_summary(window, arguments)
                                if window["outcome"] not in {"triggered", "window_complete"}:
                                    record["status"] = "inconclusive"
                                elif operation == "sample_serial" and not window["samples"]:
                                    record["status"] = "no_data"
                            record.update(evidence=evidence_name, duration_seconds=round(time.monotonic() - begin, 3))
                            if operation == "wokwi_take_screenshot" and record["status"] == "ok":
                                images = [c for c in raw.get("content", []) if c.get("type") == "image" and c.get("mimeType") == "image/png"]
                                if len(images) != 1:
                                    record.update(status="unsupported", reason="No complete PNG image block returned")
                                else:
                                    try:
                                        image_data, info = decode_png(images[0]["data"])
                                        filename = f"screenshot-{number:03d}.png"
                                        if used_bytes + len(image_data) > MAX_EVIDENCE_BYTES:
                                            fail("MCP_OUTPUT_LIMIT", "PNG与原始证据合计超过会话预算。")
                                        used_bytes += len(image_data)
                                        (work / filename).write_bytes(image_data)
                                        record.update(artifact=filename, image=info, text="完整PNG已保存；图片内容尚未经过视觉验收。")
                                    except (ValueError, KeyError) as exc:
                                        record.update(status="tool_error", reason=f"Invalid image evidence: {type(exc).__name__}")
                            if operation == "wokwi_export_vcd":
                                vcd = work / f"waveform-{number:03d}.vcd"
                                record["artifact"] = vcd.name if vcd.is_file() else None
                                if not vcd.is_file() and record["status"] == "ok":
                                    record.update(status="no_data", reason="No waveform file returned; analyzer and samples are required.")
                                if vcd.is_file() and vcd.stat().st_size > MAX_EVIDENCE_BYTES:
                                    fail("MCP_OUTPUT_LIMIT", "VCD超过输出预算。")
                                if vcd.is_file() and record["status"] == "ok":
                                    try:
                                        record["waveform"] = vcd_info(vcd.read_text("utf8"))
                                    except (ValueError, UnicodeError):
                                        record.update(status="no_data", reason="VCD lacks valid declarations or samples")
                            if planned:
                                if record["status"] == "ok":
                                    armed.discard(index)
                                stream.log("end", index, status=record["status"], outcome=record.get("window_outcome"),
                                           ref=record.get("artifact") or evidence_name)
                            atomic_json(work / "progress.json", result)
                            return record

                        observers = []
                        barriers = {}

                        async def scheduled(action, slot, due):
                            try:
                                await asyncio.sleep(max(0, due - time.monotonic()))
                                return await call(action.operation, action.arguments, slot=slot)
                            except asyncio.CancelledError:
                                records[slot]["status"] = "cancelled"
                                raise
                            except Exception:
                                records[slot]["status"] = "tool_error"
                                raise

                        try:
                            first = await call("wokwi_start_simulation", {})
                            if first["status"] != "ok":
                                result["execution_status"] = "tool_error"
                                result["halt"] = {"action_index": None, "operation": first["operation"],
                                                  "reason": first["status"], "skipped_action_count": len(actions)}
                            else:
                                if stream:
                                    stream.log("started")
                                    await stream.refresh()
                                anchor = None
                                completed_at = time.monotonic()
                                for i, action in enumerate(actions):
                                    if action.offset_ms is not None:
                                        # Reserve the declared evidence index before starting a concurrent RPC.
                                        # Completion order must not shift any later read or serial watermark.
                                        slot = len(records)
                                        due = completed_at + action.offset_ms / 1000
                                        records.append({"operation": action.operation, "status": "scheduled",
                                                        "arguments": action.arguments,
                                                        "schedule": {"after_index": anchor, "offset_ms": action.offset_ms,
                                                                     "due_seconds": round(due - started, 3)}})
                                        observers.append(asyncio.create_task(scheduled(action, slot, due)))
                                        if i in required:
                                            barriers[i] = observers[-1]
                                        continue
                                    if barriers and action.operation in {"wokwi_set_control", "wokwi_write_serial"}:
                                        await asyncio.gather(*barriers.values())
                                        missing = [j for j in barriers if records[j+1]["status"] != "ok"]
                                        barriers.clear()
                                        if missing:
                                            result["halt"] = {"action_index":i, "operation":action.operation,
                                                "reason":"baseline_missing", "missing":missing,
                                                "skipped_action_count":len(actions)-i}
                                            stream.log("skipped", i, reason="baseline_missing", missing=missing)
                                            break
                                    record = await call(action.operation, action.arguments)
                                    anchor, completed_at = i, time.monotonic()
                                    # A quiet UART is missing evidence, not a missed state gate.
                                    quiet = (stream is not None and action.operation == "sample_serial"
                                             and record["status"] == "no_data"
                                             and record.get("window_outcome") == "window_complete")
                                    window = action.operation in {"wait_serial", "sample_serial"} and not quiet
                                    if ((window or i in required or i in restores.values()) and record["status"] != "ok") or record["status"] == "skipped" or (
                                            record["status"] == "tool_error" and action.operation not in READ_OPERATIONS):
                                        # Required baselines, transport errors and gates remain blocking.
                                        reason = record.get("window_outcome") if record["status"] == "inconclusive" else None
                                        result["halt"] = {"action_index": i, "operation": action.operation,
                                                          "reason": reason or record.get("reason") or record["status"],
                                                          "skipped_action_count": len(actions) - i - 1}
                                        break  # Never fire downstream actions after a missed prerequisite.
                                if observers and (stream or not result.get("halt")):
                                    await asyncio.gather(*observers)
                                result["execution_status"] = "completed_with_gaps" if any(r["status"] != "ok" for r in records) else "completed"
                        finally:
                            for observer in observers:
                                observer.cancel()
                            for index in sorted(armed):
                                action = actions[index]
                                stream.log("emergency_release_sent", index, arguments=action.arguments)
                                try:
                                    reply = await asyncio.wait_for(session.call_tool(action.operation, action.arguments),
                                                                   limits.MCP_CLEANUP_SECONDS)
                                    status = decode_result(reply.model_dump(mode="json", by_alias=True), action.operation)["status"]
                                except Exception:
                                    status = "unconfirmed"
                                result["release_status"] = status
                                stream.log("emergency_release_reply", index, status=status)
                            if observers:
                                await asyncio.gather(*observers, return_exceptions=True)
                                for r in records:
                                    if r["status"] == "scheduled":
                                        r["status"] = "cancelled"
                            try:
                                if stream:
                                    await stream.close(min(1, limits.MCP_CLEANUP_SECONDS))
                            finally:
                                # A final UART read can itself time out or be cancelled.
                                result["cleanup_status"] = "stop_unconfirmed"
                                try:
                                    stopped = await asyncio.wait_for(call("wokwi_stop_simulation", {}),
                                                                     timeout=limits.MCP_CLEANUP_SECONDS)
                                    if stopped["status"] == "ok":
                                        result["cleanup_status"] = "stop_acknowledged"
                                except Exception:
                                    pass
                                if result["cleanup_status"] == "stop_unconfirmed" and result["execution_status"] == "completed":
                                    result["execution_status"] = "completed_with_gaps"
    except asyncio.CancelledError:
        result["execution_status"] = "cancelled"
        raise
    except TimeoutError:
        result["execution_status"] = "timeout"
    except Exception as exc:
        # Do not echo exception text which may contain credentials or transport internals.
        result.update(execution_status="tool_error", error_code=exc.code if isinstance(exc, ProjectError) else type(exc).__name__)
        persist("error.json", {"traceback": traceback.format_exc()[-12000:]})
    finally:
        if stream:
            stream.log("cleanup", status=result.get("cleanup_status", "unconfirmed"), halt=result.get("halt"))
            result["actual_timeline"] = stream.export(work, token, MAX_EVIDENCE_BYTES - used_bytes)
            if result["actual_timeline"]["gaps"] and result["execution_status"] == "completed":
                result["execution_status"] = "completed_with_gaps"
        for record in records:
            if record["status"] == "pending":
                record["status"] = result["execution_status"]
        log = work / "server.log"
        if log.exists():
            with log.open("rb") as f:
                data = f.read(MAX_EVIDENCE_BYTES)
            stderr = data.decode("utf-8", "replace").replace(token, "[REDACTED]")
            log.write_text(stderr, encoding="utf-8")
            if ci_quota_failure(records, stderr):
                result["error_code"] = CI_QUOTA_EXHAUSTED
        result["wall_seconds"] = round(time.monotonic() - started, 3)
        # All model-visible fields are redacted too.
        clean = json.loads(json.dumps(result, ensure_ascii=False).replace(token, "[REDACTED]"))
        result.clear()
        result.update(clean)
        atomic_json(work / "result.json", result)
    return result


def _checked_snapshot(project, state, request):
    """Called under the project lock; never reads tokens or starts any backend."""
    if state["template"] != "vscode" or check(state)["verdict"] != "pass":
        fail("CHECK_REQUIRED", "MCP需要通过基础检查的VS Code工程。")
    build, blobs = verified_build(project, state)
    validate_controls(state, request.actions)
    validate_config(state["files"]["wokwi.toml"])
    return build, blobs, subject(state, build, PLAN)


def preflight(project, expected_version, actions):
    """Offline checks only: no credential read, CLI probe, MCP connection or compilation."""
    request = InspectSimulationInput.model_validate({"expected_version": expected_version,
        "actions": [a.model_dump() if hasattr(a, "model_dump") else a for a in actions]})
    with project.locked():
        state = project._load()
        project._check_version(state, expected_version)
        project._check_live_files(state)
        build, _, identity = _checked_snapshot(project, state, request)
    return {"version": expected_version, "subject_sha256": identity,
            "build_source_sha256": build["source_sha256"], "action_count": len(request.actions),
            "execution_ready": True, "backend_probed": False, "execution_performed": False}


async def inspect(project, expected_version, actions, *, timeline_spec=None):
    request = InspectSimulationInput.model_validate({"expected_version": expected_version,
        "actions": [a.model_dump() if hasattr(a, "model_dump") else a for a in actions]})
    with project.locked():
        state = project._load()
        project._check_version(state, expected_version)
        project._check_live_files(state)
        build, blobs, identity = _checked_snapshot(project, state, request)
        if not CLI.is_file():
            fail("SIMULATOR_UNAVAILABLE", "未找到Wokwi CLI。")
        token = read_token()
        attempt = uuid.uuid4().hex
        work = ROOT / "temp/mcp-simulations" / project.id / attempt
        work.mkdir(parents=True)
        for name in ("diagram.json", "wokwi.toml"):
            (work / name).write_text(state["files"][name], encoding="utf-8")
        for name, data in blobs.items():
            path = work / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        options = {"timeline_spec": timeline_spec} if timeline_spec else {}
        atomic_json(work / "binding.json", {"project_id": project.id, "version": expected_version, **options,
                    "subject_sha256": identity, "actions": [a.model_dump() for a in request.actions]})
    report = await run_session(work, request.actions, token, **options)
    with project.locked():
        current = project._load()
        project._check_version(current, expected_version)
        project._check_live_files(current)
        fresh, _ = verified_build(project, current)
        if subject(current, fresh, PLAN) != identity:
            fail("STALE_SIMULATION", "MCP运行期间工程变化，证据只保留在temp。")
        folder = project.meta / "mcp" / attempt
        folder.mkdir(parents=True)
        hashes = {}
        # Fixed host evidence filenames only; never copy project sources or credentials.
        for path in work.iterdir():
            if path.is_file() and (path.name in {"binding.json", "inventory.json", "server.log", "result.json", "progress.json", "error.json", "timeline.json"}
                                  or path.name.startswith("response-") and path.suffix == ".json"
                                  or path.name.startswith("waveform-") and path.suffix == ".vcd"
                                  or path.name.startswith("screenshot-") and path.suffix == ".png"):
                data = path.read_bytes()
                if len(data) > MAX_EVIDENCE_BYTES:
                    fail("MCP_OUTPUT_LIMIT", "MCP证据文件超过保存预算，原始数据保留在temp。")
                (folder / path.name).write_bytes(data)
                hashes[path.name] = hashlib.sha256(data).hexdigest()
        report = report | {"version": expected_version, "attempt": attempt, "subject_sha256": identity,
                           "evidence_directory": str(folder), "evidence_sha256": hashes}
        atomic_json(folder / "manifest.json", report)
    return report


def read_evidence(project, expected_version, attempt, filename, offset=0, limit=4000):
    from ..contracts.simulation_mcp import ReadSimulationEvidenceInput
    ReadSimulationEvidenceInput.model_validate(dict(expected_version=expected_version, attempt=attempt, filename=filename, offset=offset, limit=limit))
    with project.locked():
        state = project._load()
        project._check_version(state, expected_version)
        project._check_live_files(state)
        folder = safe_path(project.meta, f"mcp/{attempt}")
        manifest = safe_path(folder, "manifest.json")
        if not manifest.is_file():
            fail("NOT_FOUND", "未找到该MCP会话证据。")
        report = json.loads(manifest.read_text(encoding="utf-8"))
        build, _ = verified_build(project, state)
        if report.get("version") != expected_version or report.get("subject_sha256") != subject(state, build, PLAN):
            fail("STALE_SIMULATION", "证据不属于当前固件/电路版本。")
        checksum = report.get("evidence_sha256", {}).get(filename)
        if checksum is None:
            fail("NOT_FOUND", "文件未在该会话证据清单登记。")
        path = safe_path(folder, filename)
        if not path.is_file() or path.stat().st_size > MAX_EVIDENCE_BYTES:
            fail("EVIDENCE_CHANGED", "证据文件缺失或超过大小限制。")
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != checksum:
            fail("EVIDENCE_CHANGED", "证据哈希不匹配。")
        if filename.endswith(".png"):
            return {"version": expected_version, "attempt": attempt, "filename": filename,
                    "sha256": checksum, "image_path": str(path), "image": png_info(raw),
                    "content": "此读取接口只返回完整PNG的元数据；用view_simulation_image向模型提供实际像素。", "next_offset": None,
                    "full_project_acceptance": "not_evaluated"}
        text = raw.decode("utf-8")
        if offset > len(text):
            fail("INVALID_ARGUMENT", "offset超过证据末尾。")
        end = min(offset+limit, len(text))
        return {"version": expected_version, "attempt": attempt, "filename": filename,
                "sha256": checksum, "offset": offset, "total_characters": len(text),
                "content": text[offset:end], "next_offset": end if end < len(text) else None,
                "full_project_acceptance": "not_evaluated",
                **({"waveform": vcd_info(text)} if filename.endswith(".vcd") else {})}
