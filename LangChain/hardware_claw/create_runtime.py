"""Production adapter for the single new-project workflow, shared by web and CLI."""
import asyncio
import time
import uuid

from langchain_core.messages import AIMessage, HumanMessage

from . import limits
from .coordinator.create_graph import create_project_graph
from .coordinator.completion import completion_message, review_context
from .coordinator.store import WorkflowError
from .runtime import error_message


async def execute_turn(model, question, history, emit, *, coordinator, timeout=None, with_review=True,
                       evidence_from=None):
    """with_review=False is available to host qualification runners, not to user prompts."""
    started = time.monotonic()
    run_id = uuid.uuid4().hex
    timeout = limits.COORDINATOR_STAGE_TIMEOUT_SECONDS if timeout is None else timeout
    nodes, children = [], []
    outcome = {}
    status = 'error'
    error_code = None

    async def publish(kind, data):
        if kind == 'stage_summary':
            children.append(data)
        await emit(kind, data)

    try:
        if coordinator.builtin_stages:
            from .stages.selection import attach_selection
            from .stages.generation import attach_generation
            from .stages.verification import attach_verification
            attach_selection(coordinator, model, publish)
            attach_generation(coordinator, model, publish)
            if with_review:
                attach_verification(coordinator, model, publish)
        graph = create_project_graph(coordinator, with_review=with_review, resume_evidence=evidence_from is not None)
        initial = {'request': question}
        if evidence_from is not None:
            prior = coordinator.store.record(coordinator.task_id, evidence_from)
            initial.update(handoff=evidence_from, revision=prior['result']['project_version'],
                           review_repaired=coordinator.store.load(coordinator.task_id).get('last_review_repair_turn')
                           == coordinator.store.load(coordinator.task_id)['turn_count'])
        async with asyncio.timeout(timeout):
            async for update in graph.astream(initial, stream_mode='updates',
                    config={'recursion_limit': limits.COORDINATOR_GRAPH_STEPS}):
                for node, delta in update.items():
                    if not isinstance(delta, dict):
                        continue
                    outcome.update(delta)
                    nodes.append({'node': node, **{k: delta[k] for k in (
                        'stage', 'status', 'revision', 'handoff', 'functional', 'overall', 'delivery_scope'
                    ) if k in delta}})
        status = outcome.get('status') or 'incomplete'
        if status not in ('completed', 'needs_input', 'blocked', 'failed', 'cancelled'):
            status = 'incomplete'
    except asyncio.CancelledError:
        status, error_code = 'cancelled', 'CANCELLED'
        raise
    except Exception as exc:
        error_code = getattr(exc, 'code', type(exc).__name__)
        status = 'blocked' if isinstance(exc, (WorkflowError, TimeoutError)) else 'error'
        await emit('error', {'text': error_message(exc)})
    finally:
        usage = [u for c in children for u in c['usage'] if u is not None]
        attempts = sum(c['api_attempts'] for c in children)
        responses = sum(c['model_responses'] for c in children)
        summary = dict(run_id=run_id, execution_graph='evidence_continuation' if evidence_from else 'new_project',
            resumed_from=evidence_from, status=status, error_code=error_code,
            conversation_status=status, graph_nodes=nodes, child_runs=children, usage=usage,
            api_attempts=attempts, model_responses=responses, main_model_responses=0, main_usage=[],
            elapsed_seconds=round(time.monotonic()-started, 2), budget_profile=limits.snapshot(),
            effective_timeout_seconds=timeout, tool_requests=0, tool_results=0, project=None,
            workflow_status='no_project', usage_complete=attempts == responses == len(usage)
                and all(c['usage_complete'] for c in children))
        for key in ('input_tokens', 'output_tokens', 'total_tokens'):
            summary[('tokens' if key == 'total_tokens' else key)+'_reported'] = (
                sum(u[key] for u in usage) if usage and all(key in u for u in usage) else None)
        try:
            if coordinator.project:
                summary['project'] = coordinator.delivery_state()
                summary['workflow_status'] = summary['project']['delivery_status']
                summary.update(review_context(coordinator.project, summary['project'], outcome.get('repair_basis')))
        except Exception as exc:
            summary['delivery_read_error'] = type(exc).__name__
        last_review = next((c for c in reversed(children) if c['role'] == 'verification'), {})
        partial = last_review.get('partial_review')
        delivery = summary.get('project')
        if partial and (not delivery or (partial['project_id'], partial['version']) ==
                        (delivery['project_id'], delivery['version'])):
            summary['partial_review'] = partial
        summary['final_text'] = completion_message(question, outcome, summary)
        if not error_code:
            history.extend((HumanMessage(content=question), AIMessage(content=summary['final_text'])))
            del history[:-2 * limits.HISTORY_TURNS]
        try:
            summary['coordinator'] = coordinator.state()
            with coordinator.store.connect() as con:
                coordinator.store.save_record(con, coordinator.task_id, dict(run_id=run_id, kind='main_turn',
                    question=question, summary=summary, events=nodes))
        except Exception as exc:
            summary['log_status'] = f'write_failed:{type(exc).__name__}'
        await emit('summary', summary)
    return status
