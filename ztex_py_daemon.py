#!/usr/bin/env python3
"""Low-latency Linux/Unix persistent Python daemon for ztex-pydaemon.

Uses a strictly single-threaded selectors event loop in the parent process
and os.fork() copy-on-write workers for per-request isolation and hard
SIGKILL timeout enforcement. Pure Python 3 standard library.
"""
import argparse
import errno
import importlib
import os
from pathlib import Path
import runpy
import selectors
import signal
import socket
import struct
import sys
import time
import traceback

PROTO_VERSION = 1
MAX_PAYLOAD = 16 * 1024 * 1024
HEADER_FMT = '!BI'
HEADER_SIZE = 5
PIPE_CHUNK = 65536


def default_socket_path() -> str:
    env_sock = os.environ.get('ZTEX_PY_SOCKET', '').strip()
    if env_sock:
        return env_sock
    xdg = os.environ.get('XDG_RUNTIME_DIR', '').strip()
    if xdg:
        return str(Path(xdg) / 'ztex-py.sock')
    return '/tmp/ztex-py.sock'


def pack_frame(ftype: int, payload: bytes = b'') -> bytes:
    return struct.pack(HEADER_FMT, ftype, len(payload)) + payload


def send_all_bytes(sock: socket.socket, data: bytes) -> bool:
    view = memoryview(data)
    sent = 0
    while sent < len(view):
        try:
            n = sock.send(view[sent:])
            if n <= 0:
                return False
            sent += n
        except BlockingIOError:
            time.sleep(0.0005)
        except OSError:
            return False
    return True


def parse_exec_payload(payload: bytes):
    if len(payload) < 6:
        return None
    version = payload[0]
    timeout_ms = struct.unpack('!I', payload[1:5])[0]
    mode = chr(payload[5])
    if version != PROTO_VERSION or mode not in ('F', 'E'):
        return None
    parts = payload[6:].split(b'\x00')
    if not parts or parts[-1] != b'':
        return None
    parts.pop()
    if len(parts) < 2:
        return None
    try:
        decoded = [p.decode('utf-8') for p in parts]
    except UnicodeDecodeError:
        return None
    return timeout_ms, mode, decoded[0], decoded[1], decoded[2:]


def _exec_in_worker(mode: str, cwd: str, source: str, args: list) -> None:
    os.chdir(cwd)
    if mode == 'F':
        script_path = os.path.abspath(source)
        sys.argv = [source, *args]
        script_dir = os.path.dirname(script_path)
        if not sys.path or sys.path[0] != script_dir:
            sys.path.insert(0, script_dir)
        runpy.run_path(script_path, run_name='__main__')
        return
    sys.argv = ['-c', *args]
    if not sys.path or sys.path[0] != '':
        sys.path.insert(0, '')
    code = compile(source, '<expr>', 'exec')
    exec(code, {'__name__': '__main__', '__file__': '<expr>'})


def run_worker_child(
    mode: str, cwd: str, source: str, args: list, out_w: int, err_w: int,
) -> None:
    try:
        os.setpgrp()
    except OSError:
        pass
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    os.dup2(out_w, 1)
    os.dup2(err_w, 2)
    devnull = os.open(os.devnull, os.O_RDONLY)
    os.dup2(devnull, 0)
    os.closerange(3, os.sysconf('SC_OPEN_MAX'))

    exit_code = 0
    try:
        _exec_in_worker(mode, cwd, source, args)
    except SystemExit as exc:
        code = exc.code
        if code is None:
            exit_code = 0
        elif isinstance(code, int):
            exit_code = code & 0xff
        else:
            sys.stderr.write(f'{code}\n')
            exit_code = 1
    except BaseException:
        traceback.print_exc(file=sys.stderr)
        exit_code = 2
    finally:
        try:
            sys.stdout.flush()
        except OSError:
            pass
        try:
            sys.stderr.flush()
        except OSError:
            pass
    os._exit(exit_code)


