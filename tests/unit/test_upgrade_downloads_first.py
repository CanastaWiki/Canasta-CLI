"""`canasta upgrade` downloads the images the new release needs before it
changes anything of an instance, and skips the instance if one of them can be
neither downloaded nor found on the host.

Runs the real download_images.yml with a compose command and a container
runtime that are shell scripts.
"""

import json
import os
import subprocess
import sys

import pytest
import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.template import Templar, trust_as_template

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
COMMON = os.path.join(REPO_ROOT, "roles", "common")
DOWNLOAD = os.path.join(REPO_ROOT, "roles", "upgrade", "tasks", "download_images.yml")
sys.path.insert(0, os.path.join(REPO_ROOT, "filter_plugins"))

from canasta_edge_render import ACME_IMAGE, HAPROXY_IMAGE, SPOA_IMAGE
from canasta_images import canasta_upgrade_images

OLD = "ghcr.io/canastawiki/canasta:5.0.4"
NEW = "ghcr.io/canastawiki/canasta:5.0.5"
DB = "docker.io/library/mariadb:11.4"
SEARCH = "ghcr.io/canastawiki/canasta-opensearch:"

COMPOSE = """#!/bin/bash
echo "$*" > "$MARKS/compose_args"
echo "$CANASTA_IMAGE|$CANASTA_CADDY_IMAGE|$COMPOSE_PROFILES" > "$MARKS/compose_env"
[ "$CONFIG_RC" = 0 ] || exit "$CONFIG_RC"
cat <<X
services:
  db: {image: "%s"}
  web: {image: "$CANASTA_IMAGE"}
$EXTRA
X
""" % DB

RUNTIME = """#!/bin/bash
case "$1" in
  pull)
    image=${*: -1}
    echo "$*" >> "$MARKS/pulls"
    case " $UNREACHABLE " in
      *" $image "*) echo "first line" >&2; echo "no such host" >&2; exit 1 ;;
    esac
    echo "$image" >> "$MARKS/present" ;;
  image)
    grep -qx "$3" "$MARKS/present" && echo "id-of-$3" ;;
esac
"""


@pytest.fixture
def download(tmp_path):
    inst, marks = tmp_path / "inst", tmp_path / "marks"
    inst.mkdir()
    marks.mkdir()
    for name, text in (("compose", COMPOSE), ("podman-compose", COMPOSE),
                       ("runtime", RUNTIME)):
        (tmp_path / name).write_text(text)
        (tmp_path / name).chmod(0o755)
    (inst / "docker-compose.yml").write_text("old\n")

    def run(env="CANASTA_IMAGE=%s\n" % OLD, unreachable=(), present=(),
            config_rc=0, compose="compose", extra=""):
        if env is not None:
            (inst / ".env").write_text(env)
        (marks / "present").write_text("".join(i + "\n" for i in present))
        before = {p.name: p.read_bytes() for p in inst.iterdir()}
        play = tmp_path / "play.yml"
        play.write_text(yaml.safe_dump([{
            "hosts": "localhost", "connection": "local", "gather_facts": False,
            "vars_files": [os.path.join(REPO_ROOT, "vars", n)
                           for n in ("images.yml", "compose_profiles.yml")],
            "vars": {
                "ansible_python_interpreter": sys.executable,
                "canasta_root": REPO_ROOT, "instance_path": str(inst),
                "instance_id": "docs", "canasta_default_image": NEW,
                "compose_command": str(tmp_path / compose),
                "inspect_command": str(tmp_path / "runtime")},
            "tasks": [
                {"ansible.builtin.include_tasks": DOWNLOAD},
                {"ansible.builtin.copy": {
                    "dest": str(marks / "result"),
                    "content": "{{ {'reason': _upgrade_download_reason,"
                               " 'arrived': _upgrade_image_arrived | default([]),"
                               " 'ready': _upgrade_images_ready} | to_json }}"}}],
        }]))
        environ = {k: v for k, v in os.environ.items()
                   if not k.startswith("ANSIBLE_")}
        environ.update(
            ANSIBLE_NOCOLOR="1", ANSIBLE_LOCALHOST_WARNING="0",
            ANSIBLE_FILTER_PLUGINS=os.path.join(REPO_ROOT, "filter_plugins"),
            ANSIBLE_LIBRARY=os.path.join(COMMON, "library"),
            ANSIBLE_MODULE_UTILS=os.path.join(COMMON, "module_utils"),
            ANSIBLE_HOME=str(tmp_path / "ansible"), MARKS=str(marks),
            UNREACHABLE=" ".join(unreachable), CONFIG_RC=str(config_rc),
            EXTRA=extra)
        proc = subprocess.run(
            [os.path.join(os.path.dirname(sys.executable), "ansible-playbook"),
             "-i", "localhost,", str(play)],
            capture_output=True, text=True, env=environ, cwd=tmp_path)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert {p.name: p.read_bytes() for p in inst.iterdir()} == before
        return json.loads((marks / "result").read_text()), proc.stdout

    run.marks = marks
    return run


