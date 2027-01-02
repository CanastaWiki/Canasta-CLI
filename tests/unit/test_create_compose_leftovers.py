"""create finds and removes exactly its own Compose volumes.

The check for existing volumes must match the instance's Compose project, not
a volume-name substring, and must not advise deleting what may be another
instance's databases. The rescue's `down -v` must name the instance's own
compose files, or Compose searches the parent directories for a project,
and the active profiles on podman-compose, which ignores COMPOSE_PROFILES.
Both run here against stub runtimes.
"""

import json
import os
import re
import subprocess
import sys

import pytest
import yaml


REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
VALIDATE = os.path.join(REPO_ROOT, "roles", "create", "tasks",
                        "_validate_inputs.yml")
CREATE = os.path.join(REPO_ROOT, "playbooks", "create.yml")
COMMON = os.path.join(REPO_ROOT, "roles", "common")

# Volumes are listed as "<compose project> <volume name>" in $STUB_VOLUMES.
DOCKER_STUB = r"""#!/bin/bash
label='"com.docker.compose.project.working_dir"'
if [ "$1" = ps ]; then
  case "$(basename "$0")" in
    docker) want="{{.Label $label}}" ;;
    podman) want="{{index .Labels $label}}" ;;
  esac
  [ "$*" = "ps -a --filter label=com.docker.compose.project=wiki2 --format $want" ] \
    && echo "$STUB_WORKING_DIR"
  exit 0
fi
[ "$1 $2" = "volume ls" ] || exit 0
if [ -n "$STUB_VOLUMES_ERROR" ]; then echo "$STUB_VOLUMES_ERROR" >&2; exit 1; fi
filter="$4"
while read -r project name; do
  case "$filter" in
    label=com.docker.compose.project=*)
      [ "$project" = "${filter#label=com.docker.compose.project=}" ] && echo "$name" ;;
    name=*)
      case "$name" in *"${filter#name=}"*) echo "$name" ;; esac ;;
  esac
done < "$STUB_VOLUMES"
exit 0
"""

COMPOSE_STUB = r"""#!/bin/bash
echo "$(basename "$PWD"): $*" >> "$STUB_LOG"
"""


def _run(tmp_path, tasks, extra_vars, env_extra=None):
    play = tmp_path / "play.yml"
    play.write_text(yaml.safe_dump([{
        "hosts": "localhost",
        "connection": "local",
        "gather_facts": False,
        "vars": dict(**extra_vars,
                     ansible_python_interpreter=sys.executable),
        "tasks": tasks,
    }]))
    env = dict(os.environ, ANSIBLE_NOCOLOR="1", ANSIBLE_LOCALHOST_WARNING="0",
               ANSIBLE_STDOUT_CALLBACK="default",
               ANSIBLE_LIBRARY=os.path.join(COMMON, "library"),
               ANSIBLE_MODULE_UTILS=os.path.join(COMMON, "module_utils"),
               **(env_extra or {}))
    playbook = os.path.join(os.path.dirname(sys.executable), "ansible-playbook")
    return subprocess.run([playbook, "-i", "localhost,", str(play)],
                          capture_output=True, text=True, env=env,
                          cwd=tmp_path)


def _stub(tmp_path, name, body):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    path = bin_dir / name
    path.write_text(body)
    path.chmod(0o755)
    return str(path)


