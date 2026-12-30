"""The instance lock is held on the instance's own host.

A scheduled backup runs from the host's registry while a restore may be run
from another controller, so a lock in either one's config directory is
invisible to the other. For a remote instance the lock is held over ssh,
stood in for here by a script that runs the remote command locally.
"""

import argparse
import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import time

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
sys.path.insert(0, REPO_ROOT)

import canasta
import canasta_instance_lock as host_lock

HOLDER = r"""
import argparse, os, sys
sys.path.insert(0, %r)
import canasta
import canasta_instance_lock
canasta_instance_lock.HEARTBEAT = 1
if sys.argv[1] == "upgrade":
    locks = canasta.lock_for_upgrade(argparse.Namespace())
else:
    canasta.acquire_instance_lock(sys.argv[1], argparse.Namespace(id="demo"))
print("locked", flush=True)
os.execvp("sleep", ["sleep", "60"])
""" % REPO_ROOT


def _registry(tmp_path, name, instances):
    cfg = tmp_path / name
    cfg.mkdir()
    (cfg / "conf.json").write_text(json.dumps({"Instances": {
        iid: {"path": str(path), "orchestrator": "compose", "host": host}
        for iid, (path, host) in instances.items()}}))
    return cfg


@pytest.fixture
def inst(tmp_path):
    path = tmp_path / "inst"
    path.mkdir()
    return path


