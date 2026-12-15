"""Independent Agent2 wiring-node qualification; no model provider, compiler or simulator."""
import tempfile
import unittest
from pathlib import Path

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from hardware_claw.coordinator import Coordinator, TaskStore, WorkflowError
from hardware_claw.projects.service import ProjectService, ROOT
from hardware_claw.stages.generation import GenerationTrace
from hardware_claw.stages.generation_wiring import run_wiring, verify_wiring, wiring_cards

BOARD = 'esp32_s3_devkitc1_n32r16v'


class WiringDouble(BaseChatModel):
    answers: list[dict]
    @property
    def _llm_type(self): return 'offline-wiring-only'

    def bind_tools(self, tools, **kwargs):
        assert {t['function']['name'] if isinstance(t, dict) else t.name for t in tools} == {'WiringDecision'}
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        answer = self.answers.pop(0)
        return ChatResult(generations=[ChatGeneration(message=AIMessage(content='', tool_calls=[
            {'id': 'proposal', 'name': 'WiringDecision', 'args': answer}],
            usage_metadata={'input_tokens': 3, 'output_tokens': 2, 'total_tokens': 5}))])


class WiringTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = ROOT/'temp'/'wiring-node-tests'
        temp.mkdir(parents=True, exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=temp)
        self.addCleanup(self.tmp.cleanup)
        directory = Path(self.tmp.name)
        project = ProjectService.create('wiring qualification', 'exercise the wiring handoff',
                                        'vscode', workspace=directory/'workspace')
        store = TaskStore(directory/'tasks')
        self.c = Coordinator(store.create(project.id), store=store, project=project)
        self.c.begin_turn('exercise wiring')
        self.trace = GenerationTrace(self.c, [BOARD, 'potentiometer'])
        self.design = {'board_id': BOARD, 'components': [{'instance_id': 'input', 'hardware_id': 'potentiometer'}],
                       'goal': 'read input', 'simulation_only': True, 'assumptions': [], 'dependencies': [],
                       'connections': [{'a': 'input:SIG', 'b': 'mcu:4'}, {'a': 'input:VCC', 'b': 'mcu:3V3.1'},
                                       {'a': 'input:GND', 'b': 'mcu:GND.1'}], 'pin_defines': {'INPUT_PIN': 4}}

    async def run_node(self, *decisions):
        return await run_wiring(WiringDouble(answers=list(decisions)), self.trace,
                                {'original_request': 'read input'}, self.c.project.get()['version'])

    async def test_rejected_design_then_corrected_and_frozen(self):
        ok = {'action': 'design', 'reason': 'connect analog input', 'design': self.design}
        bad = {**ok, 'design': {**self.design, 'connections': [{'a': 'input:NOT_A_PIN', 'b': 'mcu:4'}]}}
        h = await self.run_node(bad, ok)
        self.assertEqual(h['version'], 2)
        rows = {r['gpio']: r for r in h['gpio_map']['rows']}
        self.assertEqual(rows[4]['connected_to'][0]['endpoint'], 'input:SIG')
        self.assertEqual(self.trace.metrics()['model_responses'], 2)
        self.assertEqual([e['diagnostic']['code'] for e in self.trace.events if e['kind'] == 'wiring_rejection'],
                         ['INVALID_ENDPOINT'])
        h2 = await self.run_node({'action': 'reuse', 'reason': 'no wiring change'})
        self.assertEqual(h, h2)
        self.c.project.write_files(h['version'], {'README.md': 'firmware planning'})
        verify_wiring(self.c.project, h)
        self.c.project.update_design(self.c.project.get()['version'], self.design)
        with self.assertRaisesRegex(WorkflowError, '旧 GPIO 表'):
            verify_wiring(self.c.project, h)

    async def test_blocked_does_not_write_or_scaffold(self):
        with self.assertRaisesRegex(WorkflowError, 'no supported connection'):
            await self.run_node({'action': 'blocked', 'reason': 'no supported connection'})
        self.assertIsNone(self.c.project.get()['design'])

    def test_card_projection_includes_bus_endpoints_without_driver_implementations(self):
        cards = wiring_cards([BOARD, 'ds1307', 'mpu6050'])
        for part in ('ds1307', 'mpu6050'):
            self.assertIn('SDA', cards[part]['endpoints'])
            self.assertIn('SCL', cards[part]['endpoints'])
            self.assertNotIn('driver_profile', cards[part])
            self.assertTrue(cards[part]['sources']['record']['sha256'])
        self.assertIn('gpio_policy', cards[BOARD]['board_rules'])
