"""A local-path restic repository must be created, not assumed.

Docker creates a missing bind-mount source directory; podman refuses:

    $ podman run --rm -v /tmp/nodir:/x docker.io/library/alpine true
    Error: statfs /tmp/nodir: no such file or directory

    $ docker run --rm -v /tmp/nodir2:/x alpine true
    (succeeds, directory created)

run_backup.yml mounted RESTIC_REPOSITORY straight into the restic
container and never created it, so on Docker the directory appeared as a
side effect of the mount and on podman `canasta backup init` failed
before restic ran at all.

It only stat'd the repo's *parent*, and that is for reclaiming ownership
afterwards — not for creating anything.
"""

import os

import pytest
import yaml

from direct_commands.backup import _RELATIVE_REPO

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
RUN_BACKUP = os.path.join(
    REPO_ROOT, "roles", "compose", "tasks", "run_backup.yml")


def _tasks():
    out = []

    def walk(node):
        if isinstance(node, dict):
            out.append(node)
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for i in node:
                walk(i)

    with open(RUN_BACKUP) as f:
        walk(yaml.safe_load(f))
    return out


def _names():
    return [str(t.get("name", "")) for t in _tasks() if isinstance(t, dict)]


def _named(needle):
    return next(
        (t for t in _tasks() if needle.lower() in str(t.get("name", "")).lower()),
        None)


class TestTheRepoDirectoryIsCreated:
    def test_a_creating_task_exists(self):
        assert _named("Ensure the local repo directory exists"), (
            "nothing creates RESTIC_REPOSITORY, so podman fails the mount "
            "with statfs before restic runs"
        )

    def test_it_creates_the_repo_not_the_parent(self):
        body = _named("Ensure the local repo directory exists")[
            "ansible.builtin.file"]
        assert body["state"] == "directory"
        path = str(body["path"])
        assert "_backup_local_repo" in path
        assert "dirname" not in path, (
            "the parent is stat'd for ownership reclaim; it is the repo "
            "itself that has to exist for the bind mount"
        )

    def test_it_only_applies_to_a_local_repo(self):
        # S3 and other remote backends involve no bind mount.
        assert "_backup_local_repo | length > 0" in str(
            _named("Ensure the local repo directory exists").get("when", ""))


class TestOrdering:
    def test_it_runs_before_restic(self):
        names = _names()
        create_at = names.index("Ensure the local repo directory exists")
        restic_at = names.index("Run restic container")
        assert create_at < restic_at

    def test_it_runs_after_the_repo_path_is_known(self):
        names = _names()
        detect_at = names.index("Detect local repo (from .env or -r flag)")
        create_at = names.index("Ensure the local repo directory exists")
        assert detect_at < create_at


class TestItDoesNotEscalate:
    def test_no_become(self):
        # Created as the connecting user so the post-run chown is a no-op
        # rather than a correction; root here would defeat that.
        assert "become" not in _named("Ensure the local repo directory exists")


def _detected_repo(value):
    """Render the detection task the way Ansible does, for one
    RESTIC_REPOSITORY value."""
    from ansible.parsing.dataloader import DataLoader
    from ansible.template import Templar, trust_as_template

    task = _named("Detect local repo (from .env or -r flag)")
    templar = Templar(loader=DataLoader(), variables={
        "_backup_repo_env": {"value": value}})
    path = templar.template(trust_as_template(task["vars"]["_backup_repo_path"]))
    templar = Templar(loader=DataLoader(), variables={
        "_backup_repo_path": path})
    return templar.template(trust_as_template(
        task["ansible.builtin.set_fact"]["_backup_local_repo"]))


def _refused_as_relative(value):
    from ansible.parsing.dataloader import DataLoader
    from ansible.template import Templar, trust_as_template

    task = _named("Fail if the restic repository is a relative path")
    templar = Templar(loader=DataLoader(), variables={
        "_backup_repo_env": {"value": value}})
    return templar.template(trust_as_template("{{ %s }}" % task["when"]))


RELATIVE = [
    "repo", "backups/wiki", "./repo", "../repo", "~/repo", "local:repo",
    "local:./repo", "local:",
    # restic takes these as local paths although they contain a colon.
    "../a:b", "c:/repo", r"\a:b"]
ABSOLUTE_OR_REMOTE = [
    "/srv/backups/wiki", "/srv/a:b", "local:/srv/backups/wiki",
    "s3:s3.amazonaws.com/bucket", "sftp:user@host:/srv/r",
    "rest:http://host:8000/", "rclone:remote:path", "b2:bucket:path",
    "azure:container:/", "gs:bucket:/", "swift:container:/path"]


class TestARelativeRepositoryIsRefused:
    @pytest.mark.parametrize("value", RELATIVE)
    def test_relative(self, value):
        assert _refused_as_relative(value) is True
        assert _RELATIVE_REPO.match(value)

    @pytest.mark.parametrize("value", ABSOLUTE_OR_REMOTE)
    def test_absolute_or_remote(self, value):
        assert _refused_as_relative(value) is False
        assert not _RELATIVE_REPO.match(value)

    def test_it_is_refused_before_restic_runs(self):
        names = [t.get("name") for t in _tasks()]
        assert (names.index("Fail if the restic repository is a relative path")
                < names.index("Run restic container"))


class TestWhichRepositoriesAreLocal:
    def test_a_plain_path(self):
        assert _detected_repo("/srv/backups/wiki") == "/srv/backups/wiki"

    def test_restic_local_prefix(self):
        # restic reads local:/path as the folder /path. Without the mount
        # it writes the repository into the throwaway container.
        assert _detected_repo("local:/srv/backups/wiki") == "/srv/backups/wiki"

    def test_remote_backends(self):
        for value in ("s3:s3.amazonaws.com/bucket", "sftp:user@host:/srv/r",
                      "rest:http://host:8000/", ""):
            assert _detected_repo(value) == ""
