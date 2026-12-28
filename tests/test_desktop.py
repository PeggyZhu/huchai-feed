import os
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from huchai import desktop
from huchai.errors import SourceError


class DesktopTests(unittest.TestCase):
    @patch.dict(os.environ, {"HUCHAI_DISPLAYS": ""})
    @patch.object(desktop, "own_processes", return_value=[["/usr/bin/Xvfb", ":3"], ["Xvfb", ":1"]])
    def test_unreachable_display_uses_verified_xvfb(self, processes):
        with patch.object(desktop, "reachable", side_effect=lambda d: d == ":3"):
            self.assertEqual(desktop.select_display(":2"), ":3")
        with patch.object(desktop, "reachable", return_value=False):
            with self.assertRaises(SourceError):
                desktop.select_display(":2")

    @patch.dict(os.environ, {"HUCHAI_DISPLAYS": ":3,:1"})
    def test_keep_working_display(self):
        with patch.object(desktop, "reachable", return_value=True):
            self.assertEqual(desktop.select_display(":2"), ":2")

    def test_lock_requires_local_dead_pid_and_unused_profile(self):
        with TemporaryDirectory() as tmp:
            profile = Path(tmp)
            lock = profile / "SingletonLock"
            lock.symlink_to(f"other-{socket.gethostname()}-123")
            self.assertFalse(desktop.clear_dead_lock(profile))
            lock.unlink()
            lock.symlink_to(f"{socket.gethostname()}-{os.getpid()}")
            self.assertFalse(desktop.clear_dead_lock(profile))
            with patch.object(os, "kill", side_effect=ProcessLookupError):
                with patch.object(desktop, "own_processes", return_value=[["chrome", f"--user-data-dir={tmp}"]]):
                    self.assertFalse(desktop.clear_dead_lock(profile))
                with patch.object(desktop, "own_processes", return_value=[]):
                    self.assertTrue(desktop.clear_dead_lock(profile))
                    self.assertFalse(lock.is_symlink())
