"""A snapshot restic could not read every file for is marked as partial.

restic saves such a snapshot and exits with 3, so the INCOMPLETE and
missing-files tags can only be added afterward. `restic tag` replaces the
snapshot, which needs permission to delete, and exits with 0 even when the
repository refuses, so only the ID change it reports proves that it worked.
"""

import json
import os
import sys

import pytest
import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.template import Templar, trust_as_template

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))

from direct_commands import backup as backup_cmd
from test_backup_refusals import BACKUP, TASKS, _names, _play, _tasks

SNAPSHOT = os.path.join(TASKS, "backup_take_snapshot.yml")
CREATE = os.path.join(BACKUP, "create.yml")
RESTORE = os.path.join(BACKUP, "restore.yml")
LIST = os.path.join(BACKUP, "list.yml")
PURGE = os.path.join(BACKUP, "purge.yml")
RESTORE_INSTANCE = os.path.join(TASKS, "restore_instance.yml")

OLD = "9e6917da" + "0" * 56
NEW = "0f68901c" + "0" * 56
UNREADABLE = (
    "error: lstat /currentsnapshot/config/private: permission denied\n"
    "error: read /currentsnapshot/images/a b.png: input/output error\n"
    "Warning: at least one source file could not be read\n")
TAGGED = "\n".join([
    json.dumps({"message_type": "changed", "old_snapshot_id": OLD,
                "new_snapshot_id": NEW}),
    json.dumps({"message_type": "summary", "changed_snapshots": 1})])
REFUSED = json.dumps({"message_type": "summary", "changed_snapshots": 0})
FORBIDDEN = "Remove(<snapshot/9e6917da00>) failed: 403 Forbidden"


def _task(path, name):
    return next(t for t in _tasks(path) if t.get("name") == name)


def _render(template, **variables):
    templar = Templar(loader=DataLoader(), variables=variables)
    return templar.template(trust_as_template(template))


@pytest.fixture
def snapshot(tmp_path):
    """Run backup_take_snapshot.yml against a container runtime whose
    restic answers `backup` and `tag` as the test says."""
    script = tmp_path / "runtime"
    script.write_text("""#!/bin/sh
answer() { cat "%(d)s/$1.err" >&2; cat "%(d)s/$1.out"; exit "$(cat "%(d)s/$1.rc")"; }
echo "$@" >> %(d)s/calls
case " $* " in
  *" backup "*) answer backup ;;
  *" tag "*) answer tag ;;
esac
""" % {"d": tmp_path})
    script.chmod(0o755)

    def run(backup, tag=(0, TAGGED, "")):
        for name, (rc, out, err) in (("backup", backup), ("tag", tag)):
            (tmp_path / (name + ".rc")).write_text(str(rc))
            (tmp_path / (name + ".out")).write_text(out + "\n")
            (tmp_path / (name + ".err")).write_text(err)
        inst = tmp_path / "inst"
        inst.mkdir()
        (inst / ".env").write_text(
            "RESTIC_REPOSITORY=s3:s3.example.com/b\nRESTIC_PASSWORD=pw\n")
        rc, out = _play(
            tmp_path,
            [{"ansible.builtin.include_tasks": SNAPSHOT,
              "vars": {"backup_args": ["--tag", "t", "backup",
                                       "/currentsnapshot"],
                       "backup_volumes": {str(inst): "/currentsnapshot"}}},
             {"ansible.builtin.copy": {
                 "content": "{{ {'files': _backup_unreadable_files,"
                            " 'report': _backup_unreadable_report,"
                            " 'output': _backup_snapshot_output} | to_json }}",
                 "dest": str(tmp_path / "facts.json"), "mode": "0600"}}],
            inspect_command=str(script), restic_image="restic")
        facts = tmp_path / "facts.json"
        calls = (tmp_path / "calls").read_text().splitlines()
        return (rc, out, json.loads(facts.read_text()) if facts.exists() else {},
                [c for c in calls if " tag " in c])

    return run


SAVED = "processed 1 files\nsnapshot 9e6917da saved"


