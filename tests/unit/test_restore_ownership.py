"""Guard for restore file-ownership normalization.

The Compose restore copies files to the host with `cp -a`, which preserves the
snapshot's numeric uids. On a cross-host restore those ids need not map to a
real user, so `.env` (mode 0600) came back unreadable by the CLI user and
aborted the restore before the DB import.

Normalizing only the top-level files left config/, extensions/, skins/,
public_assets/ and images/ carrying the source host's uid, which git's
safe.directory check refuses and chmod will not touch. The whole restored
tree must be chowned to the instance dir's owner, and not by way of the
post-restore restart: the entrypoint's make_dir_writable only chgrps and
chmods, so a restart never repairs ownership at all.

The group is remapped too, except gid 33 (www-data in the web image): a
0640 settings file the web server read through that group would otherwise
come back unreadable to it.
"""

import os

import pytest
import yaml

REPO_ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
COMPOSE = os.path.join(
    REPO_ROOT, "roles", "orchestrator", "tasks", "restore_instance.yml")


def _flatten(tasks):
    for t in tasks or []:
        if not isinstance(t, dict):
            continue
        yield t
        for key in ("block", "rescue", "always"):
            if key in t:
                yield from _flatten(t[key])


def _task(name):
    with open(COMPOSE) as f:
        tasks = list(_flatten(yaml.safe_load(f)))
    return next(t for t in tasks if t.get("name") == name)


def _copy_task():
    return _task("Copy files from volume to host")


def test_copy_step_normalizes_ownership_to_instance_owner():
    cmd = _copy_task()["ansible.builtin.shell"]["cmd"]
    # Derives the target from the instance dir owner (not a hard-coded uid)...
    assert 'stat -c "%u:%g" /install' in cmd, (
        "restore must derive ownership from the instance dir, not assume a uid")
    # ...and chowns restored files to it.
    assert "chown" in cmd, (
        "restore must chown restored files or a cross-host restore leaves .env "
        "owned by an unmapped uid and unreadable by the CLI user")


def test_copy_step_normalizes_the_whole_restored_tree():
    cmd = _copy_task()["ansible.builtin.shell"]["cmd"]
    assert 'find "$@"' in cmd, (
        "a non-recursive chown leaves the restored directories owned by the "
        "source host's uid, which git refuses and chmod cannot fix"
    )
    assert '[ -f "$f" ] && chown' not in cmd, (
        "the top-level-files-only normalization is what left config/, "
        "extensions/, skins/ and public_assets/ stranded"
    )


def test_single_wiki_restore_normalizes_what_it_restored():
    cmd = _task(
        "Copy single wiki's files from volume to host"
    )["ansible.builtin.shell"]["cmd"]
    assert 'stat -c "%u:%g" /install' in cmd
    assert 'find "/install/$rel"' in cmd, (
        "a single-wiki restore copies with cp -a too, so it strands the same "
        "uids across the wiki's settings, images and public assets"
    )


def _script(cmd, snap, inst):
    import re
    script = re.search(r"sh -c '(.*)'\s*$", cmd, re.S).group(1)
    script = script.replace(
        "{{ (_restore_crossed_hosts | default(false)) | ternary(1, 0) }}", "0")
    return script.replace("/currentsnapshot", str(snap)).replace("/install", str(inst))


def _fake_tools(bindir, log):
    # chown logs "<owner> <path>" per path; stat names the instance owner.
    bindir.mkdir()
    (bindir / "chown").write_text(
        '#!/bin/sh\nown=$2; shift 2\nfor a; do echo "$own $a"; done >> %s\n' % log)
    (bindir / "stat").write_text("#!/bin/sh\necho 1000:1000\n")
    for f in ("chown", "stat"):
        (bindir / f).chmod(0o755)


@pytest.mark.parametrize("task", ["Copy files from volume to host",
                                  "Copy single wiki's files from volume to host"])
def test_files_in_the_web_servers_group_keep_it(tmp_path, task):
    """A 0640 settings file the web server reads through gid 33 must stay
    in that group; only its owner is remapped."""
    import subprocess

    groups = [g for g in os.getgroups() if g != os.getgid()]
    if not groups:
        pytest.skip("needs a supplementary group to stand in for gid 33")
    web = groups[0]
    snap, inst, bindir = tmp_path / "snap", tmp_path / "inst", tmp_path / "bin"
    settings = snap / "config" / "settings" / "wikis" / "main"
    settings.mkdir(parents=True)
    (settings / "Web.php").write_text("<?php\n")
    (settings / "Own.php").write_text("<?php\n")
    (snap / "config" / "backup").mkdir()
    (snap / "config" / "backup" / "db_main.sql").write_text("")
    inst.mkdir()
    log = tmp_path / "chown.log"
    _fake_tools(bindir, log)
    cmd = _task(task)["ansible.builtin.shell"]["cmd"]
    assert cmd.count("-group 33") == 2
    script = _script(cmd, snap, inst).replace("-group 33", "-group %d" % web)
    # cp -a keeps the group, so set it on the snapshot.
    os.chown(settings / "Web.php", -1, web)
    result = subprocess.run(
        ["sh", "-c", script], capture_output=True, text=True,
        env=dict(os.environ, W="main", PATH="%s:%s" % (bindir, os.environ["PATH"])))
    assert result.returncode == 0, result.stderr
    owners = dict(line.split(" ", 1)[::-1] for line in log.read_text().splitlines())
    restored = inst / "config" / "settings" / "wikis" / "main"
    assert owners[str(restored / "Web.php")] == "1000"
    assert owners[str(restored / "Own.php")] == "1000:1000"


def test_ownership_pass_covers_only_what_the_restore_wrote(tmp_path):
    """The instance directory holds more than a snapshot does: .git on a
    gitops instance, whose read-only objects Docker Desktop on macOS will
    not chown. Only the restored paths are re-owned."""
    import subprocess

    cmd = _copy_task()["ansible.builtin.shell"]["cmd"]
    snap, inst, bindir = tmp_path / "snap", tmp_path / "inst", tmp_path / "bin"
    for d in ("config", "images", ".env", "sidecars"):
        if d == ".env":
            (snap / d).parent.mkdir(parents=True, exist_ok=True)
            (snap / d).write_text("X=1\n")
        else:
            (snap / d).mkdir(parents=True)
            (snap / d / "f").write_text("x")
    (inst / ".git" / "objects").mkdir(parents=True)
    log = tmp_path / "chown.log"
    _fake_tools(bindir, log)
    script = _script(cmd, snap, inst)
    result = subprocess.run(
        ["sh", "-c", script], capture_output=True, text=True,
        env=dict(os.environ, PATH="%s:%s" % (bindir, os.environ["PATH"])))
    assert result.returncode == 0, result.stderr
    chowned = {os.path.relpath(line.split(" ", 1)[1], inst).split(os.sep)[0]
               for line in log.read_text().splitlines()}
    assert chowned == {".env", "config", "images", "sidecars"}
    assert (inst / "config" / "f").exists() and (inst / ".env").exists()
