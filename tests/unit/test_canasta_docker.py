"""Tests for the canasta-docker bash wrapper.

Uses CANASTA_DOCKER_DRY_RUN=1 to make the wrapper print the assembled
docker run command (one argument per line) instead of executing it.
This lets us assert on argument parsing and conditional mounts without
needing a Docker daemon.

Note: macOS limits AF_UNIX paths to 104 bytes, so any test that creates
real unix sockets uses short paths under /tmp rather than pytest's
tmp_path fixture (which lives under /private/var/folders/...).
"""

import json
import os
import shutil
import socket
import subprocess
import tempfile

import pytest


REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
WRAPPER = os.path.join(REPO_ROOT, "canasta-docker")
IMAGE_NAME = "ghcr.io/canastawiki/canasta-ansible:latest"


def user_args(argv):
    """Slice argv to just the args after the image name (i.e. the args
    canasta.py sees), so tests can look for user-supplied flags without
    matching the docker run flags that come before the image."""
    if IMAGE_NAME in argv:
        return argv[argv.index(IMAGE_NAME) + 1:]
    return argv


@pytest.fixture
def short_tmp():
    """A short /tmp-based temporary directory (for AF_UNIX path limits)."""
    d = tempfile.mkdtemp(prefix="cd-", dir="/tmp")
    try:
        yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)


# Module-level register of temp dirs run_dry() created during a test
# run, paired with the autouse fixture below that empties it after
# each test. Without this, every run_dry() call leaked a /tmp/cd-XXX
# directory permanently — a months-old test run on a developer
# laptop accumulated thousands of them under /tmp.
_run_dry_tmpdirs = []


@pytest.fixture(autouse=True)
def _cleanup_run_dry_tmpdirs():
    yield
    while _run_dry_tmpdirs:
        d = _run_dry_tmpdirs.pop()
        shutil.rmtree(d, ignore_errors=True)


