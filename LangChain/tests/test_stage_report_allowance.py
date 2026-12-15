import unittest

from hardware_claw.coordinator.store import WorkflowError
from hardware_claw.stages.common import StageTrace


class ReportAllowance(unittest.TestCase):
    def trace(self, role):
        return StageTrace(None, role=role, report_name='Report')

    def test_new_error_can_be_corrected_but_not_indefinitely(self):
        trace = self.trace('generation')
        trace.report_feedback(None, WorkflowError('UNREAD_SOURCE', 'unknown ref'))
        trace.report_feedback(None)
        self.assertTrue(trace.json_repair_pending)
        with self.assertRaises(WorkflowError):
            trace.reject_report(WorkflowError('INVALID_REPORT_JSON', 'syntax'))
        self.assertEqual([e['error_code'] for e in trace.events], ['UNREAD_SOURCE', 'INVALID_HANDOFF'])

    def test_no_extra_retry_for_same_class_or_selection(self):
        for role, second in [('generation', WorkflowError('UNREAD_SOURCE', 'still unknown')),
                             ('selection', None)]:
            trace = self.trace(role)
            trace.report_feedback(None, WorkflowError('UNREAD_SOURCE', 'unknown ref'))
            with self.assertRaises(WorkflowError):
                trace.report_feedback(None, second)
