"""Validate raw MCP execution independently of whether Agent3 submitted a report."""
import json
import re
import hashlib
from .. import limits
from ..adapters.wokwi_mcp import PLAN
from ..adapters.simulator import subject
from .service import ProjectError, safe_path, digest
from .vscode_delivery import verified_build


def observation_status(project, state):
    """Read-only fallback, never an acceptance verdict or an implicit rerun.

    Older revisions are ignored. Current evidence must match the actual build,
    circuit and saved raw result; a missing/changed file is not a successful run.
    """
    root = safe_path(project.meta, "mcp")
    if not root.is_dir():
        return None
    candidates = []
    for path in root.glob("*/manifest.json"):
        if not re.fullmatch(r"[a-f0-9]{32}", path.parent.name):
            continue
        try:
            path = safe_path(root, f"{path.parent.name}/manifest.json")
            if path.stat().st_size > limits.MCP_EVIDENCE_BYTES:
                continue
            report = json.loads(path.read_text("utf8"))
            if isinstance(report, dict) and type(report.get("version")) is int and report["version"] == state["version"]:
                candidates.append((path.stat().st_mtime_ns, path.parent.name, report))
        except (OSError, ValueError, ProjectError):
            continue
    if not candidates:
        return None
    candidates.sort(reverse=True)
    observations = []
    try:
        build, _ = verified_build(project, state)
        identity = subject(state, build, PLAN)
        for _, attempt, report in candidates:
            if report.get("attempt") != attempt or report.get("subject_sha256") != identity:
                raise ValueError("Observation binding changed")
            hashes = report.get("evidence_sha256", {})
            if not isinstance(hashes, dict) or not {"binding.json", "result.json"} <= hashes.keys() or len(hashes) > 256:
                raise ValueError("Observation has no raw binding/result")
            folder = safe_path(root, attempt)
            data = {}
            # Check all bytes, but verify the build only once per status query.
            # This checks execution provenance, not the contents of a visual claim.
            for filename, checksum in hashes.items():
                if ("/" in filename or not re.fullmatch(r"[a-z0-9-]+\.(json|log|vcd|png)", filename)
                        or not isinstance(checksum, str) or not re.fullmatch(r"[a-f0-9]{64}", checksum)):
                    raise ValueError("Invalid observation evidence entry")
                path = safe_path(folder, filename)
                if not path.is_file() or path.stat().st_size > limits.MCP_EVIDENCE_BYTES:
                    raise ValueError("Observation evidence missing or oversized")
                value = path.read_bytes()
                if hashlib.sha256(value).hexdigest() != checksum:
                    raise ValueError("Observation evidence changed")
                if filename in {"binding.json", "result.json"}:
                    data[filename] = json.loads(value)
            binding, raw = data["binding.json"], data["result.json"]
            if not isinstance(binding, dict) or not isinstance(raw, dict):
                raise ValueError("Invalid raw observation structure")
            if not isinstance(raw.get("records"), list) or not all(isinstance(r, dict) for r in raw["records"]):
                raise ValueError("Invalid raw operation records")
            if (binding.get("project_id") != project.id
                    or binding.get("version") != state["version"]
                    or binding.get("subject_sha256") != identity
                    or raw.get("records") != report.get("records")
                    or raw.get("execution_status") != report.get("execution_status")):
                raise ValueError("Raw observation identity/result changed")
            started = any(r.get("operation") == "wokwi_start_simulation" and r.get("status") == "ok"
                          for r in raw.get("records", []))
            observations.append({"adapter_attempt": attempt, "version": state["version"],
                "execution_status": report["execution_status"], "execution_performed": started,
                "files": list(hashes), "cleanup_status": report.get("cleanup_status", "not_reported")})
    except (OSError, ValueError, KeyError, TypeError, ProjectError):
        return {"simulation": "evidence_invalid", "behavior": "unverified",
                "evaluation": {"producer": "mcp_observation", "status": "evidence_invalid",
                               "verdict": "unverified", "version": state["version"]}}
    performed = any(o["execution_performed"] for o in observations)
    attempt_status = _review_attempt(project, state, {o["adapter_attempt"] for o in observations})
    return {"simulation": "observed" if performed else "execution_failed",
            "behavior": "unverified",
            "evaluation": {"producer": "mcp_observation", "status": "review_incomplete",
                "verdict": "unverified", "overall": "unverified", "version": state["version"],
                "execution_performed": performed, "session_count": len(observations),
                "observations": observations, **attempt_status,
                "basis": "validated_raw_mcp_evidence_without_final_review"}}


def _review_attempt(project, state, attempts):
    """A draft/failure explains stopping, but cannot supply pass/fail conclusions."""
    root = safe_path(project.meta, "reviews")
    if not root.is_dir():
        return {}
    matches = []
    for path in root.glob("*/simulation/state.json"):
        ref = path.parents[1].name
        if not re.fullmatch(r"[a-f0-9]{32}", ref):
            continue
        try:
            path = safe_path(root, f"{ref}/simulation/state.json")
            context_path = safe_path(root, f"{ref}/context.json")
            context = json.loads(context_path.read_text("utf8"))
            if not isinstance(context, dict):
                continue
            if (context.get("project_id") != project.id
                    or context.get("project_version") != state["version"]
                    or context.get("project_identity") != digest(json.dumps(state, ensure_ascii=False, sort_keys=True))):
                continue
            saved = json.loads(path.read_text("utf8"))
            if not isinstance(saved, dict) or not isinstance(saved.get("observations"), dict):
                continue
            if not any(isinstance(o, dict) and o.get("adapter_attempt") in attempts
                       for o in saved["observations"].values()):
                continue
            failure_path = safe_path(root, f"{ref}/failure.json")
            failure = json.loads(failure_path.read_text("utf8")) if failure_path.exists() else {}
            code = failure.get("code") if isinstance(failure, dict) else "REVIEW_INTERRUPTED"
            # Only display fixed error identifiers, never traceback/credential text.
            if code is not None and (not isinstance(code, str) or not re.fullmatch(r"[A-Za-z0-9_]{1,80}", code)):
                code = "REVIEW_INTERRUPTED"
            matches.append((context_path.stat().st_mtime_ns, ref, code))
        except (OSError, ValueError, TypeError, KeyError, ProjectError):
            continue
    if not matches:
        return {}
    _, ref, code = max(matches)
    return {"attempt_ref": ref, "stop_reason": code, "review_status": "interrupted" if code else "not_submitted"}
