"""`canasta upgrade` in Docker mode stays within the installed major.

The wrapper picks the CLI image itself, before canasta.py runs, so the
native self-update's major cap and the checks and backups of
`--allow-major` apply only if the wrapper applies them too.
"""

import os
import shutil
import subprocess
from urllib.parse import urlparse

import pytest

from test_canasta_docker import (
    WRAPPER, assert_env_var, assert_host_crontab, run_dry)

REPO = "ghcr.io/canastawiki/canasta-ansible:"
TAGS_JSON = '[{"name": "v5.0.0"}, {"name": "v5.0.0-rc.1"}, {"name": "v4.34.1"}, {"name": "v4.30.0"}]'


@pytest.fixture
def stubs(tmp_path):
    """docker and curl stubs. curl answers the tags API with $TAGS_JSON and
    logs every URL it is asked for; docker succeeds and prints nothing."""
    bin_dir = str(tmp_path / "bin")
    os.makedirs(bin_dir)
    log = str(tmp_path / "curl.log")
    with open(os.path.join(bin_dir, "curl"), "w") as f:
        f.write('#!/bin/sh\n'
                'for a in "$@"; do case "$a" in http*) echo "$a" >> "%s" ;; esac; done\n'
                'case "$*" in *api.github.com*) printf \'%%s\' "$TAGS_JSON" ;;\n'
                '  */main/VERSION) [ -n "$MAIN_VERSION" ] || exit 22; echo "$MAIN_VERSION" ;;\n'
                '  *) exit 1 ;; esac\n'
                % log)
    with open(os.path.join(bin_dir, "docker"), "w") as f:
        f.write("#!/bin/sh\nexit 0\n")
    for name in ("curl", "docker"):
        os.chmod(os.path.join(bin_dir, name), 0o755)
    return bin_dir, log


def _upgrade(stubs, tmp_path, installed, args=(), tags=TAGS_JSON,
             main_version=""):
    bin_dir, log = stubs
    config = str(tmp_path / "config")
    os.makedirs(config)
    with open(os.path.join(config, "cli_image_tag"), "w") as f:
        f.write(installed + "\n")
    out, err = run_dry(["upgrade"] + list(args), env={
        "CANASTA_CONFIG_DIR": config, "TAGS_JSON": tags,
        "MAIN_VERSION": main_version,
        "PATH": bin_dir + os.pathsep + os.environ["PATH"]})
    with open(os.path.join(config, "cli_image_tag")) as f:
        pinned = f.read().strip()
    urls = open(log).read().split() if os.path.exists(log) else []
    return out, err, pinned, urls


class TestTheDefaultStaysWithinTheMajor:
    def test_a_newer_major_is_not_taken(self, stubs, tmp_path):
        out, _, pinned, _ = _upgrade(stubs, tmp_path, "4.30.0")
        assert pinned == "4.34.1"
        assert REPO + "4.34.1" in out
        assert not any("CANASTA_MAJOR_STEP" in a for a in out)

    def test_the_newer_major_is_named(self, stubs, tmp_path):
        out, _, _, _ = _upgrade(stubs, tmp_path, "4.30.0")
        assert any("A newer major release (5.0.0)" in a
                   and "--allow-major" in a for a in out)

    def test_a_pre_release_is_never_picked(self, stubs, tmp_path):
        _, _, pinned, _ = _upgrade(stubs, tmp_path, "5.0.0")
        assert pinned == "5.0.0"


class TestAPreReleaseInstall:
    """An install of X.0.0-rc.N has no X.x release to move to yet."""

    TAGS = '[{"name": "v5.0.0-rc.1"}, {"name": "v4.34.1"}]'

    def test_it_keeps_the_installed_cli(self, stubs, tmp_path):
        out, _, pinned, _ = _upgrade(stubs, tmp_path, "5.0.0-rc.1",
                                     tags=self.TAGS)
        assert pinned == "5.0.0-rc.1"
        assert REPO + "5.0.0-rc.1" in out
        assert any("no 5.x release yet" in a for a in out)

    def test_it_keeps_its_wrapper(self, stubs, tmp_path):
        _, _, _, urls = _upgrade(stubs, tmp_path, "5.0.0-rc.1",
                                 tags=self.TAGS)
        assert "raw.githubusercontent.com" not in {urlparse(u).hostname for u in urls}

    def test_allow_major_does_not_move_it_back(self, stubs, tmp_path):
        out, _, pinned, _ = _upgrade(stubs, tmp_path, "5.0.0-rc.1",
                                     ["--allow-major"], tags=self.TAGS)
        assert pinned == "5.0.0-rc.1"
        assert not any("CANASTA_MAJOR_STEP" in a for a in out)


class TestAllowMajorGoesInSteps:
    def test_it_runs_the_checks_on_the_latest_of_the_installed_major(
            self, stubs, tmp_path):
        out, _, pinned, _ = _upgrade(stubs, tmp_path, "4.30.0",
                                     ["--allow-major"])
        # The pin moves to 5.0.0 only after the checks pass, which the
        # dry-run harness stops before.
        assert pinned == "4.34.1"
        assert REPO + "4.34.1" in out
        assert_env_var(out, "CANASTA_MAJOR_STEP", "5")

    def test_within_the_latest_major_there_is_no_step(self, stubs, tmp_path):
        out, _, pinned, _ = _upgrade(stubs, tmp_path, "5.0.0",
                                     ["--allow-major"])
        assert pinned == "5.0.0"
        assert not any("CANASTA_MAJOR_STEP" in a for a in out)


