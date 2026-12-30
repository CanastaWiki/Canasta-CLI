"""Each host keeps its own backup schedule.

config/backup-schedule.yml is the schedule a host's crontab is
re-materialized from. Gitops does not share it, a pull keeps this host's
copy, and a restore puts this host's schedule back over the snapshot's, so
a host that shares another host's repository or restores its snapshot does
not run that host's backups into the repository its own .env names.

The crontab itself is not written here: re-materializing it writes a real
host crontab, which the CI integration suite skips. The tasks around it run
for real against temporary directories and git repositories.
"""

import os
import shutil
import subprocess
import sys

import yaml


REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
TASKS = os.path.join(REPO_ROOT, "roles", "compose", "tasks")
PULL = os.path.join(REPO_ROOT, "roles", "gitops", "tasks", "_pull.yml")
REMATERIALIZE = os.path.join(TASKS, "backup_schedule_rematerialize.yml")
SCHEDULE_SET = os.path.join(TASKS, "backup_schedule_set.yml")
SCHEDULE_REMOVE = os.path.join(TASKS, "backup_schedule_remove.yml")
SCHEDULE_READ = os.path.join(TASKS, "backup_schedule_read.yml")
GITIGNORE = os.path.join(REPO_ROOT, "roles", "gitops", "files", "gitignore.default")
REFRESH = os.path.join(REPO_ROOT, "roles", "gitops", "tasks", "refresh_gitignore.yml")
RESTORE = os.path.join(REPO_ROOT, "roles", "backup", "tasks", "restore.yml")
FINISH = os.path.join(REPO_ROOT, "roles", "backup", "tasks", "finish_restore.yml")
MARKER_VARS = os.path.join(REPO_ROOT, "vars", "restore_marker.yml")

STASH = ".canasta-restore-backup-schedule"
HOST = "cron_expression: 0 2 * * *\n"
SNAPSHOT = "cron_expression: 30 4 * * 0\n"


def _tasks(path):
    with open(path) as f:
        return yaml.safe_load(f)


def _walk(tasks):
    for task in tasks or []:
        yield task
        for key in ("block", "rescue", "always"):
            yield from _walk(task.get(key))


def _named(path, name):
    return next(t for t in _walk(_tasks(path)) if t.get("name") == name)


def _includes(task):
    inc = task.get("ansible.builtin.include_tasks") or task.get("include_tasks")
    if isinstance(inc, dict):
        return inc.get("file", "")
    return inc or ""


def _play(tmp_path, tasks, **variables):
    play = tmp_path / "play.yml"
    play.write_text(yaml.safe_dump([{
        "hosts": "localhost", "connection": "local", "gather_facts": False,
        "vars": dict({"ansible_python_interpreter": sys.executable,
                      "canasta_root": REPO_ROOT,
                      "canasta_restore_schedule_stash": STASH,
                      "instance_id": "site"}, **variables),
        "tasks": tasks,
    }]))
    playbook = os.path.join(os.path.dirname(sys.executable), "ansible-playbook")
    proc = subprocess.run(
        [playbook, "-i", "localhost,", str(play)], capture_output=True,
        text=True, cwd=tmp_path,
        env=dict(os.environ, ANSIBLE_NOCOLOR="1", ANSIBLE_LOCALHOST_WARNING="0"))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return proc.stdout


def _git(cwd, *args):
    return subprocess.run(
        ["git", "-c", "user.email=t@example.com", "-c", "user.name=t", *args],
        cwd=cwd, capture_output=True, text=True, check=True).stdout


def _instance(tmp_path, schedule=None):
    inst = tmp_path / "inst"
    (inst / "config").mkdir(parents=True)
    if schedule is not None:
        (inst / "config" / "backup-schedule.yml").write_text(schedule)
    return inst


def _schedule(inst):
    path = inst / "config" / "backup-schedule.yml"
    return path.read_text() if path.exists() else None


