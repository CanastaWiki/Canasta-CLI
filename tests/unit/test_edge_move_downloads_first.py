"""Before a host's instances move behind the HAProxy edge, which replaces
their docker-compose.yml, the images they need are downloaded. If one is
missing, none of them moves and none is upgraded.

Runs the real _edge_convert_host.yml and _edge_download.yml. The plan, the
download and the steps of the move are stubs.
"""

import json
import os
import shutil
import subprocess
import sys

import pytest
import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.template import Templar, trust_as_template

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


def _write(path, tasks):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(tasks))


def _log(what, name):
    return {"ansible.builtin.shell": {
        "cmd": "echo %s {{ %s }} >> {{ log }}" % (what, name)}}


@pytest.fixture
def move(tmp_path):
    root = tmp_path / "canasta"
    shutil.copytree(os.path.join(REPO_ROOT, "playbooks"), root / "playbooks")
    for name in ("prepare", "join"):
        _write(root / "playbooks" / ("_edge_convert_%s.yml" % name),
               [_log(name, "_edge_inst.key")])
    upgrade = root / "roles" / "upgrade" / "tasks"
    _write(upgrade / "check_image_space.yml", [_log("space", "instance_id"), {"ansible.builtin.set_fact": {
        "_upgrade_space_reason":
        "{{ \"'%s': not upgraded, because it is too big\" % instance_id"
        " if instance_id in full else '' }}"}}])
    _write(upgrade / "download_images.yml", [
        _log("download", "instance_id ~ '@' ~ instance_docker_host"),
        {"ansible.builtin.set_fact": {
            "_upgrade_download_reason":
            "{{ \"'%s': not upgraded, because x:1 could not be downloaded\" % instance_id"
            " if instance_id in missing else '' }}",
            "_upgrade_images_ready": "{{ instance_id not in missing }}"}}])

    def run(missing=(), full=(), busy=(), convert=("one", "two"), built=(),
            lost=()):
        log = tmp_path / "log"
        log.write_text("")
        (tmp_path / "locks").mkdir(exist_ok=True)
        for name in lost:
            (tmp_path / "locks" / (name + ".lost")).write_text("Another command began.")
        entries = []
        for name in ("one", "two", "behind"):
            (tmp_path / name).mkdir(exist_ok=True)
            value = {"path": str(tmp_path / name), "dockerHost": "sock-" + name}
            if name in built:
                value["buildFrom"] = "/src"
            entries.append({"key": name, "value": value})
        _write(root / "playbooks" / "_edge_plan_host.yml", [
            {"ansible.builtin.set_fact": {"_edge_plan": {
                "refuse": None, "held": [], "convert": list(convert)}}}])
        play = tmp_path / "play.yml"
        _write(play, [{
            "hosts": "localhost", "connection": "local", "gather_facts": False,
            "vars": {
                "ansible_python_interpreter": sys.executable,
                "canasta_root": str(root), "log": str(log),
                "missing": list(missing), "full": list(full),
                "_edge_host_name": "localhost", "_edge_host_instances": entries,
                "_upgrade_busy": {b: "x" for b in busy},
                "_upgrade_default_compose_command": "true",
                "_upgrade_default_inspect_command": "true"},
            "tasks": [
                {"ansible.builtin.include_tasks":
                 str(root / "playbooks" / "_edge_convert_host.yml")},
                {"ansible.builtin.copy": {
                    "dest": str(tmp_path / "result"),
                    "content": "{{ {'failures': _upgrade_failures | default([]),"
                               " 'refused': _edge_refused | default([]),"
                               " 'refusals': _edge_refusals | default(0) | int,"
                               " 'downloaded': _edge_downloaded | default({}),"
                               " 'socket': instance_docker_host | default('')}"
                               " | to_json }}"}}]}])
        proc = subprocess.run(
            [os.path.join(os.path.dirname(sys.executable), "ansible-playbook"),
             "-i", "localhost,", str(play)], capture_output=True, text=True,
            env=dict(os.environ, ANSIBLE_NOCOLOR="1", CANASTA_CONFIG_DIR=str(tmp_path),
                     ANSIBLE_FILTER_PLUGINS=os.path.join(REPO_ROOT, "filter_plugins")))
        assert proc.returncode == 0, proc.stdout + proc.stderr
        return log.read_text().splitlines(), json.loads((tmp_path / "result").read_text())

    return run


SPACE = ["space one", "space two"]
DOWNLOAD = ["download one@sock-one", "download two@sock-two"]


def test_every_moving_instance_downloads_before_any_is_prepared(move):
    log, result = move()
    assert log == SPACE + DOWNLOAD + [
        "prepare one", "prepare two", "join one", "join two"]
    assert result == {"failures": [], "refused": [], "refusals": 0, "socket": "",
                      "downloaded": {"one": True, "two": True}}


def test_a_missing_image_keeps_the_whole_host_as_it_is(move):
    log, result = move(missing=["two"])
    assert log == SPACE + DOWNLOAD
    assert result["refused"] == ["one", "two"] and result["refusals"] == 1
    assert result["failures"] == [
        "not upgrading one, two on localhost: instances move behind the HAProxy"
        " edge together, and 'two': x:1 could not be downloaded"]
    assert result["downloaded"] == {"one": True}


def test_nothing_is_downloaded_when_an_image_does_not_fit(move):
    log, result = move(full=["two"])
    assert log == SPACE
    assert "'two': it is too big" in result["failures"][0]
    assert result["refused"] == ["one", "two"]


def test_an_instance_that_another_command_took_keeps_the_host_from_moving(move):
    log, result = move(lost=["two"])
    assert log == SPACE + DOWNLOAD
    assert result["failures"][0].endswith("and 'two': Another command began.")


def test_an_instance_built_from_source_downloads_nothing(move):
    log, _ = move(built=["one"])
    assert log[:3] == ["space two", "download two@sock-two", "prepare one"]


def test_nothing_is_downloaded_for_a_host_that_does_not_move(move):
    assert move(convert=())[0] == []
    assert move(busy=["one"])[0] == []


def _single():
    with open(os.path.join(REPO_ROOT, "playbooks", "_upgrade_single.yml")) as f:
        return {t["name"]: t for t in yaml.safe_load(f)}


def _value(expression, **names):
    return Templar(loader=DataLoader(), variables={
        "instance_id": "one", "_inst": {"value": {}}, **names}).template(
            trust_as_template(expression))


@pytest.mark.parametrize("downloaded, repeat", [
    ({}, True), ({"two": True}, True), ({"one": False}, True), ({"one": True}, False)])
def test_the_upgrade_repeats_only_an_incomplete_download(downloaded, repeat):
    tasks = _single()
    condition = next(c for c in tasks["Download the images the upgrade needs"]["when"]
                     if "_edge_downloaded" in c)
    space = tasks["Check that the image pull fits on the disk"]
    for expression in ("{{ %s }}" % condition, space["vars"]["space_measure_image"]):
        assert _value(expression, _edge_downloaded=downloaded) is repeat
        assert _value(expression) is True
    # The minimum free space is checked either way.
    assert "_edge_downloaded" not in str(space["when"])
    reset = tasks["Reset the image download for this instance"]
    assert _value(reset["ansible.builtin.set_fact"]["_upgrade_images_ready"],
                  _edge_downloaded=downloaded) is not repeat
