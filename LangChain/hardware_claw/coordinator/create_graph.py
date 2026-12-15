"""Host routing for one new project. Graph state holds references, not child transcripts."""
from typing import TypedDict

from langgraph.graph import END, START, StateGraph

from .store import WorkflowError


class CreationState(TypedDict, total=False):
    request: str
    status: str
    stage: str
    summary: str
    handoff: str
    revision: int | None
    repair: dict | None
    review_report_ref: str | None
    review_repair_ids: list[str]
    repair_basis: dict
    generation_repaired: bool
    review_repaired: bool
    functional: str
    overall: str
    evidence_followup: dict | None
    delivery_scope: str


def create_project_graph(coordinator, *, with_review=True, resume_evidence=False):
    """with_review=False is a host-side qualification cutoff, not a user intent."""
    graph = _creation_nodes(coordinator, with_review=with_review)
    graph.add_edge(START, 'collect_evidence' if resume_evidence else 'receive')
    return graph.compile()


def _creation_nodes(coordinator, *, with_review):
    """One set of routes; isolated qualification can exercise the already-built suffix."""
    c = coordinator

    async def receive(state):
        if c.project is not None:
            raise WorkflowError('NEW_PROJECT_REQUIRED', '新建流程不覆盖已有工程。')
        c.begin_turn(state['request'])
        return {'status': 'running', 'functional': 'not_run'}

    async def dispatch(stage, objective, *, version=None, task_version=None, **extra):
        if task_version is None:
            task_version = c.store.load(c.task_id)['version']
        result = await c.run_stage(stage=stage, objective=objective, expected_project_version=version,
                                   expected_task_version=task_version, **extra)
        feedback = result.get('review_feedback') or {}
        handoff = result['result']
        repair = result.get('repair_action') or {}
        # The stage has already checked the candidate and validated the evidence. Keep only
        # the exact repair invocation; diagnostics and observations remain in the durable handoff.
        return {'status': result['status'], 'stage': stage, 'summary': handoff['summary'],
                'handoff': result['handoff_ref'], 'revision': handoff.get('project_version'),
                'repair': repair.get('args') if repair.get('available') else None,
                **({'review_report_ref': feedback.get('review_report_ref'),
                    'evidence_followup': feedback.get('evidence_followup'),
                    'review_repair_ids': [i['item_id'] for i in feedback.get('repair_requests', [])],
                    'functional': feedback.get('functional_verdict', 'unverified'),
                    'overall': feedback.get('overall', 'unverified')} if stage == 'verification' else {})}

    async def select(state):
        return await dispatch('selection', '依据用户原始需求和约束选型，交接已核对的器件。')

    async def generate(state):
        return await dispatch('generation', '依据原始需求和已确认选型完成接线、固件与候选交付。',
                              generation_mode='create')

    async def review(state):
        return await dispatch('verification', '按用户原始需求审查当前修订，执行有区分力的外部功能实验；'
                              '复核时比较上轮问题，引用实际证据。', version=state['revision'])

    async def repair(state):
        args = state['repair'].copy()
        # Never refresh the offered versions silently: stale evidence cannot authorize a write.
        expected = args.pop('expected_task_version')
        if c.store.load(c.task_id)['version'] != expected:
            raise WorkflowError('TASK_VERSION_CONFLICT', '修复交接已过期。')
        stage = args.pop('stage')
        if stage != 'generation':
            raise WorkflowError('INVALID_REPAIR_REFERENCE', '修复只能派给生成阶段。')
        version = args.pop('expected_project_version')
        result = await dispatch(stage, args.pop('objective'), version=version, task_version=expected, **args)
        flag = 'review_repaired' if state['stage'] == 'verification' else 'generation_repaired'
        basis = ({'repair_basis': {'version': version, 'report': state['review_report_ref'],
                                   'handoff': args['review_from'], 'item_ids': state.get('review_repair_ids', [])}}
                 if flag == 'review_repaired' and state.get('review_report_ref') and args.get('review_from') else {})
        return {**result, **basis, flag: True, 'functional': 'not_run', 'overall': 'unverified'}

    async def collect_evidence(state):
        return await dispatch('verification', '继续同一修订的功能审查。根据所附补证据清单预登记行为并实际补测，'
                              '以仿真内的时间和状态判断刺激是否生效。保留原需求范围；不能测实的项目说明原因。',
                              version=state['revision'], evidence_from=state['handoff'])

    def after_generation(state):
        if state['status'] != 'completed':
            return 'repair' if state['repair'] and not state.get('generation_repaired') else 'stop'
        return 'review' if with_review else 'deliver'

    def after_review(state):
        if state['status'] != 'completed':
            return 'stop'
        if state['repair'] and not state.get('review_repaired'):
            return 'repair'
        if state.get('evidence_followup'):
            return 'collect_evidence'
        return 'deliver'

    async def deliver(state):
        successful = state.get('overall') == state['functional'] == 'pass'
        scope = 'verified' if successful else 'checked_artifacts'
        c.deliver(c.store.load(c.task_id)['version'], state['revision'], scope)
        return {'delivery_scope': scope, 'status': (
            'completed' if successful or not with_review else
            'failed' if 'fail' in (state.get('overall'), state['functional']) else 'blocked')}

    graph = StateGraph(CreationState)
    for name, fn in [('receive', receive), ('select', select), ('generate', generate),
                     ('review', review), ('collect_evidence', collect_evidence), ('repair', repair), ('deliver', deliver)]:
        graph.add_node(name, fn)
    graph.add_edge('receive', 'select')
    graph.add_conditional_edges('select', lambda s: s['status'] == 'completed', {True: 'generate', False: END})
    routes = {'repair': 'repair', 'review': 'review', 'deliver': 'deliver', 'stop': END}
    for source in ['generate', 'repair']:
        graph.add_conditional_edges(source, after_generation, routes)
    exits = {k: routes[k] for k in ('repair', 'deliver', 'stop')}
    graph.add_conditional_edges('review', after_review, {**exits, 'collect_evidence': 'collect_evidence'})
    graph.add_conditional_edges('collect_evidence', lambda s: (
        'deliver' if (route := after_review(s)) == 'collect_evidence' else route), exits)
    graph.add_edge('deliver', END)
    return graph
