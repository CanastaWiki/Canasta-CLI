"""`backup delete` keeps the only complete snapshot, and `backup purge`
leaves another instance's snapshots alone.

delete.yml and purge.yml run through ansible-playbook with a stub in place
of restic that answers from a sample listing and logs what it was asked.
"""

import json
import os
import subprocess
import sys

import pytest
import yaml

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

sys.path.insert(0, os.path.join(REPO_ROOT, "filter_plugins"))
import canasta_backup

CONTAINER_ID = "0123456789ab"


def snap(short, host, *tags, day=1):
    s = {"id": short * 8, "short_id": short, "hostname": host,
         "time": "2026-12-%02dT03:00:00.5Z" % day}
    if tags:
        s["tags"] = list(tags)
    return s


def _run(tmp_path, command, snapshots, policy_removes=(), **variables):
    log = tmp_path / "calls.log"
    root = tmp_path / "root"
    stubs = {
        "roles/common/tasks/resolve_instance.yml": [
            {"ansible.builtin.set_fact": {
                "instance_path": str(tmp_path), "instance_id": "siteB"}}],
        "roles/compose/tasks/run_backup.yml": [
            {"ansible.builtin.lineinfile": {
                "path": str(log), "create": True, "mode": "0600",
                "line": "{{ backup_args | to_json }}"}},
            {"ansible.builtin.set_fact": {"_restic_result": {
                "stdout": "{{ listing if backup_args[0] == 'snapshots'"
                          " else policy if '--json' in backup_args"
                          " else 'restic was here' }}"}}}],
    }
    for rel, tasks in stubs.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(yaml.safe_dump(tasks))
    # A string that looks like JSON would become a list on the way through -e.
    listing = " " + json.dumps(snapshots)
    policy = " " + json.dumps([{"keep": [], "remove": list(policy_removes)}])
    play = tmp_path / "play.yml"
    play.write_text(yaml.safe_dump([{
        "hosts": "localhost", "connection": "local", "gather_facts": False,
        "vars": dict(variables, canasta_root=str(root), listing=listing,
                     policy=policy,
                     ansible_python_interpreter=sys.executable),
        "tasks": [{"ansible.builtin.include_tasks": os.path.join(
            REPO_ROOT, "roles", "backup", "tasks", command + ".yml")}],
    }]))
    env = dict(os.environ, ANSIBLE_NOCOLOR="1", ANSIBLE_LOCALHOST_WARNING="0",
               ANSIBLE_FILTER_PLUGINS=os.path.join(REPO_ROOT, "filter_plugins"))
    proc = subprocess.run(
        [os.path.join(os.path.dirname(sys.executable), "ansible-playbook"),
         "-i", "localhost,", str(play)],
        capture_output=True, text=True, env=env, cwd=tmp_path)
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    previews = [c for c in calls if "--dry-run" in c and "--json" in c]
    for preview in previews:
        # Purge may forget by ID what the preview lists.
        assert "--host" in preview
    forgets = [c for c in calls if c[0] == "forget" and c not in previews]
    return proc.returncode, " ".join((proc.stdout + proc.stderr).split()), forgets


GOOD = snap("aaaa0001", "siteB", "x__on__h", day=1)
GOOD_2 = snap("aaaa0002", "siteB", day=2)
PARTIAL = snap("bbbb0001", "siteB", "INCOMPLETE", "missing-files", day=3)
SAFETY = snap("cccc0001", "siteB", "safety-before-restore", day=4)
OTHER = snap("dddd0001", "siteA", day=5)
OLD = snap("eeee0001", CONTAINER_ID, day=1)


