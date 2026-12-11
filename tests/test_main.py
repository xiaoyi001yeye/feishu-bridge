"""The process entry point must refuse a second owner of the state file.

Two bridge processes on one state database would both replay unfinished
messages and both create issues. The `flock` itself is covered in
``test_store.SingleInstanceLockTest``; here the real ``main`` returns the
documented exit code 3 without opening the database or starting the server.
"""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from bridge.__main__ import main
from bridge.store import SingleInstanceLock
from tests.support import BASE_ENV


class MainLockTest(unittest.TestCase):
    def test_a_second_instance_exits_with_three(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(BASE_ENV)
            env["DEDUPE_DB_PATH"] = str(Path(tmp) / "state.db")
            holder = SingleInstanceLock(env["DEDUPE_DB_PATH"])
            holder.acquire()
            try:
                with mock.patch.dict(os.environ, env, clear=True):
                    self.assertEqual(main([]), 3)
            finally:
                holder.release()

    def test_a_released_lock_lets_the_next_instance_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(BASE_ENV)
            env["DEDUPE_DB_PATH"] = str(Path(tmp) / "state.db")
            holder = SingleInstanceLock(env["DEDUPE_DB_PATH"])
            holder.acquire()
            holder.release()
            # The kernel dropped the flock: a fresh acquire must succeed.
            again = SingleInstanceLock(env["DEDUPE_DB_PATH"])
            again.acquire()
            again.release()


if __name__ == "__main__":
    unittest.main()
