"""`canasta config set` and `config unset` apply the change to the running
instance without stopping it, and record it in a gitops instance's host vars.

Applying converges the containers, recreating only the services whose
settings changed, and then delivers what the converge cannot see (the
Caddyfile, wikis.yaml, the Varnish cache), as `canasta reconcile` does.
"""

import os

import yaml

from _config_play import _set, _unset

REPO_ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
TASKS = os.path.join(REPO_ROOT, "roles", "{}", "tasks", "{}")


def test_set_applies_without_restarting_and_updates_the_host_vars(tmp_path):
    out, lines, _ = _set(tmp_path)
    assert "RESTART" not in lines
    assert lines.index("UPDATE_GITOPS_VARS") < lines.index("APPLY") \
        < lines.index("EDGE_LEARN")
    assert "Applying changes to the instance..." in out
    assert "staged in its gitops repo" not in out


def test_unset_applies_without_restarting(tmp_path):
    out, lines, _ = _unset(tmp_path)
    assert "RESTART" not in lines
    assert lines.index("APPLY") < lines.index("EDGE_LEARN")
    assert "Applying changes to the instance..." in out


def test_no_restart_applies_nothing(tmp_path):
    for run in (_set, _unset):
        sub = tmp_path / run.__name__
        sub.mkdir()
        _, lines, _ = run(sub, no_restart=True)
        for step in ("RESTART", "APPLY", "EDGE_LEARN"):
            assert step not in lines, (run.__name__, step)


def _load(path):
    with open(path) as f:
        return yaml.safe_load(f)


def test_reconcile_and_config_share_the_apply_step():
    assert "apply_config.yml" in str(
        _load(TASKS.format("instance_lifecycle", "reconcile.yml")))
    froms = [t.get("ansible.builtin.include_role", {}).get("tasks_from")
             for t in _load(TASKS.format("instance_lifecycle", "apply_config.yml"))]
    assert [f for f in froms if f] == [
        "reload_caddy.yml", "start.yml", "reload_caddy.yml",
        "restart_db_for_mycnf.yml", "apply_wikis_to_web.yml", "varnish_ban.yml"]


def test_caddy_skips_varnish_before_it_is_removed():
    tasks = _load(TASKS.format("instance_lifecycle", "apply_config.yml"))
    early = next(t for t in tasks
                 if t.get("name") == "Send requests past a Varnish that is being turned off")
    assert early["ansible.builtin.include_role"]["tasks_from"] == "reload_caddy.yml"
    assert any("!= 'true'" in c for c in early["when"])
    assert any("'varnish' in" in c for c in early["when"])


def test_the_apply_is_not_in_a_block():
    # A block's condition reaches the tasks its includes run, so a nested
    # config set passing no_restart would have its own steps skipped.
    for name in ("set.yml", "unset.yml"):
        for task in _load(TASKS.format("config", name)):
            assert "apply_config.yml" not in str(task.get("block", "")), name
