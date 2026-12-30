"""A restore that fails keeps the record of an earlier, interrupted one.

The marker, the parked backup schedule and the parked database password are
all that says an instance is half restored. A second restore that fails, or is
killed, before it changes anything must leave them.
"""

import os
import subprocess
import sys

import pytest
import yaml

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
BACKUP = os.path.join(REPO_ROOT, "roles", "backup", "tasks")
COMMON = os.path.join(REPO_ROOT, "roles", "common")
MARKER = ".canasta-restore-in-progress"
SCHEDULE = ".canasta-restore-backup-schedule"

# restore.yml without the steps that need a real instance and repository.
CHECKS = ("Check for an interrupted restore",
          "Note how far the interrupted restore got",
          "Refuse a single-wiki restore that would not complete the interrupted one")
RESTORE = ("Note when this restore started",
           "Mark the restore as in flight",
           "Read this host's backup schedule before the restore",
           "Park this host's backup schedule",
           "Restore from snapshot")


def _run(tmp_path, prior=None, wiki=None, fails_in="starting", prior_wiki="(all wikis)"):
    """Run those steps with a restore that fails in the given phase."""
    inst = tmp_path / "inst"
    (inst / "config").mkdir(parents=True)
    (inst / "config" / "backup-schedule.yml").write_text("from: snapshot\n")
    if prior:
        (inst / MARKER).write_text(
            "snapshot: abc12345\nwiki: %s\nphase: %s\n" % (prior_wiki, prior))
        (inst / SCHEDULE).write_text("from: host\n")
    with open(os.path.join(BACKUP, "restore.yml")) as handle:
        steps = {t["name"]: t for t in yaml.safe_load(handle)}
    tasks = [steps[name] for name in CHECKS + RESTORE if name in steps]
    fake = [{"name": "Fail", "ansible.builtin.fail": {"msg": "restic broke"}}]
    if fails_in != "starting":
        fake.insert(0, {"ansible.builtin.include_tasks":
                        os.path.join(BACKUP, "_restore_marker.yml"),
                        "vars": {"restore_marker_phase": fails_in}})
    steps["Restore from snapshot"]["block"] = fake
    tasks_file = os.path.join(str(tmp_path), "tasks.yml")
    text = yaml.safe_dump(tasks, width=10000).replace(
        "include_tasks: _restore_marker.yml",
        "include_tasks: " + os.path.join(BACKUP, "_restore_marker.yml"))
    with open(tasks_file, "w") as handle:
        handle.write(text)
    play = tmp_path / "play.yml"
    variables = {"ansible_python_interpreter": sys.executable,
                 "canasta_root": REPO_ROOT, "instance_id": "mysite",
                 "instance_path": str(inst), "_resolved_snapshot": "def67890"}
    if wiki:
        variables["wiki"] = wiki
    play.write_text(yaml.safe_dump([{
        "hosts": "localhost", "connection": "local", "gather_facts": False,
        "vars": variables,
        "vars_files": [os.path.join(REPO_ROOT, "vars", "restore_marker.yml")],
        "tasks": [{"ansible.builtin.include_tasks": tasks_file}]}]))
    env = dict(os.environ, ANSIBLE_NOCOLOR="1", ANSIBLE_LOCALHOST_WARNING="0",
               ANSIBLE_STDOUT_CALLBACK="default",
               ANSIBLE_LIBRARY=os.path.join(COMMON, "library"),
               ANSIBLE_MODULE_UTILS=os.path.join(COMMON, "module_utils"))
    playbook = os.path.join(os.path.dirname(sys.executable), "ansible-playbook")
    proc = subprocess.run([playbook, "-i", "localhost,", str(play)],
                          capture_output=True, text=True, env=env, cwd=tmp_path)
    assert proc.returncode != 0, proc.stdout
    marker = inst / MARKER
    schedule = inst / SCHEDULE
    return (" ".join(proc.stdout.split()),
            marker.read_text() if marker.exists() else None,
            schedule.read_text() if schedule.exists() else None)


@pytest.mark.parametrize("phase, advice", [
    ("files", "Run the restore again to complete it."),
    ("databases", "Run the restore again to complete it."),
    ("restart", "finish it with 'canasta start -i mysite'."),
    ("start", "finish it with 'canasta start -i mysite'."),
    ("restart-failed", "finish it with 'canasta start -i mysite'."),
])
def test_a_retry_that_changes_nothing_keeps_the_record(tmp_path, phase, advice):
    out, marker, schedule = _run(tmp_path, prior=phase)
    assert marker == "snapshot: abc12345\nwiki: (all wikis)\nphase: %s\n" % phase
    assert schedule == "from: host\n"
    assert "still as the earlier, interrupted restore left it" in out
    assert advice in out


@pytest.mark.parametrize("prior", [None, "starting"])
def test_a_failure_with_nothing_changed_leaves_no_record(tmp_path, prior):
    out, marker, schedule = _run(tmp_path, prior=prior)
    assert (marker, schedule) == (None, None)
    assert "this instance is as it was." in out


def test_a_retry_that_got_further_records_its_own_phase(tmp_path):
    out, marker, _ = _run(tmp_path, prior="databases", fails_in="files")
    assert "snapshot: def67890" in marker and "phase: files" in marker
    assert "partway through, in its files phase" in out


@pytest.mark.parametrize("prior_wiki, again", [
    ("(all wikis)", "canasta backup restore -i mysite -s abc12345'."),
    ("other", "canasta backup restore -i mysite -s abc12345 -w other'."),
])
def test_one_wiki_does_not_complete_a_restore_of_others(tmp_path, prior_wiki, again):
    out, marker, _ = _run(tmp_path, prior="databases", wiki="docs",
                          prior_wiki=prior_wiki)
    assert "would not complete it" in out and again in out
    assert "phase: databases" in marker


def test_the_same_wiki_can_be_restored_again(tmp_path):
    out, _, _ = _run(tmp_path, prior="databases", wiki="docs", prior_wiki="docs")
    assert "would not complete it" not in out and "restic broke" in out
