"""Isolated software-mechanism fixtures; no simulator, network, or hardware acceptance."""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, AsyncMock

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import PrivateAttr

from hardware_claw import limits
from hardware_claw.contracts.verification import (Requirements, TestPlan, Scenario, Timeline,
    check_requirements, check_plan, compile_timeline)
from hardware_claw.coordinator import Coordinator, TaskStore, WorkflowError
from hardware_claw.projects.gpio_map import build_gpio_map
from hardware_claw.projects.service import ProjectService, ProjectError, ROOT
from hardware_claw.runtime import execute_turn
from hardware_claw.stages.verification import VerificationPlanningExecutor, validate_saved_plan
from hardware_claw.stages.verification_context import planning_context, project_identity

REQS = {'requirements':[{'id':'R1','description':'fixture requirement','source_line':1}]}
CASE = {'test_id':'T1','requirement_ids':['R1'],'fault_type':'nominal','channel':'serial',
        'reason':'fixture observation','expected_observable':'fixture output, not hardware evidence'}
TIMELINE = {'test_id':'T1','requirement_ids':['R1'],'duration_ms':100,
    'events':[{'at_ms':100,'action':'read','channel':'serial','expected':'fixture output'}]}
IO = {'inputs':{'control':{'action':'set','operation':'wokwi_set_control',
    'arguments':{'partId':'part','control':'position'},'type':'float','range':[0,1]}},
    'outputs':{'serial':{'action':'read','operation':'wokwi_read_serial','arguments':{'clear':True}}}}


class PlanningModel(BaseChatModel):
    mode: str = 'normal'
    _calls: list = PrivateAttr(default_factory=list)
    _bad: bool = PrivateAttr(default=False)
    _tools: set = PrivateAttr(default_factory=set)
    @property
    def _llm_type(self): return 'offline-planning-fixture'
    def bind_tools(self, tools, **kwargs):
        self._tools = {t.name if hasattr(t, 'name') else t.get('function', {}).get('name', t.get('name'))
                       for t in tools}
        return self
    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        usage={'input_tokens':10,'output_tokens':2,'total_tokens':12}
        if 'inspect_project' in self._tools:
            self._calls.append(messages)
            def received(name):
                return [json.loads(m.content) for m in messages if isinstance(m, ToolMessage) and m.name == name]
            def call(name, args):
                return {'name': name, 'args': args, 'id': f'{len(messages)}-{name}'}
            if not received('inspect_project'):
                calls = [call('inspect_project', {'section':'overview'})]
            elif not received('save_verification_requirements'):
                lines = received('inspect_project')[0]['data']['source_lines']
                calls = [call('save_verification_requirements', {'items':[
                    {'description':lines[0]['text'], 'source_line':lines[0]['line']}]})]
            elif self.mode == 'batch' and not received('read_verification_resources'):
                brief = received('inspect_project')[0]['data']
                refs = [f['ref'] for f in brief['files'] if f['ref'].endswith('.cpp')]
                calls = [call('read_verification_resources', {'requests': [{'ref': ref} for ref in refs]})]
            elif self.mode == 'all_gaps':
                calls = [] if received('check_test_suite') else [call('check_test_suite', {
                    'gaps':[{'requirement_ids':['R1'],'reason':'fixture not observable'}]})]
            elif not received('save_test_case') or (
                    received('save_test_case')[-1].get('execution_status', 'error') == 'error'
                    and len(received('save_test_case')) < 3):
                if self.mode == 'bad_json' and not self._bad:
                    self._bad = True
                    return ChatResult(generations=[ChatGeneration(message=AIMessage(content='',
                        invalid_tool_calls=[{'name':'save_test_case','args':'{broken',
                                             'id':'broken-arguments','error':'fixture syntax error'}],
                        usage_metadata=usage))])
                args = {'requirement_ids':['R1'], 'reason':'fixture observation',
                        'expected_observable':'manual observation, no hardware acceptance',
                        'steps':[{'action':'read','channel':'serial','expected':'fixture output'}]}
                if self.mode == 'bad_channel':
                    args['steps'][0]['channel'] = 'not_registered'
                if self.mode == 'rule':
                    args['steps'][0]['rule'] = {'kind':'text','operator':'contains','value':'fixture',
                        'basis_ref':'R1','reason':'software mechanism only'}
                calls = [call('save_test_case', args)]
            elif received('save_test_case')[-1].get('execution_status', 'error') == 'error':
                calls = []
            elif not received('check_test_suite'):
                calls = [call('check_test_suite', {})]
            elif not received('submit_review'):
                calls = [call('submit_review', {'summary':'Fixture review: plan only, not executed.'})]
            else:
                calls = []
            msg=AIMessage(content='' if calls else 'Planning stopped; never simulated.',
                          tool_calls=calls, usage_metadata=None if self.mode=='no_usage' else usage)
        else:
            last=messages[-1]
            if not isinstance(last,ToolMessage): name,args='get_task_state',{}
            elif last.name=='get_task_state':
                state=json.loads(last.content)['data']
                name,args='run_stage',{'stage':'verification','objective':'fixture planning',
                    'expected_task_version':state['version'],'expected_project_version':state['project']['version']}
            else: name,args=None,None
            msg=AIMessage(content='' if name else 'Plan only; no simulation.',
                tool_calls=[{'name':name,'args':args,'id':str(len(messages))}] if name else [],usage_metadata=usage)
        return ChatResult(generations=[ChatGeneration(message=msg)])


