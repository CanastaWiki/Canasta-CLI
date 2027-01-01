"""An error at any step of one instance does not end `canasta upgrade`: it is
recorded, the other instances are upgraded, and the summary names it.

Runs the real upgrade.yml, _upgrade_instance.yml, _edge_move_host.yml and
_prune_host.yml. The work on each instance, host and image store is a stub.
"""

import json
import os
import shutil
import subprocess
import sys

import pytest
import yaml

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
ROLES = os.path.join(REPO_ROOT, "roles")
sys.path.insert(0, os.path.join(REPO_ROOT, "filter_plugins"))

INSTANCES = {"first": "localhost", "second": "localhost", "third": "localhost"}


def _say(what, name):
    return {"name": "Report", "ansible.builtin.debug": {
        "msg": "%s ran for {{ %s }}" % (what, name)}}


def _write(path, tasks):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(tasks, sort_keys=False))


@pytest.fixture
def upgrade(tmp_path):
    root = tmp_path / "canasta"
    shutil.copytree(os.path.join(REPO_ROOT, "playbooks"), root / "playbooks")
    (root / "roles").mkdir()
    os.symlink(os.path.join(ROLES, "common"), root / "roles" / "common")
    config = tmp_path / "config"
    (config / "locks").mkdir(parents=True)

    def run(step=None, edge=None, prune=None, instances=INSTANCES, steps=(),
            **extra):
        """`step` runs for the instance 'second', inside a role, as most of an
        upgrade does; `steps` run for every instance, and `edge` and `prune`
        for every host."""
        _write(root / "roles" / "work" / "tasks" / "main.yml",
               ([dict(step, when="_inst.key == 'second'")] if step else [])
               + list(steps) + [{"ansible.builtin.meta": "noop"}])
        _write(root / "playbooks" / "_upgrade_single.yml", [
            {"name": "Set the instance", "ansible.builtin.set_fact": {
                "instance_id": "{{ _inst.key }}"}},
            {"name": "Work", "ansible.builtin.include_role": {"name": "work"}},
            _say("upgrade", "_inst.key")])
        _write(root / "playbooks" / "_edge_convert_host.yml",
               ([edge] if edge else []) + [_say("edge", "_edge_host_name")])
        _write(root / "roles" / "compose" / "tasks" / "image_reclaim.yml",
               ([prune] if prune else []) + [_say("prune", "_reclaim_host_name")])
        (config / "conf.json").write_text(json.dumps({"Instances": {
            iid: {"path": "/x/" + iid, "host": host}
            for iid, host in instances.items()}}))
        play = tmp_path / "play.yml"
        _write(play, [{
            "hosts": "localhost", "gather_facts": False,
            "vars": {"canasta_root": str(root),
                     "compose_command": "docker compose",
                     "inspect_command": "docker", **extra},
            "tasks": [
                {"ansible.builtin.add_host": {"name": "canasta_controller"}},
                {"ansible.builtin.include_tasks":
                 str(root / "playbooks" / "upgrade.yml")}]}])
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("ANSIBLE_")}
        env.update(
            ANSIBLE_NOCOLOR="1", ANSIBLE_LOCALHOST_WARNING="0",
            ANSIBLE_HOME=str(tmp_path / "ansible-home"),
            ANSIBLE_ROLES_PATH=str(root / "roles"),
            ANSIBLE_LIBRARY=os.path.join(ROLES, "common", "library"),
            ANSIBLE_MODULE_UTILS=os.path.join(ROLES, "common", "module_utils"),
            ANSIBLE_FILTER_PLUGINS=os.path.join(REPO_ROOT, "filter_plugins"),
            ANSIBLE_CALLBACK_PLUGINS=os.path.join(REPO_ROOT, "callback_plugins"),
            ANSIBLE_STDOUT_CALLBACK="canasta_minimal",
            CANASTA_CONFIG_DIR=str(config))
        proc = subprocess.run(
            [os.path.join(os.path.dirname(sys.executable), "ansible-playbook"),
             "-i", "localhost,", "-c", "local", str(play)],
            capture_output=True, text=True, env=env, cwd=tmp_path)
        return proc.returncode, proc.stdout + proc.stderr

    run.locks = config / "locks"
    return run


