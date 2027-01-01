"""A long queue must not reread its whole history at every step."""
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

# Source checkout: the shared backend and sibling modules sit next to this repository.
sys.path[:0] = [str(p) for p in Path(__file__).resolve().parents[2:3]]

from rapidpy_common.hardware_safety import HardwareSafetyError
from rapidpy_common.queue_safety import QueueSafetyStore, QueueSafeStateRecord, QueueWorkflowSession


def record(**extra):
    payload = dict(safe_state_confirmed=True, simulated=False, **extra)
    return SimpleNamespace(safe_state_confirmed=True, simulated=False, to_dict=lambda: payload)


class QueueHistoryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'safety.json'
        self.store = QueueSafetyStore(self.path)
        self.binding = {'port': 'COM5'}
        self.profile = {'stage_profiles': {'motion': self.binding}}
        self.session = QueueWorkflowSession.start(self.store, {'commands': []}, self.profile, run_id='run')
        self.addCleanup(self.session.release)
        self.events = []
        for _ in range(6):
            self.stage()

    def stage(self, **extra):
        with self.session.claim() as child, child.operation_lease():
            token = child.begin('motion', {'move': 1}, self.binding, sample_id='specimen', run_id='run')
            child.finish(token, self.binding, record(**extra))
        self.events.append(self.store.pending()['history_head']['id'])

    def reads(self, check):
        with patch.object(self.store, 'stage_event', wraps=self.store.stage_event) as read:
            result = check()
        return result, [call.args[1]['id'] for call in read.call_args_list]

    def damage(self, number):
        path = self.store._event_path(self.session.token, self.events[number])
        event = json.loads(path.read_bytes())
        event['stage']['sample_id'] = 'another'
        path.write_text(json.dumps(event), encoding='utf-8')

    def test_only_events_not_checked_before_are_read_again(self):
        self.assertEqual(self.reads(lambda: self.store.verify_history(self.store.pending())), (6, self.events[::-1]))
        self.assertEqual(self.reads(lambda: self.store.verify_history(self.store.pending())), (6, self.events[-1:]))
        self.stage()
        self.stage()
        self.assertEqual(self.reads(lambda: self.store.verify_history(self.store.pending())), (8, self.events[:5:-1]))

    def test_a_changed_newest_event_is_still_found_at_every_step(self):
        self.store.verify_history(self.store.pending())
        self.damage(-1)
        with self.assertRaises(HardwareSafetyError):
            self.store.verify_history(self.store.pending())

    def test_a_failed_check_is_not_remembered(self):
        self.damage(0)
        for _ in range(2):
            with self.assertRaises(HardwareSafetyError):
                self.store.verify_history(self.store.pending())

    def test_finishing_the_queue_reads_every_event_again(self):
        self.store.verify_history(self.store.pending())
        self.damage(0)
        with self.assertRaises(HardwareSafetyError):
            self.store.finish_queue(self.session.token, self.profile, QueueSafeStateRecord(True, True, True))
        self.assertEqual(self.store.pending()['status'], 'pending')

    def test_recovery_reads_every_event_again(self):
        self.store.verify_history(self.store.pending())
        self.damage(0)
        self.session.release()
        with self.assertRaises(HardwareSafetyError):
            QueueWorkflowSession.recover(self.store, self.profile)

    def test_another_queue_does_not_use_the_remembered_events(self):
        self.store.verify_history(self.store.pending())
        self.store.finish_queue(self.session.token, self.profile, QueueSafeStateRecord(True, True, True))
        self.session.release()
        self.session = QueueWorkflowSession.start(self.store, {'commands': []}, self.profile, run_id='next')
        self.addCleanup(self.session.release)
        self.events = []
        self.stage()
        self.assertEqual(self.reads(lambda: self.store.verify_history(self.store.pending())), (1, self.events))


if __name__ == '__main__':
    unittest.main()
