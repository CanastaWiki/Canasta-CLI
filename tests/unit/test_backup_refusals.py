"""What `backup create` checks besides the instance lock.

It refuses a half-restored instance and one where a killed run's work is
still going, tags a snapshot whose dump vanished, and clears a stale restic
lock instead of failing every run after it.
"""

import os
import subprocess
import sys

import pytest
import yaml

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
COMMON = os.path.join(REPO_ROOT, "roles", "common")
BACKUP = os.path.join(REPO_ROOT, "roles", "backup", "tasks")
TASKS = os.path.join(REPO_ROOT, "roles", "compose", "tasks")
sys.path.insert(0, REPO_ROOT)

import canasta_instance_lock as host_lock


def _walk(tasks):
    for task in tasks or []:
        yield task
        for key in ("block", "rescue", "always"):
            yield from _walk(task.get(key))


def _tasks(path):
    with open(path) as handle:
        return list(_walk(yaml.safe_load(handle)))


def _names(path):
    return [t.get("name") for t in _tasks(path)]


def _includes(path):
    return [str(t.get("ansible.builtin.include_tasks", "")) for t in _tasks(path)]


@pytest.fixture
def runtime(tmp_path):
    """A container runtime whose `ps` lists what the test put in ps.out."""
    script = tmp_path / "runtime"
    script.write_text('#!/bin/sh\necho "$@" >> %s/calls\n'
                      '[ "$1" = ps ] && cat %s/ps.out\nexit 0\n'
                      % (tmp_path, tmp_path))
    script.chmod(0o755)
    (tmp_path / "ps.out").write_text("")
    return str(script)


def _play(tmp_path, tasks, **play_vars):
    inst = tmp_path / "inst"
    inst.mkdir(exist_ok=True)
    play = tmp_path / "play.yml"
    play.write_text(yaml.safe_dump([{
        "hosts": "localhost", "connection": "local", "gather_facts": False,
        "vars": dict({"ansible_python_interpreter": sys.executable,
                      "canasta_root": REPO_ROOT, "instance_id": "mysite",
                      "instance_path": str(inst)}, **play_vars),
        "vars_files": [os.path.join(REPO_ROOT, "vars", "restore_marker.yml"),
                       os.path.join(REPO_ROOT, "vars", "instance_lock.yml")],
        "tasks": tasks}]))
    env = dict(os.environ, ANSIBLE_NOCOLOR="1", ANSIBLE_LOCALHOST_WARNING="0",
               ANSIBLE_STDOUT_CALLBACK="default",
               ANSIBLE_ASYNC_DIR=str(tmp_path / "async"),
               ANSIBLE_LIBRARY=os.path.join(COMMON, "library"),
               ANSIBLE_MODULE_UTILS=os.path.join(COMMON, "module_utils"),
               ANSIBLE_FILTER_PLUGINS=os.path.join(REPO_ROOT, "filter_plugins"))
    playbook = os.path.join(os.path.dirname(sys.executable), "ansible-playbook")
    proc = subprocess.run([playbook, "-i", "localhost,", str(play)],
                          capture_output=True, text=True, env=env, cwd=tmp_path)
    return proc.returncode, proc.stdout + proc.stderr


class TestAnUnfinishedRestore:
    REFUSE = os.path.join(BACKUP, "_refuse_unfinished_restore.yml")

    def _run(self, tmp_path, phase, wiki="(all wikis)"):
        inst = tmp_path / "inst"
        inst.mkdir()
        if phase:
            (inst / ".canasta-restore-in-progress").write_text(
                "snapshot: abc12345\nwiki: %s\nphase: %s\n" % (wiki, phase))
        return _play(tmp_path, [{"ansible.builtin.include_tasks": self.REFUSE}])

    @pytest.mark.parametrize("phase", ["starting", "files", "databases"])
    def test_a_half_restored_instance_is_sent_back_to_the_restore(
            self, tmp_path, phase):
        rc, out = self._run(tmp_path, phase)
        assert rc != 0, out
        assert "a restore of instance 'mysite' did not finish" in out
        assert "canasta backup restore -i mysite -s abc12345'" in out
        assert "canasta start -i mysite --force'" in out

    def test_a_single_wiki_restore_is_repeated_for_that_wiki(self, tmp_path):
        """Without -w it would replace the whole instance."""
        rc, out = self._run(tmp_path, "databases", wiki="docs")
        assert rc != 0, out
        assert "canasta backup restore -i mysite -s abc12345 -w docs'" in out

    @pytest.mark.parametrize("phase", [
        "restart", "start", "restart-failed", "backup-schedule", "accepted"])
    def test_a_restore_with_its_data_in_place_is_finished_by_start(
            self, tmp_path, phase):
        rc, out = self._run(tmp_path, phase)
        assert rc != 0, out
        assert "canasta start -i mysite" in out
        assert "canasta backup restore" not in out

    def test_no_marker_lets_the_backup_go_on(self, tmp_path):
        rc, out = self._run(tmp_path, None)
        assert rc == 0, out

    def test_create_checks_before_it_touches_the_dump_folder(self):
        path = os.path.join(BACKUP, "create.yml")
        includes = _includes(path)
        stage = next(i for i, t in enumerate(includes)
                     if "backup_stage_db_dumps.yml" in t)
        assert includes.index("_refuse_unfinished_restore.yml") < stage
        assert includes.index("_refuse_leftover_work.yml") < stage

    def test_a_restore_is_not_refused_by_its_own_marker(self):
        assert "_refuse_unfinished_restore.yml" not in _includes(
            os.path.join(BACKUP, "restore.yml"))