FAIL = {"name": "Write a file",
        "ansible.builtin.fail": {"msg": "No space left. Free some.\nMore."}}


def _summary(out):
    assert "failed to upgrade:" in out, out
    return out.split("failed to upgrade:", 1)[1]


def test_the_other_instances_are_upgraded(upgrade):
    rc, out = upgrade(FAIL)
    assert "upgrade ran for first" in out, out
    assert "upgrade ran for second" not in out
    assert "upgrade ran for third" in out, out
    assert "prune ran for localhost" in out
    assert "Upgraded 2 instance(s)." in out
    assert "1 instance(s) failed to upgrade" in out
    assert "'second': failed at \"Write a file\": No space left." in _summary(out)
    assert rc == 2


def test_the_summary_still_names_an_instance_skipped_earlier(upgrade):
    _, out = upgrade(FAIL, upgrade_busy={"first": "a backup is running"})
    assert "Upgraded 1 instance(s)." in out, out
    assert "2 instance(s) failed to upgrade" in out
    assert "'first': not upgraded, because a backup is running" in _summary(out)
    assert "'second': failed at" in _summary(out)


def test_the_failed_instance_lets_go_of_its_lock(upgrade):
    upgrade(FAIL)
    assert "second.release" in [f.name for f in upgrade.locks.iterdir()]


def test_the_output_of_a_hidden_step_stays_hidden(upgrade):
    _, out = upgrade({"name": "Log in", "no_log": True,
                      "ansible.builtin.shell": "echo hunter2 >&2; exit 1"})
    assert "'second': failed at \"Log in\"" in _summary(out)
    assert "upgrade ran for third" in out
    assert "hunter2" not in out


def test_an_instance_with_two_failures_counts_once(upgrade):
    _, out = upgrade(
        {"name": "Both", "block": [
            {"name": "Record", "ansible.builtin.set_fact": {
                "_upgrade_failures": ["'second': building web failed"]}},
            FAIL]})
    assert "Upgraded 2 instance(s)." in out, out
    assert "1 instance(s) failed to upgrade" in out
    assert "building web failed" in _summary(out)
    assert "'second': failed at" in _summary(out)


def test_a_host_whose_edge_move_fails_does_not_stop_the_others(upgrade):
    rc, out = upgrade(
        edge=dict(FAIL, name="Plan", when="_edge_host_name == 'wikihost'"),
        instances={"first": "wikihost", "second": "wikihost",
                   "third": "localhost"},
        ansible_ssh_executable=_local_ssh(upgrade))
    assert "upgrade ran for third" in out, out
    assert "upgrade ran for first" not in out
    assert "Upgraded 1 instance(s)." in out
    assert ("not upgrading first, second: preparing wikihost for the HAProxy "
            "edge failed at \"Plan\": No space left.") in _summary(out)
    assert "2 instance(s) failed to upgrade" in out
    assert rc == 2


def test_a_failed_edge_move_names_no_instance_that_was_busy_anyway(upgrade):
    _, out = upgrade(edge=dict(FAIL, name="Plan"),
                     instances={"first": "localhost"},
                     upgrade_busy={"first": "a backup is running"})
    assert "1 instance(s) failed to upgrade" in out, out
    assert "not upgrading" not in _summary(out)


def test_a_failed_undo_of_the_edge_move_says_sites_may_be_down(upgrade):
    _, out = upgrade(edge={"block": [
        {"name": "Undo", "ansible.builtin.set_fact": {
            "_edge_move_error": "port 443 is taken"}},
        dict(FAIL, name="Start Caddy")]})
    assert ("not upgrading first, second, third: moving them behind the HAProxy "
            "edge failed (port 443 is taken), and their sites may be down, "
            "because undoing it failed at \"Start Caddy\": No space left."
            ) in _summary(out)


