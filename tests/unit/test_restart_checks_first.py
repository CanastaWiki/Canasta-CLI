"""`canasta restart` refuses before it stops anything when the start that
follows would fail: the database password is missing and cannot be
generated, or an image can be neither found on the host nor downloaded.

Runs the real check_restart.yml with a compose command and a container
runtime that are shell scripts.
"""

import os
import subprocess
import sys

import pytest
import yaml

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
COMMON = os.path.join(REPO_ROOT, "roles", "common")
CHECK = os.path.join(REPO_ROOT, "roles", "compose", "tasks", "check_restart.yml")
sys.path.insert(0, os.path.join(REPO_ROOT, "filter_plugins"))

from canasta_edge_render import ACME_IMAGE, HAPROXY_IMAGE, SPOA_IMAGE

WEB = "ghcr.io/canastawiki/canasta:5.0.5"
DB = "docker.io/library/mariadb:11.4"
ALL = (WEB, DB, HAPROXY_IMAGE, ACME_IMAGE)
SIDECARS = "sidecars:\n- name: cache\n  image: example.com/cache:1\n"

COMPOSE = """#!%s
import os, sys, yaml
marks = os.environ["MARKS"]
args = sys.argv[1:]
open(marks + "/compose_args", "w").write(" ".join(args))
open(marks + "/compose_env", "w").write(os.environ.get("COMPOSE_PROFILES", "") + "|"
                                        + os.environ.get("CANASTA_CADDY_IMAGE", ""))
if os.environ["CONFIG_RC"] != "0":
    print("warning: X is not set", file=sys.stderr)
    sys.exit(os.environ["CONFIG_ERROR"])
services = {}
for flag, path in zip(args, args[1:]):
    if flag == "-f":
        services.update(yaml.safe_load(open(path))["services"])
print(yaml.safe_dump({"services": services}))
""" % sys.executable

RUNTIME = """#!/bin/bash
case "$1" in
  pull)
    image=${*: -1}
    echo "$image" >> "$MARKS/pulls"
    echo "$*" >> "$MARKS/pull_args"
    case " $UNREACHABLE " in
      *" $image "*) echo "first line" >&2; echo "no such host" >&2; exit 1 ;;
    esac
    echo "$image" >> "$MARKS/present" ;;
  image) grep -qxF "$3" "$MARKS/present" ;;
  volume) [ "$VOLUME" = 1 ] ;;
  ps) [ "$RUNNING" = 1 ] && echo abc; true ;;
esac
"""


@pytest.fixture
def check(tmp_path):
    inst, marks = tmp_path / "docs", tmp_path / "marks"
    (inst / "config").mkdir(parents=True)
    marks.mkdir()
    for name, text in (("compose", COMPOSE), ("podman-compose", COMPOSE),
                       ("runtime", RUNTIME)):
        (tmp_path / name).write_text(text)
        (tmp_path / name).chmod(0o755)

    def run(env="MYSQL_PASSWORD=x\n", unreachable=(), present=ALL, volume=True,
            running=True, config_rc=0, compose="compose", sidecars=None,
            config_error='service "cache" depends on undefined service "nosuch"',
            web=None, layers=None, services=None):
        (inst / ".env").write_text(env)
        (inst / "docker-compose.yml").write_text(yaml.safe_dump({
            "services": {"web": web or {"image": WEB}, "db": {"image": DB},
                         **(services or {})}}))
        for name, images in (layers or {}).items():
            (inst / ("docker-compose.%s.yml" % name)).write_text(yaml.safe_dump(
                {"services": {k: {"image": v} for k, v in images.items()}}))
        if sidecars:
            (inst / "config" / "sidecars.yaml").write_text(sidecars)
        (marks / "present").write_text("".join(i + "\n" for i in present))

        def files():
            return {str(p): p.read_bytes() for p in inst.rglob("*") if p.is_file()}
        before = files()
        play = tmp_path / "play.yml"
        play.write_text(yaml.safe_dump([{
            "hosts": "localhost", "connection": "local", "gather_facts": False,
            "vars_files": [os.path.join(REPO_ROOT, "vars", n) for n in
                           ("images.yml", "compose_profiles.yml",
                            "secret_classification.yml")],
            "vars": {
                "ansible_python_interpreter": sys.executable,
                "canasta_root": REPO_ROOT, "instance_path": str(inst),
                "instance_id": "docs",
                "compose_command": str(tmp_path / compose),
                "inspect_command": str(tmp_path / "runtime")},
            "tasks": [{"ansible.builtin.include_tasks": CHECK}],
        }]))
        environ = {k: v for k, v in os.environ.items()
                   if not k.startswith("ANSIBLE_")}
        environ.update(
            ANSIBLE_NOCOLOR="1", ANSIBLE_LOCALHOST_WARNING="0",
            ANSIBLE_FILTER_PLUGINS=os.path.join(REPO_ROOT, "filter_plugins"),
            ANSIBLE_LIBRARY=os.path.join(COMMON, "library"),
            ANSIBLE_MODULE_UTILS=os.path.join(COMMON, "module_utils"),
            ANSIBLE_HOME=str(tmp_path / "ansible"), MARKS=str(marks),
            CONFIG_ERROR=config_error, UNREACHABLE=" ".join(unreachable),
            CONFIG_RC=str(config_rc), VOLUME=str(int(volume)),
            RUNNING=str(int(running)))
        proc = subprocess.run(
            [os.path.join(os.path.dirname(sys.executable), "ansible-playbook"),
             "-i", "localhost,", str(play)],
            capture_output=True, text=True, env=environ, cwd=tmp_path)
        assert files() == before
        pulls = marks / "pulls"
        return (proc.returncode, " ".join((proc.stdout + proc.stderr).split()),
                pulls.read_text().split() if pulls.exists() else [])

    run.marks = marks
    return run


