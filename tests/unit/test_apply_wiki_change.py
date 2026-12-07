"""apply_wiki_change.yml applies a wiki added to or removed from wikis.yaml
without stopping the instance: an `up -d` converge (which brings the edge
and MediaWiki's database account in line), a Caddy reload, and the per-wiki
setup of the running web container. add and remove use it in place of a
restart, so a farm's other wikis keep serving."""

import os

import yaml

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
APPLY = os.path.join(REPO_ROOT, "roles", "instance_lifecycle", "tasks",
                     "apply_wiki_change.yml")


def _load(path):
    with open(path) as f:
        return yaml.safe_load(f)


def _step(task):
    role = task.get("ansible.builtin.include_role") or {}
    return role.get("tasks_from") or os.path.basename(
        str(task.get("ansible.builtin.include_tasks", "")).strip())


def test_converges_then_reloads_then_sets_up_the_wikis():
    tasks = _load(APPLY)
    assert [_step(t) for t in tasks] == [
        "start.yml", "reload_caddy.yml", "warn_missing_wiki_databases.yml",
        "apply_wikis_to_web.yml", "edge_probe.yml"]
    assert tasks[0]["vars"] == {"start_converge": True}
    assert not any("when" in t for t in tasks)


def test_never_stops_the_instance():
    steps = [_step(t) for t in _load(APPLY)]
    assert "stop.yml" not in steps and "restart.yml" not in steps


def test_add_and_remove_apply_the_change_instead_of_restarting():
    for name in ("add.yml", "remove.yml"):
        tasks = _load(os.path.join(REPO_ROOT, "playbooks", name))
        steps = [_step(t) for t in tasks]
        assert "restart.yml" not in steps, name
        assert "apply_wiki_change.yml" in steps, name
        assert steps.index("update_config.yml") < steps.index(
            "apply_wiki_change.yml"), name