@pytest.fixture
def fake_ssh(tmp_path, monkeypatch):
    """ssh that runs the remote command here, or fails for host 'down'."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    ssh = bindir / "ssh"
    ssh.write_text('#!/bin/bash\n'
                   'n=$#; host="${@:n-1:1}"\n'
                   '[ "$host" = down ] && { echo "ssh: no route" >&2; exit 255; }\n'
                   # As OpenSSH does to the stderr it is given.
                   "python3 -c 'import os; os.set_blocking(2, False)'\n"
                   'echo "Welcome to the host"\n'
                   'exec sh -c "${@: -1}"\n')
    ssh.chmod(0o755)
    monkeypatch.setenv("PATH", "%s:%s" % (bindir, os.environ["PATH"]))


@pytest.fixture
def hold():
    """Start a run of `command` from the controller at `cfg`."""
    procs = []

    def start(cfg, command, code=HOLDER):
        proc = subprocess.Popen(
            [sys.executable, "-c", code, command], stdout=subprocess.PIPE,
            stderr=open(str(cfg) + ".err", "w"),
            env=dict(os.environ, CANASTA_CONFIG_DIR=str(cfg),
                     CANASTA_HOST_NAME=cfg.name))
        procs.append(proc)
        assert proc.stdout.readline() == b"locked\n"
        return proc

    yield start
    for proc in procs:
        proc.kill()
        proc.wait()


def _acquire(monkeypatch, cfg, command, **args):
    monkeypatch.setenv("CANASTA_CONFIG_DIR", str(cfg))
    return canasta.acquire_instance_lock(
        command, argparse.Namespace(**dict({"id": "demo"}, **args)))


def _refused(monkeypatch, capsys, cfg, command, **args):
    with pytest.raises(SystemExit) as exc:
        _acquire(monkeypatch, cfg, command, **args)
    return exc.value.code, capsys.readouterr().err


def _free(inst):
    with open(inst / host_lock.HOST_LOCK, "a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
    return True


def _wait_free(inst, seconds=10):
    deadline = time.time() + seconds
    while time.time() < deadline:
        if _free(inst):
            return True
        time.sleep(0.05)
    return False


@pytest.mark.parametrize("held,action", [
    ("backup_restore", "restore"), ("backup_create", "backup"),
    ("backup_purge", "backup purge"), ("backup_delete", "backup delete")])
def test_a_command_from_another_controller_is_refused(
        tmp_path, inst, hold, monkeypatch, capsys, held, action):
    one = _registry(tmp_path, "one", {"demo": (inst, "localhost")})
    two = _registry(tmp_path, "two", {"demo": (inst, "localhost")})
    proc = hold(one, held)
    for command in ("backup_create", "backup_purge", "restart"):
        code, err = _refused(monkeypatch, capsys, two, command)
        assert code == canasta.EXIT_INSTANCE_BUSY
        assert "a %s of instance 'demo' is in progress" % action in err
        assert "on one, process %d)" % proc.pid in err


@pytest.mark.usefixtures("fake_ssh")
class TestARemoteInstance:
    @pytest.fixture
    def controllers(self, tmp_path, inst):
        """The laptop reaches the instance over ssh; its host runs the
        schedule from a registry of its own."""
        return (_registry(tmp_path, "laptop", {"demo": (inst, "wikihost")}),
                _registry(tmp_path, "wikihost", {"demo": (inst, "localhost")}))

    def test_a_remote_restore_blocks_the_hosts_own_backup(
            self, controllers, hold, monkeypatch, capsys):
        laptop, wikihost = controllers
        hold(laptop, "backup_restore")
        code, err = _refused(monkeypatch, capsys, wikihost, "backup_create")
        assert code == canasta.EXIT_INSTANCE_BUSY
        assert "a restore of instance 'demo' is in progress" in err
        assert "on laptop" in err

    def test_the_hosts_own_backup_blocks_a_remote_restore(
            self, controllers, hold, monkeypatch, capsys):
        laptop, wikihost = controllers
        monkeypatch.setattr(host_lock, "RELEASE_LAG", 0.2)
        hold(wikihost, "backup_create")
        code, err = _refused(monkeypatch, capsys, laptop, "backup_restore")
        assert code == canasta.EXIT_INSTANCE_BUSY
        assert "a backup of instance 'demo' is in progress" in err
        assert "on wikihost" in err

    @pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGKILL])
    def test_the_lock_goes_when_the_run_is_killed(
            self, controllers, inst, hold, sig):
        proc = hold(controllers[0], "backup_create")
        assert not _free(inst)
        proc.send_signal(sig)
        proc.wait()
        assert _wait_free(inst)

    @staticmethod
    def _holder(inst):
        """The process that holds the lock on the instance's host."""
        return json.loads((inst / host_lock.HOST_LOCK).read_text())["pid"]

    def test_a_lost_lock_is_taken_again(self, controllers, inst, hold):
        proc = hold(controllers[0], "backup_restore")
        first = self._holder(inst)
        os.kill(first, signal.SIGKILL)
        assert _wait_free(inst)
        assert _wait(lambda: not _free(inst))
        assert self._holder(inst) != first
        time.sleep(2.5)
        assert not _free(inst) and proc.poll() is None
        proc.kill()
        proc.wait()
        assert _wait_free(inst)

    def test_a_run_stops_when_another_command_has_its_lock(
            self, controllers, inst, hold):
        laptop, _ = controllers
        proc = hold(laptop, "backup_restore")
        fd = self._lose_to_a_backup(inst)
        try:
            assert proc.wait(timeout=15) == -signal.SIGTERM
        finally:
            os.close(fd)
        err = (laptop.parent / "laptop.err").read_text()
        assert "another command (backup, started 12:00 on wikihost)" in err
        assert "This command stops" in err

    def test_a_command_that_is_already_done_stops_the_run_too(
            self, controllers, inst, hold):
        laptop, _ = controllers
        proc = hold(laptop, "backup_restore")
        os.close(self._lose_to_a_backup(inst))
        assert proc.wait(timeout=15) == -signal.SIGTERM
        assert "another command (backup" in (
            laptop.parent / "laptop.err").read_text()
        assert _wait_free(inst)

    def test_a_run_whose_messages_go_nowhere_stops_too(
            self, controllers, inst, hold):
        laptop, _ = controllers
        os.symlink("/dev/full", str(laptop) + ".err")
        proc = hold(laptop, "backup_restore")
        fd = self._lose_to_a_backup(inst)
        try:
            assert proc.wait(timeout=15) == -signal.SIGTERM
        finally:
            os.close(fd)

    def test_what_a_stopped_run_waits_for_stops_too(
            self, controllers, inst, hold, tmp_path):
        done = tmp_path / "done"
        wait = "subprocess.run(['sh', '-c', 'sleep 9; touch %s'])" % done
        last = 'os.execvp("sleep", ["sleep", "60"])'
        proc = hold(controllers[0], "backup_restore", code=HOLDER.replace(
            last, "import subprocess; " + wait))
        started = time.time()
        os.close(self._lose_to_a_backup(inst))
        assert proc.wait(timeout=8) == 143
        time.sleep(max(0, started + 10 - time.time()))
        assert not done.exists()

    def test_an_upgrade_goes_on_without_that_instance(
            self, controllers, inst, hold):
        laptop, _ = controllers
        proc = hold(laptop, "upgrade")
        fd = self._lose_to_a_backup(inst)
        lost = laptop / "locks" / "demo.lost"
        try:
            assert _wait(lost.exists)
            assert "another command (backup, started 12:00" in lost.read_text()
            time.sleep(1.5)
            assert proc.poll() is None
        finally:
            os.close(fd)
        # It may be working on the instance, so it takes the lock once free.
        assert _wait(lambda: not _free(inst), 30)
        proc.kill()
        proc.wait()
        # The next command starts without it.
        assert _wait_free(inst)
        hold(laptop, "restart")
        assert not lost.exists()

    def _lose_to_a_backup(self, inst):
        os.kill(self._holder(inst), signal.SIGKILL)
        fd, holder = host_lock.take(str(inst / host_lock.HOST_LOCK), {
            "command": "backup", "started": "12:00", "host": "wikihost"})
        assert holder is None
        return fd

    def test_a_host_only_run_locks_the_one_instance_there(
            self, controllers, inst, monkeypatch):
        fd = _acquire(monkeypatch, controllers[0], "backup_create",
                      id=None, host="wikihost")
        assert not _free(inst)
        os.close(fd)
        assert _wait_free(inst)

    def test_ansible_keeps_a_blocking_stderr(self, controllers, monkeypatch):
        """ansible-playbook refuses to start without one."""
        fd = _acquire(monkeypatch, controllers[0], "backup_create")
        blocking = os.get_blocking(2)
        os.set_blocking(2, True)
        os.close(fd)
        assert blocking

    def test_an_unreachable_host_stops_the_command(
            self, tmp_path, inst, monkeypatch, capsys):
        cfg = _registry(tmp_path, "ctl", {"demo": (inst, "down")})
        code, err = _refused(monkeypatch, capsys, cfg, "backup_create")
        assert code == 1
        assert "could not lock instance 'demo' on down: ssh: no route" in err

    def test_delete_goes_on_without_an_unreachable_host(
            self, tmp_path, inst, monkeypatch):
        cfg = _registry(tmp_path, "ctl", {"demo": (inst, "down")})
        assert _acquire(monkeypatch, cfg, "delete") is not None


