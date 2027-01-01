"""An upgrade locks each instance it covers, and skips one it cannot lock.

It covers several instances in one ansible-playbook run, so canasta.py takes
the locks before it and the playbook lets go of each instance when it is done
with it, by creating the file the lock's guard process looks for.
"""

import argparse
import fcntl
import json
import os
import subprocess
import sys
import time

import jinja2
import pytest
import yaml

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
sys.path.insert(0, REPO_ROOT)

import canasta
import canasta_instance_lock as host_lock


@pytest.fixture
def instances(tmp_path, monkeypatch):
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    paths = {}
    for iid in ("one", "two"):
        paths[iid] = tmp_path / iid
        paths[iid].mkdir()
    (cfg / "conf.json").write_text(json.dumps({"Instances": {
        iid: {"path": str(path), "host": "localhost"}
        for iid, path in paths.items()}}))
    monkeypatch.setenv("CANASTA_CONFIG_DIR", str(cfg))
    return cfg, paths


def _free(path):
    with open(path / host_lock.HOST_LOCK, "a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
    return True


def _wait_free(path, seconds=10):
    deadline = time.time() + seconds
    while time.time() < deadline:
        if _free(path):
            return True
        time.sleep(0.05)
    return False


def _lock():
    return canasta.lock_for_upgrade(argparse.Namespace())


def test_it_locks_the_free_instances_and_names_the_busy_one(instances):
    _, paths = instances
    backup = canasta.acquire_instance_lock(
        "backup_create", argparse.Namespace(id="one"))
    locks, busy = _lock()
    try:
        assert len(locks) == 1 and not _free(paths["two"])
        assert list(busy) == ["one"]
        assert "a backup of instance 'one' is in progress" in busy["one"]
    finally:
        for fd in locks + [backup]:
            os.close(fd)


def test_the_playbook_lets_go_of_one_instance_at_a_time(instances):
    cfg, paths = instances
    locks, busy = _lock()
    try:
        assert not busy
        (cfg / "locks" / "one.release").touch()
        assert _wait_free(paths["one"])
        assert not _free(paths["two"])
        # The next command is not let go of by what this upgrade left.
        fd = canasta.acquire_instance_lock(
            "restart", argparse.Namespace(id="one"))
        time.sleep(1.5)
        assert not _free(paths["one"])
        os.close(fd)
    finally:
        for fd in locks:
            os.close(fd)


def test_an_unreachable_host_does_not_stop_the_others(instances, monkeypatch):
    def hold(path, record, ssh=None):
        if path.endswith("one"):
            raise host_lock.LockError("no route")
        return real(path, record, ssh)
    real = host_lock.hold
    monkeypatch.setattr(host_lock, "hold", hold)
    locks, busy = _lock()
    for fd in locks:
        os.close(fd)
    assert len(locks) == 1
    assert "could not lock instance 'one'" in busy["one"]


def _tasks(name):
    with open(os.path.join(REPO_ROOT, "playbooks", name)) as f:
        return yaml.safe_load(f)


def _flat(tasks):
    for task in tasks:
        yield task
        for key in ("block", "rescue", "always"):
            yield from _flat(task.get(key, []))


def _named(name, start):
    return next(t for t in _flat(_tasks(name)) if t["name"].startswith(start))


def _env():
    env = jinja2.Environment()
    env.filters["difference"] = lambda a, b: [x for x in a if x not in b]
    env.filters["intersect"] = lambda a, b: [x for x in a if x in b]
    env.filters["bool"] = bool
    return env


def test_every_instance_is_let_go_of_at_the_end_of_its_upgrade():
    last = _tasks("_upgrade_instance.yml")[-1]
    assert last["ansible.builtin.file"]["path"].endswith(
        "/locks/{{ _inst.key }}.release")
    assert last["delegate_to"] == "canasta_controller"
    assert "when" not in last


def test_a_busy_instance_is_not_upgraded():
    loop = _named("upgrade.yml", "Upgrade instances")["loop"]
    assert "rejectattr('key', 'in', _upgrade_busy)" in loop
    tasks = [t["name"] for t in _flat(_tasks("upgrade.yml"))]
    assert tasks.index("Skip the instances that are busy or cannot be reached") < \
        tasks.index("Move each host's instances behind the edge")


@pytest.mark.parametrize("convert,busy,moves,waiting", [
    (["a", "b"], {}, True, []),
    (["a", "b"], {"a": "x"}, False, ["b"]),
    (["a"], {"a": "x"}, False, []),
    # An instance that does not move does not keep the others from moving.
    (["a"], {"c": "x"}, True, []),
])
def test_a_host_moves_behind_the_edge_only_when_none_of_its_movers_is_busy(
        convert, busy, moves, waiting):
    env = _env()

    def value(text, **names):
        return env.compile_expression(
            text.strip().removeprefix("{{").removesuffix("}}"))(**names)

    names = {"_edge_plan": {"convert": convert}, "_upgrade_busy": busy}
    note = _named("_edge_convert_host.yml", "Note the instances that keep")
    names["_edge_busy"] = value(
        note["ansible.builtin.set_fact"]["_edge_busy"], **names)
    held = _named("_edge_convert_host.yml", "Hold a host back")
    assert value(held["vars"]["_edge_waiting"], **names) == (
        waiting if busy and not moves else convert)
    move = _named("_edge_convert_host.yml", "Move instances behind the edge")
    assert all(env.compile_expression(c)(**names)
               for c in move["when"]) is moves


@pytest.mark.parametrize("lost", [False, True])
def test_an_instance_whose_lock_was_lost_is_not_upgraded(tmp_path, lost):
    names = ("Decide whether the instance upgrades",
             "Skip an instance whose lock another command took")
    (tmp_path / "locks").mkdir()
    if lost:
        (tmp_path / "locks" / "one.lost").write_text("Another command began.")
    play = tmp_path / "play.yml"
    play.write_text(yaml.safe_dump([{
        "hosts": "localhost", "connection": "local", "gather_facts": False,
        "vars": {"instance_id": "one", "unfinished_pull": False,
                 "_upgrade_caddy_tls": {}, "_upgrade_space_reason": "",
                 "_upgrade_db_password_reason": "", "_upgrade_override_reason": "",
                 "_upgrade_download_reason": ""},
        "tasks": [_named("_upgrade_single.yml", name) for name in names] + [
            {"ansible.builtin.debug": {
                "msg": "skip={{ _upgrade_skip | bool }} "
                       "{{ _upgrade_failures | default([]) }}"}}]}]))
    proc = subprocess.run(
        [os.path.join(os.path.dirname(sys.executable), "ansible-playbook"),
         "-i", "localhost,", str(play)], capture_output=True, text=True,
        env=dict(os.environ, CANASTA_CONFIG_DIR=str(tmp_path)))
    assert proc.returncode == 0, proc.stdout
    assert "skip=%s" % lost in proc.stdout
    assert ("'one': not upgraded. Another command began." in proc.stdout) is lost