def test_a_healthy_instance_passes_without_a_download(check):
    rc, out, pulls = check()
    assert rc == 0, out
    assert pulls == [] and "Downloading" not in out


@pytest.mark.parametrize("running", [True, False])
def test_a_password_that_cannot_be_generated_is_refused(check, running):
    rc, out, _ = check(env="A=b\n", running=running)
    assert rc != 0
    assert "MYSQL_PASSWORD is missing from" in out
    assert "Instance 'docs' was not restarted%s" % (
        " and is still running." if running else ".") in out


def test_a_password_that_can_be_generated_is_left_to_the_start(check):
    rc, out, _ = check(env="A=b\n", volume=False)
    assert rc == 0, out


@pytest.mark.parametrize("missing", ALL)
def test_an_image_that_cannot_be_downloaded_is_refused(check, missing):
    rc, out, _ = check(present=[i for i in ALL if i != missing],
                       unreachable=[missing])
    assert rc != 0
    assert ("%s could not be downloaded: no such host. Instance 'docs' was "
            "not restarted and is still running." % missing) in out


def test_only_missing_images_are_downloaded(check):
    rc, out, pulls = check(present=ALL[1:])
    assert rc == 0, out
    assert pulls == [WEB] and "Downloading" in out


def test_an_image_that_is_always_pulled_has_to_be_downloadable(check):
    web = {"image": WEB, "pull_policy": "always"}
    assert check(web=web)[2] == [WEB]
    assert check(web=web, unreachable=[WEB])[0] != 0


def test_a_service_that_is_built_needs_no_download(check):
    rc, out, pulls = check(present=ALL[1:], web={"image": "mine", "build": "."})
    assert rc == 0, out
    assert pulls == []


def test_an_edited_sidecar_is_checked_before_its_layer_is_written(check):
    rc, out, _ = check(sidecars=SIDECARS, unreachable=["example.com/cache:1"])
    assert rc != 0
    assert "example.com/cache:1 could not be downloaded" in out


def test_the_settings_the_start_will_apply_count(check):
    rc, out, pulls = check(
        env="MYSQL_PASSWORD=x\nCANASTA_ENABLE_CROWDSEC=true\n")
    assert rc == 0, out
    assert pulls == [SPOA_IMAGE]
    profiles, caddy = (check.marks / "compose_env").read_text().split("|")
    assert "crowdsec" in profiles.split(",")
    assert caddy.startswith("ghcr.io/canastawiki/canasta-caddy:")


def test_podman_compose_gets_the_profiles_as_flags(check):
    rc, out, _ = check(compose="podman-compose")
    assert rc == 0, out
    assert (check.marks / "compose_args").read_text().endswith(
        "--profile varnish --profile internal-db config")


def test_a_configuration_compose_cannot_read_is_refused(check):
    rc, out, pulls = check(config_rc=1, present=())
    assert rc != 0 and pulls == []
    assert ("The instance's compose files are not valid: service \"cache\" "
            "depends on undefined service \"nosuch\". Instance 'docs' was not "
            "restarted and is still running.") in out.replace('\\"', '"')


@pytest.mark.parametrize("error, shown", [
    ('failed to read /x/.env: line 4: unterminated quoted value "hunter2',
     "failed to read /x/.env: line 4: unterminated quoted value"),
    ('failed to read /x/.env: line 4: unexpected character "!" in variable name "hunter2!"',
     "failed to read /x/.env: line 4: unexpected character"),
    ('invalid interpolation format for services.web.environment.A: "hunter2${"',
     "invalid interpolation format for services.web.environment.A"),
    ('Invalid template: "hunter2${"', "Invalid template"),
])
def test_a_value_that_compose_quotes_is_not_printed(check, error, shown):
    rc, out, _ = check(config_rc=1, config_error=error)
    assert rc != 0 and "hunter2" not in out
    assert "not valid: %s. Instance" % shown in out


