"""ARAC-01 regression: logging must work on a read-only filesystem (Vercel).

On Vercel Functions the application directory (/var/task) is read-only; the
previous setup_logging crashed every worker invocation with PermissionError
while opening bot_execution.log. The fix: stdout is always a handler, the file
handler is best-effort.
"""
import builtins
import contextlib
import errno
import io
import logging
import os
import shutil
import sys
import tempfile
import unittest.mock as mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from helpers import run_tests  # noqa: E402
from utils.helpers import setup_logging  # noqa: E402

@contextlib.contextmanager
def fresh_logging():
    """Isolates setup_logging's effect on the root logger.

    Without this, a StreamHandler bound to a closed redirect buffer survives
    the test and logging tries to flush it at interpreter shutdown, which can
    kill the process with "I/O operation on closed file" / "lost sys.stderr"
    (observed on Windows + Python 3.13)."""
    root = logging.getLogger()
    saved = list(root.handlers)
    try:
        yield
    finally:
        added = [handler for handler in root.handlers if handler not in saved]
        for handler in added:
            if isinstance(handler, logging.FileHandler):
                try:
                    handler.close()
                except Exception:  # noqa: BLE001
                    pass
        root.handlers = [handler for handler in root.handlers if handler in saved]


def test_setup_logging_survives_readonly_cwd():
    """stdout keeps working when the filesystem denies log-file writes.

    The failure is simulated deterministically at open() instead of
    os.chmod(dir, 0o555): on Windows, chmod only maps to the DOS read-only
    flag, which for DIRECTORIES is ignored by the OS — files can still be
    created inside it (python docs: "you can only set the file's read-only
    flag"; see docs/ARAC01_BACKEND_STABILIZATION.md section 10). The chmod
    simulation was therefore Linux-only and produced a false failure on
    Windows by actually creating the file. PermissionError and
    OSError(EROFS) are exercised so both deny modes stay covered."""
    real_open = builtins.open
    scenarios = [
        ("PermissionError", lambda path: PermissionError(13, "Permission denied", str(path))),
        ("EROFS", lambda path: OSError(errno.EROFS, "Read-only file system", str(path))),
    ]
    old_cwd = os.getcwd()
    tmp = Path(tempfile.mkdtemp(prefix="aracbot_ro_"))
    try:
        for name, raise_in_deny in scenarios:
            with fresh_logging():
                os.chdir(tmp)
                buf = io.StringIO()

                def deny_log_writes(path, *args, **kwargs):
                    if str(path).endswith("bot_execution.log"):
                        raise raise_in_deny(path)
                    return real_open(path, *args, **kwargs)

                with mock.patch("builtins.open", side_effect=deny_log_writes), \
                     contextlib.redirect_stdout(buf):  # setup_logging binds to the live sys.stdout
                    setup_logging(logging.INFO)
                    logging.getLogger("arac01").info(f"readonly smoke message ({name})")
                assert f"readonly smoke message ({name})" in buf.getvalue(), \
                    f"stdout must keep logging when open() raises {name}"
                root = logging.getLogger()
                assert not [h for h in root.handlers if isinstance(h, logging.FileHandler)], \
                    f"no FileHandler may be installed when open() raises {name}"
                assert not (tmp / "bot_execution.log").exists(), \
                    f"no log file may be created when open() raises {name}"
    finally:
        os.chdir(old_cwd)
        shutil.rmtree(tmp, ignore_errors=True)


def test_setup_logging_uses_file_on_writable_cwd():
    tmp = Path(tempfile.mkdtemp(prefix="aracbot_rw_"))
    old_cwd = os.getcwd()
    try:
        with fresh_logging():
            os.chdir(tmp)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                setup_logging(logging.INFO)
                logging.getLogger("arac01").info("writable smoke message")
            log_file = tmp / "bot_execution.log"
            assert log_file.exists(), "local runs keep the file handler"
            assert "writable smoke message" in log_file.read_text(encoding="utf-8")
            assert "writable smoke message" in buf.getvalue(), "stdout handler always present"
    finally:
        os.chdir(old_cwd)
        shutil.rmtree(tmp, ignore_errors=True)


def test_log_file_env_override():
    tmp = Path(tempfile.mkdtemp(prefix="aracbot_env_"))
    old_cwd = os.getcwd()
    old_env = os.environ.get("LOG_FILE")
    try:
        with fresh_logging():
            os.chdir(tmp)
            os.environ["LOG_FILE"] = str(tmp / "custom.log")
            setup_logging(logging.INFO)
            logging.getLogger("arac01").info("env override message")
            assert (tmp / "custom.log").exists()
            assert not (tmp / "bot_execution.log").exists()
    finally:
        os.chdir(old_cwd)
        if old_env is None:
            os.environ.pop("LOG_FILE", None)
        else:
            os.environ["LOG_FILE"] = old_env
        shutil.rmtree(tmp, ignore_errors=True)


def test_setup_logging_force_resets_handlers():
    tmp = Path(tempfile.mkdtemp(prefix="aracbot_force_"))
    old_cwd = os.getcwd()
    try:
        with fresh_logging():
            os.chdir(tmp)
            setup_logging(logging.INFO)
            root = logging.getLogger()
            file_handlers = [h for h in root.handlers if isinstance(h, logging.FileHandler)]
            stream_handlers = [h for h in root.handlers if isinstance(h, logging.StreamHandler)
                               and not isinstance(h, logging.FileHandler)]
            assert len(file_handlers) == 1
            assert len(stream_handlers) == 1
    finally:
        os.chdir(old_cwd)
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(run_tests(globals()))
