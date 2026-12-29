"""`canasta upgrade` refuses to move an instance from an earlier line.

From 5.0.0 on, the CLI and the Canasta images share a version, so an
instance on a release image of a lower major is on an earlier line. Moving
it is the major upgrade, and only the earlier major's CLI runs that
upgrade's checks and backups (`upgrade --allow-major`). A CLI that got
here another way, such as an old Docker wrapper that crossed the major on
a plain `canasta upgrade`, stops before any instance moves.
"""

import json

import pytest

import canasta


@pytest.fixture
def setup(tmp_path, monkeypatch):
    script = tmp_path / "cli"
    script.mkdir()
    (script / "VERSION").write_text("5.0.0\n")
    monkeypatch.setattr(canasta, "SCRIPT_DIR", str(script))
    config = tmp_path / "config"
    config.mkdir()
    monkeypatch.setenv("CANASTA_CONFIG_DIR", str(config))
    # No test reads the real tags on GitHub.
    monkeypatch.setattr(canasta, "_github_release_tags", lambda: [])

    def register(**images):
        instances = {}
        for iid, image in images.items():
            path = tmp_path / iid
            path.mkdir()
            (path / ".env").write_text("CANASTA_IMAGE=%s\n" % image)
            instances[iid] = {"path": str(path), "host": "localhost"}
        (config / "conf.json").write_text(json.dumps({"Instances": instances}))

    return register, config


def _check():
    try:
        canasta.check_earlier_line_instances()
    except SystemExit as e:
        return e.code
    return 0


def test_an_earlier_line_instance_stops_the_upgrade(setup, capsys):
    register, _ = setup
    register(old="ghcr.io/canastawiki/canasta:3.6.2",
             new="ghcr.io/canastawiki/canasta:5.0.0")
    assert _check() == 1
    err = capsys.readouterr().err
    assert "old: ghcr.io/canastawiki/canasta:3.6.2" in err
    assert "new:" not in err
    assert "latest 4.x release" in err and "--allow-major" in err


def test_a_canasta_base_pin_counts(setup):
    register, _ = setup
    register(base="ghcr.io/canastawiki/canasta-base:3.6.0")
    assert _check() == 1


def test_the_recorded_checks_let_it_through(setup):
    register, config = setup
    register(old="ghcr.io/canastawiki/canasta:3.6.2")
    (config / canasta.MAJOR_MOVE_FILE).write_text("5\n")
    assert _check() == 0


def test_checks_recorded_for_another_major_do_not(setup):
    register, config = setup
    register(old="ghcr.io/canastawiki/canasta:3.6.2")
    (config / canasta.MAJOR_MOVE_FILE).write_text("4\n")
    assert _check() == 1


@pytest.mark.parametrize("image", [
    "ghcr.io/canastawiki/canasta:5.0.0-rc.1",
    "ghcr.io/canastawiki/canasta:5.1.0",
    "example.com/mywiki:3.0.0",
    "",
])
def test_anything_else_is_left_alone(setup, image):
    register, _ = setup
    register(site=image)
    assert _check() == 0


def _git_checkout(script, tags):
    """Make the CLI dir a git checkout holding `tags`."""
    import subprocess
    run = lambda *a: subprocess.run(["git", "-C", str(script)] + list(a),
                                    check=True, capture_output=True)
    run("init", "-q")
    run("-c", "user.name=t", "-c", "user.email=t@example.com",
        "commit", "-q", "--allow-empty", "-m", "x")
    for tag in tags:
        run("tag", tag)


def test_docker_mode_names_the_release_and_the_commands(
        setup, capsys, monkeypatch):
    register, config = setup
    monkeypatch.setattr(canasta, "_github_release_tags", lambda: [
        "v5.0.4", "v5.0.0-rc.1", "v4.35.9", "v4.35.10-rc.1", "v4.35.6",
        "v3.6.8"])
    register(old="ghcr.io/canastawiki/canasta:3.6.2")
    assert _check() == 1
    err = capsys.readouterr().err
    assert "Put the CLI back on v4.35.9" in err
    assert "\n  echo 4.35.9 > %s\n" % (config / "cli_image_tag") in err
    assert err.rstrip().endswith("\n  canasta upgrade --allow-major")
    assert "curl" not in err


def test_docker_mode_without_the_tags_names_the_tag_file(setup, capsys):
    register, config = setup
    register(old="ghcr.io/canastawiki/canasta:3.6.2")
    assert _check() == 1
    err = capsys.readouterr().err
    assert ("Find the latest 4.x release at "
            "https://github.com/CanastaWiki/Canasta-CLI/tags") in err
    assert "leading 'v' to %s" % (config / "cli_image_tag") in err
    assert "--allow-major" in err
    assert "curl" not in err


def test_docker_mode_without_4x_tags_names_the_tag_file(
        setup, capsys, monkeypatch):
    register, config = setup
    monkeypatch.setattr(canasta, "_github_release_tags",
                        lambda: ["v5.0.4", "v3.6.8"])
    register(old="ghcr.io/canastawiki/canasta:3.6.2")
    assert _check() == 1
    err = capsys.readouterr().err
    assert "Find the latest 4.x release" in err
    assert "echo" not in err


class _Response:
    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return self.body


def test_the_release_tags_are_read_from_github(monkeypatch):
    seen = {}

    def urlopen(request, timeout):
        seen["url"] = request.full_url
        seen["timeout"] = timeout
        return _Response(json.dumps(
            [{"name": "v5.0.4"}, {"name": "v4.35.9"}, {"commit": {}}]
        ).encode("utf-8"))

    monkeypatch.setattr(canasta.urllib.request, "urlopen", urlopen)
    assert canasta._github_release_tags() == ["v5.0.4", "v4.35.9"]
    assert seen["url"] == canasta.RELEASE_TAGS_URL
    assert seen["timeout"] == 10


@pytest.mark.parametrize("outcome", [
    OSError("no network"),
    b"not json",
    b'{"message": "API rate limit exceeded"}',
])
def test_unreadable_release_tags_are_none(monkeypatch, outcome):
    def urlopen(request, timeout):
        if isinstance(outcome, Exception):
            raise outcome
        return _Response(outcome)

    monkeypatch.setattr(canasta.urllib.request, "urlopen", urlopen)
    assert canasta._github_release_tags() == []


def test_a_native_install_gets_the_installer_command(setup, capsys):
    register, _ = setup
    _git_checkout(canasta.SCRIPT_DIR,
                  ["v3.6.8", "v4.35.6", "v4.35.7", "v5.0.0", "v5.0.1"])
    register(old="ghcr.io/canastawiki/canasta:3.6.2")
    assert _check() == 1
    err = capsys.readouterr().err
    assert "Put the CLI back on v4.35.7 with the installer" in err
    assert ("| bash -s -- --native --version 4.35.7 --prefix %s"
            % canasta.SCRIPT_DIR) in err
    assert "--allow-major" in err


def test_a_native_install_without_4x_tags_says_so(setup, capsys):
    register, _ = setup
    _git_checkout(canasta.SCRIPT_DIR, ["v5.0.1"])
    register(old="ghcr.io/canastawiki/canasta:3.6.2")
    assert _check() == 1
    err = capsys.readouterr().err
    assert "back on the latest 4.x release with the installer" in err
    assert "--version <latest 4.x version>" in err
