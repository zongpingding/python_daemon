#!/usr/bin/env python3
"""End-to-end test suite for pyclient + ztex_py_daemon.py."""
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest

DIR = Path(__file__).resolve().parent
CLIENT = DIR / 'pyclient'
DAEMON = DIR / 'ztex_py_daemon.py'


class PyDaemonTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix='pydaemon-test-')
        cls.tmp_path = Path(cls.tmp.name)
        cls.sock = cls.tmp_path / 'test.sock'
        cls.pidfile = cls.tmp_path / 'daemon.pid'
        cls.proc = subprocess.Popen(
            [
                sys.executable, str(DAEMON),
                '--socket', str(cls.sock),
                '--preload', 'math,json',
                '--pidfile', str(cls.pidfile),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        res = cls.run_client('--ping', '--connect-timeout', '3')
        assert res.returncode == 0, res.stderr

    @classmethod
    def tearDownClass(cls):
        cls.proc.terminate()
        try:
            cls.proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            cls.proc.kill()
            cls.proc.wait()
        if cls.proc.stdout:
            cls.proc.stdout.close()
        if cls.proc.stderr:
            cls.proc.stderr.close()
        cls.tmp.cleanup()

    @classmethod
    def run_client(cls, *args, cwd=None, sock=None):
        cmd = [str(CLIENT), '--connect', str(sock or cls.sock), *args]
        return subprocess.run(
            cmd, cwd=cwd or cls.tmp_path,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )

    def test_ping_reports_python_and_preload(self):
        res = self.run_client('--ping')
        self.assertEqual(res.returncode, 0)
        self.assertIn('python=', res.stdout)
        self.assertIn('preload=math,json', res.stdout)
        self.assertTrue(self.pidfile.is_file())

    def test_inline_expression_and_args(self):
        res = self.run_client(
            'import sys, math; print(int(math.sqrt(16)), sys.argv[1:])',
            '--', 'alpha', 'beta',
        )
        self.assertEqual(res.returncode, 0)
        self.assertEqual(res.stdout.strip(), "4 ['alpha', 'beta']")

    def test_file_execution_cwd_and_argv(self):
        workdir = self.tmp_path / 'work'
        workdir.mkdir(exist_ok=True)
        script = workdir / 'probe.py'
        script.write_text(
            'import os, sys\n'
            'print(os.getcwd())\n'
            'print(sys.argv[1:])\n'
            'print(os.environ.get("ZTEX_PY_DAEMON"))\n',
            encoding='utf-8',
        )
        res = self.run_client(
            '--file', str(script), '--cwd', str(workdir), '--', 'x', 'y',
        )
        self.assertEqual(res.returncode, 0)
        lines = res.stdout.strip().splitlines()
        self.assertEqual(Path(lines[0]).resolve(), workdir.resolve())
        self.assertEqual(lines[1], "['x', 'y']")
        self.assertEqual(lines[2], '1')

    def test_cow_state_isolation_between_requests(self):
        mutate = (
            'import os, sys, math\n'
            'os.chdir("/tmp")\n'
            'os.environ["LEAK_VAR"] = "dirty"\n'
            'sys.path.insert(0, "/nonexistent_leak")\n'
            'math.LEAK_ATTR = 999\n'
            'print("mutated")\n'
        )
        r1 = self.run_client(mutate)
        self.assertEqual(r1.returncode, 0)

        verify = (
            'import os, sys, math\n'
            'assert os.environ.get("LEAK_VAR") is None\n'
            'assert "/nonexistent_leak" not in sys.path\n'
            'assert not hasattr(math, "LEAK_ATTR")\n'
            'print("clean")\n'
        )
        r2 = self.run_client(verify)
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertEqual(r2.stdout.strip(), 'clean')

    def test_syntax_and_runtime_errors_return_2(self):
        r_syn = self.run_client('def broken(:')
        self.assertEqual(r_syn.returncode, 2)
        self.assertIn('SyntaxError', r_syn.stderr)

        r_run = self.run_client('1 / 0')
        self.assertEqual(r_run.returncode, 2)
        self.assertIn('ZeroDivisionError', r_run.stderr)

    def test_hard_timeout_kills_worker_and_recovers(self):
        t0 = time.monotonic()
        r_to = self.run_client('--timeout', '0.5', 'import time; time.sleep(10)')
        elapsed = time.monotonic() - t0
        self.assertEqual(r_to.returncode, 124)
        self.assertLess(elapsed, 2.0)

        r_ok = self.run_client('print(2 + 2)')
        self.assertEqual(r_ok.returncode, 0)
        self.assertEqual(r_ok.stdout.strip(), '4')

    def test_sigint_aborts_worker_with_130(self):
        proc = subprocess.Popen(
            [
                str(CLIENT), '--connect', str(self.sock),
                'import time; print("ready", flush=True); time.sleep(10)',
            ],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        line = proc.stdout.readline()
        self.assertEqual(line.strip(), 'ready')
        proc.send_signal(signal.SIGINT)
        rc = proc.wait(timeout=3)
        self.assertEqual(rc, 130)
        proc.stdout.close()
        proc.stderr.close()

        r_ok = self.run_client('print("alive")')
        self.assertEqual(r_ok.returncode, 0)
        self.assertEqual(r_ok.stdout.strip(), 'alive')

    def test_connect_error_returns_1(self):
        missing = self.tmp_path / 'no-such.sock'
        res = self.run_client(
            '--connect-timeout', '0.1', 'print(1)', sock=missing,
        )
        self.assertEqual(res.returncode, 1)
        self.assertIn('connect(', res.stderr)

    def test_large_utf8_streaming(self):
        res = self.run_client('print("中文" * 20000)')
        self.assertEqual(res.returncode, 0)
        self.assertEqual(len(res.stdout.strip()), 40000)

    def test_init_file_runs_before_serving(self):
        init_sock = self.tmp_path / 'init.sock'
        init_script = self.tmp_path / 'warmup.py'
        init_script.write_text(
            'import os\nos.environ["ZTEX_WARMUP_MARK"] = "warmed"\n',
            encoding='utf-8',
        )
        proc = subprocess.Popen(
            [
                sys.executable, str(DAEMON),
                '--socket', str(init_sock),
                '--init-file', str(init_script),
            ],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            res = self.run_client(
                '--connect-timeout', '3',
                'import os; print(os.environ.get("ZTEX_WARMUP_MARK"))',
                sock=init_sock,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(res.stdout.strip(), 'warmed')
        finally:
            proc.terminate()
            proc.wait(timeout=3)
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()


if __name__ == '__main__':
    unittest.main()
