"""The per-instance command lock, held on the instance's own host.

An flock on a file in the instance directory, so every controller that
manages the instance, and the host's own scheduled backups, meet at the same
lock. The kernel releases it when the holder ends, however it ends.

A guard process on the controller owns the lock and lets go when the run's
main process ends. The run itself does not own it, because its descriptors
pass to Ansible's worker processes, which outlive a killed run for as long
as their current task lasts.

For an instance on another host this file's own source is run there over
ssh. That process holds the lock until its input closes or goes silent, and
the guard keeps it fed. When that connection is lost, the guard takes the lock
again over a new one, and stops the run if another command got it first. So
this module uses nothing but the standard library.
"""

import fcntl
import json
import os
import queue
import select
import signal
import subprocess
import sys
import tempfile
import threading
import time

HOST_LOCK = ".canasta-lock"

# Prefixes the remote holder's answer, which a login banner may precede.
ANSWER = "canasta-lock:"

# How often the controller is heard from, and how long the remote holder
# waits before it takes the controller for gone. The run's own connections
# survive ten minutes without an answer (canasta.py's ANSIBLE_SSH_ARGS), and
# the lock must not go before they do.
HEARTBEAT = 30
SILENCE = 660

# Added to a remote lock's ssh command, whose own ssh_args would take ten
# minutes to notice a dead connection.
KEEPALIVE = ["-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=4"]

# How long to wait before trying again to reach a host whose connection was
# lost, and before a run that was told to stop is told again.
RETRY = 10

# How long to wait for a lock a run that just finished may still hold, here
# and on another host, where the end of its ssh connection has to arrive.
LOCAL_LAG = 1
RELEASE_LAG = 5


class LockError(Exception):
    """The lock could not be tried, so nothing is known about it."""


def take(path, record, wait=LOCAL_LAG, again=False):
    """Lock the file at `path` and write `record` in it.

    Returns (descriptor, None), or (None, the holder's record) when it is
    already held, or when `again` is set and another command held it since
    `record` was written.
    """
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o664)
    deadline = time.monotonic() + wait
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            if time.monotonic() < deadline:
                time.sleep(0.1)
                continue
            holder = _read(fd)
            os.close(fd)
            return None, holder
    if again:
        last = _read(fd)
        if last and not _same_run(last, record):
            os.close(fd)
            return None, last
        os.lseek(fd, 0, os.SEEK_SET)
    os.ftruncate(fd, 0)
    os.write(fd, json.dumps(record).encode())
    return fd, None


def _read(fd):
    try:
        return json.loads(os.read(fd, 4096) or b"{}")
    except ValueError:
        return {}


def _same_run(one, other):
    """Whether two records are of one run, whose holders differ in pid."""
    return dict(one, pid=0) == dict(other, pid=0)


def _take_in(instance_path, record, wait=LOCAL_LAG, again=False):
    """take() on the instance's lock file. An instance without a directory
    has nothing to lock."""
    if not os.path.isdir(instance_path):
        return None, None
    path = os.path.join(instance_path, HOST_LOCK)
    fd, holder = take(path, record, wait, again)
    if fd is not None and os.fstat(fd).st_uid == os.geteuid():
        # The instance may be managed by several accounts of one group.
        os.fchmod(fd, 0o664)
    return fd, holder


def hold(instance_path, record, ssh=None, again=False):
    """Lock the instance at `instance_path`, for guard() to keep.

    `ssh` is the command that reaches the instance's host, None for this
    machine. `again` is for a remote lock whose connection was lost. Returns
    (descriptor, holder) as take() does. Raises LockError.
    """
    if ssh is not None:
        return _hold_remote(instance_path, record, ssh, again)
    try:
        return _take_in(instance_path, record)
    except OSError as exc:
        raise LockError("%s: %s" % (exc.filename or instance_path, exc.strerror))


def guard(locks, feed=None, release="", remote=None, lost=""):
    """Hand the `locks` descriptors to a guard process, which keeps them
    until this process ends, an exec aside, or the returned descriptor and
    every inherited copy of it are closed, or a file appears at `release`.

    `feed` is the one of them that reaches a remote holder, and `remote` the
    arguments hold() got for it, by name. If another command takes that
    lock while the connection is lost, this process gets a SIGTERM, or, with
    `lost`, the reason is written to the file of that name instead.
    """
    alive, ours = os.pipe()
    job = {"run": os.getpid(), "feed": feed, "release": release,
           "remote": remote, "lost": lost, "heartbeat": HEARTBEAT}
    subprocess.Popen(
        [sys.executable, os.path.abspath(__file__), "--guard",
         json.dumps(job)],
        stdin=alive, stdout=subprocess.DEVNULL,
        # To say why the run is stopped.
        stderr=None if remote else subprocess.DEVNULL,
        pass_fds=locks, preexec_fn=_ignore_interrupt)
    for fd in [alive] + list(locks):
        os.close(fd)
    os.set_inheritable(ours, True)
    return ours


def _ignore_interrupt():
    # Ctrl-C reaches every process of the terminal; the lock has to outlast
    # the run it stops.
    signal.signal(signal.SIGINT, signal.SIG_IGN)


