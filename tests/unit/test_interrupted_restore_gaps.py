"""What an interrupted restore left stays on record until it is really gone.

- A snapshot that lacks a database the interrupted restore had begun to
  replace cannot complete it.
- A safety snapshot of a half-restored instance says that it is one.
- A backup schedule changed meanwhile is the one the finished restore keeps.
"""

import json
import os
import subprocess
import sys

import pytest
import yaml

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, REPO_ROOT)

from direct_commands import backup

BACKUP = os.path.join(REPO_ROOT, "roles", "backup", "tasks")
COMPOSE = os.path.join(REPO_ROOT, "roles", "compose", "tasks")
RESTORE = os.path.join(BACKUP, "restore.yml")
RESTORE_INSTANCE = os.path.join(COMPOSE, "restore_instance.yml")
MARKER = ".canasta-restore-in-progress"
STASH = ".canasta-restore-backup-schedule"


def _load(path):
    with open(path) as f:
        return yaml.safe_load(f)


def _slice(path, first, last):
    tasks = _load(path)
    names = [t.get("name") for t in tasks]
    return tasks[names.index(first):names.index(last) + 1]


def _play(tmp_path, tasks, fails=False, **variables):
    out = tmp_path / "facts.json"
    play = tmp_path / "play.yml"
    play.write_text(yaml.safe_dump([{
        "hosts": "localhost", "connection": "local", "gather_facts": False,
        "vars": dict(_load(os.path.join(REPO_ROOT, "vars", "restore_marker.yml")),
                     **{"ansible_python_interpreter": sys.executable,
                        "canasta_root": REPO_ROOT, "instance_id": "site",
                        "instance_path": str(tmp_path), **variables}),
        "tasks": tasks + [{"ansible.builtin.copy": {
            "content": "{{ {'tag': _safety_tag | default('')} | to_json }}",
            "dest": str(out)}}]}], sort_keys=False))
    # Includes in the slices are relative to the backup role.
    for name in ("_restore_marker.yml", "_check_removed_wikis.yml",
                 "_check_half_replaced.yml"):
        link = tmp_path / name
        if not link.exists():
            link.symlink_to(os.path.join(BACKUP, name))
    proc = subprocess.run(
        [os.path.join(os.path.dirname(sys.executable), "ansible-playbook"),
         "-i", "localhost,", str(play)], capture_output=True, text=True,
        cwd=tmp_path, env=dict(
            os.environ, ANSIBLE_NOCOLOR="1", ANSIBLE_LOCALHOST_WARNING="0",
            ANSIBLE_FILTER_PLUGINS=os.path.join(REPO_ROOT, "filter_plugins")))
    text = " ".join((proc.stdout + proc.stderr).replace("\\n", " ").split())
    assert (proc.returncode != 0) is fails, text
    return text if fails else (text, json.loads(out.read_text()))


def _marker(tmp_path, phase, snapshot="aaaa1111", wiki="(all wikis)",
            databases=None):
    (tmp_path / MARKER).write_text(
        "snapshot: %s\nwiki: %s\nphase: %s\n" % (snapshot, wiki, phase)
        + ("databases: %s\n" % databases if databases is not None else "")
        + "started: 2026-12-29T12:00:00Z\n")


def _snapshot(short_id, *tags):
    return {"id": short_id + "0" * 8, "short_id": short_id,
            "time": "2026-12-29T00:00:00Z", "tags": ["t__on__h"] + list(tags)}


def _wikis(*wikis):
    return yaml.safe_dump({"wikis": [
        dict({"id": w.split("+")[0], "url": "x"},
             **({"extra_databases": w.split("+")[1:]} if "+" in w else {}))
        for w in wikis]})


