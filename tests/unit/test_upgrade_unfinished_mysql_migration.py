"""The MySQL 8 to MariaDB migration empties the data volume before it imports
the dump. If it ends in between, mysql8_dump.sql holds the only complete copy
of the databases, and the instance must not be started on what is left.

Runs the real migration file with a container runtime that is a shell script.
"""

import os
import subprocess
import sys

import pytest
import yaml

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(REPO_ROOT, "filter_plugins"))

from canasta_failures import canasta_failure_reason

MIGRATION = os.path.join(REPO_ROOT, "roles", "upgrade", "tasks", "migrations",
                         "mysql_to_mariadb.yml")

RUNTIME = """#!/bin/bash
echo "$*" >> "$MARKS/runtime"
case "$*" in
  *"test -f /data/mysql.ibd"*) [ "$MYSQL8" = 1 ] ;;
  "cp "*) touch "$INSTANCE/mysql8_dump.sql" ;;
  *"rm -rf /data"*) ls -A "$INSTANCE" > "$MARKS/files_at_clear" ;;
  *) true ;;
esac
"""


def _stub(path, *tasks):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(list(tasks)))


def _note(name):
    return {"name": "Stub " + name, "ansible.builtin.shell": {
        "cmd": "test -e '{{ instance_path }}/.upgrade-incomplete'"
               " && echo marked >> \"$MARKS/%s\""
               " || echo unmarked >> \"$MARKS/%s\"" % (name, name)}}


@pytest.fixture
def migrate(tmp_path):
    inst, marks, root = (tmp_path / n for n in ("inst", "marks", "root"))
    inst.mkdir()
    marks.mkdir()
    (inst / ".env").write_text("MYSQL_PASSWORD=x\n")
    runtime = tmp_path / "runtime"
    runtime.write_text(RUNTIME)
    runtime.chmod(0o755)
    compose = root / "roles" / "compose" / "tasks"
    _stub(compose / "stop.yml", _note("stopped"))
    _stub(compose / "start.yml", _note("started"))
    _stub(root / "roles" / "instance_lifecycle" / "tasks" / "stop.yml",
          _note("stopped_again"),
          {"name": "Stub failed stop", "ansible.builtin.fail": {"msg": "no stop"},
           "when": "lookup('env', 'FAIL_STOP') == '1'"})
    _stub(compose / "exec.yml", {
        "name": "Stub import", "ansible.builtin.fail": {"msg": "no import"},
        "when": "lookup('env', 'FAIL_IMPORT') == '1'"
                " and '/tmp/dump.sql' in exec_command and 'rm -f' not in exec_command"},
        {"name": "Stub cleanup", "ansible.builtin.fail": {"msg": "no cleanup"},
         "when": "lookup('env', 'FAIL_CLEANUP') == '1' and 'rm -f' in exec_command"})
    for name in ("write_stack_files.yml", "copy_into_container.yml"):
        _stub(compose / name, {"ansible.builtin.meta": "noop"})
    _stub(root / "roles" / "mediawiki" / "tasks" / "wait_for_db.yml",
          {"ansible.builtin.meta": "noop"})

    def run(*, mysql8=False, running=False, unfinished=False, dump=False,
            cleared=False, fail_import=False,
            fail_cleanup=False, fail_stop=False):
        if unfinished:
            (inst / ".upgrade-incomplete").touch()
        if cleared:
            (inst / ".mysql-migration-incomplete").touch()
        if dump:
            (inst / "mysql8_dump.sql").touch()
        play = tmp_path / "play.yml"
        play.write_text(yaml.safe_dump([{
            "hosts": "localhost", "connection": "local", "gather_facts": False,
            "vars": {
                "ansible_python_interpreter": sys.executable,
                "canasta_root": str(root), "instance_path": str(inst),
                "instance_id": "docs", "inspect_command": str(runtime),
                "_container_running": running,
                "_upgrade_incomplete": unfinished,
                "_was_running": running or unfinished,
                "_mig": {"env": {}, "env_present": {"COMPOSE_PROFILES": False}},
            },
            "tasks": [{"ansible.builtin.include_tasks": MIGRATION}]}]))
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("ANSIBLE_")}
        env.update(ANSIBLE_NOCOLOR="1", ANSIBLE_LOCALHOST_WARNING="0",
                   ANSIBLE_COLLECTIONS_PATH=str(tmp_path / "collections"),
                   ANSIBLE_ROLES_PATH=str(root / "roles"),
                   ANSIBLE_FILTER_PLUGINS=os.path.join(REPO_ROOT, "filter_plugins"),
                   ANSIBLE_LIBRARY=os.path.join(
                       REPO_ROOT, "roles", "common", "library"),
                   ANSIBLE_MODULE_UTILS=os.path.join(
                       REPO_ROOT, "roles", "common", "module_utils"),
                   ANSIBLE_LOCAL_TEMP=str(tmp_path / "ansible-tmp"),
                   MARKS=str(marks), INSTANCE=str(inst),
                   MYSQL8="1" if mysql8 else "0",
                   FAIL_IMPORT="1" if fail_import else "0",
                   FAIL_CLEANUP="1" if fail_cleanup else "0",
                   FAIL_STOP="1" if fail_stop else "0")
        proc = subprocess.run(
            [os.path.join(os.path.dirname(sys.executable), "ansible-playbook"),
             "-i", "localhost,", str(play)],
            capture_output=True, text=True, env=env, cwd=tmp_path)
        return proc.returncode, proc.stdout + proc.stderr

    run.inst, run.marks = inst, marks
    return run


