"""Storing the Caddy bouncer's key brings Caddy alone up to date.

Only Caddy reads CROWDSEC_BOUNCER_API_KEY, so enrollment stores it with
config set's apply left off, then converges (which recreates Caddy, whose
environment changed) and reloads Caddy. The other services, and what
Varnish has cached, are left as they are.
"""

import os

import yaml

ENROLL = os.path.join(os.path.dirname(__file__), "..", "..", "roles",
                      "crowdsec", "tasks", "bouncer_enroll.yml")


def _tasks():
    with open(ENROLL) as f:
        return yaml.safe_load(f)


def _names():
    return [t.get("name") for t in _tasks()]


def _task(name):
    return next(t for t in _tasks() if t.get("name") == name)


def test_the_key_is_stored_without_applying_it():
    store = _task("Store the key and re-render the Caddyfile")
    assert store["ansible.builtin.include_role"]["tasks_from"] == "set.yml"
    assert store["vars"]["no_restart"] is True
    assert store["vars"]["config_restart_by_caller"] is True


def test_caddy_is_recreated_and_reloaded_after_the_key_is_stored():
    names = _names()
    converge = _task("Recreate Caddy with the key")
    assert converge["ansible.builtin.include_role"]["tasks_from"] == "start.yml"
    assert converge["vars"]["start_converge"] is True
    reload = _task("Load the re-rendered Caddyfile")
    assert reload["ansible.builtin.include_role"]["tasks_from"] == "reload_caddy.yml"
    assert (names.index("Store the key and re-render the Caddyfile")
            < names.index("Recreate Caddy with the key")
            < names.index("Load the re-rendered Caddyfile")
            < names.index("Report success"))


def test_nothing_else_is_applied():
    froms = [str((t.get("ansible.builtin.include_role") or {}).get("tasks_from"))
             for t in _tasks()]
    for step in ("apply_config.yml", "restart.yml", "varnish_ban.yml"):
        assert step not in froms


def test_the_steps_are_plain_tasks_gated_on_this_runs_decision():
    # Storing the key re-enters this file through the converge's
    # auto-enroll, so a block's condition would reach the re-entered run.
    for name in ("Store the key and re-render the Caddyfile",
                 "Recreate Caddy with the key", "Load the re-rendered Caddyfile"):
        task = _task(name)
        assert "block" not in task
        assert task["when"] == "_crowdsec_enroll_stack | last | bool"