class TestLeftoverWork:
    REFUSE = os.path.join(BACKUP, "_refuse_leftover_work.yml")

    def _run(self, tmp_path, runtime):
        return _play(tmp_path, [{"ansible.builtin.include_tasks": self.REFUSE}],
                     inspect_command=runtime)

    def test_nothing_left_lets_the_command_go_on(self, tmp_path, runtime):
        rc, out = self._run(tmp_path, runtime)
        assert rc == 0, out

    def test_a_dump_still_running_is_refused(self, tmp_path, runtime):
        """The hold is the one the dumps and imports take, run for real."""
        with open(os.path.join(REPO_ROOT, "vars", "instance_lock.yml")) as f:
            hold = yaml.safe_load(f)["canasta_hold_work_lock"]
        inst = tmp_path / "inst"
        inst.mkdir()
        cmd = hold.replace("{{ (instance_path ~ '/' ~ canasta_work_lock) | quote }}",
                           str(inst / ".canasta-work-lock"))
        assert "{{" not in cmd
        proc = subprocess.Popen(["sh", "-c", cmd + " echo on; exec sleep 60"],
                                stdout=subprocess.PIPE)
        try:
            assert proc.stdout.readline() == b"on\n"
            rc, out = self._run(tmp_path, runtime)
            assert rc != 0, out
            assert "still running" in out and "canasta restart -i mysite" in out
        finally:
            proc.kill()
            proc.stdout.close()
            proc.wait()
        rc, out = self._run(tmp_path, runtime)
        assert rc == 0, out

    def test_a_restic_container_still_running_is_refused(self, tmp_path, runtime):
        (tmp_path / "ps.out").write_text("0123456789ab\n")
        rc, out = self._run(tmp_path, runtime)
        assert rc != 0, out
        assert "0123456789ab" in out
        assert "label=canasta.backup=%s" % (tmp_path / "inst") in \
            (tmp_path / "calls").read_text()

    @pytest.mark.parametrize("name, tasks", [
        ("restore_instance.yml", ["Clear backup volume before restore",
                                  "Copy files from volume to host",
                                  "Copy single wiki's files from volume to host"]),
        ("run_backup.yml", ["Build and run staging container"]),
    ])
    def test_the_copies_carry_the_label_too(self, name, tasks):
        """A killed command does not stop its containers."""
        found = {}

        def walk(items):
            for t in items:
                found[t.get("name")] = t
                walk(t.get("block", []))

        walk(_tasks(os.path.join(TASKS, name)))
        for task in tasks:
            t = found[task]
            cmd = (t.get("ansible.builtin.shell")
                   or t["ansible.builtin.command"])["cmd"]
            assert "--label {{ ('canasta.backup=' ~ instance_path) | quote }}" in cmd, task

    def test_restore_checks_before_it_changes_anything(self):
        path = os.path.join(BACKUP, "restore.yml")
        assert "_refuse_leftover_work.yml" in _includes(path)
        assert (_includes(path).index("_refuse_leftover_work.yml")
                < _includes(path).index("_recover_dbpass.yml"))

    def test_dumps_and_imports_hold_the_work_lock(self):
        for name, task_name in (
                ("backup_dump_db_group.yml", "Dump the database group"),
                ("restore_instance.yml", "Import each wiki database dump")):
            task = next(t for t in _tasks(os.path.join(TASKS, name))
                        if t.get("name") == task_name)
            assert task["vars"]["rx_cmd"].startswith(
                "{{ canasta_hold_work_lock }}")


