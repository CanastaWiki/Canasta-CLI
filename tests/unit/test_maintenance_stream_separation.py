"""`canasta maintenance` output keeps stdout and stderr apart, so
`canasta maintenance script dumpBackup --full > dump.xml` captures only
the script's stdout."""

import sys

from direct_commands import _helpers

_CHILD = (
    "import sys; "
    "sys.stdout.write('OUT\\n'); sys.stdout.flush(); "
    "sys.stderr.write('ERR\\n'); sys.stderr.flush()"
)


def test_stream_in_container_keeps_stderr_off_stdout(monkeypatch, capfd):
    monkeypatch.setattr(_helpers, "_resolve_compose_cmd",
                        lambda inst: [sys.executable, "-c", _CHILD])
    monkeypatch.setattr(_helpers, "_compose_exec_args",
                        lambda service, user=None: [])
    rc = _helpers._stream_in_container(
        "mysite", {"host": "localhost", "path": ""}, "true")
    assert rc == 0
    captured = capfd.readouterr()
    assert captured.out == "OUT\n"
    assert captured.err == "ERR\n"


class _Recorder:
    """sys.stdout whose bytes the test can read while the stream runs."""

    def __init__(self):
        self.data = b""
        self.buffer = self

    def write(self, chunk):
        self.data += chunk if isinstance(chunk, bytes) else chunk.encode()

    def flush(self):
        pass


def test_a_progress_redraw_without_a_newline_is_relayed_at_once(
        monkeypatch, tmp_path):
    # Semantic MediaWiki redraws its progress counter in place with
    # ESC[0G and writes no newline until the step ends.
    import threading
    import time

    done = tmp_path / "done"
    child = (
        "import os, sys, time; "
        "sys.stdout.write('\\033[0G 42%%'); sys.stdout.flush(); "
        "[time.sleep(0.05) for _ in iter(lambda: os.path.exists(%r), True)]; "
        "sys.stdout.write('\\n')" % str(done))
    monkeypatch.setattr(_helpers, "_resolve_compose_cmd",
                        lambda inst: [sys.executable, "-c", child])
    monkeypatch.setattr(_helpers, "_compose_exec_args",
                        lambda service, user=None: [])
    out = _Recorder()
    monkeypatch.setattr(sys, "stdout", out)
    result = {}
    stream = threading.Thread(target=lambda: result.update(
        rc=_helpers._stream_in_container(
            "mysite", {"host": "localhost", "path": ""}, "true")))
    stream.start()
    try:
        deadline = time.time() + 10
        while b"42%" not in out.data and time.time() < deadline:
            time.sleep(0.05)
        assert out.data == b"\x1b[0G 42%"
    finally:
        done.touch()
        stream.join(10)
    assert result["rc"] == 0
    assert out.data == b"\x1b[0G 42%\n"
