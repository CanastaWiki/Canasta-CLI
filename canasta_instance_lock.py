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
the guard keeps it fed. So this module uses nothing but the standard library.
"""

import fcntl
import json
import os
import select
import signal
import subprocess
import sys
import tempfile
import time

HOST_LOCK = ".canasta-lock"

# Prefixes the remote holder's answer, which a login banner may precede.
ANSWER = "canasta-lock:"

# How often the controller is heard from, and how long the remote holder
# waits before it takes the controller for gone.
HEARTBEAT = 30
SILENCE = 120

# How long to wait for a lock a run that just finished may still hold, here
# and on another host, where the end of its ssh connection has to arrive.
LOCAL_LAG = 1
RELEASE_LAG = 5


class LockError(Exception):
    """The lock could not be tried, so nothing is known about it."""


def take(path, record, wait=LOCAL_LAG):
    """Lock the file at `path` and write `record` in it.

    Returns (descriptor, None), or (None, the holder's record) when it is
    already held.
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
            try:
                holder = json.loads(os.read(fd, 4096) or b"{}")
            except ValueError:
                holder = {}
            os.close(fd)
            return None, holder
    os.ftruncate(fd, 0)
    os.write(fd, json.dumps(record).encode())
    return fd, None


def _take_in(instance_path, record, wait=LOCAL_LAG):
    """take() on the instance's lock file. An instance without a directory
    has nothing to lock."""
    if not os.path.isdir(instance_path):
        return None, None
    path = os.path.join(instance_path, HOST_LOCK)
    fd, holder = take(path, record, wait)
    if fd is not None and os.fstat(fd).st_uid == os.geteuid():
        # The instance may be managed by several accounts of one group.
        os.fchmod(fd, 0o664)
    return fd, holder


def hold(instance_path, record, ssh=None):
    """Lock the instance at `instance_path`, for guard() to keep.

    `ssh` is the command that reaches the instance's host, None for this
    machine. Returns (descriptor, holder) as take() does. Raises LockError.
    """
    if ssh is not None:
        return _hold_remote(instance_path, record, ssh)
    try:
        return _take_in(instance_path, record)
    except OSError as exc:
        raise LockError("%s: %s" % (exc.filename or instance_path, exc.strerror))


def guard(locks, feed=None, release=""):
    """Hand the `locks` descriptors to a guard process, which keeps them
    until this process ends, an exec aside, or the returned descriptor and
    every inherited copy of it are closed, or a file appears at `release`.

    `feed` is the one of them that reaches a remote holder.
    """
    alive, ours = os.pipe()
    subprocess.Popen(
        [sys.executable, os.path.abspath(__file__), "--guard",
         str(os.getpid()), "-1" if feed is None else str(feed), release],
        stdin=alive, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        pass_fds=locks, preexec_fn=_ignore_interrupt)
    for fd in [alive] + list(locks):
        os.close(fd)
    os.set_inheritable(ours, True)
    return ours


def _ignore_interrupt():
    # Ctrl-C reaches every process of the terminal; the lock has to outlast
    # the run it stops.
    signal.signal(signal.SIGINT, signal.SIG_IGN)


def _hold_remote(instance_path, record, ssh):
    with open(os.path.abspath(__file__)) as f:
        source = f.read()
    command = " ".join("'%s'" % part.replace("'", "'\\''") for part in (
        "/usr/bin/python3", "-c", source, instance_path, json.dumps(record),
        str(RELEASE_LAG), str(SILENCE)))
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


def _guard(run, feed, release):
    """Wait for the process `run`, our parent, or the pipe on our input to
    end, or for the file `release`, and keep a remote holder fed meanwhile."""
    fed = time.monotonic()
    while (os.getppid() == run and not select.select([0], [], [], 1)[0]
           and not (release and os.path.exists(release))):
        if feed >= 0 and time.monotonic() - fed >= HEARTBEAT:
            fed = time.monotonic()
            try:
                os.write(feed, b"\n")
            except OSError:
                feed = -1


def _hold_here(instance_path, record, wait, silence):
    """The remote holder: answer on stdout, then hold the lock while input
    keeps arriving."""
    try:
        fd, holder = _take_in(instance_path, record, wait)
        answer = {"held": fd is not None, "holder": holder}
    except OSError as exc:
        fd, answer = None, {"error": "%s: %s" % (exc.filename, exc.strerror)}
    print(ANSWER + json.dumps(answer), flush=True)
    while fd is not None:
        if not select.select([0], [], [], silence)[0] or not os.read(0, 4096):
            break


if __name__ == "__main__":
    if sys.argv[1] == "--guard":
        _guard(int(sys.argv[2]), int(sys.argv[3]), sys.argv[4])
    else:
        _hold_here(sys.argv[1], json.loads(sys.argv[2]),
                   float(sys.argv[3]), float(sys.argv[4]))
