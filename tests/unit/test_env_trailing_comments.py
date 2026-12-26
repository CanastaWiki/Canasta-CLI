"""A comment after a .env value is not part of the value.

Docker Compose ends a bare value at ` #`, and allows a comment after a
quoted one. Every reader of .env gives the value Compose passes to the
containers.
"""
import json
import os
import shutil
import subprocess
import sys

import pytest
import yaml

import canasta_env
import canasta_env_keys
import canasta_env_quote
import canasta_image_pin
from canasta_env_lines import read_env_file
from mock_ansible import run_module_with_params

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
FILES = os.path.join(ROOT, "roles", "upgrade", "files")
sys.path.insert(0, FILES)
import probe_migration_state

READINGS = {
    "off # note": "off",
    "off   # note": "off",
    '"off" # note': "off",
    "'off' # note": "off",
    '"off"#note': "off",
    "'it\\'s' # it's": "it's",
    '"off" # "note"': "off",
    '"a # b"': "a # b",
    "'a # b'": "a # b",
    "'a # b' # c": "a # b",
    'a "b" # note': 'a "b"',
    "off#note": "off#note",
    "#note": "#note",
    " # note": "# note",
    "off\t# note": "off\t# note",
    "plain": "plain",
    "": "",
}


@pytest.fixture
def env_path(tmp_path):
    path = tmp_path / ".env"
    path.write_text("".join(
        "K%d=%s\n" % (i, raw) for i, raw in enumerate(READINGS)))
    return path


def _expected():
    return {"K%d" % i: value for i, value in enumerate(READINGS.values())}


@pytest.mark.parametrize("raw,value", READINGS.items())
def test_values_are_read_without_their_comment(raw, value):
    assert canasta_env_quote.unquote_value(raw) == value
    assert canasta_env_quote.unquote_value(raw + "\r") == value
    assert probe_migration_state.unquote(raw) == value


def test_shell_readers_agree(env_path):
    out = subprocess.run(
        ["sh", "-c", canasta_env_quote.decode_sed_command(str(env_path))],
        capture_output=True, text=True, check=True).stdout
    assert dict(line.split("=", 1) for line in out.splitlines()) == _expected()


def test_the_decoder_leaves_comment_lines(tmp_path):
    path = tmp_path / ".env"
    path.write_text("# A=1 # x\nB=2\n")
    out = subprocess.run(
        ["sh", "-c", canasta_env_quote.decode_sed_command(str(path))],
        capture_output=True, text=True, check=True).stdout
    assert out == "# A=1 # x\nB=2\n"


def _compose_available():
    return shutil.which("docker") is not None and subprocess.run(
        ["docker", "compose", "version"], capture_output=True).returncode == 0


@pytest.mark.skipif(not _compose_available(), reason="needs docker compose")
def test_compose_reads_the_same_values(env_path):
    (env_path.parent / "docker-compose.yml").write_text(
        "services:\n  web:\n    image: alpine\n    environment:\n"
        + "".join("      - %s=${%s}\n" % (k, k) for k in _expected()))
    out = subprocess.run(
        ["docker", "compose", "config", "--format", "json"],
        cwd=str(env_path.parent), capture_output=True, text=True, check=True).stdout
    assert json.loads(out)["services"]["web"]["environment"] == _expected()
    assert read_env_file(str(env_path)) == _expected()


@pytest.mark.parametrize("raw", ["off # note", '"off" # note'])
def test_a_commented_plain_http_setting_is_tls_mode_off(tmp_path, raw):
    path = tmp_path / ".env"
    path.write_text("CADDY_TLS_MODE=internal\nCADDY_AUTO_HTTPS=%s\n" % raw)
    assert canasta_env_keys.modernize_values(
        read_env_file(str(path)))["TLS_MODE"] == "off"


def test_quoting_a_dollar_keeps_the_comment_outside():
    assert canasta_env_quote.requote_raw("ab$cd # x", set()) == ("'ab$cd' # x", False)
    assert canasta_env_quote.requote_raw("ab # costs $5", set()) == (None, False)


@pytest.mark.parametrize("image", [
    "ghcr.io/canastawiki/canasta:5.0.4 # pinned",
    '"ghcr.io/canastawiki/canasta:5.0.4" # pinned'])
def test_a_commented_image_pin_is_a_pin(image):
    assert canasta_image_pin.is_cli_image_pin(image)


@pytest.mark.parametrize("image,expected", [
    ("ghcr.io/canastawiki/canasta:3.6.10", True),
    ("ghcr.io/canastawiki/canasta:5.0.4-rc.1", True),
    ("ghcr.io/canastawiki/canasta:5.0.4", True),
    ("ghcr.io/canastawiki/canasta:5.0.5-rc.1", False),
    ("ghcr.io/canastawiki/canasta:5.0.5", False),
    ("canasta:local", False),
    ("", False),
])
def test_release_up_to(image, expected):
    assert canasta_image_pin.is_release_up_to(image, "5.0.4") is expected