def test_an_image_that_another_service_builds_is_not_downloaded(check):
    rc, out, pulls = check(present=ALL[1:], web={"image": "mine"},
                           services={"builder": {"image": "mine", "build": "."}})
    assert rc == 0, out
    assert pulls == []


def test_an_image_that_is_never_pulled_is_not_downloaded(check):
    assert check(present=ALL[1:], web={"image": WEB, "pull_policy": "never"})[2] == []


def test_a_release_image_that_web_builds_is_not_downloaded(check):
    assert check(present=ALL[1:], web={"image": WEB, "build": "."})[2] == []


def test_the_edited_sidecars_replace_the_rendered_layer_and_an_override_wins(check):
    old = {"cache": "example.com/cache:0", "gone": "example.com/gone:1"}
    layers = {"sidecars": old, "web-env": {}, "edge": {}}
    assert check(sidecars=SIDECARS, layers=layers)[2] == ["example.com/cache:1"]
    layers["override"] = {"cache": "example.com/cache:2"}
    assert check(sidecars=SIDECARS, layers=layers)[2][1:] == ["example.com/cache:2"]
    files = (check.marks / "compose_args").read_text().split(" --profile")[0].split()
    assert [os.path.basename(f) for f in files[1::2] if f != "config"] == [
        "docker-compose.yml", ".docker-compose.restart.yml", "docker-compose.web-env.yml",
        "docker-compose.edge.yml", "docker-compose.override.yml"]


def test_an_instance_that_searches_needs_the_hosts_search_image(check):
    pulls = check(env="MYSQL_PASSWORD=x\nCANASTA_ENABLE_OPENSEARCH=true\n")[2]
    assert [p.rpartition(":")[0] for p in pulls] == [
        "ghcr.io/canastawiki/canasta-opensearch"]


def test_a_service_with_a_platform_downloads_that_one(check):
    check(services={"arm": {"image": "example.com/a:1", "platform": "linux/arm64"}})
    assert "--platform linux/arm64" in (check.marks / "pull_args").read_text()


def test_the_settings_and_configuration_stay_out_of_the_output():
    with open(CHECK) as handle:
        tasks = yaml.safe_load(handle)
    hidden = [t["name"] for t in tasks + next(t["block"] for t in tasks if "always" in t)
              if t.get("no_log")]
    assert hidden == ["Read the instance's settings",
                      "Render the configuration the start will use"]


@pytest.mark.parametrize("marker, unchecked, checked", [
    (None, False, True), ("phase: restart\n", False, False),
    ("phase: restart-failed\n", False, True), (None, True, False)])
def test_containers_that_must_not_go_on_are_stopped_unchecked(
        tmp_path, marker, unchecked, checked):
    with open(os.path.join(REPO_ROOT, "roles", "instance_lifecycle", "tasks",
                           "restart.yml")) as handle:
        tasks = yaml.safe_load(handle)
    names = [t["name"] for t in tasks]
    start = names.index("Read whether a restore is waiting for this restart")
    role = tmp_path / "roles" / "compose" / "tasks"
    role.mkdir(parents=True)
    (role / "check_restart.yml").write_text(
        '[{"ansible.builtin.debug": {"msg": "CHECKED"}}]')
    if marker:
        (tmp_path / "marker").write_text(marker)
    play = tmp_path / "play.yml"
    play.write_text(yaml.safe_dump([{
        "hosts": "localhost", "connection": "local", "gather_facts": False,
        "vars": {"ansible_python_interpreter": sys.executable,
                 "instance_path": str(tmp_path), "canasta_restore_marker": "marker",
                 "restart_unchecked": unchecked},
        "tasks": tasks[start:start + 2]}]))
    proc = subprocess.run(
        [os.path.join(os.path.dirname(sys.executable), "ansible-playbook"),
         "-i", "localhost,", str(play)],
        capture_output=True, text=True, cwd=tmp_path,
        env=dict(os.environ, ANSIBLE_NOCOLOR="1", ANSIBLE_LOCALHOST_WARNING="0"))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert ("CHECKED" in proc.stdout) is checked


def test_restart_checks_before_it_stops():
    with open(os.path.join(REPO_ROOT, "roles", "instance_lifecycle", "tasks",
                           "restart.yml")) as handle:
        tasks = yaml.safe_load(handle)
    order = [(t.get("ansible.builtin.include_role") or {}).get("tasks_from")
             for t in tasks]
    assert order.index("check_restart.yml") < order.index("stop.yml")
