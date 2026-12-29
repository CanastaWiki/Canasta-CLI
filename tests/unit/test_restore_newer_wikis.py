"""A full restore refuses to drop wikis the snapshot does not have.

_check_removed_wikis.yml runs through ansible-playbook with a stub in place
of restic that answers `dump` with a sample wikis.yaml.
"""

import json
import os
import subprocess
import sys

import pytest
import yaml

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
BACKUP = os.path.join(REPO_ROOT, "roles", "backup", "tasks")
CHECK = os.path.join(BACKUP, "_check_removed_wikis.yml")
RESTORE = os.path.join(BACKUP, "restore.yml")

NOT_FOUND = ('Fatal: cannot dump file: path '
             '"/currentsnapshot/config/wikis.yaml" not found in snapshot')


def _yaml(*wikis):
    return yaml.safe_dump({"wikis": [
        w if isinstance(w, dict) else {"id": w, "url": w + ".example.com"}
        for w in wikis]})


def _run(tmp_path, current, dumped, rc=0, stderr="", **variables):
    config = tmp_path / "instance" / "config"
    config.mkdir(parents=True)
    if current is not None:
        (config / "wikis.yaml").write_text(current)
    stub = tmp_path / "root" / "roles" / "compose" / "tasks" / "run_backup.yml"
    stub.parent.mkdir(parents=True)
    stub.write_text(yaml.safe_dump([
        {"ansible.builtin.copy": {
            "content": "{{ [backup_args, backup_exit_codes] | to_json }}",
            "dest": str(tmp_path / "call.json"), "mode": "0600"}},
        {"ansible.builtin.set_fact": {"_restic_result": {
            "stdout": "{{ lookup('file', dumped_file) }}",
            "stderr": stderr, "rc": rc}}}]))
    (tmp_path / "dumped").write_text(dumped)
    play = tmp_path / "play.yml"
    play.write_text(yaml.safe_dump([{
        "hosts": "localhost", "connection": "local", "gather_facts": False,
        "vars": dict(variables, canasta_root=str(tmp_path / "root"),
                     dumped_file=str(tmp_path / "dumped"),
                     instance_path=str(tmp_path / "instance"),
                     instance_id="mysite", _resolved_snapshot="abc12345",
                     ansible_python_interpreter=sys.executable),
        "tasks": [
            {"ansible.builtin.include_tasks": CHECK},
            {"ansible.builtin.debug": {
                "msg": "RESULT={{ [_restore_removed_wikis,"
                       " _restore_left_databases] | to_json }}="}}],
    }]))
    env = dict(os.environ, ANSIBLE_NOCOLOR="1", ANSIBLE_LOCALHOST_WARNING="0",
               ANSIBLE_FILTER_PLUGINS=os.path.join(REPO_ROOT, "filter_plugins"))
    proc = subprocess.run(
        [os.path.join(os.path.dirname(sys.executable), "ansible-playbook"),
         "-i", "localhost,", str(play)],
        capture_output=True, text=True, env=env, cwd=tmp_path)
    out = " ".join((proc.stdout + proc.stderr).split())
    result = None
    if "RESULT=" in out:
        result = json.loads(
            out.split("RESULT=")[1].split("=")[0].replace('\\"', '"'))
    return proc.returncode, out, result


def test_a_wiki_the_snapshot_lacks_is_refused_by_name(tmp_path):
    rc, out, _ = _run(tmp_path, _yaml("main", "extra"), _yaml("main", "docs"))
    assert rc != 0
    assert "Snapshot abc12345 does not have wiki(s) extra," in out
    assert "--allow-wiki-removal" in out
    assert "-w" in out
    assert "new instance" in out and "wiki ID from the snapshot (main, docs)" in out
    call = json.loads((tmp_path / "call.json").read_text())
    assert call[0] == ["dump", "abc12345", "/currentsnapshot/config/wikis.yaml"]