class TestGitops:
    def test_the_schedule_is_gitignored(self, tmp_path):
        shutil.copy(GITIGNORE, tmp_path / ".gitignore")
        _git(tmp_path, "init", "-q")
        assert subprocess.run(
            ["git", "check-ignore", "-q", "config/backup-schedule.yml"],
            cwd=tmp_path).returncode == 0

    def test_set_and_remove_do_not_stage_it(self):
        for path in (SCHEDULE_SET, SCHEDULE_REMOVE, SCHEDULE_READ):
            with open(path) as f:
                text = f.read()
            assert "stage_backup_schedule" not in text, path
            assert "_stage_tracked_paths" not in text, path
        assert not os.path.exists(os.path.join(
            REPO_ROOT, "roles", "gitops", "tasks", "stage_backup_schedule.yml"))

    def test_upgrade_untracks_a_shared_schedule(self, tmp_path):
        inst = _instance(tmp_path, HOST)
        (inst / ".gitignore").write_text(".env\n")
        _git(inst, "init", "-q")
        _git(inst, "add", "-A")
        _git(inst, "commit", "-q", "-m", "init")
        (inst / ".gitops-host").write_text("prod\n")
        out = _play(tmp_path, [{"ansible.builtin.include_tasks": REFRESH}],
                    instance_path=str(inst))
        assert _git(inst, "ls-files", "config/backup-schedule.yml") == ""
        assert _schedule(inst) == HOST
        assert sorted(_git(inst, "diff", "--cached", "--name-status").split(
            "\n")[:-1]) == ["D\tconfig/backup-schedule.yml", "M\t.gitignore"]
        assert "config/backup-schedule.yml is no longer tracked" in out

    def test_an_untracked_schedule_is_left_alone(self, tmp_path):
        inst = _instance(tmp_path, HOST)
        shutil.copy(GITIGNORE, inst / ".gitignore")
        _git(inst, "init", "-q")
        _git(inst, "add", "-A")
        _git(inst, "commit", "-q", "-m", "init")
        (inst / ".gitops-host").write_text("prod\n")
        out = _play(tmp_path, [{"ansible.builtin.include_tasks": REFRESH}],
                    instance_path=str(inst))
        assert "no longer tracked" not in out
        assert _schedule(inst) == HOST


class TestPull:
    def _pull(self, tmp_path, inst, pulled):
        """Run the pull's read and put-back around `pulled`, which stands
        in for what the pull did to this host's file."""
        return _play(tmp_path, [
            _named(PULL, "Read this host's backup schedule"),
            pulled,
            _named(PULL, "Put back this host's backup schedule"),
        ], instance_path=str(inst))

    def test_a_pull_that_untracks_it_keeps_this_hosts_copy(self, tmp_path):
        inst = _instance(tmp_path, HOST)
        self._pull(tmp_path, inst, {"ansible.builtin.file": {
            "path": str(inst / "config" / "backup-schedule.yml"),
            "state": "absent"}})
        assert _schedule(inst) == HOST

    def test_a_pull_cannot_replace_this_hosts_schedule(self, tmp_path):
        inst = _instance(tmp_path, HOST)
        self._pull(tmp_path, inst, {"ansible.builtin.copy": {
            "dest": str(inst / "config" / "backup-schedule.yml"),
            "content": SNAPSHOT}})
        assert _schedule(inst) == HOST

    def test_a_host_without_a_schedule_gets_none(self, tmp_path):
        inst = _instance(tmp_path)
        self._pull(tmp_path, inst, {"ansible.builtin.debug": {"msg": "pulled"}})
        assert _schedule(inst) is None

    def test_a_pull_no_longer_rematerializes_the_schedule(self):
        assert not [t for t in _walk(_tasks(PULL))
                    if "backup_schedule_rematerialize.yml" in _includes(t)]

    def test_the_schedule_is_put_back_after_the_local_changes(self):
        pull = next(t for t in _tasks(PULL)
                    if t.get("name") == "Pull with local changes carried through")
        names = [t["name"] for t in pull["always"]]
        assert names == ["Put back the local changes",
                         "Put back this host's backup schedule"]
        names = [t.get("name") for t in _tasks(PULL)]
        assert names.index("Read this host's backup schedule") < names.index(
            "Pull with local changes carried through")


