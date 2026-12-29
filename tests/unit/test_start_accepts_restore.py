"""`canasta start --force` accepts an instance that no restore can complete,
which would otherwise refuse backups for good."""

import fcntl
import os
import subprocess
import sys

import pytest
import yaml

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, REPO_ROOT)

from direct_commands import info

COMMON = os.path.join(REPO_ROOT, "roles", "common")
MARKER = ".canasta-restore-in-progress"
WORK_LOCK = ".work.lock"


def _instance(tmp_path, phase):
    if phase:
        (tmp_path / MARKER).write_text(
            "snapshot: abc12345\nwiki: (all wikis)\nphase: %s\n" % phase)
        (tmp_path / ".canasta-restore-dbpass").write_text("this-hosts\n")
        (tmp_path / ".canasta-restore-backup-schedule").write_text("")
    (tmp_path / ".env").write_text("MYSQL_PASSWORD=the-snapshots\n")


def _accept(tmp_path):
    play = tmp_path / "play.yml"
    play.write_text(yaml.safe_dump([{
        "hosts": "localhost", "connection": "local", "gather_facts": False,
        "vars": {
            "ansible_python_interpreter": sys.executable,
            "canasta_root": REPO_ROOT, "instance_id": "mysite",
            "instance_path": str(tmp_path), "canasta_work_lock": WORK_LOCK,
            "inspect_command": "true",  # Lists no containers.
        },
        "vars_files": [os.path.join(REPO_ROOT, "vars", "restore_marker.yml")],
        "tasks": [{"ansible.builtin.include_tasks": os.path.join(
            REPO_ROOT, "roles", "backup", "tasks", "_accept_restore.yml")}]}]))
    env = dict(os.environ, ANSIBLE_NOCOLOR="1", ANSIBLE_LOCALHOST_WARNING="0",
               ANSIBLE_STDOUT_CALLBACK="default",
               ANSIBLE_LIBRARY=os.path.join(COMMON, "library"),
               ANSIBLE_FILTER_PLUGINS=os.path.join(REPO_ROOT, "filter_plugins"),
               ANSIBLE_MODULE_UTILS=os.path.join(COMMON, "module_utils"))
    proc = subprocess.run(
        [os.path.join(os.path.dirname(sys.executable), "ansible-playbook"),
         "-i", "localhost,", str(play)],
        capture_output=True, text=True, env=env, cwd=tmp_path)
    return proc.returncode, " ".join(proc.stdout.split())


@pytest.mark.parametrize("phase", ["starting", "files", "databases"])
def test_it_accepts_what_a_plain_start_does_not_finish(tmp_path, phase):
    _instance(tmp_path, phase)
    rc, out = _accept(tmp_path)
    assert rc == 0, out
    assert "phase: accepted" in (tmp_path / MARKER).read_text()
    assert "MYSQL_PASSWORD=this-hosts" in (tmp_path / ".env").read_text()
    # A start that fails from here on leaves the parked schedule for the next.
    assert (tmp_path / ".canasta-restore-backup-schedule").exists()


@pytest.mark.parametrize("phase", ["restart", "start", "restart-failed", "backup-schedule"])
def test_it_leaves_what_a_plain_start_finishes(tmp_path, phase):
    _instance(tmp_path, phase)
    rc, out = _accept(tmp_path)
    assert rc == 0 and "phase: %s\n" % phase in (tmp_path / MARKER).read_text(), out


def test_an_instance_without_an_unfinished_restore_is_left_alone(tmp_path):
    _instance(tmp_path, None)
    rc, out = _accept(tmp_path)
    assert rc == 0 and not (tmp_path / MARKER).exists(), out
    assert "the-snapshots" in (tmp_path / ".env").read_text()


def test_it_refuses_while_the_restores_import_still_runs(tmp_path):
    _instance(tmp_path, "databases")
    with open(tmp_path / WORK_LOCK, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        rc, out = _accept(tmp_path)
    assert rc != 0 and "is still running" in out, out
    assert "phase: databases" in (tmp_path / MARKER).read_text()
    assert "the-snapshots" in (tmp_path / ".env").read_text()


def test_only_canasta_start_accepts():
    """`force` is an extra var, which `config set --force` sets as well."""
    with open(os.path.join(REPO_ROOT, "roles", "instance_lifecycle", "tasks",
                           "start.yml")) as f:
        tasks = yaml.safe_load(f)
    names = [t["name"] for t in tasks]
    accept = names.index("Accept the instance as an unfinished restore left it")
    assert "force" not in tasks[accept]["when"]
    assert accept < names.index("Read how far an unfinished restore got")
    with open(os.path.join(REPO_ROOT, "playbooks", "start.yml")) as f:
        play = yaml.safe_load(f)
    assert "force" in play[0]["vars"]["start_accepts_restore"]


@pytest.mark.parametrize("phase, way_out", [
    ("databases", "canasta start --force'"), ("accepted", "Run 'canasta start'")])
def test_status_names_the_way_out(capsys, phase, way_out):
    info._print_restore_marker("snapshot: abc12345\nphase: %s\n" % phase)
    assert way_out in capsys.readouterr().out