def test_the_flag_lets_it_through_and_names_the_databases(tmp_path):
    extra = {"id": "extra", "url": "x", "extra_databases": [
        "extra_cargo", {"name": "shared"}]}
    kept = {"id": "main", "url": "m", "extra_databases": ["shared"]}
    rc, out, result = _run(tmp_path, _yaml(kept, extra), _yaml(kept),
                           allow_wiki_removal="true")
    assert rc == 0, out
    assert result == [["extra"], ["extra", "extra_cargo"]]
    assert "WARNING" in out and "extra, extra_cargo" in out


@pytest.mark.parametrize("current, dumped", [
    (_yaml("main"), _yaml("main", "docs")),
    # Same ID at another URL.
    (_yaml({"id": "main", "url": "new.example.com/w"}), _yaml("main")),
    (_yaml({"id": 2026, "url": "a"}), _yaml({"id": "2026", "url": "a"})),
    # No wikis, and config/ emptied by an interrupted restore.
    ("wikis: []\n", _yaml("main")),
    ("", _yaml("main")),
    (None, _yaml("main")),
])
def test_nothing_to_remove_is_not_refused(tmp_path, current, dumped):
    rc, out, result = _run(tmp_path, current, dumped)
    assert rc == 0, out
    assert result == [[], []]
    assert "WARNING" not in out


class TestUnreadable:
    def test_a_snapshot_without_wikis_yaml_has_no_wikis(self, tmp_path):
        rc, out, _ = _run(tmp_path, _yaml("main"), "", 1, NOT_FOUND)
        assert rc != 0
        assert "has no config/wikis.yaml" in out
        assert "main" in out and "--allow-wiki-removal" in out

    def test_which_the_flag_accepts(self, tmp_path):
        rc, out, result = _run(tmp_path, _yaml("main"), "", 1, NOT_FOUND,
                               allow_wiki_removal="true")
        assert rc == 0, out
        assert result == [["main"], ["main"]]

    def test_any_other_restic_error_stops_the_restore(self, tmp_path):
        rc, out, _ = _run(tmp_path, _yaml("main"), "", 1, "Fatal: no network",
                          allow_wiki_removal="true")
        assert rc != 0
        assert "Fatal: no network" in out

    @pytest.mark.parametrize("dumped", [
        "wikis: [", "- main\n", "wikis: [main]\n", "wikis:\n",
        "wikis: [{id: main, extra_databases: x}]\n",
        "wikis: [{id: main, name: 2026-99-99}]\n"])
    def test_a_snapshot_with_a_broken_wikis_yaml_is_refused(
            self, tmp_path, dumped):
        rc, out, _ = _run(tmp_path, _yaml("main"), dumped,
                          allow_wiki_removal="true")
        assert rc != 0
        assert "config/wikis.yaml in snapshot abc12345 is not valid" in out

    def test_an_instance_with_a_broken_wikis_yaml_needs_the_flag(self, tmp_path):
        rc, out, _ = _run(tmp_path, "wikis: [", _yaml("main"))
        assert rc != 0
        assert "This instance's config/wikis.yaml is not valid" in out
        assert "--allow-wiki-removal and --skip-safety-backup" in out

    def test_and_the_flag_repairs_it(self, tmp_path):
        rc, out, result = _run(tmp_path, "wikis: [", _yaml("main"),
                               allow_wiki_removal="true")
        assert rc == 0, out
        assert result == [[], []]


def test_a_full_restore_checks_before_it_changes_anything():
    with open(RESTORE) as f:
        tasks = yaml.safe_load(f)
    names = [t["name"] for t in tasks]
    check = next(i for i, t in enumerate(tasks)
                 if t.get("ansible.builtin.include_tasks")
                 == "_check_removed_wikis.yml")
    assert tasks[check]["when"] == "wiki is not defined"
    assert names.index("Refuse an INCOMPLETE snapshot") < check
    assert check < names.index("Mark the restore as in flight")