def test_an_instance_the_upgrade_leaves_out_is_not_counted(upgrade):
    _, out = upgrade(
        edge={"name": "Refuse", "ansible.builtin.set_fact": {
            "_upgrade_failures": ["not upgrading localhost: no"],
            "_edge_refused": ["first", "second", "third"],
            "_edge_refusals": 1}},
        upgrade_skip_instances=["third"])
    assert "Upgraded 0 instance(s)." in out, out
    assert "2 instance(s) failed to upgrade" in out


def test_a_failed_edge_move_notes_why_before_it_is_undone():
    with open(os.path.join(REPO_ROOT, "playbooks", "_edge_convert_host.yml")) as f:
        rescue = yaml.safe_load(f)[-1]["rescue"]
    assert "_edge_move_error" in rescue[0]["ansible.builtin.set_fact"]
    assert "_edge_convert_revert.yml" in rescue[1]["ansible.builtin.include_tasks"]


def test_a_host_gone_before_its_images_are_pruned_is_named(upgrade):
    gone = upgrade.locks.parent / "gone"
    ssh = upgrade.locks.parent / "ssh"
    ssh.write_text('#!/bin/bash\n[ -e %s ] && exit 255\nexec sh -c "${@: -1}"\n' % gone)
    ssh.chmod(0o755)
    rc, out = upgrade(
        prune={"name": "Lose the host", "ansible.builtin.file": {
            "path": str(gone), "state": "touch"}},
        instances={"first": "localhost", "second": "wikihost"},
        ansible_ssh_executable=str(ssh))
    assert "Upgraded 2 instance(s)." in out, out
    assert "Images on wikihost were not pruned, because its host wikihost" in out
    assert rc == 2


def _local_ssh(upgrade):
    ssh = upgrade.locks.parent / "ssh"
    ssh.write_text('#!/bin/bash\nexec sh -c "${@: -1}"\n')
    ssh.chmod(0o755)
    return str(ssh)


def test_a_failed_prune_does_not_hide_the_summary(upgrade):
    rc, out = upgrade(FAIL, prune=dict(FAIL, name="List images"))
    assert "'second': failed at \"Write a file\"" in _summary(out)
    assert "1 instance(s) failed to upgrade" in out
    assert ("Pruning images on localhost failed at \"List images\": No space "
            "left.") in _summary(out)
    assert rc == 2


def test_a_failed_prune_alone_fails_without_blaming_an_instance(upgrade):
    rc, out = upgrade(prune=dict(FAIL, name="List images"))
    assert "Upgraded 3 instance(s)." in out, out
    assert "instance(s) failed to upgrade" not in out
    assert "Pruning images on localhost failed at \"List images\"" in out
    assert rc == 2


class TestReason:
    def reason(self, result, hidden=False):
        from canasta_failures import canasta_failure_reason
        return canasta_failure_reason(result, hidden)

    def test_a_message_gives_its_first_sentence(self):
        assert self.reason({"msg": "It broke. Try this.\n--- logs ---\nx"}) == "It broke."

    def test_a_wrapped_sentence_is_joined(self):
        assert self.reason({"msg": "It\nbroke\n\nMore"}) == "It broke"

    def test_a_command_gives_the_last_line_of_its_error(self):
        # docker build: a deprecation notice first, the error last.
        assert self.reason({
            "msg": "The command exited with a non-zero return code.",
            "stderr": "DEPRECATED: old builder. Use buildx.\n\nexit code: 1\n"
        }) == "exit code: 1"

    def test_a_loop_gives_its_first_failed_item(self):
        assert self.reason({"msg": "One or more items failed", "results": [
            {"msg": "fine"}, {"failed": True, "msg": "item broke"}]}) == "item broke"

    def test_a_hidden_step_gives_nothing_of_its_output(self):
        assert "hunter2" not in self.reason({"stderr": "hunter2", "msg": "hunter2"}, True)

    def test_an_empty_result_still_gives_a_reason(self):
        assert self.reason({}) == "unknown error"
