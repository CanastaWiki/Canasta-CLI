"""An interrupted restore must leave a record, and be visible carrying one.

`canasta backup restore` mutates an instance in stages — config files, then
databases, then a restart, then the backup schedule. The rescue that explains
a failed restart only fires when the restart *task* fails; a killed process
never reaches it. Two restores died mid-task on a dropped SSH connection,
leaving instances running on half-applied config that `canasta list` reported
as healthy.

The marker's presence is the record: a restore that finishes removes it.
"""
import contextlib
import os
import re
import subprocess
import sys

import jinja2
import pytest
import yaml

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, REPO_ROOT)

import canasta_instance_lock
from direct_commands import _helpers, info

RESTORE = os.path.join(REPO_ROOT, "roles", "backup", "tasks", "restore.yml")
RESTORE_INSTANCE = os.path.join(
    REPO_ROOT, "roles", "compose", "tasks", "restore_instance.yml")
MARKER_TASKS = os.path.join(
    REPO_ROOT, "roles", "backup", "tasks", "_restore_marker.yml")
MARKER_VARS = os.path.join(REPO_ROOT, "vars", "restore_marker.yml")
FINISH = os.path.join(REPO_ROOT, "roles", "backup", "tasks", "finish_restore.yml")
START = os.path.join(
    REPO_ROOT, "roles", "instance_lifecycle", "tasks", "start.yml")
RESTART = os.path.join(
    REPO_ROOT, "roles", "instance_lifecycle", "tasks", "restart.yml")


def _walk(tasks):
    for task in tasks or []:
        yield task
        for key in ("block", "rescue", "always"):
            for nested in _walk(task.get(key)):
                yield nested


def _tasks(path):
    with open(path) as fh:
        return list(_walk(yaml.safe_load(fh)))


def _named(path, name):
    for task in _tasks(path):
        if (task.get("name") or "") == name:
            return task
    return None


def _index(path, name):
    for i, task in enumerate(_tasks(path)):
        if (task.get("name") or "") == name:
            return i
    return -1


def _phases(path):
    return [t["vars"]["restore_marker_phase"]
            for t in _tasks(path)
            if "restore_marker_phase" in (t.get("vars") or {})]


class TestTheNameIsSharedWithThePythonSide:
    def test_ansible_and_the_cli_agree_on_the_filename(self):
        # _helpers.py cannot read Ansible vars, so the two are separate
        # definitions of one thing.
        with open(MARKER_VARS) as fh:
            assert yaml.safe_load(fh)["canasta_restore_marker"] == \
                _helpers.RESTORE_MARKER

    def test_they_agree_on_when_the_data_is_in_place(self):
        with open(MARKER_VARS) as fh:
            assert yaml.safe_load(fh)["canasta_restore_data_in_place"] == \
                _helpers.RESTORE_DATA_IN_PLACE

    def test_it_sits_outside_the_directories_a_restore_replaces(self):
        # config/ is removed and recopied wholesale, so a marker there would
        # be destroyed by the very operation it is tracking.
        assert "/" not in _helpers.RESTORE_MARKER
        assert _helpers.RESTORE_MARKER.startswith(".")


class TestTheMarkerTracksTheRestore:
    def test_it_is_written_before_anything_is_mutated(self):
        assert (_index(RESTORE, "Mark the restore as in flight")
                < _index(RESTORE, "Restore from snapshot"))

    def test_every_phase_boundary_is_recorded(self):
        recorded = set(_phases(RESTORE) + _phases(RESTORE_INSTANCE))
        for phase in ("starting", "files", "databases", "restart",
                      "restart-failed", "backup-schedule"):
            assert phase in recorded, "phase '%s' is not recorded" % phase

    def test_it_is_cleared_only_after_the_last_mutating_step(self):
        assert (_index(FINISH, "Clear the restore marker")
                > _index(FINISH, "Re-materialize this host's backup schedule") > -1)
        task = _named(FINISH, "Clear the restore marker")
        assert task["vars"]["restore_marker_clear"] is True

    def test_the_restore_finishes_through_the_shared_steps(self):
        assert (_index(RESTORE, "Mark the backup-schedule phase")
                < _index(RESTORE, "Finish the restore"))
        task = _named(RESTORE, "Finish the restore")
        assert task["ansible.builtin.include_tasks"] == "finish_restore.yml"
        assert task["vars"]["finish_restore_quiet"] is True

    def test_a_failed_restart_leaves_the_marker_in_place(self):
        # Restored but not running, and the backup schedule never
        # re-materialized: that is not a finished restore.
        task = _named(RESTORE, "Mark the restart as the phase that failed")
        assert task, "the rescue must record where it stopped"
        assert task["vars"]["restore_marker_phase"] == "restart-failed"

    def test_the_record_names_the_snapshot_and_the_target(self):
        content = str(_named(MARKER_TASKS, "Record the restore phase")
                      ["ansible.builtin.copy"]["content"])
        for field in ("_resolved_snapshot", "wiki", "restore_marker_phase",
                      "_restore_started_at"):
            assert field in content