class TestDelete:
    @pytest.mark.parametrize("spec, snapshots", [
        ("aaaa0001", [GOOD, PARTIAL, SAFETY]),
        ("aaaa", [GOOD, PARTIAL, SAFETY]),
        (GOOD["id"], [GOOD, OTHER]),
        ("latest", [GOOD]),
    ])
    def test_the_only_complete_snapshot_is_refused(
            self, tmp_path, spec, snapshots):
        rc, out, forgets = _run(tmp_path, "delete", snapshots, snapshot=spec)
        assert rc != 0
        assert forgets == []
        assert ("Snapshot aaaa0001 is the only complete snapshot of instance "
                "'siteB' in the repository") in out
        assert "--force" in out

    def test_force_deletes_it(self, tmp_path):
        rc, out, forgets = _run(tmp_path, "delete", [GOOD, PARTIAL],
                                snapshot="aaaa", force="true")
        assert rc == 0, out
        assert forgets == [["forget", GOOD["id"], "--prune"]]

    @pytest.mark.parametrize("spec, snapshots, deleted", [
        ("bbbb0001", [GOOD, PARTIAL], PARTIAL),
        ("cccc0001", [GOOD, SAFETY], SAFETY),
        ("latest", [SAFETY, GOOD], SAFETY),
        ("aaaa0001", [GOOD, GOOD_2], GOOD),
        ("aaaa0001", [GOOD, OLD], GOOD),
    ])
    def test_other_snapshots_are_deleted(
            self, tmp_path, spec, snapshots, deleted):
        rc, out, forgets = _run(tmp_path, "delete", snapshots, snapshot=spec)
        assert rc == 0, out
        assert forgets == [["forget", deleted["id"], "--prune"]]
        assert "restic was here" in out

    @pytest.mark.parametrize("spec, message", [
        ("ffff", "Snapshot 'ffff' not found in the backup repository"),
        ("aaaa", "matches more than one snapshot (aaaa0001, aaaa0002)"),
        ("", "Snapshot '' not found"),
    ])
    def test_an_id_that_names_no_single_snapshot_is_refused(
            self, tmp_path, spec, message):
        rc, out, forgets = _run(tmp_path, "delete", [GOOD, GOOD_2],
                                snapshot=spec, force="true")
        assert rc != 0
        assert forgets == []
        assert message in out


class TestPurge:
    THIRD = snap("dddd0002", "siteC", "INCOMPLETE", day=6)

    def test_another_instances_snapshots_are_left_out(self, tmp_path):
        rc, out, forgets = _run(
            tmp_path, "purge",
            [GOOD, OTHER, self.THIRD, snap("dddd0003", "siteA"), OLD],
            keep_last="1")
        assert rc == 0, out
        assert forgets == [["forget", "--prune", "--keep-last", "1",
                            "--host", CONTAINER_ID, "--host", "siteB"]]
        assert "siteA (2 snapshots), siteC (1 snapshot)" in out
        assert "--former-id" in out

    def test_ids_that_differ_only_in_case_are_all_purged(self, tmp_path):
        rc, out, forgets = _run(
            tmp_path, "purge", [snap("dddd0004", "SITEB"), GOOD],
            keep_last="1", former_id="SITEB")
        assert rc == 0, out
        assert forgets == [["forget", "--prune", "--keep-last", "1",
                            "--host", "SITEB", "--host", "siteB"]]

    def test_a_dry_run_warns_and_leaves_them_out_too(self, tmp_path):
        rc, out, forgets = _run(tmp_path, "purge", [GOOD, OTHER],
                                keep_last="1", dry_run="true")
        assert rc == 0, out
        assert forgets == [["forget", "--prune", "--keep-last", "1",
                            "--host", "siteB", "--dry-run"]]
        assert "siteA (1 snapshot)" in out

    def test_there_is_no_warning_without_them(self, tmp_path):
        rc, out, _ = _run(tmp_path, "purge", [GOOD, OLD], keep_last="1")
        assert rc == 0, out
        assert "WARNING" not in out

    @pytest.mark.parametrize("snapshots", [[], [OTHER], [OTHER, THIRD]])
    @pytest.mark.parametrize("extra", [{}, {"dry_run": "true"}])
    def test_nothing_is_forgotten_without_own_snapshots(
            self, tmp_path, snapshots, extra):
        """Without a --host, restic would apply the policy to every host."""
        rc, out, forgets = _run(tmp_path, "purge", snapshots,
                                keep_last="1", **extra)
        assert rc == 0, out
        assert forgets == []
        assert "no snapshots of 'siteB'" in out

    @pytest.mark.parametrize("former", ["siteA,siteC", "siteC, siteA"])
    def test_former_ids_are_the_instances_own(self, tmp_path, former):
        rc, out, forgets = _run(tmp_path, "purge", [GOOD, OTHER, self.THIRD],
                                keep_last="1", former_id=former)
        assert rc == 0, out
        assert forgets == [["forget", "--prune", "--keep-last", "1",
                            "--host", "siteA", "--host", "siteB",
                            "--host", "siteC"]]
        assert "holds snapshots of" not in out

    def test_the_own_newest_complete_snapshot_is_protected(self, tmp_path):
        """Another instance's newer complete one does not take its place."""
        rc, out, forgets = _run(
            tmp_path, "purge", [GOOD, GOOD_2, PARTIAL, OTHER],
            policy_removes=[GOOD, GOOD_2], keep_last="1")
        assert rc == 0, out
        assert "Keeping aaaa0002" in out
        assert forgets == [["forget", "--prune", "aaaa0001"]]


