"""The upgrade and doctor warn when config/default.vcl does not serve the
maintenance pages, and never change the file."""
import os
import subprocess
import sys

import pytest
import yaml

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
TASKS = os.path.join(REPO_ROOT, "roles", "upgrade", "tasks", "warn_outdated_vcl.yml")
UPGRADE = os.path.join(REPO_ROOT, "roles", "upgrade", "tasks", "main.yml")
TEMPLATE = os.path.join(REPO_ROOT, "instance_template", "config", "default.vcl")
sys.path.insert(0, REPO_ROOT)

from direct_commands import doctor

WARNING = "WARNING: config/default.vcl of instance 'mywiki'"


def _template():
    with open(TEMPLATE) as fh:
        return fh.read()


def _run(tmp_path, vcl, env=""):
    inst = tmp_path / "inst"
    (inst / "config").mkdir(parents=True)
    (inst / ".env").write_text(env)
    path = inst / "config" / "default.vcl"
    if vcl is not None:
        path.write_text(vcl)
    play = tmp_path / "play.yml"
    play.write_text(yaml.safe_dump([{
        "hosts": "localhost", "connection": "local", "gather_facts": False,
        "vars": {"instance_path": str(inst), "instance_id": "mywiki",
                 "ansible_python_interpreter": sys.executable},
        "tasks": [{"ansible.builtin.include_tasks": TASKS}],
    }]))
    environ = dict(os.environ, ANSIBLE_NOCOLOR="1", ANSIBLE_LOCALHOST_WARNING="0",
                   ANSIBLE_CONFIG=os.path.join(REPO_ROOT, "ansible.cfg"))
    playbook = os.path.join(os.path.dirname(sys.executable), "ansible-playbook")
    proc = subprocess.run([playbook, "-i", "localhost,", str(play)],
                          capture_output=True, text=True, env=environ, cwd=REPO_ROOT)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    if vcl is None:
        assert not path.exists()
    else:
        assert path.read_text() == vcl
    out = " ".join(proc.stdout.split())
    lines = doctor._varnish_vcl_lines({"id": "mywiki", "path": str(inst)})
    assert bool(lines) == ("WARNING" in out)
    if lines:
        assert "default.vcl: WARN" in lines[-1]
        assert lines[-1].split("predates")[1] in out
    return out


@pytest.mark.parametrize("page", ["50x.html", "hold.html"])
def test_a_vcl_that_misses_a_page_is_reported(tmp_path, page):
    vcl = _template().replace("/etc/varnish/maintenance/%s" % page, "/elsewhere")
    out = _run(tmp_path, vcl)
    assert WARNING in out
    assert "canasta config refresh-template config/default.vcl -i mywiki" in out
    assert "canasta restart -i mywiki" in out


def test_a_page_named_only_in_a_comment_is_reported(tmp_path):
    out = _run(tmp_path, "vcl 4.0;\n# /etc/varnish/maintenance/50x.html\n"
                         "  # /etc/varnish/maintenance/hold.html\n")
    assert WARNING in out


def test_the_current_template_is_not_reported(tmp_path):
    assert "WARNING" not in _run(tmp_path, _template())


def test_a_customized_vcl_that_serves_the_pages_is_not_reported(tmp_path):
    vcl = _template().replace("first_byte_timeout = 120s", "first_byte_timeout = 300s")
    assert vcl != _template()
    assert "WARNING" not in _run(tmp_path, vcl)


def test_an_instance_without_varnish_is_not_reported(tmp_path):
    out = _run(tmp_path, "vcl 4.0;\n", env="CANASTA_ENABLE_VARNISH=false\n")
    assert "WARNING" not in out


def test_a_missing_vcl_is_not_an_error(tmp_path):
    assert "WARNING" not in _run(tmp_path, None)


def test_the_upgrade_checks_every_instance():
    with open(UPGRADE) as fh:
        tasks = yaml.safe_load(fh)
    task = next(t for t in tasks
                if t.get("ansible.builtin.include_tasks") == "warn_outdated_vcl.yml")
    assert "when" not in task


def test_doctor_runs_the_check():
    assert "_varnish_vcl_lines" in doctor.cmd_doctor.__code__.co_names