class TestTakingTheSnapshot:
    def test_a_full_snapshot_is_left_alone(self, snapshot):
        rc, out, facts, tag_calls = snapshot((0, SAVED, ""))
        assert rc == 0, out
        assert tag_calls == []
        assert facts["files"] == [] and facts["report"] == ""

    def test_a_partial_snapshot_is_tagged(self, snapshot):
        rc, out, facts, tag_calls = snapshot((3, SAVED, UNREADABLE))
        assert rc == 0, out
        assert len(tag_calls) == 1
        assert "--add INCOMPLETE,missing-files 9e6917da" in tag_calls[0]
        assert "snapshot 9e6917da saved" in facts["output"]

    def test_the_files_are_named_as_they_are_in_the_instance(self, snapshot):
        _, _, facts, _ = snapshot((3, SAVED, UNREADABLE))
        assert facts["files"] == [
            "config/private: permission denied",
            "images/a b.png: input/output error"]
        for name in facts["files"]:
            assert name in facts["report"]

    def test_the_report_gives_the_id_the_repository_now_has(self, snapshot):
        _, _, facts, _ = snapshot((3, SAVED, UNREADABLE))
        assert "tagged INCOMPLETE as snapshot 0f68901c" in facts["report"]
        assert "9e6917da" in facts["report"]

    @pytest.mark.parametrize("tag", [
        (0, REFUSED, FORBIDDEN), (1, "", FORBIDDEN)])
    def test_a_snapshot_that_cannot_be_tagged_is_pointed_out(
            self, snapshot, tag):
        rc, out, facts, _ = snapshot((3, SAVED, UNREADABLE), tag)
        assert rc == 0, out
        assert "Snapshot 9e6917da could not be tagged" in facts["report"]
        assert "looks complete" in facts["report"]
        assert "403 Forbidden" in facts["report"]
        assert "canasta backup delete -i mysite -s 9e6917da --force" in facts["report"]
        assert "config/private" in facts["report"]

    def test_without_an_id_no_snapshot_is_tagged(self, snapshot):
        """`restic tag` with no ID changes every snapshot."""
        rc, out, facts, tag_calls = snapshot((3, "", UNREADABLE))
        assert rc == 0, out
        assert tag_calls == []
        assert "could not be tagged" in facts["report"]

    def test_other_failures_still_fail(self, snapshot):
        rc, out, facts, tag_calls = snapshot((1, "", "Fatal: no space"))
        assert rc != 0
        assert "restic backup failed (exit 1)" in out and "no space" in out
        assert facts == {} and tag_calls == []


class TestCallers:
    @pytest.mark.parametrize("path,name", [
        (CREATE, "Create backup snapshot"),
        (RESTORE_INSTANCE, "Run safety backup with staged files")])
    def test_every_backup_goes_through_the_check(self, path, name):
        assert _task(path, name)["ansible.builtin.include_tasks"].endswith(
            "backup_take_snapshot.yml")

    def _create_failure(self, failures, report):
        task = _task(CREATE, "Fail when the snapshot is INCOMPLETE")
        variables = {"_backup_dump_failures": failures,
                     "_backup_unreadable_files": ["f"] if report else [],
                     "_backup_unreadable_report": report}
        return (_render("{{ %s }}" % task["when"], **variables),
                _render(task["ansible.builtin.fail"]["msg"], **variables))

    def test_create_fails_for_files_or_databases(self):
        assert self._create_failure([], "")[0] is False
        fails, msg = self._create_failure([], "REPORT")
        assert fails is True
        assert "REPORT" in msg and "databases" not in msg
        fails, msg = self._create_failure(["docs: boom"], "")
        assert fails is True and "  - docs: boom" in msg
        assert "--allow-incomplete" in msg
        _, msg = self._create_failure(["docs: boom"], "REPORT")
        assert "docs: boom" in msg and "REPORT" in msg

    def test_create_fails_after_the_dumps_are_removed(self):
        names = _names(CREATE)
        assert names.index("Fail when the snapshot is INCOMPLETE") > \
            names.index("Clean up backup staging directory")

    def test_a_restore_stops_before_it_changes_anything(self):
        names = _names(RESTORE_INSTANCE)
        stop = names.index("Stop when the safety snapshot lacks files")
        assert names.index("Run safety backup with staged files") < stop
        assert stop < names.index("Clear backup volume before restore")
        assert stop < names.index("Mark the files phase")
        task = _task(RESTORE_INSTANCE, "Stop when the safety snapshot lacks files")
        assert task["when"] == "_backup_unreadable_files | length > 0"
        assert "_backup_unreadable_report" in task["ansible.builtin.fail"]["msg"]


