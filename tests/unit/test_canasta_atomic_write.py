"""A failed .env write must leave the previous file whole."""

import errno
import os
import stat
import subprocess

import pytest

import canasta_atomic_write
import canasta_env
from mock_ansible import run_module_with_params


def _no_space(*_args, **_kwargs):
    raise OSError(errno.ENOSPC, "No space left on device")


def _mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


class TestReadText:
    def test_a_missing_file_reads_as_none(self, tmp_path):
        assert canasta_atomic_write.read_text(str(tmp_path / "f")) is None

    def test_a_file_that_is_not_utf8_names_the_file(self, tmp_path):
        path = tmp_path / "f"
        path.write_bytes(b"ok\n\xe9\n")
        with pytest.raises(canasta_atomic_write.NotUtf8Error) as exc:
            canasta_atomic_write.read_text(str(path))
        assert exc.value.path == str(path)
        assert str(exc.value) == (
            "%s is not valid UTF-8 (byte 0xe9 at position 3). Save it as UTF-8." % path)


@pytest.mark.parametrize("write", [canasta_atomic_write.write_if_changed,
                                   canasta_atomic_write.replace_file])
def test_files_are_written_as_utf8_whatever_the_locale(tmp_path, monkeypatch, write):
    fdopen = os.fdopen

    def latin1_locale(fd, mode="r", *args, **kwargs):
        if "b" not in mode:
            kwargs.setdefault("encoding", "latin-1")
        return fdopen(fd, mode, *args, **kwargs)
    monkeypatch.setattr(canasta_atomic_write.os, "fdopen", latin1_locale)
    path = tmp_path / "f"
    write(str(path), "café\n")
    assert path.read_bytes() == "café\n".encode("utf-8")


class TestWriteIfChanged:
    def test_writes_new_content_with_the_mode(self, tmp_path):
        path = tmp_path / "f"
        assert canasta_atomic_write.write_if_changed(str(path), "a\n", 0o600)
        assert path.read_text() == "a\n"
        assert _mode(path) == 0o600

    def test_same_content_is_not_written(self, tmp_path):
        path = tmp_path / "f"
        path.write_text("a\n")
        os.chmod(path, 0o640)
        assert not canasta_atomic_write.write_if_changed(str(path), "a\n")
        assert _mode(path) == 0o640

    def test_makes_the_directory_only_when_asked(self, tmp_path):
        path = tmp_path / "d" / "f"
        with pytest.raises(OSError):
            canasta_atomic_write.write_if_changed(str(path), "a")
        assert canasta_atomic_write.write_if_changed(str(path), "a", make_dirs=True)
        assert path.read_text() == "a"


class TestReplaceFile:
    def test_replaces_content_and_keeps_mode(self, tmp_path):
        env = tmp_path / ".env"
        env.write_text("A=1\n")
        os.chmod(env, 0o600)
        canasta_atomic_write.replace_file(str(env), "B=2\n")
        assert env.read_text() == "B=2\n"
        assert _mode(env) == 0o600

    def test_new_file_gets_the_umask_mode(self, tmp_path):
        env = tmp_path / ".env"
        old = os.umask(0o022)
        try:
            canasta_atomic_write.replace_file(str(env), "A=1\n")
        finally:
            os.umask(old)
        assert env.read_text() == "A=1\n"
        assert _mode(env) == 0o644

    def test_failed_write_leaves_the_original(self, tmp_path, monkeypatch):
        env = tmp_path / ".env"
        env.write_text("MYSQL_PASSWORD=secret\n")
        monkeypatch.setattr(canasta_atomic_write.os, "fsync", _no_space)
        with pytest.raises(OSError):
            canasta_atomic_write.replace_file(str(env), "")
        assert env.read_text() == "MYSQL_PASSWORD=secret\n"
        assert sorted(p.name for p in tmp_path.iterdir()) == [".env"]


class TestModuleWrite:
    def test_set_reports_a_failed_write_and_keeps_the_file(
            self, sample_env_file, monkeypatch):
        with open(sample_env_file) as f:
            before = f.read()
        monkeypatch.setattr(canasta_env, "replace_file", _no_space)
        _, failed, msg = run_module_with_params(canasta_env, {
            "path": sample_env_file, "state": "set",
            "key": "NEW_KEY", "value": "v", "keys": None,
        })
        assert failed
        assert "No space left" in msg
        with open(sample_env_file) as f:
            assert f.read() == before


class TestRemoteScript:
    def _run(self, path, content, env=None):
        return subprocess.run(
            ["sh", "-c", canasta_atomic_write.REMOTE_REPLACE_SCRIPT, "sh",
             str(path)],
            input=content, text=True, capture_output=True, env=env,
        )

    def test_replaces_content_and_keeps_mode(self, tmp_path):
        env = tmp_path / "my dir" / ".env"
        env.parent.mkdir()
        env.write_text("A=1\n")
        os.chmod(env, 0o600)
        assert self._run(env, "B=2\n").returncode == 0
        assert env.read_text() == "B=2\n"
        assert _mode(env) == 0o600
        assert sorted(p.name for p in env.parent.iterdir()) == [".env"]

    def test_failed_write_leaves_the_original(self, tmp_path):
        env = tmp_path / ".env"
        env.write_text("MYSQL_PASSWORD=secret\n")
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        fake_cat = bin_dir / "cat"
        fake_cat.write_text("#!/bin/sh\necho 'No space left on device' >&2\nexit 1\n")
        fake_cat.chmod(0o755)
        path = "%s:%s" % (bin_dir, os.environ["PATH"])
        result = self._run(env, "", env=dict(os.environ, PATH=path))
        assert result.returncode != 0
        assert env.read_text() == "MYSQL_PASSWORD=secret\n"
        assert sorted(p.name for p in tmp_path.iterdir()) == [".env", "bin"]