def _pulls(download):
    return [line.split()[-1] for line in
            (download.marks / "pulls").read_text().splitlines()]


def test_the_images_of_the_new_release_are_downloaded(download):
    result, _ = download("CANASTA_IMAGE=%s\nCANASTA_ENABLE_CROWDSEC=true\n" % OLD)
    assert _pulls(download) == [DB, SPOA_IMAGE, HAPROXY_IMAGE, ACME_IMAGE, NEW]
    assert result == {"reason": "", "arrived": ["docs"], "ready": True}
    image, caddy, profiles = (
        download.marks / "compose_env").read_text().strip().split("|")
    assert image == NEW
    assert caddy.startswith("ghcr.io/canastawiki/canasta-caddy:")
    assert profiles.split(",") == ["varnish", "crowdsec", "internal-db"]


@pytest.mark.parametrize("missing", [NEW, DB])
def test_a_missing_image_skips_the_instance(download, missing):
    result, _ = download(unreachable=[missing])
    assert result["reason"] == (
        "'docs': not upgraded, because %s could not be downloaded: no such host"
        % missing)
    assert result["ready"] is False


def test_an_image_already_on_the_host_will_do(download):
    images = [NEW, DB, HAPROXY_IMAGE, ACME_IMAGE]
    result, _ = download(unreachable=images, present=images)
    assert result == {"reason": "", "arrived": [], "ready": True}


def test_an_image_the_operator_chose_is_kept(download):
    download("CANASTA_IMAGE=example.com/wiki:7\n")
    assert _pulls(download)[-1] == "example.com/wiki:7"


def test_an_instance_without_an_image_gets_the_default(download):
    download("MYSQL_PASSWORD=x\n")
    assert _pulls(download)[-1] == NEW


@pytest.mark.parametrize("key", ["CANASTA_ENABLE_OPENSEARCH",
                                 "CANASTA_ENABLE_ELASTICSEARCH"])
def test_the_hosts_search_image_is_needed_by_an_instance_that_searches(
        download, key):
    download("CANASTA_IMAGE=%s\n%s=true\n" % (OLD, key))
    assert any(i.startswith(SEARCH) for i in _pulls(download))


def test_podman_compose_gets_the_profiles_as_flags(download):
    download(compose="podman-compose")
    args = (download.marks / "compose_args").read_text()
    assert "--profile varnish --profile internal-db config" in args


def test_the_canasta_image_is_still_checked_when_compose_lists_nothing(download):
    result, _ = download(config_rc=1, unreachable=[NEW])
    assert NEW in result["reason"]


def test_an_incomplete_list_is_not_taken_for_all_images(download):
    result, _ = download(config_rc=1)
    assert result == {"reason": "", "arrived": ["docs"], "ready": False}


def test_an_instance_without_env_is_left_to_the_upgrade(download):
    result, _ = download(env=None)
    assert result == {"reason": "", "arrived": [], "ready": False}
    assert not (download.marks / "pulls").exists()


CONFIG = {
    "web": {"image": NEW},
    "built": {"image": "x", "build": "."},
    "never": {"image": "local", "pull_policy": "never"},
    "arm": {"image": "example.com/a:1", "platform": "linux/arm64"},
    "again": {"image": "example.com/a:1", "platform": "linux/arm64"},
}