def _check(tmp_path, tags, fails, restores="bbbb2222", has=("main", "docs"),
           instance=("main", "docs"), others=(), then=(), restic=None,
           **variables):
    """The checks a restore of a snapshot with `tags` makes, up to the point
    where it goes ahead."""
    # restic's part is played by a file that answers with `has`.
    root = tmp_path / "root" / "roles"
    (root / "compose" / "tasks").mkdir(parents=True)
    (root / "backup").symlink_to(os.path.join(REPO_ROOT, "roles", "backup"))
    (root / "compose" / "tasks" / "run_backup.yml").write_text(yaml.safe_dump([
        {"ansible.builtin.set_fact": {"_restic_result": restic or {
            "rc": 0, "stderr": "", "stdout": _wikis(*has)}}}]))
    (tmp_path / "config").mkdir(exist_ok=True)
    (tmp_path / "config" / "wikis.yaml").write_text(_wikis(*instance))
    read = _slice(RESTORE, "Check for an interrupted restore",
                  "Refuse a single-wiki restore that would not complete the "
                  "interrupted one")
    tasks = _slice(RESTORE, "Set effective snapshot ID",
                   "Refuse to leave databases half replaced")
    return _play(tmp_path, read + tasks + list(then), fails, snapshot=restores,
                 allow_incomplete=True, allow_wiki_removal=True,
                 canasta_root=str(tmp_path / "root"),
                 _restore_snapshots=[_snapshot(restores, *tags), *others],
                 **variables)


LACKS_DOCS = ("INCOMPLETE", "missing-db:docs")


