"""upgrade refuses an instance whose docker-compose.override.yml would
defeat it, before it changes anything.

An image the override pins for web or caddy wins over the .env key the
upgrade moves, so the instance kept running its old image while the
upgrade reported success. An elasticsearch service in the override, which
the stack no longer defines, kept the instance from starting after the
move to OpenSearch.
"""

import os
import subprocess
import sys

import pytest
import yaml

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
SINGLE = os.path.join(REPO_ROOT, "playbooks", "_upgrade_single.yml")
sys.path.insert(0, os.path.join(REPO_ROOT, "filter_plugins"))

from canasta_images import canasta_override_upgrade_problems as problems

PREFLIGHT = [
    "Reset the override check for this instance",
    "Check docker-compose.override.yml for what would defeat the upgrade",
    "Skip an instance whose override would defeat the upgrade",
    "Decide whether the instance upgrades",
]


def _single():
    with open(SINGLE) as f:
        return yaml.safe_load(f)


class TestTheFilter:
    def test_a_web_image_pin_is_a_problem(self):
        found = problems(
            "services:\n  web:\n    image: ghcr.io/canastawiki/canasta@sha256:abc\n")
        assert len(found) == 1
        assert "web service" in found[0]
        assert "ghcr.io/canastawiki/canasta@sha256:abc" in found[0]
        assert "CANASTA_IMAGE" in found[0]

    def test_a_caddy_image_pin_is_a_problem(self):
        found = problems("services:\n  caddy:\n    image: caddy:2.8\n")
        assert len(found) == 1
        assert "CANASTA_CADDY_IMAGE" in found[0]

    @pytest.mark.parametrize("image", [
        "${CANASTA_IMAGE}",
        "${CANASTA_IMAGE:-ghcr.io/canastawiki/canasta:latest}",
    ])
    def test_an_image_named_by_the_env_key_is_fine(self, image):
        assert problems("services:\n  web:\n    image: %s\n" % image) == []

    def test_a_built_image_is_fine(self):
        assert problems(
            "services:\n  web:\n    build: ./custom\n    image: mywiki:custom\n") == []

    def test_other_web_settings_are_fine(self):
        assert problems(
            "services:\n  web:\n    environment:\n      A: b\n"
            "  db:\n    image: mariadb:11.4\n") == []

    def test_an_elasticsearch_service_is_a_problem(self):
        found = problems(
            "services:\n  elasticsearch:\n    environment:\n      - x=y\n")
        assert len(found) == 1
        assert "elasticsearch service" in found[0]

    def test_both_problems_are_reported(self):
        found = problems(
            "services:\n  web:\n    image: old:1\n"
            "  elasticsearch:\n    image: es@sha256:def\n")
        assert len(found) == 2

    @pytest.mark.parametrize("text", [
        "", "# nothing\n", "services:\n", "services: [a]\n", "- a\n",
        "services:\n  web: [\n",
    ])
    def test_empty_odd_or_broken_text_has_no_problems(self, text):
        assert problems(text) == []


def _run(tmp_path, override):
    site = tmp_path / "site"
    site.mkdir()
    if override is not None:
        (site / "docker-compose.override.yml").write_text(override)
    tasks = [t for t in _single() if t.get("name") in PREFLIGHT]
    assert [t["name"] for t in tasks] == PREFLIGHT
    tasks.append({"ansible.builtin.debug": {"msg": (
        "SKIP=<<{{ _upgrade_skip }}>> FAILURES=<<{{ _upgrade_failures"
        " | default([]) | join('|') }}>>")}})
    play = tmp_path / "play.yml"
    play.write_text(yaml.safe_dump([{
        "hosts": "localhost",
        "connection": "local",
        "gather_facts": False,
        "vars": {"canasta_root": REPO_ROOT, "instance_id": "site",
                 "instance_path": str(site), "unfinished_pull": False,
                 "_upgrade_caddy_tls": {}, "_upgrade_space_reason": "",
                 "_upgrade_download_reason": "",
                 "_upgrade_db_password_reason": "",
                 "ansible_python_interpreter": sys.executable},
        "tasks": tasks,
    }]))
    env = dict(os.environ, ANSIBLE_NOCOLOR="1", ANSIBLE_LOCALHOST_WARNING="0",
               ANSIBLE_STDOUT_CALLBACK="canasta_minimal",
               ANSIBLE_CALLBACK_PLUGINS=os.path.join(REPO_ROOT, "callback_plugins"),
               ANSIBLE_FILTER_PLUGINS=os.path.join(REPO_ROOT, "filter_plugins"))
    playbook = os.path.join(os.path.dirname(sys.executable), "ansible-playbook")
    proc = subprocess.run([playbook, "-i", "localhost,", str(play)],
                          capture_output=True, text=True, env=env, cwd=tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    # A refusal is reported once, in the failures summary.
    assert "Error:" not in proc.stdout + proc.stderr, proc.stdout + proc.stderr
    skip = proc.stdout.split("SKIP=<<", 1)[1].split(">>", 1)[0]
    failures = proc.stdout.split("FAILURES=<<", 1)[1].split(">>", 1)[0]
    return skip, failures


class TestTheCheck:
    def test_a_pinned_web_image_skips_the_instance(self, tmp_path):
        skip, failures = _run(
            tmp_path, "services:\n  web:\n    image: ghcr.io/canastawiki/canasta@sha256:abc\n")
        assert skip == "True"
        assert failures.startswith("'site': not upgraded, because ")
        assert "web service" in failures

    def test_an_elasticsearch_service_skips_the_instance(self, tmp_path):
        skip, failures = _run(
            tmp_path, "services:\n  elasticsearch:\n    mem_limit: 2g\n")
        assert skip == "True"
        assert "elasticsearch service" in failures

    def test_an_override_without_either_goes_ahead(self, tmp_path):
        skip, failures = _run(
            tmp_path, "services:\n  web:\n    environment:\n      A: b\n")
        assert skip == "False"
        assert failures == ""

    def test_no_override_goes_ahead(self, tmp_path):
        skip, failures = _run(tmp_path, None)
        assert skip == "False"
        assert failures == ""


class TestTheOrder:
    def test_the_check_runs_before_the_upgrade_role(self):
        names = [t.get("name") for t in _single()]
        assert names.index(
            "Check docker-compose.override.yml for what would defeat the upgrade") < (
            names.index("Run upgrade role (migrations + refresh + restart)"))