class ContractTests(unittest.TestCase):
    def test_requirements_and_coverage_reject_missing_unknown_and_duplicate(self):
        reqs=Requirements.model_validate(REQS)
        check_requirements(reqs,['fixture'])
        with self.assertRaises(ValueError): check_requirements(reqs,[])
        with self.assertRaises(ValueError):
            check_requirements(Requirements.model_validate({'requirements':REQS['requirements']*2}),['fixture'])
        for plan in ({'test_plan':[]}, {'test_plan':[CASE|{'requirement_ids':['R2']}]},
                     {'test_plan':[CASE,CASE]}, {'test_plan':[CASE|{'channel':'missing'}]}):
            with self.subTest(plan=plan), self.assertRaises(ValueError):
                check_plan(TestPlan.model_validate(plan),reqs,IO)

    def test_compiler_maps_controls_waits_and_evidence_indices(self):
        data=copy.deepcopy(TIMELINE)
        data['events'].insert(0,{'at_ms':0,'action':'set','channel':'control','value':0.5})
        result=compile_timeline(Timeline.model_validate(data),Scenario.model_validate(CASE),IO)
        self.assertEqual([a['operation'] for a in result['actions']],['wokwi_set_control','wait','wokwi_read_serial'])
        self.assertEqual(result['observations'][0]['action_index'],2)
        self.assertEqual(result['actions'][0]['arguments'],{'partId':'part','control':'position','value':0.5})
        self.assertFalse(result['execution_performed'])
        self.assertIn('host_wall',result['time_basis'])

    def test_invalid_events_fail_without_silent_fallback(self):
        for event in ({'at_ms':0,'action':'set','channel':'control','value':2},
            {'at_ms':0,'action':'set','channel':'control','value':True},
            {'at_ms':0,'action':'set','channel':'control','value':float('nan')},
            {'at_ms':0,'action':'read','channel':'missing','expected':'x'},
            {'at_ms':0,'action':'read','channel':'serial'},
            {'at_ms':101,'action':'read','channel':'serial','expected':'x'}):
            data=copy.deepcopy(TIMELINE);data['events']=[event]
            with self.subTest(event=event),self.assertRaises(ValueError):
                compile_timeline(Timeline.model_validate(data),Scenario.model_validate(CASE),IO)

    def test_inserted_wait_overflow_reports_actionable_counts(self):
        data=copy.deepcopy(TIMELINE)
        data['duration_ms']=3201
        data['events']=[{'at_ms':i*100,'action':'read','channel':'serial','expected':'fixture'} for i in range(1,33)]
        with self.assertRaisesRegex(ValueError,'65操作（32个事件\\+33个等待）'):
            compile_timeline(Timeline.model_validate(data),Scenario.model_validate(CASE),IO)

    def test_event_and_expanded_action_boundaries_are_accepted(self):
        data=copy.deepcopy(TIMELINE)
        data['duration_ms']=3200
        data['events']=[{'at_ms':i*100,'action':'read','channel':'serial','expected':'fixture'} for i in range(1,33)]
        result=compile_timeline(Timeline.model_validate(data),Scenario.model_validate(CASE),IO)
        self.assertEqual(len(result['actions']),64)
        self.assertEqual(result['observations'][-1]['action_index'],63)

    def test_event_limit_does_not_hide_expanded_limit_or_channel_errors(self):
        data=copy.deepcopy(TIMELINE)
        data['duration_ms']=3400
        data['events']=[{'at_ms':i*100,'action':'read','channel':'serial','expected':'fixture'} for i in range(1,35)]
        data['events'][0]['channel']='unknown'
        original=copy.deepcopy(data)
        value=Timeline.model_validate(data)
        with self.assertRaises(ValueError) as caught:
            compile_timeline(value,Scenario.model_validate(CASE),IO)
        message=str(caught.exception)
        self.assertIn('events数量为34，上限32',message)
        self.assertIn('68操作（34个事件+34个等待）',message)
        self.assertIn('至少减少4个最终操作',message)
        self.assertIn('events[0]',message)
        self.assertEqual(data,original)
        self.assertEqual(Timeline.model_json_schema()['properties']['events']['maxItems'],32)

    def test_event_count_limit_still_applies_when_actions_fit(self):
        data=copy.deepcopy(TIMELINE)
        data['events']=[{'at_ms':0,'action':'read','channel':'serial','expected':'fixture'} for _ in range(33)]
        with self.assertRaisesRegex(ValueError,'events数量为33，上限32'):
            compile_timeline(Timeline.model_validate(data),Scenario.model_validate(CASE),IO)

    def test_counts_include_long_gaps_and_trailing_wait(self):
        data=copy.deepcopy(TIMELINE)
        data['duration_ms']=60000
        data['events']=[{'at_ms':20000,'action':'read','channel':'serial','expected':'fixture'} for _ in range(27)]
        result=compile_timeline(Timeline.model_validate(data),Scenario.model_validate(CASE),IO)
        self.assertEqual(len(result['actions']),33)
        self.assertEqual(sum(a['arguments']['milliseconds'] for a in result['actions'] if a['operation']=='wait'),60000)


class PlannerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        base=ROOT/'temp/verification-tests';base.mkdir(parents=True,exist_ok=True)
        self.tmp=tempfile.TemporaryDirectory(dir=base);self.root=Path(self.tmp.name)
        self.project=ProjectService.create('fixture','fixture requirement','vscode',workspace=self.root/'projects')
        self.project.update_design(0,{'goal':'fixture','simulation_only':True,
            'board_id':'esp32_s3_devkitc1_n32r16v','components':[], 'connections':[],
            'dependencies':[], 'pin_defines':{},'assumptions':[]})
        self.project.scaffold(1)
        self.project.write_files(2,{'src/main.cpp':'#include <Arduino.h>\nvoid setup() {}\nvoid loop() {}\n'})
        self.store=TaskStore(self.root/'tasks')
        self.c=Coordinator(self.store.create(project_id=self.project.id),store=self.store,project=self.project)
        self.c.begin_turn('fixture planning')
        self.before=project_identity(self.project)
        self.events=[]
        async def emit(k,d):self.events.append((k,d))
        self.emit=emit
        # Any accidental compilation or simulation dispatch is a test failure.
        self.build=patch('hardware_claw.adapters.compiler.compile_project',new=AsyncMock(side_effect=AssertionError('no compilation')))
        self.build_mock=self.build.start()
        self.mcp=patch('hardware_claw.adapters.wokwi_mcp.inspect',new=AsyncMock(side_effect=AssertionError('no simulation')))
        self.mcp_mock=self.mcp.start()
        self.cli=patch('hardware_claw.adapters.simulator.simulate',new=AsyncMock(side_effect=AssertionError('no simulation')))
        self.cli_mock=self.cli.start()

    async def asyncTearDown(self):
        self.build.stop();self.mcp.stop();self.cli.stop();self.tmp.cleanup()

    async def invoke(self,mode='normal'):
        self.model=PlanningModel(mode=mode)
        self.c.executors["verification"] = VerificationPlanningExecutor(self.model,self.c,self.emit)
        return await self.c.run_stage('verification','fixture planning',self.c.state()['version'],
                                      expected_project_version=self.project.get()['version'])

    def detail(self,result):
        return self.store.record(self.c.task_id,result['result']['detail_ref'])

    async def test_tool_agent_preserves_project_and_does_not_claim_verified(self):
        result=await self.invoke()
        self.assertEqual(result['status'],'completed',result)
        detail=self.detail(result)
        self.assertEqual(detail['metrics']['model_responses'],6)
        self.assertEqual(detail['metrics']['tokens_reported'],72)
        self.assertEqual(self.c.state()['usage_by_role']['verification']['total_tokens'],72)
        self.assertEqual(detail['metrics']['tool_calls'],5)
        plan=self.store.record(self.c.task_id,result['result']['verification_plan_ref'])
        self.assertFalse(plan['execution_performed'])
        self.assertTrue((Path(detail['path'])/'plan.md').is_file())
        folder = Path(detail['path'])
        self.assertTrue((folder/'input-checks.json').is_file())
        initial = json.loads((folder/'acceptance-status.json').read_text('utf8'))
        self.assertEqual(initial['overall'], 'unverified')
        self.assertEqual(initial['counts']['unverified'], 1)
        self.assertEqual(plan['compiled'][0]['observations'][0]['rule']['kind'], 'review')
        self.assertEqual(plan['rule_summary']['review_or_assumption_observations'], 1)
        self.assertEqual(project_identity(self.project),self.before)
        self.assertEqual(self.project.delivery()['behavior'],'not_run')
        self.build_mock.assert_not_called()
        self.mcp_mock.assert_not_called()
        self.cli_mock.assert_not_called()
        with self.assertRaises(WorkflowError) as err:
            self.c.deliver(self.c.state()['version'],self.project.get()['version'],'verified')
        self.assertEqual(err.exception.code,'NOT_VERIFIED')
        self.assertTrue(all('fixture requirement' not in str(call[1].content)
                            for call in self.model._calls[:1]))
        for path in Path(detail['path']).glob('request-*.json'):
            self.assertTrue(json.loads(path.read_text('utf8'))['tools'])

    async def test_invalid_tool_json_is_returned_for_local_repair(self):
        result=await self.invoke('bad_json')
        self.assertEqual(result['status'],'completed',result)
        self.assertEqual(len(self.model._calls),7)
        detail = self.detail(result)
        feedback = next(e for e in detail['events'] if e['kind'] == 'tool_argument_feedback')
        self.assertIn('{broken', feedback['content'])
        self.assertIn('parser_error', feedback['content'])

    async def test_machine_rule_passes_translation_not_functional_acceptance(self):
        result = await self.invoke('rule')
        self.assertEqual(result['status'], 'completed', result)
        record = self.store.record(self.c.task_id, result['result']['verification_plan_ref'])
        observation = record['compiled'][0]['observations'][0]
        self.assertEqual(observation['rule']['kind'], 'text')
        self.assertEqual(observation['evidence_scope'], 'firmware_serial_report_only')
        self.assertEqual(record['functional_verdict'], 'unverified')
        self.assertFalse(record['execution_performed'])
        self.assertEqual(record['rule_summary']['review_or_assumption_observations'], 0)
        self.build_mock.assert_not_called()
        self.mcp_mock.assert_not_called()

    async def test_single_brief_batch_read_and_submission_use_the_real_tool_graph(self):
        result = await self.invoke('batch')
        self.assertEqual(result['status'], 'completed', result)
        detail = self.detail(result)
        tools = [e for e in detail['events'] if e['kind'] == 'tool']
        self.assertEqual(sum(e['name'] == 'inspect_project' for e in tools), 1)
        self.assertEqual(sum(e['name'] == 'read_verification_resources' for e in tools), 1)
        self.assertFalse(any(e['name'] == 'get_test_capabilities' for e in tools))
        self.assertEqual(detail['metrics']['resource_batches'], 1)
        self.assertGreater(detail['metrics']['resource_text_characters'], 0)
        self.assertEqual(project_identity(self.project), self.before)
        self.assertEqual(tools[-1]['name'], 'submit_review')
        self.assertFalse(tools[-1]['result']['data']['execution_performed'])

    async def test_invalid_case_is_not_silently_dropped(self):
        result=await self.invoke('bad_channel')
        self.assertEqual(result['status'],'blocked')
        self.assertIn('PLAN_NOT_SUBMITTED',result['result']['blockers'])
        self.assertEqual(len(self.model._calls),6)
        detail=self.detail(result)
        self.assertFalse((Path(detail['path'])/'plan.json').exists())
        errors=[e for e in detail['events'] if e['kind']=='tool' and e['result']['execution_status']=='error']
        self.assertEqual(len(errors),3)
        self.assertTrue((Path(detail['path'])/'draft.json').is_file())

    async def test_budget_stops_next_call_and_preserves_response(self):
        with patch.object(limits,'VERIFICATION_TOTAL_TOKENS',11):
            result=await self.invoke()
        self.assertEqual(result['status'],'blocked')
        self.assertEqual(len(self.model._calls),1)
        self.assertEqual(self.detail(result)['metrics']['tokens_reported'],12)
        self.assertTrue((Path(self.detail(result)['path'])/'response-001.json').is_file())
        with self.assertRaises(WorkflowError):self.c.check_budget()

    async def test_missing_usage_stops_unmetered_calls(self):
        result=await self.invoke('no_usage')
        self.assertEqual(result['status'],'blocked')
        self.assertIn('USAGE_MISSING',result['result']['blockers'])
        self.assertEqual(len(self.model._calls),1)
        self.assertFalse(self.detail(result)['metrics']['usage_complete'])

    async def test_all_gaps_cannot_be_completed(self):
        result=await self.invoke('all_gaps')
        self.assertEqual(result['status'],'blocked')
        self.assertIn('PLAN_NOT_SUBMITTED',result['result']['blockers'])
        errors = [e for e in self.detail(result)['events'] if e['kind']=='tool' and e['name']=='check_test_suite']
        self.assertIn('NO_EXECUTABLE_SCENARIOS',str(errors))

    async def test_changed_project_invalidates_record(self):
        result=await self.invoke()
        with self.store.edit(self.c.task_id) as (state,_): state['active_run']=result['run_id']
        validate_saved_plan(self.c,result['result']['verification_plan_ref'])
        self.project.write_files(self.project.get()['version'],{'README.md':'changed fixture'})
        with self.assertRaises(WorkflowError) as err:
            validate_saved_plan(self.c,result['result']['verification_plan_ref'])
        self.assertEqual(err.exception.code,'UNPROVEN_COMPLETION')

    async def test_main_routes_to_builtin_planner_and_includes_child_usage(self):
        self.c.builtin_stages=True
        def attach_legacy(c, model, emit):
            c.executors["verification"] = VerificationPlanningExecutor(model, c, emit)
        with patch("hardware_claw.stages.verification.attach_verification", side_effect=attach_legacy):
            status=await execute_turn(PlanningModel(),'fixture planning',[],self.emit,coordinator=self.c)
        self.assertEqual(status,'completed')
        summary=next(d for k,d in reversed(self.events) if k=='summary')
        self.assertEqual(summary['tokens_reported'],108)
        self.assertEqual(summary['model_responses'],9)
        self.assertTrue(any(k=='verification_plan' for k,_ in self.events))
        self.assertEqual(project_identity(self.project),self.before)

    async def test_context_is_local_and_includes_scope_without_api_docs(self):
        context=planning_context(self.c,{'objective':'only inspect startup','user_request':'fixture planning'})
        self.assertNotIn('only inspect startup',context['spec_lines'])
        self.assertEqual(context['planning_request']['objective'],'only inspect startup')
        self.assertEqual(context['spec_lines'],['fixture requirement'])
        self.assertIn('serial',context['io_map']['outputs'])
        self.assertTrue(context['documents'])
        self.assertFalse(any('/drivers/' in ref for ref in context['documents']))
        self.assertEqual(project_identity(self.project),self.before)

    async def test_complete_wiring_report_is_available_without_automatic_prompt_injection(self):
        from hardware_claw.projects.gpio_map import build_gpio_map
        result=await self.invoke()
        self.assertEqual(result['status'],'completed')
        detail=self.detail(result)
        folder=Path(detail['path'])
        context=json.loads((folder/'context.json').read_text('utf8'))
        with self.project.locked():
            expected=build_gpio_map(self.project._load())
        self.assertEqual(context['io_map']['wiring'],expected)
        self.assertEqual([r['gpio'] for r in expected['rows']],[43,44])
        self.assertEqual(expected['rows'][0]['board_pins'],['TX'])
        self.assertTrue(expected['sources'])
        first=json.loads((folder/'request-001.json').read_text('utf8'))
        self.assertNotIn('io_map',first['messages'][1]['content'])
        from hardware_claw.stages.verification_workbench import VerificationWorkbench
        bench=VerificationWorkbench(self.c,{},folder,context)
        self.assertEqual(bench.inspect('wiring'),expected)
        self.assertEqual(project_identity(self.project),self.before)

    async def test_wiring_is_not_an_operation_and_errors_are_local_tool_feedback(self):
        result=await self.invoke('bad_channel')
        self.assertEqual(result['status'],'blocked')
        folder=Path(self.detail(result)['path'])
        context=json.loads((folder/'context.json').read_text('utf8'))
        errors=[e for e in self.detail(result)['events'] if e['kind']=='tool'
                and e['result']['execution_status']=='error']
        self.assertTrue(errors)
        self.assertNotIn('project_files',str(errors))
        for channel in ('wiring','GPIO43'):
            value=Timeline.model_validate({**TIMELINE,'events':[
                {'at_ms':0,'action':'read','channel':channel,'expected':'fixture'}]})
            with self.assertRaises(ValueError):
                compile_timeline(value,Scenario.model_validate(CASE),context['io_map'])

    async def test_context_refreshes_wiring_and_preserves_unknown_endpoint_gap(self):
        first=planning_context(self.c,{'user_request':'fixture','objective':'fixture'})
        diagram=json.loads(self.project.read_file('diagram.json')['content'])
        diagram['connections'].append(['mcu:999','$serialMonitor:RX','',[]])
        with self.assertRaises(ProjectError) as caught:
            self.project.write_files(self.project.get()['version'],{'diagram.json':json.dumps(diagram)})
        self.assertEqual(caught.exception.code,'HOST_OWNED_FILE')
        with self.project.locked():
            state=self.project._load()
            state['files']['diagram.json']=json.dumps(diagram)
            report=build_gpio_map(state)
        self.assertEqual(report['version'],self.project.get()['version'])
        self.assertNotEqual(report['diagram_sha256'],first['io_map']['wiring']['diagram_sha256'])
        self.assertEqual(report['status'],'partial')
        self.assertIn('mcu:999',report['unmapped_board_endpoints'])
        self.assertIn('UNKNOWN_BOARD_PIN',{item['code'] for item in report['issues']})
        self.assertNotIn(999,[row['gpio'] for row in report['rows']])


if __name__=='__main__': unittest.main()