class Session:
    def __init__(self, sock: socket.socket):
        self.sock = sock
        self.rx = bytearray()
        self.pid = None
        self.out_r = None
        self.err_r = None
        self.deadline = None
        self.aborted = False
        self.timed_out = False
        self.closed = False

    def kill_worker(self) -> None:
        if self.pid is None:
            return
        try:
            os.killpg(self.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except OSError:
            try:
                os.kill(self.pid, signal.SIGKILL)
            except OSError:
                pass


class PyDaemon:
    def __init__(
        self, sock_path: str, preload: list,
        pidfile: str = '', init_files: list = None,
    ):
        self.sock_path = Path(sock_path)
        self.preload = preload
        self.init_files = list(init_files or [])
        self.pidfile = Path(pidfile) if pidfile else None
        self.sel = selectors.DefaultSelector()
        self.sessions = {}
        self.running = True
        self.server = None

    def preload_modules(self) -> None:
        os.environ.setdefault('MPLBACKEND', 'Agg')
        os.environ.setdefault('OPENBLAS_NUM_THREADS', '1')
        os.environ.setdefault('OMP_NUM_THREADS', '1')
        os.environ.setdefault('MKL_NUM_THREADS', '1')
        os.environ['ZTEX_PY_DAEMON'] = '1'
        for mod in self.preload:
            importlib.import_module(mod)
        for path in self.init_files:
            runpy.run_path(os.path.abspath(path), run_name='__ztex_init__')

    def bind_socket(self) -> None:
        self.sock_path.parent.mkdir(parents=True, exist_ok=True)
        if self.sock_path.exists():
            probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                probe.connect(str(self.sock_path))
                probe.close()
                raise RuntimeError(
                    f'another daemon is already listening on {self.sock_path}'
                )
            except OSError:
                probe.close()
                self.sock_path.unlink(missing_ok=True)
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(self.sock_path))
        os.chmod(self.sock_path, 0o600)
        srv.listen(64)
        srv.setblocking(False)
        self.server = srv
        self.sel.register(srv, selectors.EVENT_READ, ('accept', None))
        if self.pidfile:
            self.pidfile.parent.mkdir(parents=True, exist_ok=True)
            self.pidfile.write_text(f'{os.getpid()}\n', encoding='utf-8')

    def serve(self) -> None:
        def _stop(signum, _frame):
            self.running = False

        signal.signal(signal.SIGPIPE, signal.SIG_IGN)
        signal.signal(signal.SIGINT, _stop)
        signal.signal(signal.SIGTERM, _stop)
        try:
            while self.running:
                timeout = self._next_timeout()
                events = self.sel.select(timeout=timeout)
                for key, _mask in events:
                    kind, obj = key.data
                    if kind == 'accept':
                        self._accept_client()
                    elif kind == 'client':
                        self._on_client_readable(obj)
                    elif kind in ('stdout', 'stderr'):
                        self._on_pipe_readable(obj, kind)
                self._check_timeouts()
        finally:
            self._shutdown()

    def _next_timeout(self) -> float:
        now = time.monotonic()
        wait = 0.2
        for sess in self.sessions.values():
            if sess.deadline is not None and not sess.timed_out:
                rem = max(0.0, sess.deadline - now)
                if rem < wait:
                    wait = rem
        return wait

    def _accept_client(self) -> None:
        try:
            conn, _ = self.server.accept()
        except OSError:
            return
        conn.setblocking(False)
        sess = Session(conn)
        self.sessions[conn.fileno()] = sess
        self.sel.register(conn, selectors.EVENT_READ, ('client', sess))

    def _on_client_readable(self, sess: Session) -> None:
        try:
            chunk = sess.sock.recv(65536)
        except BlockingIOError:
            return
        except OSError:
            chunk = b''
        if not chunk:
            if sess.pid is not None:
                sess.aborted = True
                sess.kill_worker()
            else:
                self._close_session(sess)
            return
        sess.rx.extend(chunk)
        self._drain_frames(sess)

    def _drain_frames(self, sess: Session) -> None:
        while len(sess.rx) >= HEADER_SIZE:
            ftype, flen = struct.unpack(HEADER_FMT, sess.rx[:HEADER_SIZE])
            if flen > MAX_PAYLOAD:
                self._finish_immediate(sess, 1, b'bad-request')
                return
            if len(sess.rx) < HEADER_SIZE + flen:
                return
            payload = bytes(sess.rx[HEADER_SIZE:HEADER_SIZE + flen])
            del sess.rx[:HEADER_SIZE + flen]
            self._handle_frame(sess, chr(ftype), payload)
            if sess.closed:
                return

    def _handle_frame(self, sess: Session, ftype: str, payload: bytes) -> None:
        if ftype == 'P':
            mods = ','.join(self.preload) if self.preload else 'none'
            ver = sys.version.split()[0]
            info = f'python={ver} pid={os.getpid()} preload={mods}\n'
            send_all_bytes(sess.sock, pack_frame(ord('O'), info.encode('utf-8')))
            self._finish_immediate(sess, 0, b'ok')
            return
        if ftype == 'A':
            sess.aborted = True
            sess.kill_worker()
            return
        if ftype == 'R' and sess.pid is None:
            parsed = parse_exec_payload(payload)
            if parsed is None:
                self._finish_immediate(sess, 1, b'bad-request')
                return
            self._spawn_worker(sess, *parsed)
            return
        self._finish_immediate(sess, 1, b'bad-request')

    def _spawn_worker(
        self, sess: Session, timeout_ms: int, mode: str,
        cwd: str, source: str, args: list,
    ) -> None:
        out_r, out_w = os.pipe()
        err_r, err_w = os.pipe()
        sys.stdout.flush()
        sys.stderr.flush()
        pid = os.fork()
        if pid == 0:
            run_worker_child(mode, cwd, source, args, out_w, err_w)
        os.close(out_w)
        os.close(err_w)
        os.set_blocking(out_r, False)
        os.set_blocking(err_r, False)
        sess.pid = pid
        sess.out_r = out_r
        sess.err_r = err_r
        if timeout_ms > 0:
            sess.deadline = time.monotonic() + (timeout_ms / 1000.0)
        self.sel.register(out_r, selectors.EVENT_READ, ('stdout', sess))
        self.sel.register(err_r, selectors.EVENT_READ, ('stderr', sess))

    def _on_pipe_readable(self, sess: Session, kind: str) -> None:
        fd = sess.out_r if kind == 'stdout' else sess.err_r
        if fd is None:
            return
        try:
            data = os.read(fd, PIPE_CHUNK)
        except BlockingIOError:
            return
        except OSError:
            data = b''
        if data:
            ftype = ord('O') if kind == 'stdout' else ord('E')
            send_all_bytes(sess.sock, pack_frame(ftype, data))
            return
        self.sel.unregister(fd)
        os.close(fd)
        if kind == 'stdout':
            sess.out_r = None
        else:
            sess.err_r = None
        if sess.out_r is None and sess.err_r is None:
            self._finalize_worker(sess)

    def _finalize_worker(self, sess: Session) -> None:
        pid = sess.pid
        sess.pid = None
        status = 0
        if pid is not None:
            try:
                _, status = os.waitpid(pid, 0)
            except ChildProcessError:
                status = 0
        if sess.timed_out:
            code, stage = 124, b'timeout'
        elif sess.aborted:
            code, stage = 130, b'aborted'
        elif os.WIFEXITED(status):
            rc = os.WEXITSTATUS(status)
            code = rc
            stage = b'ok' if rc == 0 else b'runtime-error'
        else:
            code, stage = 2, b'runtime-error'
        self._finish_immediate(sess, code, stage)

    def _check_timeouts(self) -> None:
        now = time.monotonic()
        for sess in list(self.sessions.values()):
            if sess.deadline is not None and not sess.timed_out:
                if now >= sess.deadline:
                    sess.timed_out = True
                    sess.kill_worker()

    def _finish_immediate(
        self, sess: Session, code: int, stage: bytes,
    ) -> None:
        frame = pack_frame(ord('X'), bytes([code & 0xff]) + stage)
        send_all_bytes(sess.sock, frame)
        self._close_session(sess)

    def _close_session(self, sess: Session) -> None:
        if sess.closed:
            return
        sess.closed = True
        for fd in (sess.out_r, sess.err_r):
            if fd is not None:
                try:
                    self.sel.unregister(fd)
                except (KeyError, ValueError):
                    pass
                try:
                    os.close(fd)
                except OSError:
                    pass
        sess.out_r = None
        sess.err_r = None
        try:
            self.sel.unregister(sess.sock)
        except (KeyError, ValueError):
            pass
        self.sessions.pop(sess.sock.fileno(), None)
        try:
            sess.sock.close()
        except OSError:
            pass

    def _shutdown(self) -> None:
        for sess in list(self.sessions.values()):
            sess.kill_worker()
            if sess.pid is not None:
                try:
                    os.waitpid(sess.pid, 0)
                except ChildProcessError:
                    pass
                sess.pid = None
            self._close_session(sess)
        if self.server is not None:
            try:
                self.sel.unregister(self.server)
            except (KeyError, ValueError):
                pass
            self.server.close()
        self.sel.close()
        self.sock_path.unlink(missing_ok=True)
        if self.pidfile:
            self.pidfile.unlink(missing_ok=True)


def parse_cli() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description='Low-latency fork-based persistent Python daemon.'
    )
    parser.add_argument(
        '--socket', default=default_socket_path(),
        help='Unix domain socket path',
    )
    parser.add_argument(
        '--preload', default='',
        help='Comma-separated modules to preload before serving',
    )
    parser.add_argument(
        '--init-file', action='append', default=[],
        help='Optional Python warmup script to run before serving',
    )
    parser.add_argument(
        '--pidfile', default='',
        help='Optional PID file path',
    )
    return parser.parse_args()


def main() -> int:
    args = parse_cli()
    mods = [m.strip() for m in args.preload.split(',') if m.strip()]
    daemon = PyDaemon(args.socket, mods, args.pidfile, args.init_file)
    daemon.preload_modules()
    daemon.bind_socket()
    daemon.serve()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
