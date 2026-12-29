"""Files that are written as UTF-8 are read as UTF-8 too, whatever the
locale, so changing one line leaves the others as they were."""

import builtins

import pytest

import canasta_edge_acme
import canasta_env
import canasta_schedules
from direct_commands import _helpers
from mock_ansible import run_module_with_params


@pytest.fixture(autouse=True)
def latin1_locale(monkeypatch):
    real_open = builtins.open

    def latin1_open(file, mode="r", buffering=-1, encoding=None, *args, **kwargs):
        if "b" not in mode and encoding is None:
            encoding = "latin-1"
        return real_open(file, mode, buffering, encoding, *args, **kwargs)
    monkeypatch.setattr(builtins, "open", latin1_open)


def test_the_env_module_keeps_other_values(tmp_path):
    path = tmp_path / ".env"
    path.write_bytes("NAME=café\nA=1\n".encode("utf-8"))
    _, failed, msg = run_module_with_params(canasta_env, {
        "path": str(path), "state": "set", "key": "A", "value": "2", "keys": None})
    assert not failed, msg
    assert path.read_bytes() == "NAME=café\nA=2\n".encode("utf-8")


def test_the_direct_commands_keep_other_values(tmp_path):
    path = tmp_path / ".env"
    path.write_bytes("NAME=café\n".encode("utf-8"))
    content = _helpers._read_env_content(str(tmp_path), "localhost")
    assert _helpers._write_env_content(str(tmp_path), "localhost", content + "A=1\n")
    assert path.read_bytes() == "NAME=café\nA=1\n".encode("utf-8")


def test_schedules_keep_their_commands(tmp_path):
    (tmp_path / "config").mkdir()
    path = tmp_path / "config" / "schedules.yml"
    path.write_text("a:\n  cron: 0 3 * * *\n  service: web\n  command: echo café\n",
                    encoding="utf-8")
    assert canasta_schedules._read_schedules(None, str(tmp_path))["a"]["command"] == "echo café"


def test_a_crontab_file_keeps_other_lines(tmp_path):
    path = tmp_path / "crontab"
    before = "5 5 * * * echo café\n".encode("utf-8")
    path.write_bytes(before)
    text, _ = canasta_schedules._read_crontab(None, str(path), True)
    canasta_schedules._write_crontab(None, str(path), text)
    assert path.read_bytes() == before


def test_an_acme_conf_file_keeps_other_lines(tmp_path):
    path = tmp_path / "account.conf"
    path.write_bytes("NAME='café'\n".encode("utf-8"))
    assert canasta_edge_acme._set_conf(str(path), "A", "1")
    assert path.read_bytes() == "NAME='café'\nA='1'\n".encode("utf-8")