class TestOwnership:
    def _foreign(self, *hosts, instance="siteB", former=""):
        snapshots = [snap("aaaa0001", h) for h in hosts]
        own = canasta_backup.backup_own(snapshots, instance, former)
        return [s["hostname"] for s in snapshots if s not in own]

    def test_the_instance_id_and_container_ids_are_its_own(self):
        assert self._foreign("siteB", CONTAINER_ID, "ffffffffffff") == []

    @pytest.mark.parametrize("host", [
        "siteA", "siteb", "0123456789a", "0123456789abc", "0123456789AB",
        "0123456789ag", CONTAINER_ID + "\n"])
    def test_anything_else_is_not(self, host):
        assert self._foreign(host) == [host]

    def test_an_instance_id_may_look_like_a_container_id(self):
        assert self._foreign("abcdefabcdef", CONTAINER_ID,
                             instance="abcdefabcdef") == []

    def test_a_snapshot_without_a_host_is_not_its_own(self):
        s = snap("aaaa0001", "x")
        del s["hostname"]
        assert canasta_backup.backup_own([s], "siteB") == []
        assert canasta_backup.backup_host_counts([s]) == [
            "(no host recorded) (1 snapshot)"]


class TestOnlyComplete:
    def _owner(self, target, *others):
        return canasta_backup.backup_only_complete_of(
            [target, *others], target, "siteB")

    def test_another_instances_complete_snapshot_does_not_count(self):
        assert self._owner(GOOD, OTHER) == "siteB"

    def test_an_old_container_id_snapshot_counts_as_the_instances(self):
        assert self._owner(GOOD, OLD) == ""
        assert self._owner(OLD, OTHER) == "siteB"

    def test_another_instances_last_complete_snapshot_is_kept_too(self):
        assert self._owner(OTHER, GOOD, OLD) == "siteA"
        assert self._owner(OTHER, snap("dddd0009", "siteA")) == ""

    def test_an_incomplete_or_safety_snapshot_is_never_the_one(self):
        assert self._owner(PARTIAL, SAFETY) == ""
        assert self._owner(SAFETY) == ""


def test_delete_and_purge_share_the_rule_for_complete():
    assert canasta_backup.backup_complete(
        [GOOD, PARTIAL, SAFETY, OLD]) == [GOOD, OLD]
    with open(os.path.join(REPO_ROOT, "roles/backup/tasks/purge.yml")) as f:
        assert "backup_complete" in f.read()