class TestADumpThatDisappeared:
    CHECK = os.path.join(BACKUP, "_check_dumps.yml")

    def _run(self, tmp_path, present, failures=()):
        dumps = tmp_path / "inst" / "config" / "backup"
        dumps.mkdir(parents=True)
        for wiki in present:
            (dumps / ("db_%s.sql" % wiki)).write_text("-- dump\n")
        return _play(
            tmp_path,
            [{"ansible.builtin.include_tasks": self.CHECK},
             {"ansible.builtin.debug": {
                 "msg": "FAILURES={{ _backup_dump_failures | join('|') }}."}}],
            _backup_wikis={"db_groups": [
                {"wiki": "main", "databases": ["main", "main_cargo"]},
                {"wiki": "docs", "databases": ["docs"]}]},
            _backup_dump_failures=list(failures))

    GONE = "its dump disappeared before the snapshot was taken"

    def test_every_dump_present_adds_nothing(self, tmp_path):
        rc, out = self._run(tmp_path, ["main", "docs"])
        assert rc == 0 and "FAILURES=." in out, out

    def test_each_database_of_a_missing_dump_is_recorded(self, tmp_path):
        rc, out = self._run(tmp_path, ["docs"])
        assert rc == 0, out
        assert "FAILURES=main: %s|main_cargo: %s." % (self.GONE, self.GONE) in out

    def test_a_database_that_failed_to_dump_is_not_recorded_twice(self, tmp_path):
        rc, out = self._run(tmp_path, ["main"], ["docs: boom"])
        assert rc == 0 and "FAILURES=docs: boom." in out, out

    def test_create_checks_after_everything_else_and_then_tags(self):
        path = os.path.join(BACKUP, "create.yml")
        names, includes = _names(path), _includes(path)
        tag = names.index("Tag a snapshot that is missing databases")
        assert names.index("Add custom build inputs to staging") \
            < includes.index("_check_dumps.yml") < tag
        assert tag + 1 == names.index("Create backup snapshot")


RESTIC = r"""#!/bin/bash
# `docker run ... <image> --cache-dir DIR <restic command>`
d=%s
while [ "$1" != --cache-dir ]; do shift; done; shift 2
echo "$*" >> $d/calls
case "$1" in
  unlock) if [ -e $d/denied ]; then
            echo "Remove(<lock/05ab>) failed: not authorized: s3:DeleteObject"
            echo "stack trace"; exit 1; fi >&2
          [ -e $d/live ] || rm -f $d/locked; exit 0;;
  *) [ -e $d/locked ] && { echo "repository is already locked" >&2; exit 11; }
     [ -e $d/broken ] && { echo "boom" >&2; exit 1; }
     echo "[]"; exit 0;;
esac
"""


class TestAStaleResticLock:
    def _run(self, tmp_path, *state):
        for name in state:
            (tmp_path / name).write_text("")
        docker = tmp_path / "docker"
        docker.write_text(RESTIC % tmp_path)
        docker.chmod(0o755)
        (tmp_path / "inst").mkdir()
        (tmp_path / "inst" / ".env").write_text(
            "RESTIC_REPOSITORY=s3:x\nRESTIC_PASSWORD=y\n")
        task = next(t for t in _tasks(os.path.join(TASKS, "run_backup.yml"))
                    if t.get("name") == "Run restic container")
        rc, out = _play(
            tmp_path,
            [task, {"ansible.builtin.debug": {
                "msg": "RC={{ _compose_restic_result.rc }} "
                       "OUT={{ _compose_restic_result.stdout }} "
                       "ERR={{ _compose_restic_result.stderr }}"}}],
            inspect_command=str(docker), restic_image="restic",
            backup_args=["forget", "--prune"], _backup_sources={},
            _bvol="vol", _backup_local_repo="", _backup_tee="")
        assert rc == 0, out
        return out, (tmp_path / "calls").read_text().splitlines()

    def test_an_unlocked_repository_is_not_touched(self, tmp_path):
        out, calls = self._run(tmp_path)
        assert "RC=0 OUT=[]" in out
        assert calls == ["forget --prune"]

    def test_a_stale_lock_is_removed_and_the_command_repeated(self, tmp_path):
        out, calls = self._run(tmp_path, "locked")
        assert "RC=0 OUT=[]" in out
        assert calls == ["forget --prune", "unlock", "forget --prune"]

    def test_a_live_lock_is_respected(self, tmp_path):
        out, calls = self._run(tmp_path, "locked", "live")
        assert "RC=11" in out and "already locked" in out
        assert calls == ["forget --prune", "unlock", "forget --prune"]

    def test_a_lock_that_cannot_be_removed_says_why(self, tmp_path):
        out, calls = self._run(tmp_path, "locked", "denied")
        assert "RC=11" in out
        assert "s3:DeleteObject" in out and "permission to delete" in out
        assert "stack trace" not in out
        assert calls == ["forget --prune", "unlock"]

    def test_any_other_failure_is_not_retried(self, tmp_path):
        out, calls = self._run(tmp_path, "broken")
        assert "RC=1 " in out
        assert calls == ["forget --prune"]


def test_the_lock_files_stay_out_of_gitops():
    with open(os.path.join(REPO_ROOT, "vars", "instance_lock.yml")) as f:
        work_lock = yaml.safe_load(f)["canasta_work_lock"]
    with open(os.path.join(REPO_ROOT, "roles", "gitops", "files",
                           "gitignore.default")) as f:
        rules = f.read().splitlines()
    assert host_lock.HOST_LOCK in rules and work_lock in rules