def _hold_remote(instance_path, record, ssh, again):
    with open(os.path.abspath(__file__)) as f:
        source = f.read()
    command = " ".join("'%s'" % part.replace("'", "'\\''") for part in (
        "/usr/bin/python3", "-c", source, instance_path, json.dumps(record),
        str(RELEASE_LAG), str(SILENCE)) + (("again",) if again else ()))
    # ssh makes the stderr it is given non-blocking, which the run shares and
    # ansible-playbook refuses, so it gets one of its own.
    errors = tempfile.TemporaryFile()
    try:
        holder = subprocess.Popen(
            ssh + [command], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=errors, preexec_fn=_ignore_interrupt)
    except OSError as exc:
        raise LockError(str(exc))
    answer = None
    for line in holder.stdout:
        line = line.decode(errors="replace")
        if line.startswith(ANSWER):
            answer = json.loads(line[len(ANSWER):])
            break
    holder.stdout.close()
    if answer is None or answer.get("error") or not answer.get("held"):
        holder.stdin.close()
        holder.wait()
        if answer is None:
            errors.seek(0)
            raise LockError(errors.read().decode(errors="replace").strip()
                            or "no answer over ssh")
        if answer.get("error"):
            raise LockError(answer["error"])
        return None, answer.get("holder")
    feed = os.dup(holder.stdin.fileno())
    holder.stdin.close()
    return feed, None


def _guard(run, feed, release, remote, lost, heartbeat):
    """Wait for the process `run`, our parent, or the pipe on our input to
    end, or for the file `release`, and keep a remote holder fed meanwhile."""
    fed = time.monotonic()
    again = None
    stops = []
    while (os.getppid() == run and not select.select([0], [], [], 1)[0]
           and not (release and os.path.exists(release))):
        if stops and time.monotonic() - fed >= RETRY:
            fed = time.monotonic()
            os.kill(run, stops.pop(0))
        elif again is not None and not again.empty():
            feed, holder = again.get()
            again = None
            fed = time.monotonic()
            if holder is not None and lost:
                _write(lost, _taken(holder))
                # The instance may be the one the run is working on.
                again = _hold_again(remote, wait=True)
            elif holder is not None:
                os.kill(run, signal.SIGTERM)
                # The first process of a container ignores a SIGTERM that it
                # does not handle.
                stops = [signal.SIGINT, signal.SIGKILL]
                try:
                    print("Error: %s This command stops, because the two must "
                          "not work on the instance at the same time."
                          % _taken(holder), file=sys.stderr, flush=True)
                except OSError:
                    pass
        elif feed is not None and time.monotonic() - fed >= heartbeat:
            fed = time.monotonic()
            try:
                os.write(feed, b"\n")
            except OSError:
                os.close(feed)
                feed = None
                again = _hold_again(remote)


def _hold_again(remote, wait=False):
    """Take the remote lock again as soon as its host answers. Returns the
    queue that hold()'s result arrives in. It is None twice for an instance
    whose directory is gone. With `wait`, another command that has the lock,
    or had it, is no result: the lock is taken once it is free."""
    result = queue.Queue()
    # Nobody is asked for a password in the middle of a run.
    ssh = remote["ssh"][:1] + ["-o", "BatchMode=yes"] + remote["ssh"][1:]

    def run():
        while True:
            try:
                taken = hold(remote["instance_path"], remote["record"], ssh,
                             again=not wait)
                if not wait or taken[1] is None:
                    result.put(taken)
                    return
            except (LockError, OSError, ValueError):
                pass
            time.sleep(RETRY)

    # A daemon, because the guard ends with the run, reachable host or not.
    threading.Thread(target=run, daemon=True).start()
    return result


def _taken(holder):
    return ("The connection to the instance's host was lost for a while, and "
            "another command (%s, started %s on %s) began to work on the "
            "instance." % (holder.get("command", "unknown"),
                           holder.get("started", "at an unknown time"),
                           holder.get("host", "an unknown host")))


def _write(path, text):
    with open(path + ".tmp", "w") as f:
        f.write(text)
    os.replace(path + ".tmp", path)


def _hold_here(instance_path, record, wait, silence, again):
    """The remote holder: answer on stdout, then hold the lock while input
    keeps arriving."""
    record = dict(record, pid=os.getpid())
    try:
        fd, holder = _take_in(instance_path, record, 0, again)
        if holder and _same_run(holder, record):
            # Our own run's, which waits for a connection that is dead.
            os.kill(holder["pid"], signal.SIGTERM)
        if holder is not None:
            fd, holder = _take_in(instance_path, record, wait, again)
        answer = {"held": fd is not None, "holder": holder}
    except OSError as exc:
        fd, answer = None, {"error": "%s: %s" % (exc.filename, exc.strerror)}
    print(ANSWER + json.dumps(answer), flush=True)
    while fd is not None:
        if not select.select([0], [], [], silence)[0] or not os.read(0, 4096):
            break


if __name__ == "__main__":
    if sys.argv[1] == "--guard":
        _guard(**json.loads(sys.argv[2]))
    else:
        _hold_here(sys.argv[1], json.loads(sys.argv[2]),
                   float(sys.argv[3]), float(sys.argv[4]),
                   sys.argv[5:] == ["again"])
