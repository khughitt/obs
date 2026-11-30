"""Catchable parent termination preserves cutover process and lock ownership."""
import ctypes
import fcntl
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest

from obs.pilots import _index_inputs


WORKER = '''import json,os,pathlib,signal,subprocess,sys,time
root = pathlib.Path(__file__).parent
job = json.loads(pathlib.Path(sys.argv[1]).read_text())
if (root / 'succeed').exists():
    state = pathlib.Path(job['state'])
    (state / 'index.sqlite').write_bytes(b'opaque completed database')
    (state / 'flushes.json').write_text('{}')
    pathlib.Path(job['receipt']).write_text(json.dumps({'status':0,'result':{'complete':True}}))
    raise SystemExit(0)
def stopped(signum, frame):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    (root / 'stopping').write_text(str(signum))
    deadline = time.monotonic() + 5
    while not (root / 'release').exists() and time.monotonic() < deadline:
        time.sleep(.01)
    raise SystemExit(128 + signum)
signal.signal(signal.SIGTERM, stopped)
signal.signal(signal.SIGINT, stopped)
children = []
try:
    for separate in (False, True):
        child = subprocess.Popen([sys.executable,'-B','-S','-c','import time; time.sleep(60)'],
            env={'PATH':os.defpath,'HOME':str(root),'XDG_CONFIG_HOME':str(root/'.config'),
                 'GIT_CONFIG_GLOBAL':'/dev/null','GIT_CONFIG_NOSYSTEM':'1'},
            stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
            start_new_session=separate)
        children.append(child)
        (root / ('descendant-' + str(int(separate)))).write_text(str(child.pid))
    (root / 'started').write_text(str(os.getpid()))
    time.sleep(60)
finally:
    for child in children:
        child.terminate()
        child.wait(timeout=5)
'''


class InterruptionTests(unittest.TestCase):
    def wait_for(self, predicate, label):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(.01)
        self.fail('timed out waiting for ' + label)

    def interrupted(self, mode, signum):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            (root / 'worker.py').write_text(WORKER)
            env = _index_inputs.environment(root)
            env['PYTHONPATH'] = str(Path(__file__).resolve().parents[2] / 'src')
            prefix = [sys.executable, '-B', '-S',
                       str(Path(__file__).resolve().parents[1] / 'support/cutover_interruption.py'),
                       str(root)]
            command = [*prefix, mode, str(signum)]
            # Adopt only our orphaned descendants on RED, so even the broken owner is reaped.
            libc = ctypes.CDLL(None, use_errno=True)
            previous = ctypes.c_int()
            self.assertEqual(libc.prctl(37, ctypes.byref(previous), 0, 0, 0), 0)
            self.assertEqual(libc.prctl(36, 1, 0, 0, 0), 0)
            parent = subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
            pids = []
            try:
                self.wait_for(lambda: (root / 'started').exists(), 'worker and descendants')
                pids = [int(path.read_text()) for path in root.glob('descendant-*')]
                self.wait_for(lambda: (root / 'spawned').exists() and len(
                    (root / 'spawned').read_text().splitlines()) ==
                    (2 if mode in ('blind', 'launch-hasher') else 1), 'owned child ids')
                pids += [int(value) for value in (root / 'spawned').read_text().splitlines()]
                if mode == 'pipeline-timeout':
                    self.wait_for(lambda: (root / 'stopping').exists(), 'timeout cleanup')
                if not mode.startswith('launch-'):
                    parent.send_signal(signum)
                self.wait_for(lambda: (root / 'stopping').exists() or parent.poll() is not None,
                              'termination handler')
                self.assertTrue((root / 'stopping').exists(), 'parent exited without stopping its worker')
                with self.assertRaises(subprocess.TimeoutExpired):
                    parent.wait(timeout=.1)
                with (root / 'output/run.lock').open() as handle:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                # A second catchable stop must not interrupt the first cleanup.
                parent.send_signal(signum)
                with self.assertRaises(subprocess.TimeoutExpired):
                    parent.wait(timeout=.1)
                (root / 'release').touch()
                stdout, stderr = parent.communicate(timeout=10)
                self.assertEqual(parent.returncode, 128 + signum, stderr)
                self.assertEqual(stdout, b'')
                for pid in pids:
                    with self.assertRaises(ProcessLookupError):
                        os.kill(pid, 0)
                masks = (root / 'child-masks').read_text().splitlines()
                self.assertEqual(len(masks), 2 if mode in ('blind', 'launch-hasher') else 1)
                for mask in masks:
                    self.assertEqual(int(mask, 16) & ((1 << (signal.SIGTERM - 1)) | (1 << (signal.SIGINT - 1))), 0,
                                     'launched child inherited blocked TERM/INT')
                self.assertFalse(list((root / 'output/receipts').rglob('*.json')))
                with (root / 'output/run.lock').open() as handle:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                (root / 'succeed').touch()
                done = subprocess.run([*prefix, 'pipeline'], env=env, stdin=subprocess.DEVNULL,
                                      capture_output=True, timeout=10)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertEqual(json.loads(done.stdout)['status'], 'incomplete')
                self.assertEqual(len(list((root / 'output/attempts/old/full').iterdir())), 2)
                self.assertEqual(len(list((root / 'output/receipts').rglob('*.json'))), 1)
            finally:
                (root / 'release').touch()
                # Signal only individually recorded test-owned processes, never a host group.
                if (root / 'spawned').exists():
                    pids += [int(value) for value in (root / 'spawned').read_text().splitlines()]
                pids += [int(path.read_text()) for path in root.glob('descendant-*')]
                for pid in set([parent.pid, *pids]):
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                parent.communicate(timeout=5)
                for pid in set(pids):
                    try:
                        os.waitpid(pid, 0)
                    except ChildProcessError:
                        pass
                self.assertEqual(libc.prctl(36, previous.value, 0, 0, 0), 0)

    def test_parent_term_reaps_pipeline_and_descendants_before_unlock_and_resume(self):
        self.interrupted('pipeline', signal.SIGTERM)

    def test_parent_term_reaps_blind_producer_hasher_and_descendants(self):
        self.interrupted('blind', signal.SIGTERM)

    def test_parent_term_during_timeout_cleanup_keeps_lock_until_children_exit(self):
        self.interrupted('pipeline-timeout', signal.SIGTERM)

    def test_parent_int_cannot_interrupt_cleanup_and_release_lock_early(self):
        for mode in ('pipeline', 'blind'):
            with self.subTest(mode=mode):
                self.interrupted(mode, signal.SIGINT)

    def test_stop_between_real_creation_and_registration_reaps_every_launch_position(self):
        for mode in ('launch-pipeline', 'launch-producer', 'launch-hasher'):
            for signum in (signal.SIGTERM, signal.SIGINT):
                with self.subTest(mode=mode, signum=signum):
                    self.interrupted(mode, signum)