def _quote_whole(tmp_path, content):
    path = tmp_path / ".env"
    path.write_text(content)
    result, failed, _ = run_module_with_params(canasta_env, {
        "path": str(path), "state": "quote_whole", "key": None, "value": None,
        "keys": ["RESTIC_PASSWORD", "RESTIC_REPOSITORY"]})
    assert not failed
    return result, path.read_text()


@pytest.mark.parametrize("raw", ["ab #cd", '"ab" # cd', "a$b #cd", "it's #1"])
def test_quote_whole_keeps_all_the_text(tmp_path, raw):
    result, text = _quote_whole(tmp_path, "RESTIC_PASSWORD=%s\nA=1 # x\n" % raw)
    assert result["requoted_keys"] == ["RESTIC_PASSWORD"]
    assert text.splitlines()[1] == "A=1 # x"
    assert read_env_file(str(tmp_path / ".env"))["RESTIC_PASSWORD"] == raw


def test_quote_whole_leaves_what_no_comment_follows(tmp_path):
    content = "RESTIC_PASSWORD='ab #cd'\nRESTIC_REPOSITORY=/srv/a#b\n"
    result, text = _quote_whole(tmp_path, content)
    assert text == content and not result["changed"]


def test_quote_whole_reports_text_it_cannot_quote(tmp_path):
    content = "RESTIC_PASSWORD=ab #c\\\n"
    result, text = _quote_whole(tmp_path, content)
    assert text == content
    assert result["conflict_keys"] == ["RESTIC_PASSWORD"]


def _play(tmp_path, tasks, play_vars):
    play = tmp_path / "play.yml"
    play.write_text(yaml.safe_dump([{
        "hosts": "localhost", "connection": "local", "gather_facts": False,
        "vars": play_vars, "tasks": tasks}]))
    env = {k: v for k, v in os.environ.items() if not k.startswith("ANSIBLE_")}
    env.update(ANSIBLE_NOCOLOR="1", ANSIBLE_HOME=str(tmp_path / "ansible-home"),
               ANSIBLE_CONFIG=os.path.join(ROOT, "ansible.cfg"))
    return subprocess.run(
        [os.path.join(os.path.dirname(sys.executable), "ansible-playbook"),
         "-i", "localhost,", str(play)],
        capture_output=True, text=True, env=env, cwd=tmp_path)


@pytest.mark.parametrize("image,quoted,warned", [
    ("ghcr.io/canastawiki/canasta:5.0.4", True, False),
    ("ghcr.io/canastawiki/canasta:3.6.10", True, False),
    (None, True, False),
    ("ghcr.io/canastawiki/canasta:5.0.5", False, False),
    ("canasta:local", False, True),
])
def test_upgrade_keeps_the_password_restic_was_given(tmp_path, image, quoted, warned):
    inst = tmp_path / "inst"
    inst.mkdir()
    env_file = inst / ".env"
    env_file.write_text("RESTIC_PASSWORD=ab #cd\n"
                        + ("CANASTA_IMAGE=%s\n" % image if image else ""))
    migrations = os.path.join(ROOT, "roles", "upgrade", "tasks")
    proc = _play(tmp_path, [
        {"ansible.builtin.include_tasks": os.path.join(migrations, name)}
        for name in ("pre_migration_probe.yml", "migrations/quote_restic_values.yml")
    ], {"instance_path": str(inst), "canasta_root": ROOT,
        "ansible_python_interpreter": sys.executable})
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert read_env_file(str(env_file))["RESTIC_PASSWORD"] == (
        "ab #cd" if quoted else "ab")
    assert ("Quoted RESTIC_PASSWORD" in proc.stdout) is quoted
    assert ("Warning: restic does not receive" in proc.stdout) is warned


def test_the_restic_values_are_quoted_before_the_dollar_values():
    with open(os.path.join(ROOT, "roles", "upgrade", "tasks", "run_migrations.yml")) as f:
        text = f.read()
    assert text.index("- quote_restic_values.yml") < text.index("- quote_env_dollar_values.yml")


@pytest.mark.parametrize("older_major,wiki,quoted", [
    (False, None, True),
    (False, "main", False),
    (True, None, False),
])
def test_a_full_restore_keeps_the_password_restic_was_given(
        tmp_path, older_major, wiki, quoted):
    with open(os.path.join(ROOT, "roles", "compose", "tasks", "restore_instance.yml")) as f:
        tasks = yaml.safe_load(f)
    names = [t.get("name") for t in tasks]
    at = names.index("Keep the restored restic values whole")
    assert names.index("Copy files from volume to host") < at
    inst = tmp_path / "inst"
    inst.mkdir()
    env_file = inst / ".env"
    env_file.write_text("RESTIC_PASSWORD=ab #cd\n"
                        "CANASTA_IMAGE=ghcr.io/canastawiki/canasta:5.0.3\n")
    play_vars = {"instance_path": str(inst), "canasta_root": ROOT,
                 "_restore_older_release": older_major,
                 "ansible_python_interpreter": sys.executable}
    if wiki:
        play_vars["wiki"] = wiki
    proc = _play(tmp_path, [tasks[at]], play_vars)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert read_env_file(str(env_file))["RESTIC_PASSWORD"] == (
        "ab #cd" if quoted else "ab")
