"""Current review overlay; immutable exports and historical failures are never rewritten."""
import json
import re
from ..contracts.simulation_mcp import CI_QUOTA_NOTICE, quota_exhausted
from .service import digest, atomic_json


def latest_review_pointer(project):
    path = project.meta / "review-status.json"
    if path.exists():
        return json.loads(path.read_text("utf8"))
    # Legacy reports predate the overlay. Read the most recently finalized
    # report, never drafts; do not edit old reports or silently pick an older pass.
    paths = list((project.meta / "reviews").glob("*/review.json"))
    if not paths:
        return None
    latest = max(paths, key=lambda p: (p.stat().st_mtime_ns, p.parent.name))
    record = json.loads(latest.read_text("utf8"))
    return {"review_ref": latest.parent.name, "project_version": record["project_version"],
            "report_sha256": record["report_sha256"], "recent_reviews": [latest.parent.name]}


def load_review(project, ref):
    """Validate an on-disk report against its immutable source revision."""
    if not isinstance(ref, str) or not re.fullmatch(r"[a-f0-9]{32}", ref):
        raise ValueError("Invalid review reference")
    record = json.loads((project.meta / "reviews" / ref / "review.json").read_text("utf8"))
    body = {k: v for k, v in record.items() if k != "report_sha256"}
    if (record.get("kind") != "project_review" or record.get("run_id") != ref
            or record.get("project_id") != project.id
            or record.get("report_sha256") != digest(json.dumps(body, ensure_ascii=False, sort_keys=True))):
        raise ValueError("Review identity or hash changed")
    version = record["project_version"]
    if type(version) is not int or version < 0:
        raise ValueError("Invalid revision")
    snapshot = json.loads((project.meta / "revisions" / f"v{version:06d}" / "state.json").read_text("utf8"))
    if record["project_identity"] != digest(json.dumps(snapshot, ensure_ascii=False, sort_keys=True)):
        raise ValueError("Review source identity changed")
    return record, snapshot


def publish_review(project, record):
    """Publish only a finalized report, without changing source/artifact identity."""
    path = project.meta / "review-status.json"
    previous = json.loads(path.read_text("utf8")) if path.exists() else {}
    refs = list(dict.fromkeys([record["run_id"], *previous.get("recent_reviews", [])]))[:8]
    atomic_json(path, {"review_ref": record["run_id"], "project_version": record["project_version"],
                      "report_sha256": record["report_sha256"], "recent_reviews": refs})


def review_highlights(record):
    items = record["items"]
    runtime = [i for i in items if i["scope"] == "runtime" and i["priority"] == "required"]
    pending = sorted((i for i in items if i["verdict"] == "fail" or
                      (i["priority"] == "required" and i["verdict"] == "unverified")),
                     key=lambda i: (i["verdict"] != "fail", i["scope"] != "runtime"))
    return {**({"simulation_notice": CI_QUOTA_NOTICE} if quota_exhausted(record.get("simulation_observations", [])) else {}),
            "runtime_pass": sum(i["verdict"] == "pass" for i in runtime),
            "runtime_total": sum(i["verdict"] != "not_applicable" for i in runtime),
            "issues": [{"id": i["item_id"], "verdict": i["verdict"], "reason": i["reason"],
                        "criterion": i.get("criterion", ""), "priority": i["priority"]}
                       for i in pending]}


def review_status(project, state):
    try:
        pointer = latest_review_pointer(project)
        if pointer is None:
            return None
        record, _ = load_review(project, pointer["review_ref"])
        if (pointer["report_sha256"] != record["report_sha256"]
                or pointer["project_version"] != record["project_version"]):
            raise ValueError("Review pointer changed")
        if record["project_version"] != state["version"]:
            return None
        if record["project_identity"] != digest(json.dumps(state, ensure_ascii=False, sort_keys=True)):
            raise ValueError("Review source changed")
        # Reuse the same current-build/delivery/source checks as review handoff.
        from ..stages.verification_inputs import prepare_acceptance_input
        from ..catalog import KnowledgeCatalog
        checks = prepare_acceptance_input(project, record["baseline_request"])
        if record["input_checks_sha256"] != digest(json.dumps(checks, ensure_ascii=False, sort_keys=True)):
            raise ValueError("Review prerequisites changed")
        catalog = KnowledgeCatalog()
        for ref, checksum in record["knowledge_sources"].items():
            if digest(catalog._bytes(ref, prefixes=("upstream/", "guidance/", "platforms/", "drivers/")).decode("utf8")) != checksum:
                raise ValueError("Review knowledge changed")
        from ..stages.project_review_records import check_runtime_evidence
        check_runtime_evidence(project, record)
        return {"simulation": "observed" if record["execution_performed"] else "not_run",
                "behavior": record["result"]["functional_verdict"],
                "evaluation": {"producer": "agent3_review", "review_ref": record["run_id"],
                    "version": record["project_version"], "overall": record["result"]["overall"],
                    "verdict": record["result"]["functional_verdict"], "counts": record["result"]["counts"],
                    "highlights": review_highlights(record),
                    "report_sha256": record["report_sha256"], "execution_performed": record["execution_performed"],
                    "report": str(project.meta / "reviews" / record["run_id"] / "review.md"),
                    "basis": "scoped_model_assessment_not_physical_acceptance"}}
    except (OSError, ValueError, KeyError, TypeError):
        # Never fall back to an earlier pass when the latest report is invalid.
        return {"simulation": "evidence_invalid", "behavior": "unverified",
                "evaluation": {"producer": "agent3_review", "status": "evidence_invalid"}}
