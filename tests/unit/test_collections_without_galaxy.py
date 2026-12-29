"""The Ansible collections come from GitHub, not from Ansible Galaxy.

They are fetched when the image is built, when the CLI is installed and when
it updates itself, so an outage at Galaxy would stop all three.
"""

import os
import re

import yaml

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))

_QUALIFIED_KEY = re.compile(
    r"^\s*(?:- )?([a-z_][a-z0-9_]*\.[a-z_][a-z0-9_]*)\.[a-z0-9_]+\s*:", re.M)


def _read(*parts):
    with open(os.path.join(REPO_ROOT, *parts)) as f:
        return f.read()


def _collections():
    return yaml.safe_load(_read("requirements.yml"))["collections"]


def _task_files():
    yield "canasta.yml"
    for top in ("playbooks", "roles"):
        for folder, _, names in os.walk(os.path.join(REPO_ROOT, top)):
            for name in names:
                if name.endswith((".yml", ".yaml")):
                    yield os.path.relpath(os.path.join(folder, name), REPO_ROOT)


def test_every_collection_is_an_exact_version_from_github():
    for entry in _collections():
        assert entry["type"] == "git", entry
        assert entry["source"].startswith("https://github.com/"), entry
        assert re.fullmatch(r"\d+(\.\d+)+", entry["version"]), entry


def test_the_tasks_use_only_the_collections_that_are_installed():
    used = {}
    for path in _task_files():
        for namespace in _QUALIFIED_KEY.findall(_read(path)):
            used.setdefault(namespace, path)
    used.pop("ansible.builtin")
    assert set(used) == {entry["name"] for entry in _collections()}, used


def test_nothing_installs_a_collection_by_another_route():
    for path in ("Dockerfile", ".github/workflows/integration-tests.yml"):
        content = _read(path)
        installs = re.findall(r"ansible-galaxy collection install (.*)", content)
        assert installs, path
        assert all(i.startswith("-r requirements.yml") for i in installs), path
        assert "galaxy.ansible.com" not in content, path