class TestADatabaseLeftHalfReplaced:
    @pytest.mark.parametrize("phase, databases", [
        ("databases", "main docs"),
        # A later restore was killed while it copied files.
        ("files", "docs"),
        # A record that an older release wrote.
        ("databases", None)])
    def test_a_snapshot_without_it_is_refused(self, tmp_path, phase, databases):
        _marker(tmp_path, phase, databases=databases)
        out = _check(tmp_path, LACKS_DOCS, fails=True)
        assert "bbbb2222 lacks database(s) docs, which an interrupted" in out
        assert "Nothing was changed" in out
        assert "canasta start -i site --force" in out

    def test_a_complete_one_that_never_had_it_is_refused(self, tmp_path):
        _marker(tmp_path, "databases", wiki="main", databases="main main_cargo")
        out = _check(tmp_path, (), fails=True, wiki="main", has=("main",),
                     instance=("main+main_cargo",),
                     _restore_target_wikis={"wiki_ids": ["main"]})
        assert "lacks database(s) main_cargo, which" in out

    @pytest.mark.parametrize("template, refused", [
        (None, False), (("main",), False), (("main", "docs"), True)])
    def test_a_full_restore_drops_what_the_snapshot_does_not_declare(
            self, tmp_path, template, refused):
        """Unless gitops declares it again."""
        _marker(tmp_path, "databases", databases="main docs")
        if template:
            (tmp_path / ".gitops-host").write_text("prod")
            (tmp_path / "wikis.yaml.template").write_text(
                _wikis(*template).replace("url: x", "url: {{wiki_url_x}}"))
        _check(tmp_path, (), fails=refused, has=("main",))

    def test_one_that_the_wiki_no_longer_declares_does_not_count(self, tmp_path):
        _marker(tmp_path, "databases", wiki="main", databases="main old_cargo")
        _check(tmp_path, (), fails=False, wiki="main")

    def test_an_old_record_does_not_refuse_the_same_snapshot(self, tmp_path):
        """It was taken before the instance declared the other database."""
        _marker(tmp_path, "databases", wiki="main", snapshot="aaaa11")
        _check(tmp_path, (), fails=False, restores="aaaa1111", wiki="main",
               has=("main",), instance=("main+main_cargo",))

    def test_a_snapshot_that_cannot_be_read_is_refused(self, tmp_path):
        out = _check(tmp_path, (), fails=True, wiki="main", restic={
            "rc": 1, "stdout": "", "stderr": "wrong password"})
        assert "Could not read config/wikis.yaml from snapshot bbbb2222" in out
        assert "wrong password" in out

    @pytest.mark.parametrize("phase, databases, tags, restores", [
        # Has them all.
        ("databases", "main docs", (), "bbbb2222"),
        ("databases", None, (), "bbbb2222"),
        # Lacks one that was not touched.
        ("databases", "main", LACKS_DOCS, "bbbb2222"),
        ("files", None, LACKS_DOCS, "bbbb2222"),
        ("databases", "main docs", ("INCOMPLETE", "missing-files"), "bbbb2222"),
        # The same snapshot again: it never had the database to import.
        ("databases", None, LACKS_DOCS, "aaaa1111"),
        # The databases are in, or the operator accepted them.
        ("restart-failed", "main docs", LACKS_DOCS, "bbbb2222"),
        ("accepted", "main docs", LACKS_DOCS, "bbbb2222"),
        (None, None, LACKS_DOCS, "bbbb2222")])
    def test_any_other_restore_goes_ahead(
            self, tmp_path, phase, databases, tags, restores):
        if phase:
            # As short as the operator may have typed it.
            _marker(tmp_path, phase, snapshot="aaaa11", databases=databases)
        _check(tmp_path, tags, fails=False, restores=restores)

    def test_an_old_record_of_one_wiki_is_only_about_that_wiki(self, tmp_path):
        _marker(tmp_path, "databases", wiki="main")
        _check(tmp_path, LACKS_DOCS, fails=False, wiki="main")

    @pytest.mark.parametrize("wiki, tags, has, begun", [
        (None, LACKS_DOCS, ("main+main_cargo", "docs"), "old main main_cargo"),
        (None, ("INCOMPLETE", "missing-db:main_two"),
         ("main+main_cargo+main_two", "docs"), "old main main_cargo docs"),
        ("main", (), ("main+main_cargo", "docs"), "old main main_cargo"),
        # Declared on this instance only after the snapshot was taken.
        ("main", (), ("main", "docs"), "old main"),
        # A snapshot that does not list the wiki.
        ("main", (), (), "old main main_cargo")])
    def test_the_record_names_them(self, tmp_path, wiki, tags, has, begun):
        """Those of an earlier restore stay on it until a restore completes."""
        _marker(tmp_path, "files", wiki=wiki or "(all wikis)")
        note = _slice(RESTORE_INSTANCE, "Note the databases this restore replaces",
                      "Mark the databases phase")
        started = {"ansible.builtin.set_fact": {"_restore_started_at": "now"}}
        read = {"ansible.builtin.slurp": {"src": str(tmp_path / MARKER)},
                "register": "_at_files"}
        files = {"ansible.builtin.include_tasks": "_restore_marker.yml",
                 "vars": {"restore_marker_phase": "files"}}
        show = {"ansible.builtin.debug": {
            "msg": "{{ (_at_files.content | b64decode).split() | join(' ') }}"}}
        # "old" is gone from every snapshot, so the check would refuse.
        skip = {"_restore_begun_dbs": ["old"]}
        out, _ = _check(
            tmp_path, tags, fails=False, has=has,
            instance=("main+main_cargo", "docs"),
            then=[{"ansible.builtin.set_fact": skip}, started, files, read,
                  show, *note], **({"wiki": wiki} if wiki else {}))
        assert "phase: files databases: old started" in out
        assert "phase: databases\ndatabases: %s\nstarted" % begun in (
            tmp_path / MARKER).read_text()

    def test_a_restore_that_touched_none_names_none(self, tmp_path):
        _play(tmp_path, [{"ansible.builtin.include_tasks": "_restore_marker.yml",
                          "vars": {"restore_marker_phase": "files"}}],
              _restore_started_at="now", _restore_begun_dbs=[])
        assert "databases" not in (tmp_path / MARKER).read_text()


