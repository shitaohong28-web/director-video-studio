"""Stage views must stay bounded to text and preserve the live pending dispatch."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from studio_context import job_view, workflow_view, ref


class ContextBoundary(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def write(self, name, value):
        (self.root / name).write_text(json.dumps(value), encoding='utf-8')

    def test_job_view_never_reads_media_or_full_history(self):
        self.write('job_manifest.json', {'job_id': 'test', 'state': 'REVIEW_READY',
                   'next_action': {'kind': 'HUMAN_REVIEW', 'large_private_history': 'excluded'}})
        media = self.root / 'REVIEW_MASTER.mp4'
        media.write_bytes(b'must never be opened')
        original = Path.read_bytes
        def read(path):
            self.assertNotEqual(path.suffix.lower(), '.mp4')
            return original(path)
        with patch.object(Path, 'read_bytes', read):
            view = job_view(self.root)
        self.assertEqual(view['next_action'], {'kind': 'HUMAN_REVIEW'})
        with self.assertRaises(ValueError):
            ref(media)

    def test_pending_task_is_selected_by_existing_coordination_id(self):
        self.write('workflow.json', {'review_type': 'SOURCE_QUALITY_REVIEW', 'rounds': [{'round': 0}],
                   'coordination': {'pending': 'current', 'dispatches': {
                       'old': {'task': {'task_id': 'old'}},
                       'current': {'status': 'RUNNING', 'task': {'task_id': 'current', 'phase': 'source_check'}}}}})
        view = workflow_view(self.root)
        self.assertEqual(view['pending']['task_id'], 'current')
        self.assertEqual(view['dispatch_status'], 'RUNNING')
        self.assertEqual(view['model_recommendation']['model'], 'gpt-6-luna')

    def test_frozen_job_does_not_load_current_private_configuration(self):
        self.write('job_manifest.json',{'job_id':'frozen','state':'FINALIZED'})
        with patch('studio_context.profile_context',side_effect=AssertionError('Frozen job must not resolve current preferences')):
            view=job_view(self.root)
        self.assertTrue(view['profile']['current_user_profile_not_loaded'])


if __name__ == '__main__':
    unittest.main()