def _images(services, **kwargs):
    return canasta_upgrade_images(
        yaml.safe_dump({"services": services}), NEW, **kwargs)


EDGE = [{"image": i, "platform": "", "always": False}
        for i in (HAPROXY_IMAGE, ACME_IMAGE)]


def test_only_images_that_are_pulled_are_listed():
    assert _images(CONFIG) == [
        {"image": "example.com/a:1", "platform": "linux/arm64", "always": False},
        *EDGE, {"image": NEW, "platform": "", "always": False}]


def test_an_image_that_another_service_builds_is_not_downloaded():
    assert [i["image"] for i in _images({
        "web": {"image": NEW}, "jobs": {"image": "mine"},
        "builder": {"image": "mine", "build": "."}})] == [
            HAPROXY_IMAGE, ACME_IMAGE, NEW]


def test_a_release_the_override_builds_on_is_needed():
    built = {"web": {"image": "mine", "build": "."}}
    assert _images(built)[-1]["image"] == NEW
    assert canasta_upgrade_images(
        yaml.safe_dump({"services": built}), "mine") == EDGE


def test_the_bouncer_moves_to_this_releases_image():
    images = _images({"crowdsec-spoa": {"image": "docker.io/crowdsecurity/spoa-bouncer:v0"}})
    assert images[0]["image"] == SPOA_IMAGE
    assert _images({}, crowdsec=True)[0]["image"] == SPOA_IMAGE


def test_the_operators_own_bouncer_image_is_kept():
    mirror = "mirror.example.com/spoa:1"
    images = [i["image"] for i in _images({"crowdsec-spoa": {"image": mirror}}, crowdsec=True)]
    assert mirror in images and SPOA_IMAGE not in images


def test_an_image_that_is_always_pulled_must_download(download):
    extra = '  extra: {image: "example.com/x:1", pull_policy: %s}'
    args = {"unreachable": ["example.com/x:1"], "present": ["example.com/x:1"]}
    assert download(extra=extra % "missing", **args)[0]["reason"] == ""
    assert "example.com/x:1" in download(extra=extra % "always", **args)[0]["reason"]


def _tasks(*path):
    with open(os.path.join(REPO_ROOT, *path)) as f:
        return yaml.safe_load(f)


def test_the_download_comes_last_of_the_checks_and_skips_the_instance():
    tasks = _tasks("playbooks", "_upgrade_single.yml")
    names = [t["name"] for t in tasks]
    at = names.index("Download the images the upgrade needs")
    assert names.index("Skip an instance whose override would defeat the upgrade") < at
    assert at < names.index("Decide whether the instance upgrades")
    decide = tasks[names.index("Decide whether the instance upgrades")]
    assert "_upgrade_download_reason" in decide["ansible.builtin.set_fact"]["_upgrade_skip"]
    when = str(tasks[at]["when"])
    for reason in ("unfinished_pull", "tls_directives", "_upgrade_space_reason",
                   "_upgrade_db_password_reason", "_upgrade_override_reason",
                   "buildFrom"):
        assert reason in when


def _named(tasks, name):
    return next(t for t in tasks if t.get("name") == name)


def test_a_later_failed_pull_does_not_matter_once_every_image_is_there():
    pull = _named(_tasks("roles", "upgrade", "tasks", "main.yml"), "Pull latest images")
    assert "_upgrade_images_ready" in pull["vars"]["pull_may_fail"]
    run = _named(_tasks("roles", "compose", "tasks", "pull.yml"), "Pull images")
    assert run["vars"]["rx_fail"] == "{{ not (pull_may_fail | default(false) | bool) }}"


@pytest.mark.parametrize("pulled, arrived, updated", [
    (False, False, False), (True, False, True), (False, True, True)])
def test_an_image_the_early_download_brought_still_counts_as_new(
        pulled, arrived, updated):
    task = _named(_tasks("roles", "upgrade", "tasks", "main.yml"),
                  "Check if new images were pulled")
    assert Templar(loader=DataLoader(), variables={
        "_pull_changed": pulled, "instance_id": "docs",
        "_upgrade_image_arrived": ["docs" if arrived else "other"]}).template(
            trust_as_template(task["ansible.builtin.set_fact"]["_images_updated"])
        ) is updated
