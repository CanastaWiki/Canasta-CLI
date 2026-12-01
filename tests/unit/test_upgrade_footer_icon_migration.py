"""The upgrade migration that gives the Canasta footer badge its own group.

In MediaWiki 1.47 the MediaWiki badge is a <picture>, and a badge sharing
its 'poweredby' group renders on a different baseline beside it.
"""

import os
import subprocess
import sys

import yaml

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
PROBE = os.path.join(REPO_ROOT, "roles", "upgrade", "files",
                     "probe_migration_state.py")
MIGRATION = os.path.join(REPO_ROOT, "roles", "upgrade", "tasks", "migrations",
                         "move_canasta_footer_icon.yml")
RUN_MIGRATIONS = os.path.join(REPO_ROOT, "roles", "upgrade", "tasks",
                              "run_migrations.yml")
TEMPLATE = os.path.join(REPO_ROOT, "instance_template", "config", "settings",
                        "global", "CanastaFooterIcon.php")

with open(TEMPLATE) as _f:
    OLD = _f.read().replace("['poweredbycanasta']", "['poweredby']")


def _probe(inst):
    out = subprocess.run([sys.executable, PROBE, str(inst)],
                         capture_output=True, text=True, check=True).stdout
    return yaml.safe_load(out)


def _footer(inst):
    return inst / "config" / "settings" / "global" / "CanastaFooterIcon.php"


def _instance(tmp_path, content=None):
    inst = tmp_path / "inst"
    _footer(inst).parent.mkdir(parents=True)
    if content is not None:
        _footer(inst).write_text(content)
    return inst


def _run_migration(tmp_path, inst):
    play = tmp_path / "play.yml"
    play.write_text(yaml.safe_dump([{
        "hosts": "localhost",
        "connection": "local",
        "gather_facts": False,
        "vars": {"instance_path": str(inst),
                 "_mig": _probe(inst),
                 "ansible_python_interpreter": sys.executable},
        "tasks": [{"ansible.builtin.include_tasks": MIGRATION}],
    }]))
    env = dict(os.environ, ANSIBLE_NOCOLOR="1", ANSIBLE_LOCALHOST_WARNING="0")
    playbook = os.path.join(os.path.dirname(sys.executable), "ansible-playbook")
    return subprocess.run([playbook, "-i", "localhost,", str(play)],
                          capture_output=True, text=True, env=env,
                          cwd=tmp_path)


class TestProbe:
    def test_flags_the_shared_group(self, tmp_path):
        assert _probe(_instance(tmp_path, OLD))["files"][
            "footer_icon_in_poweredby"] is True

    def test_template_is_not_flagged(self, tmp_path):
        with open(TEMPLATE) as f:
            inst = _instance(tmp_path, f.read())
        assert _probe(inst)["files"]["footer_icon_in_poweredby"] is False

    def test_absent_file_is_not_flagged(self, tmp_path):
        assert _probe(_instance(tmp_path))["files"][
            "footer_icon_in_poweredby"] is False


class TestMigration:
    def test_moves_the_badge_to_its_own_group(self, tmp_path):
        inst = _instance(tmp_path, OLD)
        proc = _run_migration(tmp_path, inst)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        text = _footer(inst).read_text()
        assert "$wgFooterIcons['poweredbycanasta']['canasta'] = [" in text
        assert "['poweredby']" not in text

    def test_result_matches_the_template(self, tmp_path):
        inst = _instance(tmp_path, OLD)
        _run_migration(tmp_path, inst)
        with open(TEMPLATE) as f:
            assert _footer(inst).read_text() == f.read()

    def test_absent_file_is_left_absent(self, tmp_path):
        inst = _instance(tmp_path)
        proc = _run_migration(tmp_path, inst)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert not _footer(inst).exists()

    def test_is_listed_in_run_migrations(self):
        with open(RUN_MIGRATIONS) as f:
            assert "move_canasta_footer_icon.yml" in f.read()
