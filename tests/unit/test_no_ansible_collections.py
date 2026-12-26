"""The CLI runs on ansible-core alone.

A collection would have to be downloaded from Ansible Galaxy when the image
is built, when the CLI is installed and when it updates itself, so an outage
there would stop all three.
"""

import os
import re
import subprocess
import sys

import yaml

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
REQUIREMENTS = os.path.join(REPO_ROOT, "requirements.yml")

_QUALIFIED_KEY = re.compile(
    r"^\s*(?:- )?([a-z_][a-z0-9_]*\.[a-z_][a-z0-9_]*)\.[a-z0-9_]+\s*:", re.M)


def _task_files():
    yield os.path.join(REPO_ROOT, "canasta.yml")
    for top in ("playbooks", "roles"):
        for folder, _, names in os.walk(os.path.join(REPO_ROOT, top)):
            for name in names:
                if name.endswith((".yml", ".yaml")):
                    yield os.path.join(folder, name)


def test_requirements_name_no_collections():
    with open(REQUIREMENTS) as f:
        assert yaml.safe_load(f) == {"collections": []}


def test_released_clis_can_install_from_it_without_galaxy(tmp_path):
    """The self-update of a released CLI runs this command and stops the
    upgrade when it fails."""
    galaxy = os.path.join(os.path.dirname(sys.executable), "ansible-galaxy")
    env = dict(os.environ, ANSIBLE_HOME=str(tmp_path),
               ANSIBLE_COLLECTIONS_PATH=str(tmp_path / "collections"),
               ANSIBLE_GALAXY_SERVER="http://127.0.0.1:9/")
    result = subprocess.run(
        [galaxy, "collection", "install", "--upgrade", "-r", REQUIREMENTS],
        env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr


def test_tasks_use_only_builtin_modules():
    used = {}
    for path in _task_files():
        with open(path) as f:
            for namespace in _QUALIFIED_KEY.findall(f.read()):
                used.setdefault(namespace, os.path.relpath(path, REPO_ROOT))
    assert "ansible.builtin" in used
    used.pop("ansible.builtin")
    assert used == {}
