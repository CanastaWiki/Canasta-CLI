"""One host that cannot be reached does not keep the other hosts' instances
from being upgraded. Ansible ends the whole run at the first task that cannot
connect, and no rescue catches that."""

import json
import os
import shutil
import subprocess
import sys

import pytest
import yaml

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
GONE = "admin@host.invalid"
# What each of the files stands in for does after the check for its host.
STUBS = {"_edge_convert_host.yml": "_edge_host_name",
         "_edge_dry_run_host.yml": "_edge_host_name",
         "_upgrade_single.yml": "_inst.key",
         "_upgrade_dry_run_instance.yml": "_inst.key"}


@pytest.fixture
def upgrade(tmp_path):
    """Run the real upgrade.yml, with a stub for the work on each host and
    instance, that connects as the real one does."""
    root = tmp_path / "canasta"
    shutil.copytree(os.path.join(REPO_ROOT, "playbooks"), root / "playbooks")
    os.symlink(os.path.join(REPO_ROOT, "roles", "common"),
               _made(root / "roles") / "common")
    reclaim = _made(root / "roles" / "compose" / "tasks") / "image_reclaim.yml"
    for path, name in [(root / "playbooks" / f, v) for f, v in STUBS.items()] + [
            (reclaim, "_reclaim_host_name")]:
        path.write_text(yaml.safe_dump([
            {"name": "Connect", "ansible.builtin.ping": None},
            {"name": "Report", "ansible.builtin.debug": {
                "msg": "%s ran for {{ %s }}" % (path.stem, name)}}]))
    config = _made(tmp_path / "config")
    _made(config / "locks")

    def run(hosts, **extra):
        (config / "conf.json").write_text(json.dumps({"Instances": {
            iid: {"path": "/x/" + iid, "host": host}
            for iid, host in hosts.items()}}))
        play = tmp_path / "play.yml"
        play.write_text(yaml.safe_dump([{
            "hosts": "localhost", "gather_facts": False,
            "vars": {"canasta_root": str(root),
                     "compose_command": "docker compose",
                     "inspect_command": "docker", **extra},
            "tasks": [
                {"ansible.builtin.add_host": {"name": "canasta_controller"}},
                {"ansible.builtin.include_tasks":
                 str(root / "playbooks" / "upgrade.yml")}]}]))
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("ANSIBLE_")}
        common = os.path.join(REPO_ROOT, "roles", "common")
        env.update(
            ANSIBLE_NOCOLOR="1", ANSIBLE_LOCALHOST_WARNING="0",
            ANSIBLE_HOME=str(tmp_path / "ansible-home"),
            ANSIBLE_LIBRARY=os.path.join(common, "library"),
            ANSIBLE_MODULE_UTILS=os.path.join(common, "module_utils"),
            ANSIBLE_FILTER_PLUGINS=os.path.join(REPO_ROOT, "filter_plugins"),
            CANASTA_CONFIG_DIR=str(config))
        proc = subprocess.run(
            [os.path.join(os.path.dirname(sys.executable), "ansible-playbook"),
             "-i", "localhost,", "-c", "local", str(play)],
            capture_output=True, text=True, env=env, cwd=tmp_path)
        return proc.returncode, proc.stdout + proc.stderr

    run.root = root
    run.locks = config / "locks"
    return run


def _made(path):
    path.mkdir(parents=True, exist_ok=True)
    return path


# Sorted by ID, so the host that is gone comes first.
HOSTS = {"away": GONE, "here": "localhost"}


def test_the_other_hosts_are_upgraded(upgrade):
    rc, out = upgrade(HOSTS)
    for ran in ("_edge_convert_host ran for localhost",
                "_upgrade_single ran for here",
                "image_reclaim ran for localhost", "Upgraded 1 instance(s)."):
        assert ran in out, out
    assert "ran for away" not in out and "ran for " + GONE not in out
    assert rc != 0
    assert "1 instance(s) failed to upgrade" in out
    assert "'away': not upgraded, because its host %s cannot be reached" % GONE in out


def test_an_instance_whose_lock_already_failed_is_named_once(upgrade):
    _, out = upgrade(HOSTS, upgrade_busy={
        "away": "could not lock instance 'away' on it: no route"})
    assert "1 instance(s) failed to upgrade" in out
    assert "'away': not upgraded, because could not lock instance 'away'" in out
    assert "because its host" not in out


def test_a_dry_run_names_the_host_and_goes_on(upgrade):
    rc, out = upgrade(HOSTS, dry_run=True)
    assert rc == 0, out
    assert "would not upgrade away: its host %s cannot be reached" % GONE in out
    assert "would upgrade 1 instance(s): here" in out
    assert "_upgrade_dry_run_instance ran for here" in out
    assert "_edge_dry_run_host ran for localhost" in out
    assert "superseded by the upgrade on: localhost\"" in out


def _lose_the_other_host_after(upgrade, playbook):
    """The ssh to use, which answers until `playbook` ran once."""
    single = upgrade.root / "playbooks" / playbook
    switch = upgrade.root / "ssh_gone"
    ssh = upgrade.root / "ssh"
    ssh.write_text('#!/bin/bash\n[ -e %s ] && exit 255\nexec sh -c "${@: -1}"\n'
                   % switch)
    ssh.chmod(0o755)
    single.write_text(yaml.safe_dump(yaml.safe_load(single.read_text()) + [
        {"name": "Lose the other host", "ansible.builtin.file": {
            "path": str(switch), "state": "touch"}}]))
    return str(ssh)


def test_a_host_that_goes_away_during_the_upgrade_is_skipped(upgrade):
    """The instances of one host can take hours before the next one's turn."""
    rc, out = upgrade(
        {"first": "localhost", "second": "wikihost"},
        ansible_ssh_executable=_lose_the_other_host_after(
            upgrade, "_upgrade_single.yml"))
    assert "_upgrade_single ran for first" in out, out
    assert "_upgrade_single ran for second" not in out
    assert "image_reclaim ran for localhost" in out
    assert "image_reclaim ran for wikihost" not in out
    assert "'second': not upgraded, because its host wikihost cannot be" in out
    assert "Upgraded 1 instance(s)." in out
    assert rc != 0
    assert sorted(f.name for f in upgrade.locks.iterdir()) == [
        "first.release", "second.release"]


def test_a_host_that_goes_away_before_its_move_to_the_edge_is_skipped(upgrade):
    rc, out = upgrade(
        {"first": "localhost", "second": "wikihost", "third": "wikihost"},
        ansible_ssh_executable=_lose_the_other_host_after(
            upgrade, "_edge_convert_host.yml"))
    assert "_upgrade_single ran for first" in out, out
    assert "_edge_convert_host ran for wikihost" not in out
    assert "not upgrading second, third, because its host wikihost" in out
    assert "Upgraded 1 instance(s)." in out
    assert "UNREACHABLE" in out and rc != 0