class TestASafetySnapshotOfAHalfRestoredInstance:
    @pytest.mark.parametrize("phase, failures, tag", [
        ("files", [], "safety-before-restore,INCOMPLETE,half-restored"),
        ("databases", ["docs: not dumped"],
         "safety-before-restore,INCOMPLETE,half-restored,missing-db:docs"),
        ("restart-failed", [], "safety-before-restore"),
        (None, ["docs: not dumped"],
         "safety-before-restore,INCOMPLETE,missing-db:docs")])
    def test_it_is_tagged(self, tmp_path, phase, failures, tag):
        if phase:
            _marker(tmp_path, phase)
        block = _load(RESTORE_INSTANCE)[0]["block"]
        tasks = _slice(RESTORE, "Check for an interrupted restore",
                       "Note what the interrupted restore left half done")
        tasks += [t for t in block if t["name"] == "Tag the safety snapshot"]
        _, facts = _play(tmp_path, tasks, _backup_dump_failures=failures)
        assert facts["tag"] == tag

    def test_a_restore_of_it_says_what_it_is(self, tmp_path):
        out, _ = _check(tmp_path, ("INCOMPLETE", "half-restored"), fails=False)
        assert "INCOMPLETE: it was taken of a half-restored instance" in out
        assert "it lacks" not in out

    def test_both_lists_say_so(self, tmp_path):
        snaps = [_snapshot("cccc3333", "INCOMPLETE", "half-restored"),
                 _snapshot("dddd4444", "INCOMPLETE", "half-restored",
                           "missing-db:docs")]
        task = _load(os.path.join(BACKUP, "list.yml"))[-1]
        out, _ = _play(tmp_path, [task], _backup_list_table="INCOMPLETE",
                       _restic_result={"stdout": json.dumps(snaps)})
        fast = " ".join(backup.incomplete_warning(json.dumps(snaps)).split())
        for text in (out, fast):
            assert ("cccc3333 2026-12-29 00:00:00 taken of a half-restored "
                    "instance") in text
            assert ("dddd4444 2026-12-29 00:00:00 missing: docs; taken of a "
                    "half-restored instance") in text


class TestAScheduleChangedMeanwhile:
    def _change(self, tmp_path, command, **variables):
        tasks = [t for t in _load(os.path.join(
            COMPOSE, "backup_schedule_%s.yml" % command))
            # The crontab is this machine's.
            if "ansible.builtin.include_tasks" not in t]
        _play(tmp_path, tasks, **variables)

    @pytest.fixture
    def file(self, tmp_path):
        (tmp_path / "config").mkdir()
        return tmp_path / "config" / "backup-schedule.yml"

    def test_the_finished_restore_keeps_the_new_one(self, tmp_path, file):
        (tmp_path / STASH).write_text("cron_expression: 0 2 * * *\n")
        self._change(tmp_path, "set", cron_expression="0 5 * * *")
        assert (tmp_path / STASH).read_text() == file.read_text()
        assert "0 5 * * *" in file.read_text()

    def test_the_finished_restore_does_not_bring_a_removed_one_back(
            self, tmp_path, file):
        (tmp_path / STASH).write_text("cron_expression: 0 2 * * *\n")
        self._change(tmp_path, "remove")
        assert (tmp_path / STASH).read_text() == ""

    @pytest.mark.parametrize("phase, kept", [
        (None, "new"), ("starting", "new"), ("files", "old"),
        ("databases", "old")])
    def test_a_copy_without_an_interrupted_restore_is_replaced(
            self, tmp_path, file, phase, kept):
        (tmp_path / STASH).write_text("old")
        file.write_text("new")
        _play(tmp_path, _slice(
            RESTORE, "Read this host's backup schedule before the restore",
            "Park this host's backup schedule"),
            _restore_prior_phase=phase or "")
        assert (tmp_path / STASH).read_text() == kept

    def test_without_an_interrupted_restore_nothing_is_set_aside(
            self, tmp_path, file):
        self._change(tmp_path, "set", cron_expression="0 5 * * *")
        self._change(tmp_path, "remove")
        assert not (tmp_path / STASH).exists()
