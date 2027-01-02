"""delete finishes when the edge cannot be updated without the instance.

Runs destroy.yml's edge tasks against a stub canasta_edge module that
reports the error.
"""

import json
import os
import subprocess
import sys

import pytest
import yaml

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
TASKS = os.path.join(REPO_ROOT, "roles", "compose", "tasks")
ERROR = "Instance 'other': config/wikis.yaml is not valid YAML."

EDGE_STUB = """#!/usr/bin/python
import json
from ansible.module_utils.basic import AnsibleModule

module = AnsibleModule(argument_spec=dict(
    state=dict(default="sync"), instance_id=dict(), instance_path=dict(),
    member=dict(), inspect_command=dict(), compose_command=dict(),
    edge_dir=dict(), recreate=dict(), restart=dict(), retry=dict(),
    restart_socket=dict(), applied=dict(type="dict")))
with open(%(log)r, "a") as f:
    f.write(module.params["state"] + "\\n")
result = json.loads(%(result)r) if module.params["state"] == "sync" else {}
module.exit_json(**result)
"""


def _run(tmp_path, tasks, result):
    # Another program holds the edge's ports, which matters only to an edge
    # that is about to start.
    probe = tmp_path / "roles" / "compose" / "files" / "scripts" / "port_listeners.sh"
    probe.parent.mkdir(parents=True)
    probe.write_text("#!/bin/sh\necho 80 nginx\n")
    library = tmp_path / "library"
    library.mkdir()
    log = tmp_path / "states"
    (library / "canasta_edge.py").write_text(EDGE_STUB % {
        "log": str(log), "result": json.dumps(result)})
    play = tmp_path / "play.yml"
    play.write_text(yaml.safe_dump([{
        "hosts": "localhost", "connection": "local", "gather_facts": False,
        "vars": {"instance_id": "gone", "instance_path": str(tmp_path),
                 "inspect_command": "true", "compose_command": "true",
                 "canasta_root": str(tmp_path), "canasta_port_probe_image": "none",
                 "ansible_python_interpreter": sys.executable},
        "tasks": tasks}]))
    playbook = os.path.join(os.path.dirname(sys.executable), "ansible-playbook")
    proc = subprocess.run(
        [playbook, "-i", "localhost,", str(play)], cwd=tmp_path,
        capture_output=True, text=True,
        env=dict(os.environ, ANSIBLE_STDOUT_CALLBACK="default",
                 ANSIBLE_NOCOLOR="1", ANSIBLE_LOCALHOST_WARNING="0",
                 ANSIBLE_LIBRARY=str(library)))
    return proc, log.read_text().split()


def _edge_tasks():
    """destroy.yml from leaving the edge up to the content cleanup."""
    with open(os.path.join(TASKS, "destroy.yml")) as f:
        tasks = yaml.safe_load(f)
    names = [t["name"] for t in tasks]
    start = names.index("Take the instance out of the edge")
    tasks = tasks[start:names.index("Clean up container-owned files")]
    tasks[0]["ansible.builtin.include_tasks"] = os.path.join(TASKS, "edge_sync.yml")
    return tasks


def _edge(**facts):
    return dict({"edge_dir": "/nonexistent", "members": ["other"],
                 "acme_running": True}, **facts)


@pytest.mark.parametrize("running", [True, False])
def test_another_instances_error_is_a_warning(tmp_path, running):
    proc, states = _run(tmp_path, _edge_tasks(), _edge(error=ERROR, running=running))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert ("Warning: the HAProxy edge was not updated after removing 'gone'. "
            + ERROR + " Once this is corrected") in proc.stdout
    # There is no new configuration to start or reload it with.
    assert states == ["writable", "sync"]


def test_no_warning_without_an_error(tmp_path):
    proc, _ = _run(tmp_path, _edge_tasks(), _edge(running=True))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "Warning" not in proc.stdout


def test_taken_ports_still_stop_an_edge_that_has_to_start(tmp_path):
    proc, _ = _run(tmp_path, _edge_tasks(), _edge(running=False))
    assert proc.returncode != 0
    assert "80 nginx" in proc.stdout


@pytest.mark.parametrize("running", [True, False])
def test_callers_that_do_not_defer_still_fail(tmp_path, running):
    proc, _ = _run(tmp_path, [{
        "ansible.builtin.include_tasks": os.path.join(TASKS, "edge_sync.yml"),
        "vars": {"edge_member": "absent"}}], _edge(error=ERROR, running=running))
    assert proc.returncode != 0
    assert ERROR in proc.stdout


def _deferred(tmp_path, **facts):
    """edge_sync.yml as start.yml includes it."""
    return _run(tmp_path, [{
        "ansible.builtin.include_tasks": os.path.join(TASKS, "edge_sync.yml"),
        "vars": {"edge_defer_errors": True}}], _edge(error=ERROR, **facts))


def test_start_fails_when_there_is_no_edge_to_fall_back_on(tmp_path):
    proc, _ = _deferred(tmp_path, running=False)
    assert proc.returncode != 0
    assert ERROR in proc.stdout


def test_start_brings_back_a_dead_acme_container_despite_an_error(tmp_path):
    _, states = _deferred(tmp_path, running=True, acme_running=False)
    assert "start" in states
