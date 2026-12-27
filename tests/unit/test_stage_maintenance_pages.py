"""The upgrade stages new maintenance pages in older gitops repos.

'gitops init' tracks config/ as it exists then; in a repo created before
the Varnish/HAProxy maintenance pages, the upgrade writes them afterwards,
and untracked they never reach the repository.
"""
import os
import subprocess
import sys

import yaml

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
TASKS = os.path.join(REPO_ROOT, "roles", "gitops", "tasks", "stage_maintenance_pages.yml")
UPGRADE = os.path.join(REPO_ROOT, "roles", "upgrade", "tasks", "main.yml")
FILES = ("config/maintenance/50x.html", "config/maintenance/hold.html.example")


def _git(inst, *args):
    return subprocess.run(["git", *args], cwd=inst, capture_output=True,
                          text=True, check=True).stdout


def _repo(tmp_path, gitops=True, present=FILES, track=(), ignore=()):
    inst = tmp_path / "inst"
    (inst / "config" / "maintenance").mkdir(parents=True)
    _git(inst, "init", "-q")
    (inst / ".gitignore").write_text("".join("%s\n" % p for p in ignore))
    if gitops:
        (inst / ".gitops-host").write_text("h1\n")
    for rel in present:
        (inst / rel).write_text("<!-- maintenance -->\n")
    _git(inst, "add", ".gitignore")
    for rel in track:
        _git(inst, "add", rel)
    _git(inst, "-c", "user.name=t", "-c", "user.email=t@example.com",
         "-c", "commit.gpgsign=false", "commit", "-q", "-m", "init")
    return inst


def _run(tmp_path, inst):
    play = tmp_path / "play.yml"
    play.write_text(yaml.safe_dump([{
        "hosts": "localhost", "connection": "local", "gather_facts": False,
        "vars": {"instance_path": str(inst),
                 "ansible_python_interpreter": sys.executable},
        "tasks": [{"ansible.builtin.include_tasks": TASKS}],
    }]))
    env = dict(os.environ, ANSIBLE_NOCOLOR="1", ANSIBLE_LOCALHOST_WARNING="0",
               ANSIBLE_CONFIG=os.path.join(REPO_ROOT, "ansible.cfg"))
    playbook = os.path.join(os.path.dirname(sys.executable), "ansible-playbook")
    proc = subprocess.run([playbook, "-i", "localhost,", str(play)],
                          capture_output=True, text=True, env=env, cwd=REPO_ROOT)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return proc.stdout


def _staged(inst):
    return _git(inst, "diff", "--cached", "--name-status")


def test_untracked_pages_are_staged_and_reported(tmp_path):
    inst = _repo(tmp_path)
    out = _run(tmp_path, inst)
    assert _staged(inst) == "A\t%s\nA\t%s\n" % FILES
    assert "canasta gitops push" in out
    _run(tmp_path, inst)
    assert _staged(inst) == "A\t%s\nA\t%s\n" % FILES


def test_a_tracked_page_is_left_alone(tmp_path):
    inst = _repo(tmp_path, track=(FILES[0],))
    out = _run(tmp_path, inst)
    assert _staged(inst) == "A\t%s\n" % FILES[1]
    assert "canasta gitops push" in out


def test_ignored_pages_are_not_staged(tmp_path):
    inst = _repo(tmp_path, ignore=FILES)
    _run(tmp_path, inst)
    assert _staged(inst) == ""


def test_an_instance_without_gitops_is_left_alone(tmp_path):
    inst = _repo(tmp_path, gitops=False)
    _run(tmp_path, inst)
    assert _staged(inst) == ""


def test_a_missing_page_is_not_an_error(tmp_path):
    inst = _repo(tmp_path, present=(FILES[0],))
    _run(tmp_path, inst)
    assert _staged(inst) == "A\t%s\n" % FILES[0]


def test_the_upgrade_stages_them_after_writing_them():
    with open(UPGRADE) as fh:
        tasks = yaml.safe_load(fh)
    names = [t.get("name") for t in tasks]
    stage = "Stage maintenance pages in a gitops repo that lacks them"
    assert names.index("Initialize orchestrator config") < names.index(stage)
    task = tasks[names.index(stage)]
    assert task["ansible.builtin.include_tasks"].strip().endswith(
        "/roles/gitops/tasks/stage_maintenance_pages.yml")
    assert "when" not in task
