"""reconcile's tasks with the shared apply step it includes laid out inline."""

import os

import yaml

TASKS = os.path.join(os.path.dirname(__file__), "..", "..", "roles",
                     "instance_lifecycle", "tasks")
RECONCILE = os.path.join(TASKS, "reconcile.yml")
APPLY_CONFIG = os.path.join(TASKS, "apply_config.yml")


def _load(path):
    with open(path) as f:
        return yaml.safe_load(f)


def reconcile_tasks():
    out = []
    for task in _load(RECONCILE):
        if task.get("ansible.builtin.include_tasks") == "apply_config.yml":
            out.extend(_load(APPLY_CONFIG))
        else:
            out.append(task)
    return out