class TestRestore:
    PARK = ["Read this host's backup schedule before the restore",
            "Park this host's backup schedule"]

    def _park(self, tmp_path, inst, phase="", **variables):
        return _play(tmp_path, [_named(RESTORE, n) for n in self.PARK],
                     instance_path=str(inst), _restore_prior_phase=phase,
                     **variables)

    def _finish(self, tmp_path, inst):
        return _play(tmp_path, [
            _named(FINISH, "Read the parked backup schedule"),
            _named(FINISH, "Put back this host's backup schedule"),
        ], instance_path=str(inst), _finish_restore_due=True,
            _finish_restore_snapshot="abc123")

    def test_the_stash_name_is_shared(self):
        assert _tasks(MARKER_VARS)["canasta_restore_schedule_stash"] == STASH

    def test_this_hosts_schedule_is_parked(self, tmp_path):
        inst = _instance(tmp_path, HOST)
        self._park(tmp_path, inst)
        assert (inst / STASH).read_text() == HOST
        assert oct((inst / STASH).stat().st_mode & 0o777) == "0o600"

    def test_no_schedule_is_parked_as_empty(self, tmp_path):
        inst = _instance(tmp_path)
        self._park(tmp_path, inst)
        assert (inst / STASH).read_text() == ""

    def test_an_interrupted_restores_stash_is_kept(self, tmp_path):
        """By now config/ may hold the snapshot's schedule."""
        inst = _instance(tmp_path, SNAPSHOT)
        (inst / STASH).write_text(HOST)
        self._park(tmp_path, inst, phase="files")
        assert (inst / STASH).read_text() == HOST

    def test_a_single_wiki_restore_parks_nothing(self, tmp_path):
        inst = _instance(tmp_path, HOST)
        self._park(tmp_path, inst, wiki="docs")
        assert not (inst / STASH).exists()

    def test_this_hosts_schedule_replaces_the_snapshots(self, tmp_path):
        inst = _instance(tmp_path, SNAPSHOT)
        (inst / STASH).write_text(HOST)
        out = self._finish(tmp_path, inst)
        assert _schedule(inst) == HOST
        assert ("Snapshot abc123 has a backup schedule ('30 4 * * 0') that "
                "this restore did not install: each host keeps its own, and "
                "this host keeps its own schedule. To run that schedule here, "
                "use 'canasta backup schedule set -i site'.") in out

    def test_a_host_without_a_schedule_does_not_get_the_snapshots(self, tmp_path):
        inst = _instance(tmp_path, SNAPSHOT)
        (inst / STASH).write_text("")
        out = self._finish(tmp_path, inst)
        assert _schedule(inst) is None
        assert "this host keeps none." in out

    def test_the_same_schedule_is_not_reported(self, tmp_path):
        inst = _instance(tmp_path, HOST)
        (inst / STASH).write_text(HOST)
        out = self._finish(tmp_path, inst)
        assert _schedule(inst) == HOST
        assert "did not install" not in out

    def test_without_a_stash_the_file_is_left_alone(self, tmp_path):
        """A single-wiki restore leaves config/backup-schedule.yml alone."""
        inst = _instance(tmp_path, HOST)
        out = self._finish(tmp_path, inst)
        assert _schedule(inst) == HOST
        assert "did not install" not in out

    def test_the_schedule_is_put_back_before_it_is_rematerialized(self):
        names = [t.get("name") for t in _tasks(FINISH)]
        assert names.index("Put back this host's backup schedule") < names.index(
            "Re-materialize this host's backup schedule") < names.index(
            "Remove the parked backup schedule") < names.index(
            "Clear the restore marker")

    def test_a_restore_that_changed_nothing_drops_the_stash(self):
        removal = _named(RESTORE,
                         "Remove the schedule parked by a restore that changed nothing")
        assert removal["ansible.builtin.file"]["path"].endswith(
            "canasta_restore_schedule_stash }}")


class TestRematerialize:
    def test_it_applies_when_present_and_unapplies_when_absent(self):
        tasks = _tasks(REMATERIALIZE)
        apply = [t for t in tasks if "backup_schedule_apply.yml" in _includes(t)]
        unapply = [t for t in tasks if "backup_schedule_unapply.yml" in _includes(t)]
        assert apply and unapply
        assert "cron_expression" in str(apply[0].get("when", ""))
        assert "not _sched_state.stat.exists" in str(unapply[0].get("when", ""))

    def test_it_carries_the_retention_policy_through(self):
        """config/backup-schedule.yml is where the policy round-trips. If
        rematerialize does not read it back, a restore rewrites the crontab
        with the purge silently dropped and snapshots accumulate."""
        apply = [t for t in _tasks(REMATERIALIZE)
                 if "backup_schedule_apply.yml" in _includes(t)]
        assert "_sched_state_data.retention" in apply[0]["vars"]["retention"]

    def test_set_persists_the_policy_it_was_given(self):
        copies = [t["ansible.builtin.copy"] for t in _tasks(SCHEDULE_SET)
                  if "ansible.builtin.copy" in t]
        content = str(copies[0].get("content"))
        assert "retention" in content and "_retention_policy" in content