def _finish_due(phase, **variables):
    task = _named(FINISH, "Decide whether a restore is waiting to finish")
    return _template(task["ansible.builtin.set_fact"]["_finish_restore_due"],
                     _marker(phase), **variables)


def _template(expression, marker, **variables):
    with open(MARKER_VARS) as fh:
        variables.update(yaml.safe_load(fh))
    env = jinja2.Environment()
    env.filters["b64decode"] = lambda value: value
    env.filters["bool"] = bool
    env.tests["search"] = lambda value, pattern: bool(re.search(pattern, value))
    return env.from_string(expression).render(
        _finish_restore_marker={"content": marker},
        _start_restore_marker={"content": marker}, **variables).strip() == "True"


def _marker(phase):
    return ("# An interrupted 'canasta backup restore'.\n"
            "snapshot: abc123\nwiki: (all wikis)\nphase: %s\n"
            "started: 2026-10-19T12:00:00Z\n" % phase)


class TestAFailedRestartIsFinishedByTheNextStart:
    """A restore whose restart fails has its data in place but never runs
    its last steps; the next successful start or restart runs them."""

    def test_start_and_restart_finish_it_after_the_containers_are_up(self):
        for path in (START, RESTART):
            finish = _named(path, "Finish a restore whose own restart failed")
            assert finish, path
            assert finish["ansible.builtin.include_tasks"].endswith(
                "/roles/backup/tasks/finish_restore.yml")
            assert (_index(path, "Start containers")
                    < _index(path, "Finish a restore whose own restart failed")), path

    def test_it_finishes_only_a_restore_whose_data_is_in_place(self):
        for phase in ("restart", "start", "restart-failed", "backup-schedule",
                      "accepted"):
            assert _finish_due(phase), phase
        for phase in ("starting", "files", "databases", "secrets"):
            assert not _finish_due(phase), phase

    @pytest.mark.parametrize("phase, restarts", [
        ("restart", True), ("start", False), ("restart-failed", False),
        ("accepted", False),
        ("backup-schedule", False), ("files", False), ("databases", False),
        (None, False)])
    def test_start_restarts_what_the_restore_did_not(self, phase, restarts):
        """The containers may still be the ones from before the restore, which
        a plain start leaves running."""
        due = _named(START, "Decide whether the restore still has to be restarted")
        due = _template(due["ansible.builtin.set_fact"]["_start_restarts"],
                        _marker(phase) if phase else "")
        assert due is restarts
        restart = _named(START, "Restart the instance with the restored state")
        assert restart["ansible.builtin.include_tasks"] == "restart.yml"
        assert restart["when"] == "_start_restarts | bool"
        plain = _named(START, "Start the instance")
        assert plain["when"] == "not (_start_restarts | bool)"
        assert [t["name"] for t in plain["block"]][0] == "Start containers"

    @pytest.mark.parametrize("before, after", [
        ("restart", "start"), ("restart-failed", "restart-failed"),
        ("accepted", "accepted"), (None, None)])
    def test_a_restart_records_that_the_old_containers_are_gone(
            self, tmp_path, before, after):
        name = "Record that the containers from before a restore are gone"
        assert (_index(RESTART, "Stop containers") < _index(RESTART, name)
                < _index(RESTART, "Start containers"))
        marker = tmp_path / _helpers.RESTORE_MARKER
        if before:
            marker.write_text(_marker(before))
        play = tmp_path / "play.yml"
        play.write_text(yaml.safe_dump([{
            "hosts": "localhost", "connection": "local", "gather_facts": False,
            "vars": {"ansible_python_interpreter": sys.executable,
                     "instance_path": str(tmp_path)},
            "vars_files": [MARKER_VARS], "tasks": [_named(RESTART, name)]}]))
        proc = subprocess.run(
            [os.path.join(os.path.dirname(sys.executable), "ansible-playbook"),
             "-i", "localhost,", str(play)], capture_output=True, text=True,
            cwd=tmp_path)
        assert proc.returncode == 0, proc.stdout
        assert (marker.read_text() if after else marker.exists()) == (
            _marker(after) if after else False)

    def test_a_restart_that_stopped_nothing_keeps_its_phase(self):
        failed = _named(RESTORE, "Mark the restart as the phase that failed")
        assert "_restart_past_old_containers" in failed["when"]

    def test_the_restores_own_restart_does_not_finish_it(self):
        """It runs restart.yml in the phase `restart` and has steps of its own
        left."""
        restart = _named(RESTORE, "Start the instance with the restored state")
        for phase in ("restart", "start"):
            assert not _finish_due(phase, **restart["vars"])
        assert "vars" not in _named(
            os.path.join(REPO_ROOT, "playbooks", "restart.yml"), "Restart instance")

    def test_every_step_waits_on_the_decision(self):
        for name in ("Read the parked backup schedule",
                     "Put back this host's backup schedule",
                     "Re-materialize this host's backup schedule",
                     "Remove the parked backup schedule",
                     "Clear the restore marker",
                     "Remove the parked database password",
                     "Report the finished restore"):
            assert "_finish_restore_due | bool" in str(
                _named(FINISH, name)["when"]), name

    def test_a_missing_marker_is_not_an_error(self):
        assert _named(FINISH, "Read the restore marker")["failed_when"] is False

    def test_the_failed_restart_names_the_command_that_finishes_it(self):
        msg = str(_named(RESTORE, "Report a restore that succeeded with a failed restart")
                  ["ansible.builtin.fail"]["msg"])
        assert "canasta start" in msg
        assert "backup schedule" in msg


