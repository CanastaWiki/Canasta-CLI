"""`canasta upgrade` never moves an instance back to an older release.

Upgrade moves every Canasta release pin to the running CLI's target. Run by
an older CLI, that would put an instance on an older MediaWiki and
extensions than its database was updated for, so the upgrade stops first.
"""

import json

import pytest

import canasta


@pytest.fixture
def setup(tmp_path, monkeypatch):
    script = tmp_path / "cli"
    script.mkdir()
    monkeypatch.setattr(canasta, "SCRIPT_DIR", str(script))
    config = tmp_path / "config"
    config.mkdir()
    monkeypatch.setenv("CANASTA_CONFIG_DIR", str(config))

    def cli(**files):
        for name, value in files.items():
            (script / name).write_text(value + "\n")

    def register(**images):
        instances = {}
        for iid, image in images.items():
            path = tmp_path / iid
            path.mkdir()
            (path / ".env").write_text("CANASTA_IMAGE=%s\n" % image)
            instances[iid] = {"path": str(path), "host": "localhost"}
        (config / "conf.json").write_text(json.dumps({"Instances": instances}))

    return cli, register


def _check():
    try:
        canasta.check_newer_instances()
    except SystemExit as e:
        return e.code
    return 0


@pytest.mark.parametrize("image", [
    "ghcr.io/canastawiki/canasta:5.0.0",
    "ghcr.io/canastawiki/canasta:5.0.0-rc.1",
    "ghcr.io/canastawiki/canasta:3.6.3",
    "ghcr.io/canastawiki/canasta-base:3.7.0",
    '"ghcr.io/canastawiki/canasta:5.0.0"',
])
def test_a_newer_release_stops_the_upgrade(setup, capsys, image):
    cli, register = setup
    cli(VERSION="4.34.1", CANASTA_VERSION="3.6.2")
    register(site=image, other="ghcr.io/canastawiki/canasta:3.6.0")
    assert _check() == 1
    err = capsys.readouterr().err
    assert "site: %s" % image.strip('"') in err
    assert "other:" not in err
    assert "canasta backup restore" in err


@pytest.mark.parametrize("image", [
    "ghcr.io/canastawiki/canasta:3.6.2",
    "ghcr.io/canastawiki/canasta:3.5.20",
    "ghcr.io/canastawiki/canasta-base:1.3.20",
    "ghcr.io/canastawiki/canasta:latest",
    "example.com/mywiki:9.0.0",
    "",
])
def test_the_same_or_an_older_release_is_upgraded(setup, image):
    cli, register = setup
    cli(VERSION="4.34.1", CANASTA_VERSION="3.6.2")
    register(site=image)
    assert _check() == 0


@pytest.mark.parametrize("image,code", [
    ("ghcr.io/canastawiki/canasta:5.1.0", 1),
    ("ghcr.io/canastawiki/canasta:5.0.0", 0),
])
def test_without_canasta_version_the_cli_version_is_the_target(
        setup, image, code):
    # 5.x: the CLI and the images share one version.
    cli, register = setup
    cli(VERSION="5.0.0")
    register(site=image)
    assert _check() == code