@pytest.mark.parametrize("state", [
    {"unfinished": True},
    {"running": True},
    {"running": True, "mysql8": True},
    {},
], ids=["left down", "started since", "MySQL 8 on the emptied volume", "stopped"])
def test_an_unfinished_migration_is_reported_with_its_dump(migrate, state):
    rc, out = migrate(dump=True, cleared=True, **state)
    assert rc == 2, out
    assert "the move from MySQL 8 did not finish" in out
    assert str(migrate.inst / "mysql8_dump.sql") in out
    assert not (migrate.marks / "started").exists()
    assert (migrate.inst / "mysql8_dump.sql").exists()
    assert not (migrate.marks / "runtime").exists()


def test_the_summary_keeps_the_path_of_the_dump():
    def fails(tasks):
        for task in tasks:
            if "ansible.builtin.fail" in task:
                yield task["ansible.builtin.fail"]["msg"]
            for key in ("block", "rescue"):
                yield from fails(task.get(key, []))

    with open(MIGRATION) as f:
        messages = list(fails(yaml.safe_load(f)))
    assert len(messages) == 2
    for msg in messages:
        reason = canasta_failure_reason({"msg": msg})
        assert "dump" in reason and "{{" in reason, reason


@pytest.mark.parametrize("state", [{"running": True}, {"unfinished": True}, {}])
def test_a_dump_left_from_long_ago_holds_nothing_back(migrate, state):
    rc, out = migrate(dump=True, **state)
    assert rc == 0, out


def test_a_migration_that_ended_before_the_clearing_runs_again(migrate):
    rc, out = migrate(dump=True, unfinished=True, mysql8=True)
    assert rc == 0, out
    assert (migrate.marks / "started").exists()
    assert not (migrate.inst / "mysql8_dump.sql").exists()
    assert not (migrate.inst / ".upgrade-incomplete").exists()


def test_a_running_instance_is_marked_before_it_is_stopped(migrate):
    rc, out = migrate(mysql8=True, running=True)
    assert rc == 0, out
    assert (migrate.marks / "stopped").read_text().split() == ["marked"]
    assert ".mysql-migration-incomplete" in (
        migrate.marks / "files_at_clear").read_text().split()
    assert not (migrate.inst / ".upgrade-incomplete").exists()
    assert not (migrate.inst / ".mysql-migration-incomplete").exists()


@pytest.mark.parametrize("running", [True, False])
def test_a_failed_import_is_still_reported_by_the_next_upgrade(migrate, running):
    rc, out = migrate(mysql8=True, running=running, fail_import=True)
    assert rc == 2, out
    assert (migrate.inst / ".upgrade-incomplete").exists() is running
    assert (migrate.inst / "mysql8_dump.sql").exists()
    rc, out = migrate(running=True)
    assert rc == 2, out
    assert "the move from MySQL 8 did not finish" in out


def test_a_failed_cleanup_does_not_ask_for_another_import(migrate):
    rc, out = migrate(mysql8=True, running=True, fail_cleanup=True)
    assert rc == 0, out
    assert "for manual import" not in out
    assert not (migrate.inst / "mysql8_dump.sql").exists()


def test_a_stopped_instance_is_not_marked(migrate):
    rc, out = migrate(mysql8=True)
    assert rc == 0, out
    assert (migrate.marks / "stopped").read_text().split() == ["unmarked"]


def test_a_stopped_instance_is_stopped_again_after_the_import(migrate):
    rc, out = migrate(mysql8=True)
    assert rc == 0, out
    assert (migrate.marks / "started").exists()
    assert (migrate.marks / "stopped_again").exists()
    assert not (migrate.inst / "mysql8_dump.sql").exists()
    assert out.index("migrated to MariaDB successfully") < out.index("Stub stopped_again")


@pytest.mark.parametrize("state", [{"running": True}, {"unfinished": True}])
def test_an_instance_that_was_up_is_not_stopped_again(migrate, state):
    rc, out = migrate(mysql8=True, **state)
    assert rc == 0, out
    assert not (migrate.marks / "stopped_again").exists()


def test_a_failed_second_stop_is_no_failed_migration(migrate):
    rc, out = migrate(mysql8=True, fail_stop=True)
    assert rc == 2, out
    assert "no stop" in out
    assert "for manual import" not in out