class TestAnInterruptedRestoreIsReported:
    def test_the_next_restore_says_what_it_is_resuming_from(self):
        task = _named(RESTORE, "Report the interrupted restore this one is resuming from")
        assert task, "the operator had to reconstruct this from timestamps"
        assert "_restore_prior_marker.content" in str(task["when"])

    def test_a_missing_marker_is_not_an_error(self):
        # The common case is no marker at all.
        assert _named(RESTORE, "Check for an interrupted restore")["failed_when"] is False


class TestListAndStatusSurfaceIt:
    def test_list_flags_the_instance(self):
        detail = _helpers._make_detail(
            "demo", "h", "/p", "Docker", "RUNNING", [],
            _helpers.RESTORE_INTERRUPTED)
        assert "RESTORE INTERRUPTED" in detail["status"]
        assert "RUNNING" in detail["status"]

    def test_list_tells_a_running_restore_from_an_interrupted_one(self):
        detail = _helpers._make_detail(
            "demo", "h", "/p", "Docker", "RUNNING", [], _helpers.RESTORE_RUNNING)
        assert detail["status"] == "RUNNING  [RESTORE RUNNING]"

    def test_an_uninterrupted_instance_reads_exactly_as_before(self):
        detail = _helpers._make_detail("demo", "h", "/p", "Docker", "RUNNING", [])
        assert detail["status"] == "RUNNING"

    def test_the_remote_gather_costs_no_extra_ssh_round_trip(self):
        # list probes every instance concurrently; a second connection per
        # instance is what the batched script exists to avoid.
        import inspect
        src = inspect.getsource(_helpers._gather_instance_info)
        assert src.count("_ssh_run(") == 1
        assert "_restore_state_script(" in src

    def test_status_prints_the_marker_itself(self, capsys):
        info._print_restore_marker(
            "# comment\nsnapshot: abc123\nphase: databases")
        out = capsys.readouterr().out
        assert "INTERRUPTED" in out
        assert "snapshot: abc123" in out
        assert "phase: databases" in out
        assert "# comment" not in out
        assert "canasta backup restore" in out, "the message must name the way out"

    @pytest.mark.parametrize("phase", ["restart", "start", "restart-failed"])
    def test_status_says_start_finishes_a_restore_whose_data_is_in_place(
            self, capsys, phase):
        info._print_restore_marker(_marker(phase))
        out = capsys.readouterr().out
        assert "UNFINISHED" in out
        assert "half-applied" not in out
        assert "canasta start" in out
        assert "canasta backup restore" not in out

    @pytest.mark.parametrize("phase", ["files", "restart"])
    def test_status_advises_nothing_while_the_restore_runs(self, capsys, phase):
        info._print_restore_marker(_marker(phase), running=True)
        out = capsys.readouterr().out
        assert "Restore:      RUNNING" in out
        assert "phase: %s" % phase in out
        assert "canasta start" not in out
        assert "canasta backup restore" not in out

    def test_status_does_not_show_an_earlier_restore_as_the_running_one(self, capsys):
        info._print_restore_marker(_marker("databases"), running=True, earlier=True)
        out = capsys.readouterr().out
        assert "Restore:      RUNNING" in out
        assert "has changed nothing yet" in out
        assert "phase:" not in out and "abc123" not in out

    def test_status_says_nothing_without_a_marker(self, capsys):
        info._print_restore_marker(None)
        assert capsys.readouterr().out == ""

    def test_reading_a_marker_needs_no_path(self):
        assert _helpers._read_restore_marker("", "localhost") is None

    def test_reading_an_absent_marker_is_not_an_error(self, tmp_path):
        assert _helpers._read_restore_marker(str(tmp_path), "localhost") is None

    def test_reading_a_present_marker_returns_it(self, tmp_path):
        (tmp_path / _helpers.RESTORE_MARKER).write_text("phase: files\n")
        assert _helpers._read_restore_marker(
            str(tmp_path), "localhost") == "phase: files"


