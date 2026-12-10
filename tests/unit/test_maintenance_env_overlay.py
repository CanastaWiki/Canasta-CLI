"""Maintenance-script controls in .env reach the web container on Compose.

The image supplies defaults for these keys, so the base compose file must not
set them with ${KEY:-default}: podman-compose before 1.4.0 passes that through
as a literal string, which isTrue() reads as false and silently disables the
default-true controls. Only keys .env actually sets are passed, so `config set`
still works while an unset key keeps the image default. Newer podman-compose
versions interpolate the default and do not need this workaround.
"""

import os

import yaml

import canasta_render_web_env
from mock_ansible import run_module_with_params

REPO_ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
OVERLAY = "docker-compose.web-env.yml"

# Image defaults from the canasta-base Dockerfile.
MAINTENANCE_KEYS = {
    "MW_ENABLE_JOB_RUNNER": "true",
    "MW_JOB_RUNNER_PAUSE": "2",
    "MW_JOB_RUNNER_MEMORY_LIMIT": "512M",
    "MW_JOB_RUNNER_MAXTIME": "60",
    "MW_JOB_RUNNER_MAXJOBS": "",
    "MW_ENABLE_TRANSCODER": "true",
    "MW_JOB_TRANSCODER_PAUSE": "60",
    "MW_ENABLE_LOG_ROTATOR": "true",
    "MW_AUTOUPDATE": "true",
}


def _load(*parts):
    with open(os.path.join(REPO_ROOT, *parts)) as f:
        return yaml.safe_load(f)


def _render(inst, env, web_keys=()):
    with open(os.path.join(inst, ".env"), "w") as f:
        f.write(env)
    if web_keys:
        os.makedirs(os.path.join(inst, "config"), exist_ok=True)
        with open(os.path.join(inst, "config", "secret-keys-web"), "w") as f:
            f.write("".join(k + "\n" for k in web_keys))
    result, failed, msg = run_module_with_params(
        canasta_render_web_env, {"instance_path": inst})
    assert not failed, msg
    path = os.path.join(inst, OVERLAY)
    if not os.path.exists(path):
        return result, None
    with open(path) as f:
        return result, yaml.safe_load(f)["services"]["web"]["environment"]


def test_base_compose_file_leaves_maintenance_keys_out():
    compose = _load(
        "roles", "orchestrator", "files", "compose", "docker-compose.yml")
    env = compose["services"]["web"]["environment"]
    names = {e.split("=", 1)[0] for e in env}
    assert not names & set(MAINTENANCE_KEYS)


def test_module_knows_every_maintenance_key():
    assert set(canasta_render_web_env.MAINTENANCE_KEYS) == set(MAINTENANCE_KEYS)


def test_keys_set_in_env_are_passed(tmp_dir):
    env = "".join("%s=1\n" % k for k in MAINTENANCE_KEYS)
    _, overlay = _render(tmp_dir, "MW_SITE_SERVER=x\n" + env)
    assert overlay == ["%s=${%s}" % (k, k) for k in MAINTENANCE_KEYS]


def test_unset_or_empty_keys_are_left_out(tmp_dir):
    _, overlay = _render(
        tmp_dir,
        "MW_ENABLE_LOG_ROTATOR=false\nMW_JOB_RUNNER_PAUSE=\n"
        "MW_JOB_RUNNER_MAXJOBS=\nMW_AUTOUPDATE=''\n")
    assert overlay == ["MW_ENABLE_LOG_ROTATOR=${MW_ENABLE_LOG_ROTATOR}"]


def test_no_layer_when_no_maintenance_key_is_set(tmp_dir):
    result, overlay = _render(tmp_dir, "MW_SITE_SERVER=x\n")
    assert overlay is None and result["keys"] == []


def test_keys_follow_web_keys(tmp_dir):
    _, overlay = _render(
        tmp_dir, "MAPS_API_KEY=v\nMW_ENABLE_LOG_ROTATOR=false\n",
        web_keys=["MAPS_API_KEY"])
    assert overlay == ["MAPS_API_KEY=${MAPS_API_KEY}",
                       "MW_ENABLE_LOG_ROTATOR=${MW_ENABLE_LOG_ROTATOR}"]


def test_pool_and_maintenance_keys_together(tmp_dir):
    _, overlay = _render(
        tmp_dir, "PM_MAX_CHILDREN=12\nMW_ENABLE_LOG_ROTATOR=false\n")
    assert overlay == ["PM_MAX_CHILDREN=${PM_MAX_CHILDREN}",
                       "MW_ENABLE_LOG_ROTATOR=${MW_ENABLE_LOG_ROTATOR}"]


def test_unset_key_is_not_reported_missing(tmp_dir):
    result, _ = _render(
        tmp_dir, "MAPS_API_KEY=v\n", web_keys=["MAPS_API_KEY"])
    assert result["missing"] == []


def test_keys_are_known_with_image_defaults():
    data = _load("roles", "config", "defaults", "main.yml")
    known = {k["name"]: k for k in data["canasta_known_keys"]}
    for key, default in MAINTENANCE_KEYS.items():
        assert key in known, key
        # An empty documented default is represented by a missing field.
        assert known[key].get("default", "") == default, key
