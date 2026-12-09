"""Guard: a maintenance-script config key recognized by `config set` must also
be forwarded to the container on BOTH orchestrators, or the set silently does
nothing (the value lands in .env but never reaches the pods/containers).

Keys whose defaults live in the image ENV are forwarded through
docker-compose.web-env.yml when .env sets them (covered in
test_maintenance_env_overlay.py); they must NOT have a Compose fallback, since
podman-compose before 1.4.0 passes `${KEY:-default}` through literally. Every key in
the "Maintenance scripts" group must still be in the K8s
_k8s_pod_env_allowlist (which curates which .env keys reach the web pods via
the env ConfigMap).
"""

import os
import re

import yaml

REPO_ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
DEFAULTS = os.path.join(REPO_ROOT, "roles", "config", "defaults", "main.yml")
COMPOSE = os.path.join(
    REPO_ROOT, "roles", "orchestrator", "files", "compose", "docker-compose.yml")
K8S_SYNC = os.path.join(
    REPO_ROOT, "roles", "orchestrator", "tasks", "k8s_sync_config.yml")


def _maintenance_keys():
    data = yaml.safe_load(open(DEFAULTS))
    return {e["name"] for e in data["canasta_known_keys"]
            if e.get("group") == "Maintenance scripts"}


def _maintenance_defaults():
    data = yaml.safe_load(open(DEFAULTS))
    return {e["name"]: e.get("default", "") for e in data["canasta_known_keys"]
            if e.get("group") == "Maintenance scripts"}


def _compose_web_env_fallbacks():
    doc = yaml.safe_load(open(COMPOSE))
    fallbacks = {}
    for item in doc["services"]["web"]["environment"]:
        key, value = item.split("=", 1)
        m = re.fullmatch(r"\$\{%s:-(.*)\}" % re.escape(key), value)
        fallbacks[key] = m.group(1) if m else None
    return fallbacks


def _compose_web_env_keys():
    doc = yaml.safe_load(open(COMPOSE))
    env = doc["services"]["web"]["environment"]
    # Entries are "KEY=${KEY:-default}" strings.
    return {item.split("=", 1)[0] for item in env}


# Image defaults from the canasta-base Dockerfile. These keys must be left out
# of the base compose file so an unset value keeps the image default.
IMAGE_DEFAULT_KEYS = {
    "MW_ENABLE_JOB_RUNNER": "true",
    "MW_JOB_RUNNER_PAUSE": "2",
    "MW_JOB_RUNNER_MEMORY_LIMIT": "512M",
    "MW_ENABLE_TRANSCODER": "true",
    "MW_JOB_TRANSCODER_PAUSE": "60",
    "MW_ENABLE_LOG_ROTATOR": "true",
    "MW_AUTOUPDATE": "true",
}


def _k8s_pod_env_allowlist():
    tasks = yaml.safe_load(open(K8S_SYNC))
    for t in tasks:
        sf = t.get("ansible.builtin.set_fact") or t.get("set_fact") or {}
        if "_k8s_pod_env_allowlist" in sf:
            return set(sf["_k8s_pod_env_allowlist"])
    return set()


class TestMaintenanceEnvForwarding:
    def test_group_is_populated(self):
        keys = _maintenance_keys()
        assert "MW_ENABLE_JOB_RUNNER" in keys, (
            "config set must recognize the maintenance-script control vars")

    def test_image_default_keys_are_not_in_compose_web(self):
        present = set(IMAGE_DEFAULT_KEYS) & _compose_web_env_keys()
        assert not present, (
            "maintenance keys with an image default must not have a Compose "
            "fallback: podman-compose passes ${KEY:-default} through literally "
            "and silently disables the default-true controls: %s"
            % sorted(present))

    def test_documented_defaults_match_image_defaults(self):
        documented = _maintenance_defaults()
        mismatched = {
            key: (documented.get(key), default)
            for key, default in IMAGE_DEFAULT_KEYS.items()
            if documented.get(key) != default
        }
        assert not mismatched, (
            "canasta_known_keys defaults that differ from the image defaults "
            "(documented, image): %s" % mismatched)

    def test_keys_without_image_default_keep_compose_fallback(self):
        fallbacks = _compose_web_env_fallbacks()
        for key, default in (("MW_JOB_RUNNER_MAXTIME", "60"),
                             ("MW_JOB_RUNNER_MAXJOBS", "")):
            assert fallbacks.get(key) == default, key
