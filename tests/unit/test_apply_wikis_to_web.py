"""apply_wikis_to_web.yml brings a running web container's per-wiki setup in
line with config/wikis.yaml, which the image does only when the container
starts: Apache rules and storage directories, the sessions table of each wiki
whose database is on the server, and the edge's localized Special: names.
reconcile runs it so a wiki added to wikis.yaml is served without a restart.
"""

import os
import shutil
import subprocess
import sys

import yaml

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
COMMON = os.path.join(REPO_ROOT, "roles", "common")
APPLY = os.path.join(REPO_ROOT, "roles", "orchestrator", "tasks",
                     "apply_wikis_to_web.yml")
RECONCILE = os.path.join(REPO_ROOT, "roles", "instance_lifecycle", "tasks",
                         "reconcile.yml")


def _record(line):
    return {"ansible.builtin.shell": "printf '%%s\\n' %s >> \"$CALLS\"" % line,
            "changed_when": False}


def _run(tmp_path, running="web\ndb", installed=("main", "docs"), db_rc=0):
    """Run the task file with its includes replaced by stubs that record
    what they were given."""
    tasks = tmp_path / "root" / "roles" / "orchestrator" / "tasks"
    tasks.mkdir(parents=True)
    shutil.copy(APPLY, tasks / "apply_wikis_to_web.yml")
    (tasks / "list_running_services.yml").write_text(yaml.safe_dump([
        {"ansible.builtin.set_fact": {"_running_services": running}}]))
    (tasks / "exec.yml").write_text(yaml.safe_dump([
        _record("exec:{{ exec_service }}"),
        {"ansible.builtin.copy": {"content": "{{ exec_command }}",
                                  "dest": str(tmp_path / "exec_command")}},
    ]))
    (tasks / "edge_learn.yml").write_text(yaml.safe_dump([
        _record("edge_learn")]))
    sessions = tmp_path / "root" / "roles" / "mediawiki" / "tasks"
    sessions.mkdir(parents=True)
    (sessions / "create_sessions_table.yml").write_text(yaml.safe_dump([
        _record("sessions:{{ sessions_table_wikis | to_json | quote }}")]))

    calls = tmp_path / "calls"
    calls.touch()
    play = tmp_path / "play.yml"
    play.write_text(yaml.safe_dump([{
        "hosts": "localhost",
        "connection": "local",
        "gather_facts": False,
        "vars": {
            "canasta_root": str(tmp_path / "root"),
            "instance_path": str(tmp_path / "inst"),
            "instance_id": "inst",
            "ansible_python_interpreter": sys.executable,
            "_missing_db_wikis": {"wiki_ids": ["main", "docs", "new"]},
            "_missing_db_list": {
                "rc": db_rc,
                "stdout_lines": (["information_schema", "mysql"]
                                 + list(installed)) if db_rc == 0 else []},
        },
        "tasks": [{"ansible.builtin.include_tasks":
                   str(tasks / "apply_wikis_to_web.yml")}],
    }]))
    env = dict(os.environ, ANSIBLE_NOCOLOR="1", ANSIBLE_LOCALHOST_WARNING="0",
               ANSIBLE_LIBRARY=os.path.join(COMMON, "library"),
               ANSIBLE_MODULE_UTILS=os.path.join(COMMON, "module_utils"),
               CALLS=str(calls))
    playbook = os.path.join(os.path.dirname(sys.executable), "ansible-playbook")
    proc = subprocess.run([playbook, "-i", "localhost,", str(play)],
                          capture_output=True, text=True, env=env, cwd=tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    command = tmp_path / "exec_command"
    return (calls.read_text().splitlines(),
            command.read_text() if command.exists() else None)


def test_sets_up_the_running_web_container(tmp_path):
    calls, command = _run(tmp_path)
    assert calls == ["exec:web", 'sessions:["main", "docs"]', "edge_learn"]
    assert "/create-storage-dirs.sh" in command
    assert "/config-subdir-wikis.sh" in command
    assert command.index("/config-subdir-wikis.sh") < command.index(
        "apache2ctl graceful")


def test_wiki_without_a_database_gets_no_sessions_table(tmp_path):
    calls, _ = _run(tmp_path, installed=("docs",))
    assert 'sessions:["docs"]' in calls


def test_no_installed_wiki_skips_the_sessions_table(tmp_path):
    # create_sessions_table.yml reads an empty list as every wiki.
    calls, _ = _run(tmp_path, installed=())
    assert calls == ["exec:web", "edge_learn"]


def test_unreachable_database_server_skips_the_sessions_table(tmp_path):
    calls, _ = _run(tmp_path, db_rc=1)
    assert calls == ["exec:web", "edge_learn"]


def test_stopped_web_container_is_left_alone(tmp_path):
    calls, command = _run(tmp_path, running="db\ncaddy")
    assert calls == []
    assert command is None


def test_reconcile_applies_wikis_after_converging_and_before_the_ban():
    with open(RECONCILE) as f:
        tasks = yaml.safe_load(f)

    def position(suffix):
        for i, task in enumerate(tasks):
            role = task.get("ansible.builtin.include_role") or {}
            include = str(task.get("ansible.builtin.include_tasks", ""))
            if (role.get("tasks_from") == suffix
                    or include.strip().endswith("/" + suffix)):
                return i
        raise AssertionError("reconcile does not run %s" % suffix)

    apply = position("apply_wikis_to_web.yml")
    assert apply > position("start.yml")
    assert apply > position("restart_db_for_mycnf.yml")
    assert apply > position("warn_missing_wiki_databases.yml")
    assert apply < position("varnish_ban.yml")
    assert "when" not in tasks[apply]
