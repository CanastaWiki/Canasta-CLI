"""What restic writes to standard error when it succeeds is shown.

restic can exit with 0 and still report a problem, such as a lock it could
not remove because the repository's credentials cannot delete. Every later
purge then fails on that lock, so the operator has to see it on the run that
left it, not first from a failed purge.
"""

import os
import subprocess
import sys

import yaml

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
COMMON = os.path.join(REPO_ROOT, "roles", "common")
RUN_BACKUP = os.path.join(REPO_ROOT, "roles", "compose", "tasks",
                          "run_backup.yml")

# `docker run ... <image> --cache-dir DIR <restic command>`: prints "[]"
# and exits with what the test put in rc, after writing err to stderr.
RESTIC = r"""#!/bin/bash
d=%s
while [ "$1" != --cache-dir ]; do shift; done; shift 2
echo "$*" >> $d/calls
case "$1" in
  unlock) rm -f $d/locked; exit 0;;
esac
[ -e $d/locked ] && { echo "repository is already locked" >&2; exit 11; }
[ -e $d/err ] && cat $d/err >&2
echo "[]"
exit $(cat $d/rc 2>/dev/null || echo 0)
"""

LOCK_LEFT = ("Remove(<lock/d97c0c8091>) failed: client.RemoveObject: "
             "not authorized to perform: s3:DeleteObject\n"
             "error while unlocking: client.RemoveObject: "
             "not authorized to perform: s3:DeleteObject\n")


def _run(tmp_path, backup_args, err="", rc=0, locked=False):
    if err:
        (tmp_path / "err").write_text(err)
    (tmp_path / "rc").write_text(str(rc))
    if locked:
        (tmp_path / "locked").write_text("")
    docker = tmp_path / "docker"
    docker.write_text(RESTIC % tmp_path)
    docker.chmod(0o755)
    inst = tmp_path / "inst"
    inst.mkdir()
    (inst / ".env").write_text("RESTIC_REPOSITORY=s3:x\nRESTIC_PASSWORD=y\n")
    with open(RUN_BACKUP) as handle:
        block = next(t for t in yaml.safe_load(handle)
                     if t.get("name") == "Run restic and hand the repo back to its owner")
    play = tmp_path / "play.yml"
    play.write_text(yaml.safe_dump([{
        "hosts": "localhost", "connection": "local", "gather_facts": False,
        "vars": {"ansible_python_interpreter": sys.executable,
                 "instance_path": str(inst), "inspect_command": str(docker),
                 "restic_image": "restic", "backup_args": backup_args,
                 "_backup_sources": {}, "_bvol": "vol",
                 "_backup_local_repo": "", "_backup_tee": ""},
        "tasks": [block, {"ansible.builtin.debug": {
            "msg": "STDOUT={{ _restic_result.stdout }}"}}]}]))
    env = dict(os.environ, ANSIBLE_NOCOLOR="1", ANSIBLE_LOCALHOST_WARNING="0",
               ANSIBLE_STDOUT_CALLBACK="canasta_minimal",
               ANSIBLE_CALLBACK_PLUGINS=os.path.join(REPO_ROOT, "callback_plugins"),
               ANSIBLE_ASYNC_DIR=str(tmp_path / "async"),
               ANSIBLE_LIBRARY=os.path.join(COMMON, "library"),
               ANSIBLE_MODULE_UTILS=os.path.join(COMMON, "module_utils"),
               ANSIBLE_FILTER_PLUGINS=os.path.join(REPO_ROOT, "filter_plugins"))
    playbook = os.path.join(os.path.dirname(sys.executable), "ansible-playbook")
    proc = subprocess.run([playbook, "-i", "localhost,", str(play)],
                          capture_output=True, text=True, env=env, cwd=tmp_path)
    return proc.returncode, proc.stdout + proc.stderr


def test_a_lock_left_behind_is_a_warning_that_names_the_cause(tmp_path):
    rc, out = _run(tmp_path, ["backup", "/currentsnapshot"], err=LOCK_LEFT)
    assert rc == 0, out
    assert "Warning: restic backup succeeded, but reported:" in out
    assert "error while unlocking" in out
    assert "credentials need permission to delete" in out


def test_any_other_warning_is_shown_without_the_delete_hint(tmp_path):
    rc, out = _run(tmp_path, ["check"],
                   err="unable to open cache: permission denied\n")
    assert rc == 0, out
    assert "Warning: restic check succeeded, but reported:" in out
    assert "unable to open cache: permission denied" in out
    assert "permission to delete" not in out


def test_a_clean_run_shows_no_warning(tmp_path):
    rc, out = _run(tmp_path, ["backup", "/currentsnapshot"])
    assert rc == 0, out
    assert "Warning" not in out


def test_parsed_output_is_not_mixed_with_the_warning(tmp_path):
    rc, out = _run(tmp_path, ["snapshots", "--json"], err=LOCK_LEFT)
    assert rc == 0, out
    assert "STDOUT=[]" in out
    assert "Warning: restic snapshots succeeded" in out


def test_a_removed_stale_lock_is_explained(tmp_path):
    rc, out = _run(tmp_path, ["forget", "--prune"], locked=True)
    assert rc == 0, out
    assert "Warning: restic forget succeeded, but reported:" in out
    assert "A stale lock was removed, and restic ran again." in out
    assert (tmp_path / "calls").read_text().splitlines() == [
        "forget --prune", "unlock", "forget --prune"]


def test_a_failure_still_fails_and_is_not_a_warning(tmp_path):
    rc, out = _run(tmp_path, ["backup", "/currentsnapshot"],
                   err="Fatal: unable to open repository\n", rc=1)
    assert rc != 0, out
    assert "restic backup failed (exit 1)" in out
    assert "Warning" not in out