class TestRestoreMessages:
    FILES = ["t", "INCOMPLETE", "missing-files"]
    DATABASES = ["t", "INCOMPLETE", "missing-db:docs"]

    def _messages(self, tags, **variables):
        variables.update(_restore_snapshot_tags=tags, _resolved_snapshot="abc")
        note = _task(RESTORE, "Note whether the snapshot is INCOMPLETE")
        for key, value in note["ansible.builtin.set_fact"].items():
            variables[key] = _render(value, **variables)
        describe = _task(RESTORE, "Describe what the snapshot lacks")
        for key, value in describe["ansible.builtin.set_fact"].items():
            variables[key] = _render(value, **variables)
        refuse = _task(RESTORE, "Refuse an INCOMPLETE snapshot")
        warn = _task(RESTORE, "Warn that the snapshot is INCOMPLETE")
        return (_render(refuse["ansible.builtin.fail"]["msg"], **variables),
                _render(warn["ansible.builtin.debug"]["msg"], **variables))

    def test_missing_files_are_said_to_be_missing(self):
        for msg in self._messages(self.FILES):
            assert "files that could not be read" in msg
            assert "database" not in msg

    def test_the_loss_of_the_instance_s_own_copies_is_said(self):
        for msg in self._messages(self.FILES):
            assert "will also be gone from this instance" in msg
            for name in ("config", "extensions", "images", "skins",
                         "public_assets"):
                assert name in msg

    def test_a_single_wiki_restore_empties_only_that_wiki_s_files(self):
        for msg in self._messages(self.FILES, wiki="docs"):
            assert "will also be gone from this instance" in msg
            assert "extensions" not in msg and "wiki 'docs'" in msg

    def test_missing_databases_are_named(self):
        for msg in self._messages(self.DATABASES):
            assert "docs" in msg and "files that could not be read" not in msg

    def test_both_are_reported(self):
        for msg in self._messages(self.FILES + ["missing-db:docs"]):
            assert "docs" in msg and "files that could not be read" in msg

    def test_an_unrecorded_gap_is_not_hidden(self):
        for msg in self._messages(["INCOMPLETE"]):
            assert "(unrecorded)" in msg


class TestList:
    SNAPSHOTS = [
        {"short_id": "aaaa1111", "time": "2026-09-01T02:00:00Z",
         "tags": ["n", "INCOMPLETE", "missing-files"]},
        {"short_id": "bbbb2222", "time": "2026-09-02T02:00:00Z",
         "tags": ["n", "INCOMPLETE", "missing-db:one", "missing-files"]},
        {"short_id": "cccc3333", "time": "2026-09-03T02:00:00Z",
         "tags": ["n", "INCOMPLETE", "missing-db:one"]},
        {"short_id": "dddd4444", "time": "2026-09-04T02:00:00Z",
         "tags": ["n", "INCOMPLETE"]}]

    def test_both_implementations_say_the_same(self):
        fast = backup_cmd.incomplete_warning(json.dumps(self.SNAPSHOTS))
        msg = _task(LIST, "Warn about INCOMPLETE snapshots")[
            "ansible.builtin.debug"]["msg"]
        slow = _render(msg, _incomplete=self.SNAPSHOTS)
        assert [line.rstrip() for line in slow.strip().splitlines()] == \
            fast.splitlines()

    def test_each_gap_is_named(self):
        lines = backup_cmd.incomplete_warning(
            json.dumps(self.SNAPSHOTS)).splitlines()
        assert lines[0] == "WARNING: 4 INCOMPLETE snapshot(s):"
        assert [line.split("missing: ")[1] for line in lines[1:]] == [
            "files that could not be read",
            "one, files that could not be read", "one", "(unrecorded)"]


def test_purge_does_not_say_that_only_databases_can_be_missing():
    with open(PURGE) as f:
        messages = [str(t.get("ansible.builtin.debug", {}).get("msg", ""))
                    for t in yaml.safe_load(f)]
    assert not [m for m in messages if "databases" in m]
