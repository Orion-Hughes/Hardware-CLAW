"""Host-owned, bounded second look on the same revision, never a new budget."""
import json
from ..contracts.simulation_mcp import quota_exhausted


def simulation_gaps(report):
    if report["result"]["overall"] != "unverified":
        return []
    pending = {i["item_id"] for i in report["items"]
               if i["priority"] == "required" and i["verdict"] == "unverified"}
    return [{k: q[k] for k in ("request_id", "item_ids", "objective")}
            for q in report["evidence_requests"]
            if q["method"] == "simulation" and pending.intersection(q["item_ids"])]


def evidence_offer(c, report, state):
    if quota_exhausted(report.get("simulation_observations", [])):
        return None
    gaps = simulation_gaps(report)
    auth = c.simulation_authorization()
    version = report["project_version"]
    if (not gaps or not auth["enabled"] or state.get("followup_revision") == version
            or state["latest"].get("verification") != report["stage_run_id"]
            or c.model_stop_reason is not None):
        return None
    from .. import limits
    if (state["stage_attempts"] >= limits.COORDINATOR_STAGE_ATTEMPTS
            or state["usage"]["total_tokens"] >= limits.COORDINATOR_TOTAL_TOKENS):
        return None
    folder = c.project.meta / "reviews" / report["run_id"]
    checks = json.loads((folder / "input-checks.json").read_text("utf8"))
    from ..projects.service import digest
    if (not checks["execution_ready"]
            or digest(json.dumps(checks, ensure_ascii=False, sort_keys=True)) != report["input_checks_sha256"]):
        return None
    ledger = folder / "simulation/state.json"
    cap = auth["max_sessions_per_review"]
    used = 0
    if ledger.exists():
        saved = json.loads(ledger.read_text("utf8"))
        used = saved["sessions_used"]
        if saved["active"] or type(used) is not int or used < len(report["simulation_observations"]):
            return None
        cap = min(cap, saved["policy"]["max_sessions"])
    elif report["simulation_observations"]:
        return None
    remaining = cap - used
    if remaining <= 0:
        return None
    return {"handoff": report["stage_run_id"], "report": report["run_id"], "revision": version,
            "sessions_remaining": remaining, "requests": gaps}
