"""A failed integration test prints the composer output the image saved.

The commands report only the first line of composer-update.failed, and
cleanup deletes the instance that holds the rest.
"""

import importlib.util
import os
import subprocess
import sys

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
RUN_TESTS = os.path.join(REPO_ROOT, "tests", "integration", "run_tests.py")


@pytest.fixture
def run_tests(monkeypatch, tmp_path):
    spec = importlib.util.spec_from_file_location("int_run_tests", RUN_TESTS)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "container_runtime", lambda: "docker")
    monkeypatch.setattr(module.tempfile, "tempdir", str(tmp_path))

    real_run = subprocess.run

    def run_without_sudo(cmd, **kwargs):
        if cmd[0] == "sudo":
            cmd = [arg for arg in cmd[1:] if arg != "-n"]
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(module.subprocess, "run", run_without_sudo)
    return module


def _run(module, monkeypatch, test_fn):
    monkeypatch.setattr(module, "ALL_TESTS", {"probe": test_fn})
    monkeypatch.setattr("sys.argv", ["run_tests.py"])
    with pytest.raises(SystemExit) as exc:
        module.main()
    return exc.value.code


def _record_failure(inst):
    directory = os.path.join(inst.instance_path(), "config", "persistent")
    os.makedirs(directory)
    with open(os.path.join(directory, "composer-update.failed"), "w") as f:
        f.write("Composer update failed at T (exit 100).\ncurl error 28\n")


@pytest.mark.parametrize("error", [AssertionError, RuntimeError])
def test_printed_when_the_test_fails(run_tests, monkeypatch, capsys, error):
    def fails(inst):
        _record_failure(inst)
        raise error("not registered")

    assert _run(run_tests, monkeypatch, fails) != 0
    assert "    curl error 28\n" in capsys.readouterr().out


def test_not_printed_when_the_test_passes(run_tests, monkeypatch, capsys):
    assert _run(run_tests, monkeypatch, _record_failure) == 0
    assert "composer-update.failed" not in capsys.readouterr().out


def test_failure_without_a_record_prints_nothing(
        run_tests, monkeypatch, capsys):
    def fails(inst):
        raise AssertionError("unrelated")

    assert _run(run_tests, monkeypatch, fails) != 0
    assert "composer-update.failed" not in capsys.readouterr().out
