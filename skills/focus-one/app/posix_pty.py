"""Minimal pseudo terminal wrapper for macOS and Linux, standard library only.

Runs a command on its own pseudo terminal so its screen can be streamed to the browser terminal (xterm.js)
in the memo pad page, which also works inside Obsidian (Web viewer or Custom Frames), instead of a separate
Terminal.app window.
"""
import fcntl
import os
import select
import signal
import struct
import subprocess
import termios
import threading

KILL_GRACE_SEC = 3


def _set_size(fd, cols, rows):
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", max(2, rows), max(2, cols), 0, 0))


class PosixPty:
    """A process attached to its own pseudo terminal. read()/write() carry UTF-8 VT text.
    The process leads a new session with the pty as stdin; for Ctrl+C to reach what it runs, it makes the pty
    its controlling terminal itself (TIOCSCTTY on fd 0, see run_session in focus_one.py)."""

    def __init__(self, args, cwd=None, cols=120, rows=30):
        master, slave = os.openpty()
        try:
            _set_size(slave, cols, rows)
            env = dict(os.environ, TERM="xterm-256color", COLORTERM="truecolor")
            self._proc = subprocess.Popen(args, cwd=cwd, env=env, stdin=slave, stdout=slave, stderr=slave,
                                          start_new_session=True, close_fds=True)
        except OSError:
            os.close(master)
            raise
        finally:
            os.close(slave)  # the child keeps its own copy; read() then ends once the child side is gone
        self._fd = master
        self._closed = False
        self._lock = threading.Lock()  # write/resize against close_output
        self.pid = self._proc.pid

    def read(self, n=65536):
        """Blocking read of screen output. b"" once the process side has closed or close() was called."""
        while True:
            if self._fd is None:
                return b""
            try:
                ready, _, _ = select.select([self._fd], [], [], 0.5)
            except (OSError, ValueError):
                return b""
            if not ready:
                if self._closed:  # the process ended but something it started still holds the terminal
                    return b""
                continue
            try:
                return os.read(self._fd, n)  # b"" or EIO (macOS/Linux) once every child side is closed
            except OSError:
                return b""

    def write(self, data):
        with self._lock:
            if self._fd is not None and not self._closed:
                os.write(self._fd, data)

    def resize(self, cols, rows):
        with self._lock:
            if self._fd is not None and not self._closed:
                _set_size(self._fd, cols, rows)  # the kernel sends SIGWINCH to the program

    def wait(self):
        """Block until the process exits; returns its exit code."""
        return self._proc.wait()

    def kill(self):
        """End the process and everything it started (claude runs as its child, in the same session)."""
        try:
            os.killpg(self.pid, signal.SIGTERM)
        except OSError:
            return

        def force():
            if self._proc.poll() is None:
                try:
                    os.killpg(self.pid, signal.SIGKILL)
                except OSError:
                    pass
        threading.Timer(KILL_GRACE_SEC, force).start()

    def close(self):
        """Called once the process has exited: read() returns what is left, then b""."""
        self._closed = True

    def close_output(self):
        """Release the terminal once read() has returned b""."""
        with self._lock:
            fd, self._fd = self._fd, None  # never close an fd number twice; it may be reused by then
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
