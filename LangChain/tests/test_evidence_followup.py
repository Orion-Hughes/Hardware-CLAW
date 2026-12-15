import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from hardware_claw.coordinator.followup import evidence_offer
from hardware_claw.projects.service import digest


class OfferTests(unittest.TestCase):
    def test_only_executable_required_requests_with_remaining_permission(self):
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root) / 'reviews/r'
            (folder / 'simulation').mkdir(parents=True)
            raw = json.dumps({'execution_ready': True})
            (folder / 'input-checks.json').write_text(raw)
            ledger = folder / 'simulation/state.json'
            ledger.write_text('{"sessions_used": 2, "active": null, "policy": {"max_sessions": 3}}')
            host = SimpleNamespace(model_stop_reason=None, project=SimpleNamespace(meta=Path(root)),
                simulation_authorization=lambda: {'enabled': True, 'max_sessions_per_review': 3})
            state = dict(stage_attempts=2, usage={'total_tokens': 20}, latest={'verification': 'h'})
            report = dict(result={'overall': 'unverified'}, run_id='r', stage_run_id='h', project_version=3,
                          items=[dict(item_id='A1', priority='required', verdict='unverified')],
                          input_checks_sha256=digest(raw), simulation_observations=[{}, {}],
                          evidence_requests=[dict(request_id='Q1', method='simulation', item_ids=['A1'], objective='observe'),
                                             dict(request_id='Q2', method='manual_observation', item_ids=['A1'], objective='inspect')])
            offer = evidence_offer(host, report, state)
            self.assertEqual((offer['sessions_remaining'], [q['request_id'] for q in offer['requests']]), (1, ['Q1']))
            self.assertIsNone(evidence_offer(host, report, dict(state, followup_revision=3)))
            self.assertIsNone(evidence_offer(host, dict(report, result={'overall': 'pass'}), state))
            ledger.write_text('{"sessions_used": 3, "active": null, "policy": {"max_sessions": 3}}')
            self.assertIsNone(evidence_offer(host, report, state))
            ledger.unlink()
            self.assertIsNone(evidence_offer(host, report, state))
