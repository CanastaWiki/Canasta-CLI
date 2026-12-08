"""Commands that need a new web container replace only web.

Moving onto a rebuilt image, loading an overriding extension or skin (or
the bundled one again), and switching dev mode give web a new container
and leave the database, Varnish, Redis and OpenSearch running. Varnish
resolves web's address only when it loads its VCL, so it loads the VCL
again whenever a start replaces a running web container.
"""

import os
import subprocess

import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.template import Templar, trust_as_template


REPO_ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
TASKS = os.path.join(REPO_ROOT, "roles", "{}", "tasks", "{}")
START = TASKS.format("orchestrator", "start.yml")
REFRESH = TASKS.format("orchestrator", "refresh_varnish_backend.yml")
RECREATE = TASKS.format("instance_lifecycle", "recreate_web.yml")


def _load(path):
    with open(path) as f:
        return yaml.safe_load(f)


def _walk(tasks):
    for t in tasks or []:
        yield t
        for key in ("block", "rescue", "always"):
            yield from _walk(t.get(key))


def _by_name(tasks, name):
    return next(t for t in _walk(tasks) if t.get("name") == name)


def _includes(path, tasks_from):
    return [t for t in _walk(_load(path))
            if (t.get("ansible.builtin.include_role") or {}).get(
                "tasks_from") == tasks_from]


def test_recreate_web_converges_and_replaces_web():
    start = _load(RECREATE)[0]
    assert start["ansible.builtin.include_role"]["tasks_from"] == "start.yml"
    assert start["vars"] == {"start_converge": True,
                             "start_recreate_web": True}


CALL_SITES = [
    ("imagebuild", "apply_build_args.yml"),
    ("extensions_skins", "add.yml"),
    ("extensions_skins", "remove.yml"),
    ("devmode", "enable.yml"),
    ("devmode", "disable.yml"),
]


def test_call_sites_replace_web_instead_of_restarting():
    for role, name in CALL_SITES:
        path = TASKS.format(role, name)
        assert _includes(path, "recreate_web.yml"), name
        for stopper in ("restart.yml", "stop.yml"):
            assert not _includes(path, stopper), (name, stopper)


class TestStart:
    def test_replaces_web_alone(self):
        task = _by_name(_load(START), "Replace the web container")
        cmd = " ".join(task["ansible.builtin.command"]["cmd"].split())
        assert cmd.endswith("up -d --no-deps --force-recreate web")

    def test_replaces_web_only_when_the_converge_kept_it(self):
        when = _by_name(_load(START), "Replace the web container")["when"]
        assert ("_start_web_cid_converged.stdout | trim"
                " == _start_web_cid_before") in when
        find = _by_name(_load(START), "Find the web container after the converge")
        assert "start_recreate_web | default(false) | bool" in find["when"]
        assert "_start_web_cid_before | length > 0" in find["when"]

    @staticmethod
    def _render_before(running, out, stopped=None):
        expr = _by_name(_load(START), "Record the web container before the start")[
            "ansible.builtin.set_fact"]["_start_web_cid_before"]
        variables = {"_container_running": running,
                     "_ps_result": {"stdout": out},
                     "_start_web_cid_stopped": (
                         {"skipped": True} if stopped is None
                         else {"stdout": stopped})}
        templar = Templar(loader=DataLoader(), variables=variables)
        return str(templar.template(trust_as_template(expr))).strip()

    def test_web_before_the_start_is_the_running_one(self):
        assert self._render_before(True, "abc123\n") == "abc123"

    def test_web_before_the_start_is_empty_when_there_is_none(self):
        assert self._render_before(False, "") == ""
        assert self._render_before(False, "", stopped="") == ""

    def test_a_stopped_web_is_the_one_to_replace(self):
        assert self._render_before(False, "", stopped="def456\n") == "def456"

    def test_a_stopped_web_is_looked_up_only_to_replace_web(self):
        find = _by_name(_load(START), "Find a stopped web container to replace")
        assert "start_recreate_web | default(false) | bool" in find["when"]
        assert "not (_container_running | default(false) | bool)" in find["when"]
        assert " ps -a " in " ".join(find["ansible.builtin.command"]["cmd"].split()) + " "

    def test_order(self):
        names = [t.get("name") for t in _load(START)]
        assert (names.index("Check if already running")
                < names.index("Find a stopped web container to replace")
                < names.index("Record the web container before the start")
                < names.index("Start containers")
                < names.index("Replace the web container")
                < names.index("Get web container id")
                < names.index("Point Varnish at the replaced web container")
                < names.index("Wait for web container to report healthy"))

    def test_varnish_reloads_only_when_a_running_web_was_replaced(self):
        when = _by_name(_load(START), "Point Varnish at the replaced web container")["when"]
        assert "_start_web_cid_before | length > 0" in when
        assert "_start_web_cid.stdout | trim != _start_web_cid_before" in when
        assert "'varnish' in (_running_services | default('')).split()" in when


