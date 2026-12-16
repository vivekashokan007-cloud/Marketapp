import unittest
from unittest.mock import Mock, patch
import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import bnf_research_host as host


class HostTests(unittest.TestCase):
    def test_only_worker_can_publish_and_it_reads_producer_archive(self):
        producer, worker=host.commands('/bundle','/state','https://example.invalid',True)
        self.assertNotIn('--publish',producer)
        self.assertIn('--joint-shortlist',producer)
        self.assertIn('--publish',worker)
        self.assertEqual(worker[worker.index('--inbox')+1],'/state/packets')
        self.assertNotIn('--publish',host.commands('/bundle','/state','https://example.invalid')[1])

    def test_child_failure_stops_peer_for_supervisor_restart(self):
        failed=Mock(); failed.poll.return_value=1
        live=Mock(); live.poll.return_value=None
        with patch.object(host.subprocess,'Popen',side_effect=[failed,live]),patch.object(host.signal,'signal'):
            with self.assertRaisesRegex(RuntimeError,'child exited'):
                host.supervise([['producer'],['worker']],{})
        live.terminate.assert_called_once()
        live.wait.assert_called_once()

    def test_second_spawn_failure_cleans_first_child(self):
        live=Mock();live.poll.return_value=None
        with patch.object(host.subprocess,'Popen',side_effect=[live,OSError('failed')]),patch.object(host.signal,'signal'):
            with self.assertRaises(OSError):host.supervise([['producer'],['worker']],{})
        live.terminate.assert_called_once()
