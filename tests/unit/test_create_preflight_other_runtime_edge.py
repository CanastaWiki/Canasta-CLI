"""The create preflight's check for an edge in the other container runtime.

Under Podman, DOCKER_HOST is Podman's socket, so a plain `docker ps`
reaches Podman's Docker-compatible API and finds Podman's own edge: a
second Podman instance on a host was refused as if the edge ran on
Docker. Docker is asked on its own daemons' sockets instead.
"""

import os
import re
import shutil
import socket
import subprocess
import tempfile

import jinja2
import pytest
import yaml

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
PREFLIGHT = os.path.join(
    REPO_ROOT, "roles", "orchestrator", "tasks", "create_preflight.yml")

# Answers like Podman's API when it is reached through DOCKER_HOST, and
# like a Docker daemon with an edge only on the socket FAKE_EDGE_SOCKET.
FAKE_DOCKER = """#!/bin/sh
host=""
while [ $# -gt 0 ]; do
  case "$1" in -H) host="$2"; shift 2 ;; *) shift ;; esac
done
if [ -z "$host" ]; then
  case "$DOCKER_HOST" in *podman*) echo podman-edge ;; esac
elif [ "$host" = "unix://$FAKE_EDGE_SOCKET" ]; then
  echo docker-edge
fi
"""


def _find(tasks, name):
    for task in tasks:
        if task.get("name") == name:
            return task
        found = _find(task.get("block") or [], name)
        if found:
            return found
    return None


def _command(compose_command):
    with open(PREFLIGHT) as f:
        task = _find(yaml.safe_load(f),
                     "Look for an edge in the other container runtime")
    env = jinja2.Environment()
    env.tests["search"] = lambda value, pattern: re.search(pattern, value) is not None
    context = {"compose_command": compose_command}
    for name, value in (task.get("vars") or {}).items():
        context[name] = env.from_string(value).render(context).strip()
    return env.from_string(task["ansible.builtin.shell"]["cmd"]).render(context)


@pytest.fixture
def runtime_dir():
    # Short, so a Unix socket path in it fits the platform's limit.
    path = tempfile.mkdtemp(dir="/tmp")
    yield path
    shutil.rmtree(path)


def _run(tmp_path, runtime_dir, edge_socket=""):
    docker = tmp_path / "docker"
    docker.write_text(FAKE_DOCKER)
    docker.chmod(0o755)
    env = dict(os.environ,
               PATH="%s:/usr/bin:/bin" % tmp_path,
               XDG_RUNTIME_DIR=runtime_dir,
               DOCKER_HOST="unix://%s/podman/podman.sock" % runtime_dir,
               FAKE_EDGE_SOCKET=edge_socket)
    return subprocess.run(["sh", "-c", _command("podman-compose")], env=env,
                          capture_output=True, text=True, check=True).stdout.strip()


def test_podmans_own_edge_is_not_taken_for_a_docker_edge(tmp_path, runtime_dir):
    assert _run(tmp_path, runtime_dir) == ""


def test_an_edge_on_rootless_docker_is_found(tmp_path, runtime_dir):
    path = os.path.join(runtime_dir, "docker.sock")
    sock = socket.socket(socket.AF_UNIX)
    try:
        sock.bind(path)
        assert _run(tmp_path, runtime_dir, edge_socket=path) == "docker-edge"
    finally:
        sock.close()


def test_under_docker_it_asks_podman():
    command = _command("docker compose")
    assert "podman ps -a -q --filter 'name=^canasta-edge$'" in command
    assert "docker" not in command