def test_the_move_follows_the_checks():
    with open(os.path.join(os.path.dirname(__file__), "..", "..",
                           "canasta-docker")) as f:
        text = f.read()
    block = text[text.index('if [[ -n "$MAJOR_TAG" ]]; then\n    _major_rc=0'):]
    block = block[:block.index("\nfi\n")]
    assert block.index('"$_major_rc" -ne 0') < block.index('> "$PINNED_TAG_FILE"')
    assert block.index('"$DRY_RUN" == "true"') < block.index('> "$PINNED_TAG_FILE"')
    assert block.index("pull") < block.index('> "$PINNED_TAG_FILE"')


def test_upgrade_gets_the_host_crontab(stubs, tmp_path):
    """`upgrade` re-applies each instance's backup schedule."""
    out, _, _, _ = _upgrade(stubs, tmp_path, "4.34.1")
    assert_host_crontab(out, str(tmp_path / "config"))


def test_a_remote_upgrade_leaves_the_host_crontab_alone(stubs, tmp_path):
    out, _, _, _ = _upgrade(stubs, tmp_path, "4.34.1", ["-H", "prod1"])
    assert not any("CANASTA_HOST_CRONTAB" in a for a in out)


def test_the_move_also_installs_the_host_crontab(stubs, tmp_path):
    """`upgrade` hands over the host crontab, which must not end the run
    before the CLI moves to the new major."""
    bin_dir, _ = stubs
    config = tmp_path / "config"
    config.mkdir()
    (config / "cli_image_tag").write_text("4.34.1\n")
    installed = tmp_path / "installed-crontab"
    for name, body in (
            ("docker", 'for a in "$@"; do case "$a" in CANASTA_HOST_CRONTAB=*)\n'
                       'echo "0 2 * * * backup" >> "${a#*=}" ;; esac; done\n'),
            ("crontab", '[ "$1" = -l ] && { echo "no crontab for me" >&2; exit 1; }\ncat "$1" > "%s"\n' % installed)):
        path = os.path.join(bin_dir, name)
        with open(path, "w") as f:
            f.write("#!/bin/sh\n" + body)
        os.chmod(path, 0o755)
    env = dict(os.environ, CANASTA_CONFIG_DIR=str(config), TAGS_JSON=TAGS_JSON,
               PATH=bin_dir + os.pathsep + os.environ["PATH"])
    env.pop("CANASTA_DOCKER_DRY_RUN", None)
    result = subprocess.run([WRAPPER, "upgrade", "--allow-major"], env=env,
                            cwd=str(tmp_path), capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert installed.read_text() == "0 2 * * * backup\n"
    assert (config / "cli_image_tag").read_text().strip() == "5.0.0"


class TestDevStaysWithinTheMajor:
    """`--dev` follows the head of main only while main is on the
    installed major."""

    def test_the_same_major_tracks_main(self, stubs, tmp_path):
        out, _, pinned, _ = _upgrade(stubs, tmp_path, "4.34.1", ["--dev"],
                                     main_version="4.35.0")
        assert pinned == "latest"
        assert any("development (head of main)" in a for a in out)

    @pytest.mark.parametrize("installed,main_version", [
        ("5.0.0-rc.1", "4.35.0"),
        ("4.35.0", "5.0.0"),
        ("4.35.0", ""),
    ])
    def test_another_major_keeps_the_installed_cli(
            self, stubs, tmp_path, installed, main_version):
        out, err, pinned, urls = _upgrade(stubs, tmp_path, installed,
                                          ["--dev"], main_version=main_version)
        assert pinned == installed
        assert REPO + installed in out
        assert "stays within the installed major" in err
        assert not any(urlparse(u).path.endswith("/canasta-docker")
                       for u in urls)


@pytest.mark.parametrize("args", [
    [], ["--allow-major"], ["--allow-major", "--skip-backup"], ["--dev"]])
def test_after_updating_itself_the_wrapper_names_the_same_command(
        stubs, tmp_path, args):
    """The run after it needs the same options: without --allow-major it
    stays on this major, and without --dev it leaves the channel."""
    bin_dir, _ = stubs
    with open(os.path.join(bin_dir, "curl"), "w") as f:
        f.write('#!/bin/sh\n'
                'case "$*" in *api.github.com*) printf \'%s\' "$TAGS_JSON" ;;\n'
                '  */main/VERSION) echo 4.35.0 ;;\n'
                '  *) while [ "$1" != -o ]; do shift; done\n'
                '     echo "# new wrapper" > "$2" ;; esac\n')
    wrapper = tmp_path / "canasta-docker"
    shutil.copy(WRAPPER, wrapper)
    config = tmp_path / "config"
    config.mkdir()
    (config / "cli_image_tag").write_text("4.34.1\n")
    env = dict(os.environ, CANASTA_CONFIG_DIR=str(config), TAGS_JSON=TAGS_JSON,
               PATH=bin_dir + os.pathsep + os.environ["PATH"])
    env.pop("CANASTA_DOCKER_DRY_RUN", None)
    result = subprocess.run([str(wrapper), "upgrade"] + args, env=env,
                            cwd=str(tmp_path), capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert wrapper.read_text() == "# new wrapper\n"
    assert result.stdout.splitlines()[-1] == (
        "Wrapper updated. Run 'canasta %s' again to finish."
        % " ".join(["upgrade"] + args))
