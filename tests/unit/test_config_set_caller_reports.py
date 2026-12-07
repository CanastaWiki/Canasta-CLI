"""Bouncer enrollment's own config set doesn't repeat config set's report.

Enabling CrowdSec applies the change with a start, then enrollment stores the
bouncer key with a nested config set, which applies it again. Enrollment
announces that and its result itself, so the nested call must not also print
the generic "Applying changes…" and "Settings updated." lines.
"""

import os

import yaml

REPO_ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
SET = os.path.join(REPO_ROOT, "roles", "config", "tasks", "set.yml")
ENROLL = os.path.join(REPO_ROOT, "roles", "crowdsec", "tasks",
                      "bouncer_enroll.yml")


def _tasks(path):
    with open(path) as f:
        return {t.get("name"): t for t in yaml.safe_load(f) or []
                if isinstance(t, dict)}


def _when(task):
    w = task.get("when", [])
    return w if isinstance(w, list) else [w]


def test_config_set_reports_are_skippable_by_the_caller():
    tasks = _tasks(SET)
    for name in ("Report applying changes",
                 "Report settings applied"):
        assert any("config_set_caller_reports" in str(c)
                   for c in _when(tasks[name])), name


def test_applying_the_change_is_not_skipped():
    restart = _tasks(SET)["Apply changes to the running instance"]
    assert not any("config_set_caller_reports" in str(c)
                   for c in _when(restart))


def test_enrollment_passes_the_flag():
    store = _tasks(ENROLL)["Store the key, re-render the Caddyfile, and apply them"]
    assert store["vars"].get("config_set_caller_reports") is True
