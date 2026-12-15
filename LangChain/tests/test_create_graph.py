"""Route mechanisms, not hardware acceptance. No model, compiler, network or Wokwi."""
from types import SimpleNamespace
import unittest

from hardware_claw.coordinator.create_graph import create_project_graph
from hardware_claw.coordinator.store import WorkflowError


class Host:
    task_id = 'test'
    project = None

    def __init__(self, outcomes):
        self.outcomes = iter(outcomes)
        self.calls, self.delivery = [], None
        self.version = 0
        self.store = SimpleNamespace(load=lambda _: {'version': self.version})

    def begin_turn(self, text):
        self.request = text

    async def run_stage(self, stage, objective, expected_task_version, expected_project_version, **extra):
        assert expected_task_version == self.version
        self.version += 1
        self.calls.append((stage, expected_project_version, extra))
        status, revision, verdict, can_repair = next(self.outcomes)
        ref = str(self.version)
        return {'status': status, 'result': {'summary': ref, 'project_version': revision}, 'handoff_ref': ref,
                'review_feedback': {'overall': verdict, 'functional_verdict': verdict,
                                    'review_report_ref': 'report-' + ref, 'repair_requests': [{'item_id': 'A1'}]},
                'repair_action': {'available': can_repair, 'args': {
                    'stage': 'generation', 'expected_task_version': self.version, 'expected_project_version': revision,
                    'objective': 'repair', **({'review_from': ref, 'generation_mode': 'modify'}
                    if stage == 'verification' else {'repair_from': ref})}}}

    def deliver(self, version, revision, scope):
        assert self.version == version
        self.delivery = (revision, scope)


selected = ('completed', None, None, False)
generated = ('completed', 4, None, False)


class CreationGraphTests(unittest.IsolatedAsyncioTestCase):
    async def run_flow(self, outcomes, review=True):
        host = Host(outcomes)
        result = await create_project_graph(host, with_review=review).ainvoke({'request': 'original requirement'})
        self.assertEqual(host.request, 'original requirement')
        return host, result

    async def test_no_review_boundary(self):
        host, result = await self.run_flow([selected, generated], False)
        self.assertEqual([stage for stage, *_ in host.calls], ['selection', 'generation'])
        self.assertEqual((result['functional'], host.delivery), ('not_run', (4, 'checked_artifacts')))

    async def test_selection_blocked(self):
        host, result = await self.run_flow([('needs_input', None, None, False)])
        self.assertEqual((len(host.calls), result['status'], host.delivery), (1, 'needs_input', None))

    async def test_repair_and_recheck_new_revision(self):
        host, result = await self.run_flow([selected, generated, ('completed', 4, 'fail', True),
            ('completed', 5, None, False), ('completed', 5, 'pass', False)])
        self.assertEqual(host.calls[3], ('generation', 4, {'review_from': '3', 'generation_mode': 'modify'}))
        self.assertEqual(host.calls[4], ('verification', 5, {}))
        self.assertEqual((result['status'], host.delivery), ('completed', (5, 'verified')))
        self.assertEqual(result['repair_basis'], {'version': 4, 'handoff': '3', 'report': 'report-3', 'item_ids': ['A1']})

    async def test_review_completed_is_not_behavior_pass(self):
        for verdict, status in [('fail', 'failed'), ('unverified', 'blocked')]:
            host, result = await self.run_flow([selected, generated, ('completed', 4, verdict, False)])
            self.assertEqual((result['status'], host.delivery), (status, (4, 'checked_artifacts')))

    async def test_one_targeted_second_look_without_regeneration(self):
        class WithGap(Host):
            async def run_stage(self, **kwargs):
                result = await super().run_stage(**kwargs)
                result['review_feedback']['evidence_followup'] = {'requests': ['Q1']}
                return result
        host = WithGap([selected, generated, ('completed', 4, 'unverified', False),
                        ('completed', 4, 'unverified', False)])
        result = await create_project_graph(host).ainvoke({'request': 'original'})
        self.assertEqual(host.calls[-1], ('verification', 4, {'evidence_from': '3'}))
        self.assertEqual((len(host.calls), result['status']), (4, 'blocked'))

    async def test_resume_can_repair_and_recheck(self):
        host = Host([('completed', 4, 'fail', True), ('completed', 5, None, False),
                     ('completed', 5, 'pass', False)])
        result = await create_project_graph(host, resume_evidence=True).ainvoke({'revision': 4, 'handoff': 'prior'})
        self.assertEqual([c[0] for c in host.calls], ['verification', 'generation', 'verification'])
        self.assertEqual(result['status'], 'completed')

    async def test_bounded_repairs(self):
        for review in (True, False):
            failure = ('completed' if review else 'blocked', 4, 'fail', True)
            seq = [selected, generated, failure, generated, failure] if review else [selected, failure, failure]
            host, result = await self.run_flow(seq)
            self.assertEqual(len(host.calls), len(seq))
            self.assertEqual(result['status'], 'failed' if review else 'blocked')

    async def test_bound_project_never_overwritten(self):
        host = Host([])
        host.project = object()
        with self.assertRaises(WorkflowError) as error:
            await create_project_graph(host).ainvoke({'request': 'create'})
        self.assertEqual(error.exception.code, 'NEW_PROJECT_REQUIRED')
        self.assertFalse(host.calls)