def _wait(condition, seconds=15):
    deadline = time.time() + seconds
    while time.time() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return False


def _hold_on_host(inst, record, silence):
    with open(host_lock.__file__) as f:
        source = f.read()
    proc = subprocess.Popen(
        [sys.executable, "-c", source, str(inst), json.dumps(record), "1",
         str(silence)], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    return proc, json.loads(
        proc.stdout.readline()[len(host_lock.ANSWER):])


def test_a_run_replaces_its_own_holder_on_a_dead_connection(inst):
    """The host has not noticed yet that the first connection is gone."""
    first, answer = _hold_on_host(inst, {"command": "restore", "host": "a"}, 60)
    second, again = _hold_on_host(inst, {"command": "restore", "host": "a"}, 60)
    third, other = _hold_on_host(inst, {"command": "restore", "host": "b"}, 60)
    try:
        assert answer["held"] and again["held"] and not other["held"]
        assert first.wait(timeout=5) == -signal.SIGTERM
        assert second.poll() is None and not _free(inst)
    finally:
        for proc in (first, second, third):
            proc.kill()
            proc.wait()


@pytest.mark.usefixtures("fake_ssh")
def test_a_run_that_is_heard_from_keeps_its_lock(tmp_path, inst):
    cfg = _registry(tmp_path, "ctl", {"demo": (inst, "wikihost")})
    code = HOLDER.replace("HEARTBEAT = 1", "HEARTBEAT = 1\n"
                          "canasta_instance_lock.SILENCE = 3")
    proc = subprocess.Popen(
        [sys.executable, "-c", code, "backup_create"], stdout=subprocess.PIPE,
        env=dict(os.environ, CANASTA_CONFIG_DIR=str(cfg)))
    try:
        assert proc.stdout.readline() == b"locked\n"
        holder = json.loads((inst / host_lock.HOST_LOCK).read_text())["pid"]
        time.sleep(5)
        assert not _free(inst)
        assert json.loads(
            (inst / host_lock.HOST_LOCK).read_text())["pid"] == holder
    finally:
        proc.kill()
        proc.stdout.close()
        proc.wait()


def test_the_lock_outlasts_the_runs_own_connections():
    with open(os.path.join(REPO_ROOT, "canasta.py")) as f:
        interval, count = re.search(
            r'"-o ServerAliveInterval=(\d+) -o ServerAliveCountMax=(\d+)"',
            f.read()).groups()
    assert host_lock.SILENCE > int(interval) * int(count)


def test_a_holder_that_stops_hearing_from_the_controller_lets_go(inst):
    with open(host_lock.__file__) as f:
        source = f.read()
    proc = subprocess.Popen(
        [sys.executable, "-c", source, str(inst), "{}", "0", "1"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        assert host_lock.ANSWER.encode() in proc.stdout.readline()
        assert not _free(inst)
        assert proc.wait(timeout=10) == 0
        assert _free(inst)
    finally:
        proc.kill()
        proc.stdin.close()
        proc.stdout.close()
        proc.wait()


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGHUP, signal.SIGKILL])
def test_a_worker_that_outlives_the_run_does_not_keep_the_lock(
        tmp_path, inst, sig):
    """Ansible's workers have sessions of their own and inherit what the run
    has open."""
    cfg = _registry(tmp_path, "ctl", {"demo": (inst, "localhost")})
    code = HOLDER.replace(
        'os.execvp("sleep", ["sleep", "60"])',
        'os.execvp("sh", ["sh", "-c", "setsid sleep 30 & exec sleep 60"])')
    proc = subprocess.Popen(
        [sys.executable, "-c", code, "backup_create"], stdout=subprocess.PIPE,
        env=dict(os.environ, CANASTA_CONFIG_DIR=str(cfg)))
    try:
        assert proc.stdout.readline() == b"locked\n"
        time.sleep(0.5)
        assert not _free(inst)
        proc.send_signal(sig)
        proc.wait()
        assert _wait_free(inst, 5)
    finally:
        proc.kill()
        proc.stdout.close()


def test_an_instance_with_no_directory_is_left_to_the_command(
        tmp_path, monkeypatch):
    cfg = _registry(tmp_path, "ctl", {"demo": (tmp_path / "gone", "localhost")})
    assert _acquire(monkeypatch, cfg, "delete") is not None
    assert not (tmp_path / "gone").exists()


class TestTheBackupBeforeAMajorUpgrade:
    @pytest.fixture
    def run(self, monkeypatch, tmp_path, inst):
        cfg = _registry(tmp_path, "ctl", {"demo": (inst, "localhost")})
        monkeypatch.setenv("CANASTA_CONFIG_DIR", str(cfg))
        steps = []
        monkeypatch.setattr(
            canasta, "build_ansible_args",
            lambda pb, name, args, data, extra=None: list(extra))
        monkeypatch.setattr(
            canasta.subprocess, "call",
            lambda argv: steps.append((argv[0], _wait_free(inst, 2))) or 0)
        monkeypatch.setattr(canasta, "_call", canasta.subprocess.call)
        args = argparse.Namespace(dry_run=False, skip_backup=False, host=None)
        return lambda: canasta.before_major_upgrade(
            "ap", "upgrade", args, {}, 6), steps

    def test_it_holds_every_instance_only_while_it_runs(self, run, inst):
        go, steps = run
        assert go() is True
        assert dict(steps)["upgrade_backup_major"] is False
        assert dict(steps)["upgrade_preflight_major"] is True
        assert _wait_free(inst)

    def test_a_busy_instance_stops_the_move(
            self, run, tmp_path, inst, hold, capsys):
        go, steps = run
        hold(_registry(tmp_path, "other", {"demo": (inst, "localhost")}),
             "backup_create")
        with pytest.raises(SystemExit) as exc:
            go()
        assert exc.value.code == canasta.EXIT_INSTANCE_BUSY
        assert "did not move to 6.x" in capsys.readouterr().err
        assert "upgrade_backup_major" not in dict(steps)


def test_the_backups_of_a_major_move_stop_with_canasta(tmp_path):
    """canasta.py waits for that playbook instead of becoming it."""
    done = tmp_path / "done"
    code = ("import sys; sys.path.insert(0, %r); import canasta\n"
            "sys.exit(canasta._call([sys.executable, '-c', %r]) != -15)" % (
                REPO_ROOT, "import time; print('up', flush=True); "
                "time.sleep(4); open(%r, 'w')" % str(done)))
    proc = subprocess.Popen([sys.executable, "-c", code],
                            stdout=subprocess.PIPE)
    assert proc.stdout.readline() == b"up\n"
    proc.terminate()
    assert proc.wait(timeout=3) == 0
    proc.stdout.close()
    time.sleep(4)
    assert not done.exists()