class TestWhetherTheRestoreStillRuns:
    """A restore holds the instance's command lock until it ends, however it
    ends."""

    @pytest.fixture(params=["local", "script"])
    def state(self, request, tmp_path):
        """What `status` reads here, and what `list` runs on another host."""
        if request.param == "local":
            return lambda: _helpers._restore_state(str(tmp_path), "localhost")[0]
        script = _helpers._restore_state_script(str(tmp_path)).replace(
            "/usr/bin/python3", sys.executable)
        return lambda: subprocess.run(
            ["sh", "-c", script], capture_output=True, text=True,
            check=True).stdout.partition("\n")[0] or None

    @contextlib.contextmanager
    def _held_by(self, tmp_path, command):
        fd, _ = canasta_instance_lock.take(
            str(tmp_path / canasta_instance_lock.HOST_LOCK), {"command": command})
        try:
            yield
        finally:
            os.close(fd)

    def test_it_runs_while_it_holds_the_lock(self, tmp_path, state):
        (tmp_path / _helpers.RESTORE_MARKER).write_text(_marker("files"))
        with self._held_by(tmp_path, "restore"):
            assert state() == _helpers.RESTORE_RUNNING
        assert state() == _helpers.RESTORE_INTERRUPTED

    def test_another_command_is_not_taken_for_it(self, tmp_path, state):
        (tmp_path / _helpers.RESTORE_MARKER).write_text(_marker("files"))
        with self._held_by(tmp_path, "start"):
            assert state() == _helpers.RESTORE_INTERRUPTED

    def test_an_instance_never_locked(self, tmp_path, state):
        (tmp_path / _helpers.RESTORE_MARKER).write_text(_marker("files"))
        assert state() == _helpers.RESTORE_INTERRUPTED
        assert not (tmp_path / canasta_instance_lock.HOST_LOCK).exists()

    def test_nothing_without_a_marker(self, tmp_path, state):
        with self._held_by(tmp_path, "restore"):
            assert state() is None

    @pytest.mark.parametrize("earlier", [True, False])
    def test_it_knows_the_record_of_an_earlier_restore(self, tmp_path, earlier):
        """A repeated restore leaves it until it changes something."""
        marker = tmp_path / _helpers.RESTORE_MARKER
        marker.write_text(_marker("databases"))
        with self._held_by(tmp_path, "restore"):
            taken = os.stat(tmp_path / canasta_instance_lock.HOST_LOCK).st_mtime
            os.utime(marker, (taken, taken + (-5 if earlier else 5)))
            assert _helpers._restore_state(str(tmp_path), "localhost") == (
                _helpers.RESTORE_RUNNING, earlier)


class TestTheConnectionIsKeptAlive:
    def test_ssh_sends_keepalives(self):
        # Neither ssh nor sshd does by default, and a restore can spend tens
        # of minutes inside one task with no traffic on the connection.
        with open(os.path.join(REPO_ROOT, "ansible.cfg")) as fh:
            cfg = fh.read()
        assert "ServerAliveInterval=30" in cfg
        assert "ServerAliveCountMax=" in cfg
