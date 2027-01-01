"""The upgrade summary names the instances that were left stopped, and does
not count them as upgraded.

Runs the real upgrade.yml and _upgrade_instance.yml, with a stub for the work
on each instance.
"""

import os

import pytest
import yaml
from test_upgrade_continues_past_any_failure import FAIL, upgrade  # noqa: F401

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

INSTRUCTION = "Run 'canasta upgrade' again after 'canasta start'"


def _stopped(*ids, pending=()):
    return {"name": "Leave stopped", "ansible.builtin.set_fact": {
        "_upgrade_left_stopped": "{{ _inst.key in %r }}" % list(ids),
        "_upgrade_db_move_pending": list(pending)}}


@pytest.fixture
def run(upgrade):  # noqa: F811
    def go(*steps, **extra):
        return upgrade(steps=steps, **extra)
    return go


def test_stopped_instances_are_named_and_not_counted(run):
    rc, out = run(_stopped("first", "third"))
    assert "Upgraded 1 instance(s)." in out, out
    assert ("Left stopped: first, third. %s to finish upgrading them."
            % INSTRUCTION) in out
    assert "Database account move pending" not in out
    assert rc == 0, out


def test_the_instruction_is_given_once(run):
    _, out = run(_stopped("first", "third", pending=["third"]))
    assert "Database account move pending: third." in out, out
    assert out.count(INSTRUCTION) == 1


def test_nothing_is_said_when_none_is_stopped(run):
    rc, out = run(_stopped())
    assert "Upgraded 3 instance(s)." in out, out
    assert "Left stopped" not in out
    assert rc == 0


def test_a_stopped_instance_that_fails_is_only_a_failure(run):
    rc, out = run(_stopped("second", "third", pending=["second"]),
                  dict(FAIL, when="_inst.key == 'second'"))
    assert "Upgraded 1 instance(s)." in out, out
    assert "Left stopped: third." in out
    assert "Database account move pending" not in out
    assert "1 instance(s) failed to upgrade" in out
    assert rc == 2


def test_a_stopped_instance_with_a_recorded_failure_is_only_a_failure(run):
    rc, out = run(_stopped("second"), {
        "name": "Record", "ansible.builtin.set_fact": {
            "_upgrade_failures": ["'second': building web failed"]},
        "when": "_inst.key == 'second'"})
    assert "Upgraded 2 instance(s)." in out, out
    assert "Left stopped" not in out
    assert rc == 2


def _tasks(*path):
    with open(os.path.join(REPO_ROOT, *path)) as f:
        return yaml.safe_load(f)


def test_the_role_says_whether_the_instance_was_left_stopped():
    role = _tasks("roles", "upgrade", "tasks", "main.yml")
    assert role[-1]["ansible.builtin.set_fact"] == {
        "_upgrade_left_stopped": "{{ not (_was_running | bool) }}"}


def test_an_instance_the_role_skips_does_not_inherit_the_one_before():
    facts = next(t for t in _tasks("playbooks", "_upgrade_single.yml")
                 if t["name"] == "Set instance facts")
    assert facts["ansible.builtin.set_fact"]["_upgrade_left_stopped"] is False