def run_dry(args, env=None, cwd=None):
    """Invoke canasta-docker in dry-run mode and return (argv_lines, stderr)."""
    base_env = os.environ.copy()
    base_env["CANASTA_DOCKER_DRY_RUN"] = "1"
    # Isolate per test so the script doesn't touch the user's real registry.
    if "CANASTA_CONFIG_DIR" not in base_env or not base_env.get(
        "CANASTA_CONFIG_DIR", ""
    ).startswith("/tmp/cd-"):
        config_dir = tempfile.mkdtemp(prefix="cd-", dir="/tmp")
        _run_dry_tmpdirs.append(config_dir)
        base_env["CANASTA_CONFIG_DIR"] = config_dir
    if env:
        base_env.update(env)
    result = subprocess.run(
        [WRAPPER] + list(args),
        env=base_env,
        cwd=cwd or "/tmp",
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, (
        "wrapper failed: rc=%d\nstdout:\n%s\nstderr:\n%s"
        % (result.returncode, result.stdout, result.stderr)
    )
    return result.stdout.splitlines(), result.stderr


def assert_env_var(argv, key, value):
    """Assert that `-e KEY=VALUE` appears in the docker run argv."""
    target = "%s=%s" % (key, value)
    found = False
    for i, a in enumerate(argv):
        if a == "-e" and i + 1 < len(argv) and argv[i + 1] == target:
            found = True
            break
    assert found, "expected -e %s in argv:\n%s" % (target, "\n".join(argv))


def assert_volume_mount(argv, src, dst, ro=False):
    """Assert that `-v SRC:DST[:ro]` appears in the docker run argv."""
    target = "%s:%s%s" % (src, dst, ":ro" if ro else "")
    found = False
    for i, a in enumerate(argv):
        if a == "-v" and i + 1 < len(argv) and argv[i + 1] == target:
            found = True
            break
    assert found, "expected -v %s in argv:\n%s" % (target, "\n".join(argv))


class TestDockerHostOverride:
    """Verify the in-container docker CLI is forced to use the mounted socket."""

    def test_docker_host_env_is_set(self):
        argv, _ = run_dry(["doctor"])
        assert_env_var(argv, "DOCKER_HOST", "unix:///var/run/docker.sock")

    def test_docker_host_set_for_create(self):
        argv, _ = run_dry(["create", "-i", "x", "-w", "main"])
        assert_env_var(argv, "DOCKER_HOST", "unix:///var/run/docker.sock")


class TestBuildFromMount:
    """--build-from path should be auto-mounted into the container."""

    def test_build_from_outside_cwd_is_mounted_ro(self, short_tmp):
        # Use two non-overlapping short_tmp dirs so the wrapper's
        # "build path is already inside cwd" check doesn't fire.
        # (On Linux CI, pytest's tmp_path lives under /tmp, so using
        # the default cwd=/tmp would suppress the redundant mount.)
        cwd_dir = tempfile.mkdtemp(prefix="cd-cwd-", dir="/tmp")
        try:
            build_dir = os.path.join(short_tmp, "canasta-build")
            os.makedirs(build_dir)
            argv, _ = run_dry(
                ["create", "-i", "x", "-w", "main",
                 "--build-from", build_dir],
                cwd=cwd_dir,
            )
            assert_volume_mount(argv, build_dir, build_dir, ro=True)
        finally:
            shutil.rmtree(cwd_dir, ignore_errors=True)

    def test_build_from_relative_path_resolved_to_absolute(self, tmp_path):
        build_dir = tmp_path / "canasta-build"
        build_dir.mkdir()
        # Run with cwd=tmp_path so the relative path resolves there
        argv, _ = run_dry(
            ["create", "-i", "x", "-w", "main", "--build-from", "canasta-build"],
            cwd=str(tmp_path),
        )
        # The arg in the rewritten argv list should be absolute
        bf_idx = argv.index("--build-from")
        assert argv[bf_idx + 1] == str(build_dir)

    def test_build_from_inside_cwd_not_double_mounted(self, tmp_path):
        # When --build-from is inside $PWD, the existing $PWD mount covers it
        # and no extra -v entry should be added for the build path.
        build_dir = tmp_path / "build"
        build_dir.mkdir()
        argv, _ = run_dry(
            ["create", "-i", "x", "-w", "main", "--build-from", "build"],
            cwd=str(tmp_path),
        )
        # Count how many -v entries reference the build dir as source
        target = "%s:%s:ro" % (str(build_dir), str(build_dir))
        v_mounts = [
            argv[i + 1] for i, a in enumerate(argv)
            if a == "-v" and i + 1 < len(argv)
        ]
        assert target not in v_mounts, (
            "build dir under cwd should not be double-mounted, found: %s"
            % v_mounts
        )


class TestEnvFileMount:
    """--envfile/-e path should be auto-mounted into the container.

    Without this, files outside $PWD/$HOME are invisible
    to ansible inside the container, and even relative paths inside
    $PWD fail because ansible-playbook's cwd isn't $PWD.
    """

    def _make_envfile(self, parent):
        """Drop a minimal env file in `parent` and return its path."""
        path = os.path.join(parent, "test.env")
        with open(path, "w") as f:
            f.write("HTTP_PORT=8080\nHTTPS_PORT=8443\nTLS_MODE=off\n")
        return path

    def test_envfile_outside_cwd_is_mounted_ro(self, short_tmp):
        cwd_dir = tempfile.mkdtemp(prefix="cd-cwd-", dir="/tmp")
        try:
            envfile = self._make_envfile(short_tmp)
            argv, _ = run_dry(
                ["create", "-i", "x", "-w", "main", "-e", envfile],
                cwd=cwd_dir,
            )
            # The individual file (not its parent dir) should be mounted
            assert_volume_mount(argv, envfile, envfile, ro=True)
            # Look at args passed to canasta.py (after the image name);
            # the first -e in the full argv is the docker run -e for
            # DOCKER_HOST, not the user's flag.
            uargv = user_args(argv)
            e_idx = uargv.index("-e")
            assert uargv[e_idx + 1] == envfile
        finally:
            shutil.rmtree(cwd_dir, ignore_errors=True)

    def test_envfile_long_flag_form_also_handled(self, short_tmp):
        cwd_dir = tempfile.mkdtemp(prefix="cd-cwd-", dir="/tmp")
        try:
            envfile = self._make_envfile(short_tmp)
            argv, _ = run_dry(
                ["create", "-i", "x", "-w", "main",
                 "--envfile", envfile],
                cwd=cwd_dir,
            )
            # The individual file (not its parent dir) should be mounted
            assert_volume_mount(argv, envfile, envfile, ro=True)
        finally:
            shutil.rmtree(cwd_dir, ignore_errors=True)

    def test_envfile_relative_path_resolved_to_absolute(self, tmp_path):
        envfile = tmp_path / "test.env"
        envfile.write_text("HTTP_PORT=8080\n")
        argv, _ = run_dry(
            ["create", "-i", "x", "-w", "main", "-e", "test.env"],
            cwd=str(tmp_path),
        )
        # Whether or not the parent dir is mounted (it's already covered
        # by cwd), the rewritten arg should be absolute so ansible's
        # slurp module can find it regardless of its own cwd.
        uargv = user_args(argv)
        e_idx = uargv.index("-e")
        assert uargv[e_idx + 1] == str(envfile)

    def test_envfile_inside_cwd_not_double_mounted(self, tmp_path):
        envfile = tmp_path / "test.env"
        envfile.write_text("HTTP_PORT=8080\n")
        argv, _ = run_dry(
            ["create", "-i", "x", "-w", "main", "-e", "test.env"],
            cwd=str(tmp_path),
        )
        # The envfile is inside $PWD (already mounted), so no extra -v
        # entry should be added for it.
        target = "%s:%s:ro" % (str(envfile), str(envfile))
        v_mounts = [
            argv[i + 1] for i, a in enumerate(argv)
            if a == "-v" and i + 1 < len(argv)
        ]
        assert target not in v_mounts, (
            "envfile under cwd should not be double-mounted, "
            "found: %s" % v_mounts
        )


class TestSSHAgentForward:
    """SSH_AUTH_SOCK forwarding should be skipped when the socket lives in
    a path Docker Desktop's virtiofs cannot share."""

    def _make_launchd_socket(self):
        """Create a real socket at a launchd-style path. /private/tmp is
        world-writable on macOS (a regular dir on Linux too). The directory
        is unique to the test, so concurrent runs cannot remove each other's.
        Path length stays well under the 104-byte AF_UNIX limit. Returns the
        socket path and the directory, which the caller removes."""
        launchd_dir = tempfile.mkdtemp(
            prefix="com.apple.launchd.CANASTA_TEST.", dir="/private/tmp")
        return launchd_dir + "/Listeners", launchd_dir

    def test_skipped_silently_when_socket_in_launchd_tmp(self):
        # The skip happens silently by default — passphraseless keys in
        # ~/.ssh continue to work via the $HOME mount, so the warning
        # would just be noise on every command.
        if not os.path.isdir("/private/tmp"):
            pytest.skip("/private/tmp not present (non-macOS layout)")
        sock_path, launchd_dir = self._make_launchd_socket()
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            srv.bind(sock_path)
            argv, stderr = run_dry(["doctor"], env={"SSH_AUTH_SOCK": sock_path})
            forwarded = [
                argv[i + 1] for i, a in enumerate(argv)
                if a == "-v" and i + 1 < len(argv)
                and argv[i + 1].endswith(":/tmp/ssh-agent.sock")
            ]
            assert not forwarded, (
                "expected SSH agent mount to be skipped, found %s"
                % forwarded
            )
            assert "skipping" not in stderr, (
                "skip message should be silent without "
                "CANASTA_DOCKER_VERBOSE=1, got stderr:\n%s" % stderr
            )
        finally:
            srv.close()
            shutil.rmtree(launchd_dir, ignore_errors=True)

    def test_skip_message_shown_with_verbose_env(self):
        if not os.path.isdir("/private/tmp"):
            pytest.skip("/private/tmp not present (non-macOS layout)")
        sock_path, launchd_dir = self._make_launchd_socket()
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            srv.bind(sock_path)
            _, stderr = run_dry(
                ["doctor"],
                env={
                    "SSH_AUTH_SOCK": sock_path,
                    "CANASTA_DOCKER_VERBOSE": "1",
                },
            )
            assert "skipping agent forward" in stderr, (
                "expected verbose skip message in stderr:\n%s" % stderr
            )
        finally:
            srv.close()
            shutil.rmtree(launchd_dir, ignore_errors=True)

    def test_forwarded_when_socket_under_short_tmp(self, short_tmp):
        # A socket at a non-launchd path should be forwarded normally.
        sock_path = os.path.join(short_tmp, "agent.sock")
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            srv.bind(sock_path)
            argv, stderr = run_dry(
                ["doctor"], env={"SSH_AUTH_SOCK": sock_path},
            )
            assert_volume_mount(argv, sock_path, "/tmp/ssh-agent.sock")
            assert_env_var(argv, "SSH_AUTH_SOCK", "/tmp/ssh-agent.sock")
            assert "skipping" not in stderr
        finally:
            srv.close()

    def test_no_ssh_mount_when_unset(self):
        argv, stderr = run_dry(["doctor"], env={"SSH_AUTH_SOCK": ""})
        forwarded = [
            argv[i + 1] for i, a in enumerate(argv)
            if a == "-v" and i + 1 < len(argv)
            and argv[i + 1].endswith(":/tmp/ssh-agent.sock")
        ]
        assert not forwarded
        assert "skipping SSH agent forward" not in stderr


class TestArgumentRewriting:
    """Verify the wrapper rewrites relative -p/-d/--build-from paths to
    absolute form so the container receives mountable paths."""

    def test_path_arg_resolved_to_absolute(self, tmp_path):
        target = tmp_path / "instance"
        target.mkdir()
        argv, _ = run_dry(
            ["create", "-i", "x", "-w", "main", "-p", "instance"],
            cwd=str(tmp_path),
        )
        p_idx = argv.index("-p")
        assert argv[p_idx + 1] == str(target)


class TestDatabaseFileMount:
    """Verify -d/--database mounts the individual file, not the parent
    directory, so system dirs like /tmp are not clobbered read-only."""

    def test_database_file_mounted_not_parent_dir(self, short_tmp):
        """A database file under /tmp must mount only the file, not /tmp."""
        cwd_dir = tempfile.mkdtemp(prefix="cd-cwd-", dir="/tmp")
        try:
            db_file = os.path.join(short_tmp, "dump.sql")
            with open(db_file, "w") as f:
                f.write("")
            argv, _ = run_dry(
                ["add", "-i", "x", "-w", "main", "-d", db_file],
                cwd=cwd_dir,
            )
            # The individual file should be mounted read-only
            assert_volume_mount(argv, db_file, db_file, ro=True)
            # The parent directory must NOT be mounted (that would
            # clobber /tmp and break Ansible temp dirs)
            parent_target = "%s:%s:ro" % (short_tmp, short_tmp)
            v_mounts = [
                argv[i + 1] for i, a in enumerate(argv)
                if a == "-v" and i + 1 < len(argv)
            ]
            assert parent_target not in v_mounts, (
                "parent dir should not be mounted, found: %s" % v_mounts
            )
        finally:
            shutil.rmtree(cwd_dir, ignore_errors=True)

    def test_database_inside_cwd_not_double_mounted(self, tmp_path):
        db_file = tmp_path / "dump.sql"
        db_file.write_text("")
        argv, _ = run_dry(
            ["add", "-i", "x", "-w", "main", "-d", "dump.sql"],
            cwd=str(tmp_path),
        )
        target = "%s:%s:ro" % (str(db_file), str(db_file))
        v_mounts = [
            argv[i + 1] for i, a in enumerate(argv)
            if a == "-v" and i + 1 < len(argv)
        ]
        assert target not in v_mounts, (
            "database file under cwd should not be double-mounted, "
            "found: %s" % v_mounts
        )


class TestHostPWDEnvVar:
    """Verify canasta-docker passes CANASTA_HOST_PWD into the container."""

    def test_canasta_host_pwd_is_set(self):
        argv, _ = run_dry(["version"])
        env_args = [
            argv[i + 1] for i, a in enumerate(argv)
            if a == "-e" and i + 1 < len(argv)
            and argv[i + 1].startswith("CANASTA_HOST_PWD=")
        ]
        assert env_args, (
            "expected -e CANASTA_HOST_PWD=... in argv:\n%s"
            % "\n".join(argv)
        )
        val = env_args[0].split("=", 1)[1]
        assert val and os.path.isabs(val), (
            "CANASTA_HOST_PWD should be an absolute path, got: %s" % val
        )


@pytest.mark.skipif(os.getuid() == 0, reason="override applies to non-root")
class TestRemoteTempIsLocalOnly:
    """The /tmp remote temp dir must not reach SSH targets, where /tmp is
    shared with other accounts."""

    def test_remote_temp_not_set_globally(self):
        argv, _ = run_dry(["version"])
        assert not any(
            a.startswith("ANSIBLE_REMOTE_TEMP=") for a in argv
        ), "\n".join(argv)

    def test_local_remote_temp_is_passed(self):
        argv, _ = run_dry(["version"])
        assert_env_var(argv, "CANASTA_LOCAL_REMOTE_TEMP",
                       "/tmp/ansible-remote")

    def test_user_is_set_in_container(self):
        argv, _ = run_dry(["version"])
        users = [
            argv[i + 1].split("=", 1)[1] for i, a in enumerate(argv)
            if a == "-e" and i + 1 < len(argv)
            and argv[i + 1].startswith("USER=")
        ]
        assert users and users[0], (
            "expected non-empty -e USER=... in argv:\n%s" % "\n".join(argv)
        )


class TestPodmanDetection:
    """Verify canasta-docker injects --userns=keep-id when `docker` is a
    podman wrapper (the rootless-podman UID-namespace fix)."""

    def _shim_docker(self, tmpdir, version_output):
        """Write a shell script named `docker` into tmpdir that reproduces
        the podman or docker --version output, then prepend tmpdir to PATH."""
        docker_path = os.path.join(tmpdir, "docker")
        with open(docker_path, "w") as f:
            f.write(
                "#!/usr/bin/env bash\n"
                "if [[ \"$1\" == \"--version\" ]]; then\n"
                "    echo %s\n"
                "    exit 0\n"
                "fi\n"
                # No other docker subcommand should be invoked in dry-run
                # mode; fail loudly if one is.
                "echo 'unexpected docker invocation: '\"$@\" >&2\n"
                "exit 99\n" % _shell_quote(version_output)
            )
        os.chmod(docker_path, 0o755)

    def test_podman_wrapper_adds_userns_keep_id(self, short_tmp):
        self._shim_docker(short_tmp, "podman version 4.9.3")
        argv, _ = run_dry(
            ["version"],
            env={"PATH": "%s:%s" % (short_tmp, os.environ.get("PATH", ""))},
        )
        assert "--userns=keep-id" in argv, (
            "expected --userns=keep-id when docker is a podman shim:\n%s"
            % "\n".join(argv)
        )

    def test_real_docker_omits_userns_keep_id(self, short_tmp):
        self._shim_docker(short_tmp, "Docker version 27.5.1, build abc123")
        argv, _ = run_dry(
            ["version"],
            env={"PATH": "%s:%s" % (short_tmp, os.environ.get("PATH", ""))},
        )
        assert "--userns=keep-id" not in argv, (
            "did not expect --userns=keep-id with real docker:\n%s"
            % "\n".join(argv)
        )


def _shell_quote(s):
    """Single-quote a string for safe embedding in a bash heredoc/echo."""
    return "'" + s.replace("'", "'\\''") + "'"


class TestPasswdEntryWinsOverImageAccount:
    """The image ships accounts at UIDs 0-10, 13, 33, 34, 38, 39, 42 and
    65534. When the operator's UID collides with one, our entry has to
    replace it — getpwuid() otherwise returns that account's home, so
    OpenSSH reads the wrong ~/.ssh/config (it resolves ~ from the passwd
    entry, not $HOME) and ansible_user_id names the image account.
    """

    def _passwd_after_run(self, seeded):
        config_dir = tempfile.mkdtemp(prefix="cd-", dir="/tmp")
        _run_dry_tmpdirs.append(config_dir)
        passwd_path = os.path.join(config_dir, ".canasta-passwd")
        with open(passwd_path, "w") as f:
            f.write(seeded)
        run_dry(["version"], env={"CANASTA_CONFIG_DIR": config_dir})
        with open(passwd_path) as f:
            return [
                line.strip() for line in f
                if line.strip() and not line.startswith("#")
            ]

    def test_colliding_image_entry_is_replaced(self):
        uid = str(os.getuid())
        # An image account squatting on the operator's UID.
        seeded = "www-data:x:%s:33:www-data:/var/www:/usr/sbin/nologin\n" % uid
        entries = self._passwd_after_run(seeded)

        mine = [e for e in entries if e.split(":")[2] == uid]
        assert len(mine) == 1, (
            "expected exactly one entry for UID %s, got %d:\n%s"
            % (uid, len(mine), "\n".join(entries))
        )
        home = mine[0].split(":")[5]
        assert home == os.environ["HOME"], (
            "passwd home is %r, not the operator's %r — ssh would read "
            "%s/.ssh/config instead of the mounted one"
            % (home, os.environ["HOME"], home)
        )

    def test_other_image_accounts_are_left_alone(self):
        uid = str(os.getuid())
        seeded = (
            "root:x:0:0:root:/root:/bin/bash\n"
            "www-data:x:%s:33:www-data:/var/www:/usr/sbin/nologin\n"
            "nobody:x:65534:65534:nobody:/nonexistent:/usr/sbin/nologin\n"
        ) % uid
        entries = self._passwd_after_run(seeded)
        uids = [e.split(":")[2] for e in entries]
        assert "0" in uids and "65534" in uids, (
            "unrelated image accounts must survive:\n%s" % "\n".join(entries)
        )


class TestPasswdEntryUsesHostUsername:
    """The /etc/passwd that canasta-docker bind-mounts into the
    container has to carry the host operator's actual login name as
    the in-container username — NOT a literal "canasta". Otherwise
    Ansible plays that SSH from the container to a remote host
    without an explicit -u override default to `canasta@<host>`,
    which the remote sshd rejects with "Too many authentication
    failures" because no `canasta` user exists there.
    """

    HOST_USERNAME = "hostoperator"

    def test_passwd_entry_uses_host_username_not_literal_canasta(
        self, short_tmp
    ):
        real_id = shutil.which("id")
        fake_id = os.path.join(short_tmp, "id")
        with open(fake_id, "w") as f:
            f.write(
                '#!/bin/sh\n'
                'if [ "$1" = "-un" ]; then echo %s; exit 0; fi\n'
                'exec %s "$@"\n' % (self.HOST_USERNAME, real_id)
            )
        os.chmod(fake_id, 0o755)
        argv, _ = run_dry(
            ["version"],
            env={
                "PATH": "%s:%s" % (short_tmp, os.environ.get("PATH", "")),
                "USER": self.HOST_USERNAME,
            },
        )
        config_dir = next(
            a.split("=", 1)[1]
            for a in argv
            if a.startswith("CANASTA_CONFIG_DIR=")
        )
        passwd_path = os.path.join(config_dir, ".canasta-passwd")
        assert os.path.isfile(passwd_path), (
            "canasta-docker should have written %s" % passwd_path
        )
        with open(passwd_path) as f:
            entries = [
                line.strip() for line in f
                if line.strip() and not line.startswith("#")
            ]
        my_uid = str(os.getuid())
        host_username = self.HOST_USERNAME
        my_entry = next(
            (e for e in entries if e.split(":")[2] == my_uid),
            None,
        )
        assert my_entry, (
            "no /etc/passwd entry for UID %s in:\n%s"
            % (my_uid, "\n".join(entries))
        )
        username = my_entry.split(":", 1)[0]
        assert username != "canasta", (
            "canasta-docker should not write a literal 'canasta' "
            "username — outbound SSH then defaults to "
            "'canasta@<host>' and trips sshd's auth-failure limit "
            "(#478). entry=%r" % my_entry
        )
        assert username == host_username, (
            "in-container username should match host operator's "
            "(%r) — got %r in entry %r"
            % (host_username, username, my_entry)
        )


def _credential_home():
    home = tempfile.mkdtemp(prefix="cd-", dir="/tmp")
    _run_dry_tmpdirs.append(home)
    os.makedirs(os.path.join(home, ".docker"))
    with open(os.path.join(home, ".docker", "config.json"), "w") as f:
        json.dump({"auths": {}, "credsStore": "desktop"}, f)
    return home


def _credential_config_dir():
    config_dir = tempfile.mkdtemp(prefix="cd-", dir="/tmp")
    _run_dry_tmpdirs.append(config_dir)
    return config_dir


def _assert_owner_only(config_dir, names):
    for name in names:
        path = os.path.join(config_dir, name)
        assert os.path.isfile(path), "%s was not written" % path
        mode = os.stat(path).st_mode & 0o777
        assert mode == 0o600, "%s has mode %o, not 600" % (path, mode)


def _check_new_copies_are_0600(names, home):
    config_dir = _credential_config_dir()
    run_dry(["version"], env={
        "HOME": home, "CANASTA_CONFIG_DIR": config_dir,
    })
    _assert_owner_only(config_dir, names)


def _check_existing_0644_copies_are_tightened(names, home):
    config_dir = _credential_config_dir()
    for name in names:
        path = os.path.join(config_dir, name)
        with open(path, "w") as f:
            f.write("stale\n")
        os.chmod(path, 0o644)
    run_dry(["version"], env={
        "HOME": home, "CANASTA_CONFIG_DIR": config_dir,
    })
    _assert_owner_only(config_dir, names)


class TestCredentialCopiesOwnerOnly:
    """The sanitized Docker config copy carries registry credentials, so
    it must not be readable by other local users, including when a copy
    from an earlier run is 0644.
    """

    NAMES = (".docker-config.json",)

    def test_new_copies_are_0600(self):
        _check_new_copies_are_0600(self.NAMES, _credential_home())

    def test_existing_0644_copies_are_tightened(self):
        _check_existing_0644_copies_are_tightened(
            self.NAMES, _credential_home())


def assert_host_crontab(argv, config_dir):
    """The run was handed a crontab file of its own in the config directory."""
    prefix = "CANASTA_HOST_CRONTAB=%s/.host-crontab." % config_dir
    assert any(a.startswith(prefix) and a[len(prefix):].isdigit()
               for a in argv), argv


def assert_no_env_key(argv, key):
    """Assert no `-e KEY=...` appears in the docker run argv."""
    for i, a in enumerate(argv):
        if a == "-e" and i + 1 < len(argv) and argv[i + 1].startswith(key + "="):
            raise AssertionError(
                "did not expect -e %s=... in argv:\n%s" % (key, "\n".join(argv))
            )


class TestBackupScheduleCrontabWiring:
    """Local 'backup schedule' commands need the host crontab mediated by
    the wrapper, since the container can't reach it. The wrapper passes
    CANASTA_HOST_CRONTAB (the mounted file the playbook edits) and always
    passes CANASTA_CLI_BIN (the host path baked into the cron entry)."""

    def test_cli_bin_always_passed(self):
        argv, _ = run_dry(["doctor"])
        # Path is host-specific; assert the key is present with some value.
        assert any(
            a == "-e" and argv[i + 1].startswith("CANASTA_CLI_BIN=/")
            for i, a in enumerate(argv[:-1])
        ), "CANASTA_CLI_BIN should be passed into the container"

    def test_host_crontab_passed_for_local_schedule_set(self):
        config_dir = tempfile.mkdtemp(prefix="cd-", dir="/tmp")
        _run_dry_tmpdirs.append(config_dir)
        argv, _ = run_dry(
            ["backup", "schedule", "set", "0 5 * * *"],
            env={"CANASTA_CONFIG_DIR": config_dir},
        )
        assert_host_crontab(argv, config_dir)

    def test_host_crontab_passed_for_local_schedule_list_and_remove(self):
        for action in ("list", "remove"):
            config_dir = tempfile.mkdtemp(prefix="cd-", dir="/tmp")
            _run_dry_tmpdirs.append(config_dir)
            argv, _ = run_dry(
                ["backup", "schedule", action],
                env={"CANASTA_CONFIG_DIR": config_dir},
            )
            assert_host_crontab(argv, config_dir)

    def test_host_crontab_not_passed_for_remote_schedule(self):
        # --host targets a remote crontab over SSH; the container handles it.
        argv, _ = run_dry(["--host", "prod1", "backup", "schedule",
                           "set", "0 5 * * *"])
        assert_no_env_key(argv, "CANASTA_HOST_CRONTAB")

    def test_host_crontab_not_passed_for_non_schedule_commands(self):
        argv, _ = run_dry(["backup", "create", "-i", "x"])
        assert_no_env_key(argv, "CANASTA_HOST_CRONTAB")


class TestRestoreAndGitopsCrontabMediation:
    """backup restore and gitops pull can re-materialize the host crontab
    (from the persisted schedule), so a local run of either must get the
    CANASTA_HOST_CRONTAB mediation, exactly like 'backup schedule'."""

    def test_host_crontab_passed_for_local_backup_restore(self):
        config_dir = tempfile.mkdtemp(prefix="cd-", dir="/tmp")
        _run_dry_tmpdirs.append(config_dir)
        argv, _ = run_dry(["backup", "restore", "-i", "x", "-s", "latest"],
                          env={"CANASTA_CONFIG_DIR": config_dir})
        assert_host_crontab(argv, config_dir)

    def test_host_crontab_passed_for_local_gitops_pull(self):
        config_dir = tempfile.mkdtemp(prefix="cd-", dir="/tmp")
        _run_dry_tmpdirs.append(config_dir)
        argv, _ = run_dry(["gitops", "pull", "-i", "x"],
                          env={"CANASTA_CONFIG_DIR": config_dir})
        assert_host_crontab(argv, config_dir)

    def test_host_crontab_not_passed_for_remote_restore(self):
        argv, _ = run_dry(["--host", "prod1", "backup", "restore",
                           "-i", "x", "-s", "latest"])
        assert_no_env_key(argv, "CANASTA_HOST_CRONTAB")

    def test_host_crontab_not_passed_for_backup_create(self):
        # create doesn't touch the crontab; no mediation needed.
        argv, _ = run_dry(["backup", "create", "-i", "x"])
        assert_no_env_key(argv, "CANASTA_HOST_CRONTAB")


class TestMaintenanceScheduleCrontabMediation:
    """`schedule add|list|remove` edit or read the host crontab, and delete
    clears the instance's schedules from it; `schedule run` does not touch
    it."""

    def _local(self, args):
        config_dir = tempfile.mkdtemp(prefix="cd-", dir="/tmp")
        _run_dry_tmpdirs.append(config_dir)
        argv, _ = run_dry(args, env={"CANASTA_CONFIG_DIR": config_dir})
        return argv, config_dir

    def test_host_crontab_passed_for_local_schedule_commands(self):
        for args in (["schedule", "add", "--name", "x", "--cron",
                      "* * * * *", "--command", "true"],
                     ["schedule", "list"],
                     ["schedule", "remove", "--name", "x"],
                     ["delete", "-i", "x", "--yes"]):
            argv, config_dir = self._local(args)
            assert_host_crontab(argv, config_dir)

    def test_host_crontab_not_passed_for_schedule_run(self):
        argv, _ = self._local(["schedule", "run", "--name", "x"])
        assert_no_env_key(argv, "CANASTA_HOST_CRONTAB")

    def test_host_crontab_not_passed_for_remote_schedule(self):
        argv, _ = run_dry(["--host", "prod1", "schedule", "list"])
        assert_no_env_key(argv, "CANASTA_HOST_CRONTAB")


class TestDeleteCrontabMediation:
    """delete removes the instance's backup schedule, so a local run needs
    the host crontab handed over; a remote one edits that host's crontab."""

    def test_host_crontab_passed_for_local_delete(self):
        config_dir = tempfile.mkdtemp(prefix="cd-", dir="/tmp")
        _run_dry_tmpdirs.append(config_dir)
        argv, _ = run_dry(["delete", "-i", "x", "--yes"],
                          env={"CANASTA_CONFIG_DIR": config_dir})
        assert_host_crontab(argv, config_dir)

    def test_host_crontab_not_passed_for_remote_delete(self):
        argv, _ = run_dry(["--host", "prod1", "delete", "-i", "x", "--yes"])
        assert_no_env_key(argv, "CANASTA_HOST_CRONTAB")

    def test_host_crontab_not_passed_for_delete_as_an_argument(self):
        # Only the command word counts, not an argument spelled 'delete'.
        argv, _ = run_dry(["backup", "create", "-i", "delete"])
        assert_no_env_key(argv, "CANASTA_HOST_CRONTAB")


class TestStartCrontabMediation:
    """start and restart finish a restore whose restart failed, which puts
    the snapshot's schedules back in the host crontab, so a local run needs
    it handed over."""

    @pytest.mark.parametrize("command", ["start", "restart"])
    def test_host_crontab_passed_for_local(self, command):
        config_dir = tempfile.mkdtemp(prefix="cd-", dir="/tmp")
        _run_dry_tmpdirs.append(config_dir)
        argv, _ = run_dry([command, "-i", "x"],
                          env={"CANASTA_CONFIG_DIR": config_dir})
        assert_host_crontab(argv, config_dir)

    @pytest.mark.parametrize("command", ["start", "restart"])
    def test_host_crontab_not_passed_for_remote(self, command):
        argv, _ = run_dry(["--host", "prod1", command, "-i", "x"])
        assert_no_env_key(argv, "CANASTA_HOST_CRONTAB")

    def test_host_crontab_not_passed_for_start_as_an_argument(self):
        argv, _ = run_dry(["backup", "create", "-i", "start"])
        assert_no_env_key(argv, "CANASTA_HOST_CRONTAB")


class TestInstallDockerMode:
    """`canasta install` under the docker wrapper.

    The wrapper passes install through unchanged — the refusal of a
    local install lives in canasta_docker_mode.py
    (check_docker_mode_install_target),
    where the parsed args and the real registry decide whether the
    target is the controller itself or a remote host. That move is what
    makes attached short forms (-Hprod1, -imysite) and pre-command flags
    ('canasta -v install docker') behave; see
    test_docker_mode_install_guard.py for the decision logic.

    These tests only assert pass-through, which is all the wrapper does.
    """

    def _conf(self, config_dir, instances):
        """Seed conf.json with the given instances."""
        path = os.path.join(config_dir, "conf.json")
        with open(path, "w") as f:
            json.dump({"Instances": instances}, f)

    def _config_dir(self):
        config_dir = tempfile.mkdtemp(prefix="cd-", dir="/tmp")
        _run_dry_tmpdirs.append(config_dir)
        return config_dir

    def test_remote_instance_via_i_passes_through(self):
        config_dir = self._config_dir()
        self._conf(config_dir, {"nichework": {
            "id": "nichework", "path": "/srv/nichework",
            "host": "nichework.com", "orchestrator": "compose"}})
        argv, _ = run_dry(
            ["install", "uv:podman-compose", "-i", "nichework"],
            env={"CANASTA_CONFIG_DIR": config_dir},
        )
        assert user_args(argv) == ["install", "uv:podman-compose",
                                   "-i", "nichework"]

    def test_remote_host_via_H_passes_through(self):
        argv, _ = run_dry(["install", "podman", "-H", "prod1.example.com"])
        assert user_args(argv) == ["install", "podman",
                                   "-H", "prod1.example.com"]

    def test_extra_flags_survive_pass_through(self):
        sock = "unix:///run/user/1000/podman/podman.sock"
        argv, _ = run_dry(["install", "podman", "--docker-host", sock,
                           "-H", "node2"])
        assert user_args(argv) == [
            "install", "podman", "--docker-host", sock, "-H", "node2",
        ]

    def test_double_dash_forms_of_target_are_handled(self):
        config_dir = self._config_dir()
        self._conf(config_dir, {"nichework": {
            "id": "nichework", "path": "/srv/nichework",
            "host": "nichework.com", "orchestrator": "compose"}})
        argv, _ = run_dry(
            ["install", "docker", "--id=nichework"],
            env={"CANASTA_CONFIG_DIR": config_dir},
        )
        assert user_args(argv) == ["install", "docker", "--id=nichework"]

    def test_a_local_install_passes_through(self):
        # The wrapper no longer refuses; canasta.py does, so the refusal
        # reaches the user only after the container starts. Tested in
        # test_docker_mode_install_guard.py.
        argv, _ = run_dry(["install", "docker"])
        assert user_args(argv) == ["install", "docker"]

    def test_an_unregistered_instance_passes_through(self):
        config_dir = self._config_dir()
        self._conf(config_dir, {})
        argv, _ = run_dry(["install", "git-crypt", "-i", "nosuch"],
                          env={"CANASTA_CONFIG_DIR": config_dir})
        assert user_args(argv) == ["install", "git-crypt", "-i", "nosuch"]

    def test_a_local_instance_passes_through(self):
        # The registry shape `canasta create` actually writes: a locally
        # created instance has no 'host' key. The wrapper does not look;
        # canasta.py resolves it to the controller and refuses.
        config_dir = self._config_dir()
        self._conf(config_dir, {"local1": {
            "id": "local1", "path": "/srv/local1",
            "orchestrator": "compose"}})
        argv, _ = run_dry(["install", "podman", "-i", "local1"],
                          env={"CANASTA_CONFIG_DIR": config_dir})
        assert user_args(argv) == ["install", "podman", "-i", "local1"]

    def test_host_localhost_passes_through(self):
        argv, _ = run_dry(["install", "podman", "-H", "localhost"])
        assert user_args(argv) == ["install", "podman", "-H", "localhost"]

    def test_non_install_commands_are_unaffected(self):
        argv, _ = run_dry(["version"])
        assert "install" not in user_args(argv)


class TestInstanceMounts:
    """Registered instances outside cwd and $HOME are mounted for every
    command; only upgrade, which writes to each of them, gets them
    read-write."""

    def _run(self, args, short_tmp):
        inst = os.path.join(short_tmp, "inst")
        os.makedirs(inst)
        config = os.path.join(short_tmp, "config")
        os.makedirs(config)
        with open(os.path.join(config, "conf.json"), "w") as f:
            json.dump({"Instances": {"one": {"path": inst}}}, f)
        stubs = os.path.join(short_tmp, "bin")
        os.makedirs(stubs)
        for name, rc in (("docker", 0), ("curl", 1)):
            with open(os.path.join(stubs, name), "w") as f:
                f.write("#!/bin/sh\nexit %d\n" % rc)
            os.chmod(os.path.join(stubs, name), 0o755)
        cwd = tempfile.mkdtemp(prefix="cd-cwd-", dir="/tmp")
        _run_dry_tmpdirs.append(cwd)
        argv, _ = run_dry(args, cwd=cwd, env={
            "CANASTA_CONFIG_DIR": config, "HOME": cwd, "CANASTA_CLI_IMAGE": IMAGE_NAME,
            "PATH": stubs + os.pathsep + os.environ["PATH"]})
        return argv, inst

    def test_other_commands_get_them_read_only(self, short_tmp):
        argv, inst = self._run(["list"], short_tmp)
        assert_volume_mount(argv, inst, inst, ro=True)

    def test_upgrade_gets_them_read_write(self, short_tmp):
        argv, inst = self._run(["upgrade"], short_tmp)
        assert "%s:%s:rw" % (inst, inst) in argv
        assert "%s:%s:ro" % (inst, inst) not in argv


class TestUpgradeWithoutReleaseLookup:
    """When the GitHub tags lookup fails (offline, rate-limited), upgrade
    warns and keeps the current image instead of exiting silently."""

    def test_upgrade_warns_and_continues(self, short_tmp):
        stubs = os.path.join(short_tmp, "bin")
        os.makedirs(stubs)
        for name, rc in (("docker", 0), ("curl", 1)):
            with open(os.path.join(stubs, name), "w") as f:
                f.write("#!/bin/sh\nexit %d\n" % rc)
            os.chmod(os.path.join(stubs, name), 0o755)
        argv, stderr = run_dry(["upgrade"], env={
            "PATH": stubs + os.pathsep + os.environ["PATH"]})
        assert "could not determine the latest release" in stderr
        assert IMAGE_NAME in argv
        assert "upgrade" in user_args(argv)


class TestTtyAllocation:
    """`docker run -t` merges stderr into stdout and rewrites line
    endings, so it is only allocated when stdin and stdout are both
    terminals."""

    @staticmethod
    def _run_with_ttys(stdin_tty, stdout_tty):
        import pty
        base_env = os.environ.copy()
        base_env["CANASTA_DOCKER_DRY_RUN"] = "1"
        config_dir = tempfile.mkdtemp(prefix="cd-", dir="/tmp")
        _run_dry_tmpdirs.append(config_dir)
        base_env["CANASTA_CONFIG_DIR"] = config_dir
        fds = []
        try:
            if stdin_tty:
                m, s = pty.openpty()
                fds += [m, s]
                stdin = s
            else:
                stdin = subprocess.DEVNULL
            if stdout_tty:
                m, s = pty.openpty()
                fds += [m, s]
                stdout = s
            else:
                stdout = subprocess.PIPE
            proc = subprocess.Popen(
                [WRAPPER, "version"], env=base_env, cwd="/tmp",
                stdin=stdin, stdout=stdout, stderr=subprocess.PIPE,
            )
            if stdout_tty:
                os.close(s)
                fds.remove(s)
                chunks = []
                while True:
                    try:
                        data = os.read(m, 4096)
                    except OSError:
                        break
                    if not data:
                        break
                    chunks.append(data)
                out = b"".join(chunks)
                proc.wait()
            else:
                out, _ = proc.communicate()
            assert proc.returncode == 0
            return out.decode().replace("\r\n", "\n").splitlines()
        finally:
            for fd in fds:
                os.close(fd)

    def _run_flags(self, argv):
        return argv[:argv.index(IMAGE_NAME)]

    def test_tty_when_stdin_and_stdout_are_terminals(self):
        argv = self._run_with_ttys(stdin_tty=True, stdout_tty=True)
        assert "-t" in self._run_flags(argv)

    def test_no_tty_when_stdout_redirected(self):
        argv = self._run_with_ttys(stdin_tty=True, stdout_tty=False)
        flags = self._run_flags(argv)
        assert "-t" not in flags
        assert "-i" in flags

    def test_no_tty_when_stdin_not_terminal(self):
        argv = self._run_with_ttys(stdin_tty=False, stdout_tty=True)
        assert "-t" not in self._run_flags(argv)


class TestInstancesBesideAMountedDirectory:
    """An instance whose path merely starts with the text of the current
    directory or $HOME is not inside it, and needs its own mount."""

    def _mounts(self, tmp, cwd, paths, args, home_suffix=""):
        home = os.path.join(tmp, "home", "user")
        config = os.path.join(tmp, "config")
        for d in [home, config, cwd] + list(paths.values()):
            os.makedirs(d, exist_ok=True)
        with open(os.path.join(config, "conf.json"), "w") as f:
            json.dump({"Instances": {i: {"path": p} for i, p in paths.items()}}, f)
        argv, _ = run_dry(args, cwd=cwd, env={
            "HOME": home + home_suffix, "CANASTA_CONFIG_DIR": config})
        mounts = [argv[i + 1] for i, a in enumerate(argv) if a == "-v"]
        return [m for m in mounts for p in paths.values()
                if m.split(":")[0] == p]

    def test_sibling_of_cwd_is_mounted(self, short_tmp):
        wiki, wiki2 = short_tmp + "/wiki", short_tmp + "/wiki2"
        mounts = self._mounts(short_tmp, wiki, {"wiki2": wiki2}, ["list"])
        assert mounts == ["%s:%s:ro" % (wiki2, wiki2)]

    def test_sibling_of_home_is_mounted(self, short_tmp):
        inst = short_tmp + "/home/user2/wiki"
        mounts = self._mounts(short_tmp, short_tmp + "/work",
                              {"wiki": inst}, ["list"])
        assert mounts == ["%s:%s:ro" % (inst, inst)]

    def test_chosen_sibling_of_cwd_is_mounted_writable(self, short_tmp):
        wiki, wiki2 = short_tmp + "/wiki", short_tmp + "/wiki2"
        mounts = self._mounts(short_tmp, wiki, {"wiki2": wiki2},
                              ["restart", "-i", "wiki2"])
        assert mounts == ["%s:%s" % (wiki2, wiki2)]

    @pytest.mark.parametrize("home_suffix", ["", "/"])
    def test_instances_inside_cwd_or_home_get_no_mount_of_their_own(
            self, short_tmp, home_suffix):
        work = short_tmp + "/work"
        mounts = self._mounts(short_tmp, work, {
            "below": work + "/wiki",
            "home": short_tmp + "/home/user/wiki",
        }, ["list"], home_suffix)
        assert mounts == []

    @pytest.mark.parametrize("args", [["list"], ["restart", "-i", "wiki"]])
    @pytest.mark.parametrize("where", ["/wiki", "/home/user"])
    def test_an_instance_that_is_cwd_or_home_is_mounted_once(
            self, short_tmp, where, args):
        wiki = short_tmp + where
        cwd = short_tmp + "/wiki"
        mounts = self._mounts(short_tmp, cwd, {"wiki": wiki}, args)
        if where == "/home/user" and "-i" in args:
            # The chosen instance is mounted again, which Docker accepts
            # when both mounts are the same.
            assert set(mounts) == {"%s:%s" % (wiki, wiki)}
        else:
            assert mounts == ["%s:%s" % (wiki, wiki)]
