"""Existing-project modification and parent-owned repair dispatch, offline only."""
import unittest
from unittest.mock import patch

from hardware_claw.coordinator import Coordinator, WorkflowError
from hardware_claw.coordinator.contracts import RunStageInput
from hardware_claw.coordinator.agent import make_coordinator_tools
from hardware_claw.stages.generation import GenerationTrace, GenerationReport, attach_generation
from hardware_claw.stages.generation_context import modification_context, dispatched_review
from hardware_claw.stages.generation_wiring import wiring_handoff
from hardware_claw.stages.verification import attach_verification
from tests import test_generation_agent as fixtures
from tests.test_project_review import ReviewModel

GenerationModel, BOARD = fixtures.GenerationModel, fixtures.BOARD


class ModificationTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.GenerationTests.asyncSetUp
    asyncTearDown = fixtures.GenerationTests.asyncTearDown
    fake_compile = fixtures.GenerationTests.fake_compile
    child = fixtures.GenerationTests.child

    async def test_existing_project_modifies_without_selection_or_new_project(self):
        await self.child()
        p = self.c.project
        before = p.get()
        fresh = self.c.store.create(project_id=p.id)
        self.c = Coordinator(fresh, store=self.c.store, project=p)
        self.c.begin_turn('Modify the existing implementation, mechanism fixture only')
        result = await self.child(expected=before['version'])
        self.assertEqual(result['status'], 'completed', result)
        self.assertNotIn('selection', self.c.state()['latest'])
        self.assertEqual(p.id, before['project_id'])
        self.assertGreater(p.get()['version'], before['version'])
        detail = self.c.store.record(fresh, result['result']['detail_ref'])
        context = detail['context']
        self.assertEqual(context['generation_mode'], 'modify')
        self.assertEqual(context['project_background']['requirements'], before['requirements'])
        self.assertEqual(context['wiring_handoff']['design'], before['design'])
        self.assertTrue(context['project_background']['files'])
        self.assertEqual(context['wiring_handoff']['gpio_map']['design_version'], before['design_version'])
        self.assertFalse({'gpio_map', 'design'} & context['project_background'].keys())
        self.assertFalse({'run_stage', 'spawn_agent'} & {
            e['name'] for e in detail['events'] if e['kind'] == 'tool'})

    async def test_read_requirement_and_source_ref_are_executable(self):
        await self.child()
        trace = GenerationTrace(self.c, [BOARD], mode='modify')
        trace.wiring = wiring_handoff(self.c.project, self.c.project.get()['version'])
        tools = {t.name: t for t in trace.make_tools()}
        await tools['read_hardware'].ainvoke({'hardware_ids': [BOARD]})
        version = self.c.project.get()['version']
        args = {'expected_version': version, 'files': {'README.md': 'Updated fixture text'}}
        denied = await tools['write_project_files'].ainvoke(args)
        self.assertEqual(denied['error_code'], 'UNREAD_PROJECT_FILE')
        self.assertEqual(self.c.project.get()['version'], version)
        read = await tools['read_project_file'].ainvoke({'path': 'README.md'})
        self.assertIn(':file:README.md', read['data']['source_ref'])
        write = await tools['write_project_files'].ainvoke(args)
        self.assertEqual(write['execution_status'], 'ok')
        trace.validate(GenerationReport(status='candidate', summary='mechanism fixture',
            project_version=write['data']['version'], hardware_ids=[BOARD],
            source_refs=[read['data']['source_ref']]))
        with self.assertRaises(WorkflowError) as forged:
            trace.validate(GenerationReport(status='blocked', summary='fixture', source_refs=['fake:source']))
        self.assertEqual(forged.exception.code, 'UNREAD_SOURCE')
        self.assertIn(read['data']['source_ref'], str(forged.exception))

    async def test_partial_read_cannot_authorize_full_overwrite(self):
        await self.child()
        trace = GenerationTrace(self.c, [BOARD], mode='modify')
        trace.wiring = wiring_handoff(self.c.project, self.c.project.get()['version'])
        tools = {t.name: t for t in trace.make_tools()}
        await tools['read_hardware'].ainvoke({'hardware_ids': [BOARD]})
        await tools['read_project_file'].ainvoke({'path': 'src/main.cpp', 'end_line': 1})
        reply = await tools['write_project_files'].ainvoke({
            'expected_version': self.c.project.get()['version'], 'files': {'src/main.cpp': 'replacement'}})
        self.assertEqual(reply['error_code'], 'UNREAD_PROJECT_FILE')

    async def test_unchanged_candidate_cannot_claim_repair(self):
        await self.child()
        trace = GenerationTrace(self.c, [BOARD], mode='modify')
        with self.assertRaises(WorkflowError) as stopped:
            trace.validate(GenerationReport(status='candidate', summary='nothing changed'))
        self.assertEqual(stopped.exception.code, 'NO_MODIFICATION')

    async def test_explicit_mode_rejects_no_design_and_other_stages(self):
        with self.assertRaises(WorkflowError):
            await self.c.run_stage('generation', 'fixture', self.c.state()['version'], generation_mode='modify')
        with self.assertRaises(WorkflowError):
            await self.c.run_stage('verification', 'fixture', self.c.state()['version'], generation_mode='modify')
        self.assertEqual(RunStageInput(stage='generation', objective='fixture', expected_task_version=0,
                                      generation_mode='modify').generation_mode, 'modify')
        self.assertIsNone(self.c.state()['active_run'])

    async def test_review_reports_to_parent_and_parent_explicitly_dispatches(self):
        await self.child()
        self.c.begin_turn('Review and repair fixture once')
        attach_verification(self.c, ReviewModel(mode='fail'))
        review = await self.c.run_stage('verification', 'review fixture',
            self.c.state()['version'], expected_project_version=self.c.project.get()['version'])
        self.assertEqual(review['status'], 'completed', review)
        brief = review['review_feedback']['repair_requests'][0]
        self.assertEqual(brief['item_id'], 'A1')
        self.assertEqual(set(brief), {'item_id', 'criterion', 'severity', 'actual', 'root_cause',
                                     'alternative_check', 'recommendation', 'behavior_ids', 'locations'})
        self.assertTrue(brief['locations'])
        action = review['repair_action']
        self.assertTrue(action['available'])
        self.assertEqual(action['args']['generation_mode'], 'modify')
        self.assertEqual(action['args']['review_from'], review['run_id'])
        self.assertNotIn('generation', [r['stage'] for r in
            [self.c.store.record(self.c.task_id, ref) for ref in self.c.state()['recent_runs'][-1:]]])
        attach_generation(self.c, GenerationModel())
        tool = {t.name: t for t in make_coordinator_tools(self.c)}['run_stage']
        with patch('hardware_claw.adapters.compiler.compile_project', side_effect=self.fake_compile):
            repaired = await tool.ainvoke(action['args'])
        self.assertEqual(repaired['data']['status'], 'completed', repaired)
        detail = self.c.store.record(self.c.task_id, repaired['data']['result']['detail_ref'])
        self.assertEqual(detail['context']['review_feedback']['review_report_ref'],
                         review['result']['review_report_ref'])
        self.assertIn('evidence', detail['context']['review_feedback']['repair_requests'][0])
        self.assertEqual(detail['repair_responses'][0]['item_id'], brief['item_id'])
        changed = {row['path'] for row in detail['change_summary']['files']}
        self.assertIn('src/main.cpp', changed)
        self.assertTrue(set(detail['repair_responses'][0]['files']) <= changed)
        from hardware_claw.coordinator.evidence import stage_evidence
        indexed = stage_evidence(self.c, repaired['data']['run_id'])
        self.assertEqual(indexed['repair_responses'], detail['repair_responses'])
        self.assertNotIn('verification', self.c.state()['latest'])
        with self.assertRaises(WorkflowError):
            dispatched_review(self.c, review['run_id'], self.c.project.get()['version'])

    async def test_review_without_errors_has_no_repair_dispatch(self):
        await self.child()
        attach_verification(self.c, ReviewModel())
        review = await self.c.run_stage('verification', 'review fixture',
            self.c.state()['version'], expected_project_version=self.c.project.get()['version'])
        self.assertFalse(review['repair_action']['available'])
        with self.assertRaises(WorkflowError) as error:
            dispatched_review(self.c, review['run_id'], self.c.project.get()['version'])
        self.assertEqual(error.exception.code, 'NO_ACTIONABLE_REPAIR')

    async def test_unknown_and_cross_task_review_rejected(self):
        await self.child()
        with self.assertRaises(WorkflowError):
            dispatched_review(self.c, 'f' * 32, self.c.project.get()['version'])
        background = modification_context(self.c, self.c.project.get()['version'])
        self.assertEqual(background['hardware_ids'], [BOARD])
        with self.assertRaises(WorkflowError):
            modification_context(self.c, self.c.project.get()['version'] + 1)
