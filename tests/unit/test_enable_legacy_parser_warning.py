"""Enabling an extension that needs the legacy parser warns for each wiki
that parses pages with Parsoid, reading the wiki's parser and loaded
extensions in the web container."""

import os
import subprocess
import sys

import pytest
import yaml

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
ENABLE = os.path.join(REPO_ROOT, "roles", "extensions_skins", "tasks", "enable.yml")
BLOCK = "Check the parser for extensions that need the legacy one"

STUB_EXEC = """\
- name: Record the exec
  ansible.builtin.copy:
    dest: "{{ log }}"
    content: "{{ exec_command }}"
- name: Stub exec result
  ansible.builtin.set_fact:
    exec_result: {stdout: "{{ stub_stdout }}", rc: 0}
"""

BOTH_PARSOID = "@@wiki main\nparsoid 1\nloaded SemanticMediaWiki\n@@wiki docs\nparsoid 1\n"
LEGACY = "@@wiki main\nparsoid 0\nloaded SemanticMediaWiki\n"


def _run(tmp_path, names, stdout, wiki=""):
    root = tmp_path / "root"
    orch = root / "roles" / "orchestrator" / "tasks"
    orch.mkdir(parents=True)
    (orch / "exec.yml").write_text(STUB_EXEC)
    (root / "roles" / "common").mkdir()
    (root / "roles" / "common" / "files").symlink_to(
        os.path.join(REPO_ROOT, "roles", "common", "files"))
    with open(ENABLE) as f:
        block = [t for t in yaml.safe_load(f) if t.get("name") == BLOCK]
    assert len(block) == 1
    log = tmp_path / "exec.log"
    play = tmp_path / "play.yml"
    play.write_text(yaml.safe_dump([{
        "hosts": "localhost", "gather_facts": False, "connection": "local",
        "vars": {"canasta_root": str(root), "log": str(log), "stub_stdout": stdout,
                 "_item_type": "extensions", "_names": names, "wiki": wiki,
                 "_enable_wikis": {"wiki_ids": ["main", "docs"]},
                 "ansible_python_interpreter": sys.executable},
        "tasks": block,
    }]))
    proc = subprocess.run(
        [os.path.join(os.path.dirname(sys.executable), "ansible-playbook"), str(play)],
        capture_output=True, text=True, cwd=str(tmp_path))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return proc.stdout, log.read_text() if log.exists() else None


def test_warns_for_the_wiki_that_parses_with_parsoid(tmp_path):
    out, command = _run(tmp_path, "Cite,SemanticMediaWiki", BOTH_PARSOID)
    assert "for w in main docs;" in command
    assert "UseParsoidParser" in command
    assert ("Warning: main: SemanticMediaWiki is loaded but pages are parsed "
            "with Parsoid, so it stores no semantic data from them.") in out
    assert "docs:" not in out


def test_no_warning_under_the_legacy_parser(tmp_path):
    out, _ = _run(tmp_path, "SemanticMediaWiki", LEGACY)
    assert "Warning:" not in out


def test_only_the_named_wiki_is_read(tmp_path):
    _, command = _run(tmp_path, "SemanticMediaWiki", LEGACY, wiki="docs")
    assert "for w in docs;" in command


@pytest.mark.parametrize("names", ["Cite", "Cite,ParserFunctions"])
def test_other_extensions_are_not_checked(tmp_path, names):
    out, command = _run(tmp_path, names, BOTH_PARSOID)
    assert command is None
    assert "Warning:" not in out


def test_an_extension_registered_under_another_name_warns(tmp_path):
    out, _ = _run(tmp_path, "ApprovedRevs",
                  "@@wiki main\nparsoid 1\nloaded ApprovedRevs\n")
    assert ("Warning: main: ApprovedRevs is loaded but pages are parsed with "
            "Parsoid, so it shows the newest version of files on them, not the "
            "approved one.") in out