class TestExistingVolumesCheck:
    def _check(self, tmp_path, instance_id, volumes, registry=None, members=None,
               runtime="docker", **env):
        with open(VALIDATE) as f:
            tasks = yaml.safe_load(f)
        block = next(t for t in tasks
                     if "Compose project that is in use" in str(t.get("name")))
        vol_file = tmp_path / "volumes"
        vol_file.write_text("".join("%s %s\n" % v for v in volumes))
        config = tmp_path / "config"
        (config / "edge").mkdir(parents=True)
        if registry:
            (config / "conf.json").write_text(json.dumps({"Instances": registry}))
        if members:
            (config / "edge" / "members.yaml").write_text(yaml.safe_dump(
                {"members": [{"id": i, "path": p} for i, p in members.items()]}))
        stub = _stub(tmp_path, runtime, DOCKER_STUB)
        proc = _run(tmp_path, [block],
                    {"id": instance_id, "inspect_command": stub},
                    dict({"STUB_VOLUMES": str(vol_file), "STUB_WORKING_DIR": "",
                          "STUB_VOLUMES_ERROR": "",
                          "CANASTA_CONFIG_DIR": str(config)}, **env))
        messages = re.findall(r'^fatal: .*?"msg": "((?:[^"\\]|\\.)*)"', proc.stdout, re.M)
        return proc.returncode, messages[0] if messages else proc.stdout + proc.stderr

    VOLUMES = [("wiki2", "wiki2_mysql-data-volume"), ("wiki2", "wiki2_images")]

    def test_another_instance_whose_name_ends_the_same_is_ignored(self, tmp_path):
        rc, out = self._check(tmp_path, "wiki", [
            ("mainwiki", "mainwiki_mysql-data-volume")],
            registry={"mainwiki": {"path": "/srv/mainwiki"}})
        assert rc == 0, out

    def test_own_volumes_are_found_for_a_mixed_case_id(self, tmp_path):
        rc, out = self._check(tmp_path, "MyWiki", [
            ("mywiki", "mywiki_mysql-data-volume")])
        assert rc != 0
        assert "mywiki_mysql-data-volume" in out

    @pytest.mark.parametrize("volumes", [VOLUMES, []])
    def test_an_instance_that_differs_only_in_case_is_named(self, tmp_path, volumes):
        path = tmp_path / "wiki2"
        path.mkdir()
        rc, out = self._check(tmp_path, "Wiki2", volumes,
                              registry={"wiki2": {"path": str(path)}})
        assert rc != 0
        assert out == (
            "Instance 'Wiki2' cannot be created: instance 'wiki2' exists on "
            "this host (path: %s), and the two IDs differ only in case. "
            "Choose another ID." % path)

    def test_a_registry_entry_without_its_directory_does_not_refuse(self, tmp_path):
        rc, out = self._check(tmp_path, "Wiki2", [],
                              registry={"wiki2": {"path": str(tmp_path / "gone")}})
        assert rc == 0, out

    def test_the_directory_is_found_in_the_hosts_own_registry(self, tmp_path):
        rc, out = self._check(tmp_path, "wiki2", self.VOLUMES,
                              registry={"wiki2": {"path": "/srv/wiki2"}})
        assert rc != 0
        assert "the instance that is or was at /srv/wiki2." in out

    def test_an_instance_on_another_host_is_not_the_owner(self, tmp_path):
        rc, out = self._check(tmp_path, "wiki2", self.VOLUMES, registry={
            "Wiki2": {"path": "/srv/elsewhere", "host": "user@node1.example.com"}})
        assert rc != 0
        assert "/srv/elsewhere" not in out

    @pytest.mark.parametrize("runtime", ["docker", "podman"])
    def test_the_directory_is_found_from_the_containers(self, tmp_path, runtime):
        rc, out = self._check(tmp_path, "wiki2", self.VOLUMES, runtime=runtime,
                              STUB_WORKING_DIR="/srv/wiki2\n/srv/wiki2")
        assert rc != 0
        assert "wiki2_mysql-data-volume, wiki2_images" in out
        assert ("They may hold the databases of the instance that is or was at "
                "/srv/wiki2.") in out

    def test_the_directory_is_found_from_the_edge(self, tmp_path):
        rc, out = self._check(tmp_path, "wiki2", self.VOLUMES,
                              members={"Wiki2": "/srv/Wiki2", "other": "/srv/other"})
        assert rc != 0
        assert "the instance that is or was at /srv/Wiki2." in out

    def test_an_unknown_owner_is_described(self, tmp_path):
        rc, out = self._check(tmp_path, "wiki2", self.VOLUMES,
                              members={"other": "/srv/other"})
        assert rc != 0
        assert ("Instance 'wiki2' cannot be created: volumes with its name exist "
                "on this host (wiki2_mysql-data-volume, wiki2_images). They may "
                "hold the databases of an instance that is stopped, was removed "
                "with --keep-data or belongs to another user. Choose another ID. "
                "Remove the volumes only if nobody needs them.") == out

    def test_no_command_to_delete_volumes_is_given(self, tmp_path):
        _, out = self._check(tmp_path, "wiki2", self.VOLUMES)
        assert "volume rm" not in out

    def test_a_failed_query_stops_create(self, tmp_path):
        rc, out = self._check(tmp_path, "wiki2", [],
                              STUB_VOLUMES_ERROR="permission denied")
        assert rc != 0
        assert "permission denied" in out


class TestRescueDown:
    def _rescue(self, tmp_path, compose_name, profiles,
                compose_files=("docker-compose.yml",), **extra_vars):
        """Run the rescue up to its `down -v`; return the compose calls."""
        with open(CREATE) as f:
            doc = yaml.safe_load(f)
        rescue = next(t for t in doc
                      if isinstance(t, dict) and "rescue" in t)["rescue"]
        down = next(i for i, t in enumerate(rescue)
                    if "destroy Compose containers" in str(t.get("name")))
        inst = tmp_path / "inst"
        inst.mkdir()
        (inst / ".env").write_text("COMPOSE_PROFILES=%s\n" % profiles)
        for name in compose_files:
            (inst / name).write_text("services: {}\n")
        log = tmp_path / "compose.log"
        log.touch()
        stub = _stub(tmp_path, compose_name, COMPOSE_STUB)
        proc = _run(tmp_path, rescue[:down + 1],
                    {"instance_path": str(inst), "compose_command": stub,
                     "canasta_root": REPO_ROOT, **extra_vars},
                    {"STUB_LOG": str(log)})
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "...ignoring" not in proc.stdout, proc.stdout
        return log.read_text().splitlines()

    def test_podman_down_names_each_profile(self, tmp_path):
        calls = self._rescue(tmp_path, "podman-compose",
                             "web,internal-db, caddy")
        assert calls == ["inst: -f docker-compose.yml --profile web "
                         "--profile internal-db --profile caddy down -v"]

    def test_docker_down_relies_on_compose_profiles(self, tmp_path):
        calls = self._rescue(tmp_path, "docker-compose", "web,internal-db")
        assert calls == ["inst: -f docker-compose.yml down -v"]

    def test_down_names_the_override(self, tmp_path):
        calls = self._rescue(tmp_path, "docker-compose", "web", (
            "docker-compose.yml", "docker-compose.override.yml"))
        assert calls == ["inst: -f docker-compose.yml "
                         "-f docker-compose.override.yml down -v"]

    def test_no_down_before_the_compose_file_is_written(self, tmp_path):
        assert self._rescue(tmp_path, "docker-compose", "web", ()) == []

    def test_no_down_with_keep_config(self, tmp_path):
        assert self._rescue(tmp_path, "docker-compose", "web",
                            keep_config=True) == []