def _reload(tmp_path, active="boot", fail_load=False):
    """Run the reload command with a varnishadm that logs its arguments."""
    log = tmp_path / "log"
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "varnishadm"
    fake.write_text(
        "#!/bin/sh\n"
        'echo "$*" >> %s\n'
        'case "$1" in\n'
        '  vcl.list) printf "available auto warm 0 old\\n'
        'active auto warm 0 %s\\n";;\n'
        '  vcl.load) %s;;\n'
        "esac\n" % (log, active, "exit 1" if fail_load else "true"))
    fake.chmod(0o755)
    cmd = _by_name(_load(REFRESH), "Reload the Varnish VCL")["vars"][
        "exec_command"]
    proc = subprocess.run(
        ["sh", "-c", " ".join(cmd.split("\n"))], capture_output=True, text=True,
        env=dict(os.environ, PATH=str(bindir) + os.pathsep + os.environ["PATH"]))
    return proc.returncode, log.read_text().splitlines()


class TestReload:
    def test_loads_uses_and_discards_the_old_vcl(self, tmp_path):
        rc, calls = _reload(tmp_path)
        assert rc == 0
        assert calls[0] == "vcl.list"
        new = calls[1].split()[1]
        assert new.startswith("reload_")
        assert calls[1:] == ["vcl.load %s /etc/varnish/default.vcl" % new,
                             "vcl.use %s" % new, "vcl.discard boot"]

    def test_a_failed_load_fails_and_keeps_the_active_vcl(self, tmp_path):
        rc, calls = _reload(tmp_path, fail_load=True)
        assert rc != 0
        assert [c.split()[0] for c in calls] == ["vcl.list", "vcl.load"]

    def test_a_failure_only_warns(self):
        block = _load(REFRESH)[0]
        assert "ansible.builtin.debug" in block["rescue"][0]


STOP_WEB = TASKS.format("orchestrator", "stop_web.yml")


def _names(path):
    return [t.get("name") for t in _load(path)]


def test_stop_web_stops_only_the_running_web_container():
    stop = _by_name(_load(STOP_WEB), "Stop the web container")
    argv = stop["ansible.builtin.command"]["argv"]
    assert argv[1:] == ["stop", "{{ _ps_result.stdout | trim }}"]
    assert stop["when"] == "_container_running | bool"


class TestFilesChangeWithWebStopped:
    """The old web container never serves files that are half gone."""

    def test_remove_stops_web_before_deleting_an_override(self):
        path = TASKS.format("extensions_skins", "remove.yml")
        names = _names(path)
        stop = "Stop web while the overriding {{ _item_type }} are removed"
        assert _by_name(_load(path), stop)["when"] == "_remove_overrides | length > 0"
        assert (names.index(stop)
                < names.index("Remove present {{ _item_type }}")
                < names.index("Replace web to load the bundled {{ _item_type }} again"))

    def test_devmode_builds_before_moving_files_with_web_stopped(self):
        names = _names(TASKS.format("devmode", "enable.yml"))
        assert (names.index("Build xdebug-enabled image")
                < names.index("Stop web while the user extensions and skins move")
                < names.index("Consolidate user extensions")
                < names.index("Consolidate user skins")
                < names.index("Replace web with the dev mode container"))
