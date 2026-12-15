"""Authoritative host configuration shared by the web and CLI entry points.

Library Coordinators remain offline by default. Only application construction
grants simulation; neither saved chat text nor model tool arguments grant it.
"""
from . import limits
from .coordinator import Coordinator
from .contracts.simulation_mcp import OPERATIONS
from .stages.review_simulation import SimulationPolicy


def application_simulation_policy():
    return SimulationPolicy(enabled=True, max_sessions=limits.SIMULATION_CALLS)


def application_capabilities():
    policy = application_simulation_policy()
    return {
        "profile": limits.PROFILE,
        "token_budget": limits.COORDINATOR_TOTAL_TOKENS,
        "generation": {"static_checks": True, "compile": True, "export": True,
                       "modify_existing_project": True, "simulation": False},
        "verification": {"engineering_review": True, "simulation": policy.enabled,
                         "evidence_followups_per_revision": 1, "followup_shares_session_limit": True,
                         "max_sessions_per_review": policy.max_sessions,
                         "mcp_operations": list(OPERATIONS), "screenshot_vision": True,
                         "compile": False, "modify_project": False},
        "repair": {"owner": "coordinator", "review_repair_rounds_per_turn": 1,
                   "generation_failure_continuations_per_turn": 1},
        "flashing": {"web_interface": True, "agent_execution": False,
                     "requires_user_action": True},
        "limits": limits.snapshot(),
        "note": "Authorization is not backend readiness, quota availability or functional acceptance.",
    }


def create_application_coordinator(task_id, *, store=None, project=None):
    return Coordinator(task_id, store=store, project=project, builtin_stages=True,
                       simulation_policy=application_simulation_policy())
