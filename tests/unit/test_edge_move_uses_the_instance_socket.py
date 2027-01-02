"""Every step of the move behind the HAProxy edge, and of undoing it, reaches
the Docker daemon whose socket is registered for the instance, and the next
host starts with the default one again.

Runs the real _edge_move_host.yml and the steps it includes, under the
environment of canasta.yml. The container commands, the plan, the image checks
and the Compose role are stubs that log the DOCKER_HOST they get.
"""

import os
import shutil
import subprocess
import sys

import pytest
import yaml

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

COMMAND = """#!/bin/bash
echo "$(basename "$0") $1 $(basename "$PWD") ${DOCKER_HOST-none}" >> "$LOG"
[ "$1" = ps ] && echo caddy
if [ "$(basename "$PWD") $*" = "$FAIL" ] && [ ! -e "$LOG.failed" ]; then touch "$LOG.failed"; exit 1; fi
"""

MODULE = """#!/usr/bin/python
import os
from ansible.module_utils.basic import AnsibleModule
module = AnsibleModule(argument_spec={k: {} for k in (
    "state", "instance_id", "instance_path", "compose_command", "inspect_command")})
with open(os.environ["LOG"], "a") as f:
    f.write("import x %s %s\\n" % (module.params["instance_id"],
                                  os.environ.get("DOCKER_HOST", "none")))
module.exit_json(changed=False, imported=[])
"""


def _write(path, tasks):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(tasks))


def _log(step, name="instance_id"):
    return {"ansible.builtin.shell": {
        "cmd": "echo %s x {{ %s }} ${DOCKER_HOST-none} >> $LOG" % (step, name)}}


@pytest.fixture
def move(tmp_path):
    root, log = tmp_path / "canasta", tmp_path / "log"
    shutil.copytree(os.path.join(REPO_ROOT, "playbooks"), root / "playbooks")
    for name in ("compose", "inspect"):
        (tmp_path / name).write_text(COMMAND)
        (tmp_path / name).chmod(0o755)
    (tmp_path / "library").mkdir()
    (tmp_path / "library" / "canasta_edge.py").write_text(MODULE)
    _write(root / "playbooks" / "_check_host.yml",
           [{"ansible.builtin.set_fact": {"_host_answers": True}}])
    _write(root / "playbooks" / "_edge_plan_host.yml", [
        _log("plan", "_edge_host_name"),
        {"ansible.builtin.set_fact": {"_edge_plan": {
            "refuse": None, "held": [], "rootless": [], "rated": [],
            "convert": "{{ _edge_host_instances | map(attribute='key') | list }}"}}}])
    upgrade = root / "roles" / "upgrade" / "tasks"
    _write(upgrade / "check_image_space.yml", [_log("space")])
    _write(upgrade / "download_images.yml", [
        _log("download"), {"ansible.builtin.set_fact": {"_upgrade_images_ready": True}}])
    compose = root / "roles" / "compose" / "tasks"
    for name in ("write_stack_files", "sync_compose_profiles", "update_config", "edge_sync"):
        _write(compose / (name + ".yml"), [_log(name)])
    shutil.copy(os.path.join(REPO_ROOT, "roles", "compose", "tasks",
                             "list_running_services.yml"), compose)
    with open(os.path.join(REPO_ROOT, "canasta.yml")) as f:
        environment = yaml.safe_load(f)[0]["environment"]

    def run(hosts, fail=""):
        log.write_text("")
        entries = {}
        for host, instances in hosts.items():
            entries[host] = []
            for name, socket in instances.items():
                (tmp_path / name / "config").mkdir(parents=True)
                value = {"path": str(tmp_path / name),
                         "composeCommand": str(tmp_path / "compose"),
                         "inspectCommand": str(tmp_path / "inspect")}
                if socket:
                    value["dockerHost"] = socket
                entries[host].append({"key": name, "value": value})
        play = tmp_path / "play.yml"
        _write(play, [{
            "hosts": "localhost", "connection": "local", "gather_facts": False,
            "environment": {"DOCKER_HOST": environment["DOCKER_HOST"]},
            "vars": {"ansible_python_interpreter": sys.executable,
                     "canasta_root": str(root), "_upgrade_busy": {},
                     "_upgrade_default_compose_command": "false",
                     "_upgrade_default_inspect_command": "false"},
            "tasks": [
                {"ansible.builtin.include_tasks": str(
                    root / "playbooks" / "_edge_move_host.yml"),
                 "vars": {"_edge_host_name": host, "_edge_host_instances": items}}
                for host, items in entries.items()] + [_log("after", "'move'")]}])
        env = {k: v for k, v in os.environ.items()
               if k != "DOCKER_HOST" and not k.startswith("ANSIBLE_")}
        env.update(ANSIBLE_NOCOLOR="1", LOG=str(log), FAIL=fail,
                   ANSIBLE_ROLES_PATH=str(root / "roles"),
                   ANSIBLE_LIBRARY=str(tmp_path / "library"),
                   ANSIBLE_FILTER_PLUGINS=os.path.join(REPO_ROOT, "filter_plugins"),
                   ANSIBLE_HOME=str(tmp_path / "ansible"))
        proc = subprocess.run(
            [os.path.join(os.path.dirname(sys.executable), "ansible-playbook"),
             "-i", "localhost,", str(play)], capture_output=True, text=True, env=env)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        return [line.split() for line in log.read_text().splitlines()], proc.stdout

    return run


def _sockets(log, name):
    return {socket for _, _, where, socket in log if where == name}


def _joins(log):
    return [(where, socket) for step, _, where, socket in log if step == "edge_sync"]


def test_each_step_uses_the_instances_own_socket(move):
    log, out = move({"first": {"one": "sock-one", "two": None}, "second": {"three": None}})
    assert "failed; " not in out
    steps = {(step, action) for step, action, where, _ in log if where == "one"}
    assert {("inspect", "ps"), ("compose", "stop"), ("compose", "-f"),
            ("download", "x"), ("import", "x")} <= steps
    assert _joins(log) == [("one", "sock-one"), ("two", "none"), ("three", "none")]
    assert _sockets(log, "one") == {"sock-one"}
    for name in ("two", "three", "second", "move"):
        assert _sockets(log, name) == {"none"}, name


def test_undoing_the_move_uses_it_too(move):
    log, out = move(
        {"first": {"one": "sock-one", "two": None}, "second": {"three": "sock-three"},
         "third": {}},
        fail="two -f docker-compose.yml up -d --no-deps --force-recreate caddy")
    assert _joins(log) == [("one", "sock-one"), ("two", "none"),
                           ("one", "sock-one"), ("two", "none"),
                           ("three", "sock-three")]
    assert _sockets(log, "one") == {"sock-one"}
    for name in ("two", "second", "third"):
        assert _sockets(log, name) == {"none"}, name
