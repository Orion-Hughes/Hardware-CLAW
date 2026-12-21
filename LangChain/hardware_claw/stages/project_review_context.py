"""Read-only engineering evidence, including incomplete projects. Never rebuilds evidence."""
import json
from ..catalog import KnowledgeCatalog, CatalogError
from ..coordinator.store import WorkflowError
from ..projects.gpio_map import build_gpio_map
from ..projects.observability import observability
from ..projects.service import digest
from ..validation.files import check
from .verification_context import project_identity, planning_context
from .verification_inputs import prepare_acceptance_input


def review_context(coordinator, request):
    project = coordinator.project
    identity = project_identity(project)
    with project.locked():
        state = project._load()
        project._check_live_files(state)
    if request.get("expected_project_version") not in (None, state["version"]):
        raise WorkflowError("REVIEW_VERSION_CONFLICT", "审查请求与当前工程版本不符。")
    try:
        checks = prepare_acceptance_input(project, request)
    except WorkflowError as exc:
        # Broken design/build/delivery is review evidence, not a reason to invent a rebuild.
        checks = {"project_identity": identity, "project_version": state["version"],
                  "static_check": check(state), "build": {"status": "unavailable"},
                  "delivery": {"status": "unavailable"}, "target": {"status": "unavailable"},
                  "execution_ready": False, "gaps": [exc.code + ": " + str(exc)],
                  "requirements_basis": {"original": state["requirements"]["original"],
                      "task_original": request.get("original_request"),
                      "planning_request": request.get("user_request"),
                      "followup_history": "not_reconstructed"},
                  "input_evidence_error": {"code": exc.code, "message": str(exc)}}
    documents, gaps = {}, list(checks["gaps"])
    catalog = KnowledgeCatalog()
    for info in state.get("hardware", {}).values():
        for kind, records in info.get("profile", {}).get("documents", {}).items():
            for doc in records:
                ref = doc["ref"]
                if ref in documents:
                    continue
                try:
                    text = catalog._bytes(ref, prefixes=("upstream/", "guidance/", "platforms/", "drivers/")).decode("utf8")
                    documents[ref] = {"text": text, "purpose": doc["purpose"], "role": kind, "sha256": digest(text)}
                except (CatalogError, UnicodeError) as exc:
                    gaps.append("SOURCE_UNAVAILABLE:" + ref + ":" + getattr(exc, "code", type(exc).__name__))
    try:
        io = planning_context(coordinator, request, enforce_size_limit=False)["io_map"]
        capabilities = {"execution_available": False, "inputs": {
            k: {f: v[f] for f in ("action", "type", "range", "unit", "default", "diagram_initial", "description") if f in v}
            for k, v in io["inputs"].items()},
            "outputs": {k: {"description": v["description"]} for k, v in io["outputs"].items()},
            "basis": "source_declared_not_live_probed"}
    except (WorkflowError, ValueError, KeyError, TypeError) as exc:
        io = {"wiring": build_gpio_map(state, catalog), "inputs": {}, "outputs": {}}
        capabilities = {"execution_available": False, "inputs": {}, "outputs": {},
                        "gap": getattr(exc, "code", type(exc).__name__)}
    capabilities["observability"] = observability(state)
    # Project requirements may be an Agent1 expansion that contains design choices
    # or caveats. They are useful engineering context, not additional user mandates.
    source = request.get("original_request") or state["requirements"]["original"]
    context = {"project_id": project.id, "project_version": state["version"], "project_identity": identity,
        "project_files": state["files"], "spec_lines": source.splitlines(),
        "documents": documents, "io_map": io, "input_checks": checks, "source_gaps": gaps,
        "capabilities": capabilities, "design": state.get("design"),
        "request": {k: request.get(k) for k in ("original_request", "user_request", "objective")}}
    from .review_history import comparison_context
    context["review_history"] = comparison_context(coordinator, request, state)
    if project_identity(project) != identity:
        raise WorkflowError("STALE_REVIEW", "准备审查期间工程发生变化。")
    return context
