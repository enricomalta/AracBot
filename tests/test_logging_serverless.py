"""ARAC-01 regression: logging must work on a read-only filesystem (Vercel).

On Vercel Functions the application directory (/var/task) is read-only; the
previous setup_logging crashed every worker invocation with PermissionError
while opening bot_execution.log. The fix: stdout is always a handler, the file
handler is best-effort.
"""
import contextlib
import io
import logging
import os
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from helpers import run_tests  # noqa: E402
from utils.helpers import setup_logging  # noqa: E402

_IS_ROOT = hasattr(os, "geteuid") and os.geteuid() == 0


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


def _make_readonly_dir():
    path = Path(tempfile.mkdtemp(prefix="aracbot_ro_"))
    os.chmod(path, 0o555)
    return path


def test_setup_logging_survives_readonly_cwd():
    if _IS_ROOT:
        print("SKIP (running as root ignores file permissions)")
        return
    ro = _make_readonly_dir()
    old_cwd = os.getcwd()
    try:
        with fresh_logging():
            os.chdir(ro)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):  # setup_logging binds to the live sys.stdout
                setup_logging(logging.INFO)
                logging.getLogger("arac01").info("readonly smoke message")
            assert "readonly smoke message" in buf.getvalue()
            assert not (ro / "bot_execution.log").exists()
    finally:
        os.chdir(old_cwd)
        os.chmod(ro, 0o755)
        shutil.rmtree(ro, ignore_errors=True)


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
