"""The gitops .gitignore excludes the uploads directory and nothing else.

Extensions and skins ship their own images/ directories, which a gitops
repository tracking them as plain files must keep. The upgrade refresh also
replaces the unanchored rule older repositories carry.
"""

import os
import subprocess
import sys

import yaml

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
DEFAULT = os.path.join(REPO_ROOT, "roles", "gitops", "files", "gitignore.default")
REFRESH = os.path.join(REPO_ROOT, "roles", "gitops", "tasks",
                       "refresh_gitignore.yml")

UPLOAD = "images/a/ab/Upload.png"
SHIPPED = ["extensions/PageForms/images/DatePickerButton.gif",
           "skins/MySkin/images/logo.png"]


def _instance(tmp_path, gitignore):
    inst = tmp_path / "inst"
    inst.mkdir()
    subprocess.run(["git", "init", "-q", str(inst)], check=True)
    (inst / ".gitignore").write_text(gitignore)
    (inst / ".gitops-host").write_text("hosta\n")
    for path in [UPLOAD] + SHIPPED:
        (inst / path).parent.mkdir(parents=True, exist_ok=True)
        (inst / path).write_text("x")
    return inst


def _ignored(inst, path):
    return subprocess.run(["git", "-C", str(inst), "check-ignore", "-q", path],
                          check=False).returncode == 0


def _refresh(tmp_path, inst):
    play = tmp_path / "play.yml"
    play.write_text(yaml.safe_dump([{
        "hosts": "localhost",
        "connection": "local",
        "gather_facts": False,
        "vars": {"instance_path": str(inst), "canasta_root": REPO_ROOT,
                 "ansible_python_interpreter": sys.executable},
        "tasks": [{"ansible.builtin.include_tasks": REFRESH}],
    }]))
    env = dict(os.environ, ANSIBLE_NOCOLOR="1", ANSIBLE_LOCALHOST_WARNING="0",
               ANSIBLE_LOCAL_TEMP=str(tmp_path / "ansible-tmp"))
    playbook = os.path.join(os.path.dirname(sys.executable), "ansible-playbook")
    proc = subprocess.run([playbook, "-i", "localhost,", str(play)],
                          capture_output=True, text=True, env=env, cwd=tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return proc.stdout


def _git(inst, *args):
    return subprocess.run(["git", "-C", str(inst), *args], check=True,
                          capture_output=True, text=True).stdout


def _commit(inst):
    _git(inst, "-c", "user.name=t", "-c", "user.email=t@example.com",
         "-c", "commit.gpgsign=false", "commit", "-q", "-m", "c")


def test_default_ignores_uploads_but_not_shipped_images(tmp_path):
    with open(DEFAULT) as f:
        inst = _instance(tmp_path, f.read())
    assert _ignored(inst, UPLOAD)
    for path in SHIPPED:
        assert not _ignored(inst, path), path


def test_refresh_replaces_the_unanchored_rule(tmp_path):
    inst = _instance(tmp_path, ".env\nimages/\nmy-own-rule\n")
    _refresh(tmp_path, inst)
    lines = (inst / ".gitignore").read_text().splitlines()
    assert "images/" not in lines
    assert lines.count("/images/") == 1
    assert "my-own-rule" in lines
    assert _ignored(inst, UPLOAD)
    for path in SHIPPED:
        assert not _ignored(inst, path), path
    before = (inst / ".gitignore").read_text()
    _refresh(tmp_path, inst)
    assert (inst / ".gitignore").read_text() == before


def test_refresh_stages_only_the_updated_gitignore(tmp_path):
    inst = _instance(tmp_path, ".env\n.gitops-host\nmy-own-rule\n")
    (inst / "notes.txt").write_text("a\n")
    _git(inst, "add", ".gitignore", "notes.txt")
    _commit(inst)
    (inst / "notes.txt").write_text("b\n")
    out = _refresh(tmp_path, inst)
    assert _git(inst, "diff", "--cached", "--name-only") == ".gitignore\n"
    assert _git(inst, "diff", "--name-only") == "notes.txt\n"
    assert "canasta gitops push" in out
    _commit(inst)
    out = _refresh(tmp_path, inst)
    assert _git(inst, "diff", "--cached", "--name-only") == ""
    assert "canasta gitops push" not in out


def test_refresh_stages_rules_an_earlier_upgrade_left_unstaged(tmp_path):
    inst = _instance(tmp_path, ".env\n")
    _git(inst, "add", ".gitignore")
    _commit(inst)
    _refresh(tmp_path, inst)
    _git(inst, "reset", "-q")
    _refresh(tmp_path, inst)
    assert _git(inst, "diff", "--cached", "--name-only") == ".gitignore\n"


def test_refresh_leaves_a_conflicted_gitignore_unresolved(tmp_path):
    inst = _instance(tmp_path, "base\n")
    _git(inst, "add", ".gitignore")
    _commit(inst)
    _git(inst, "checkout", "-q", "-b", "other")
    (inst / ".gitignore").write_text("theirs\n")
    _git(inst, "add", ".gitignore")
    _commit(inst)
    _git(inst, "checkout", "-q", "-")
    (inst / ".gitignore").write_text("ours\n")
    _git(inst, "add", ".gitignore")
    _commit(inst)
    subprocess.run(["git", "-C", str(inst), "-c", "user.name=t",
                    "-c", "user.email=t@example.com", "merge", "other"],
                   capture_output=True, check=False)
    _refresh(tmp_path, inst)
    assert _git(inst, "ls-files", "--unmerged", "--", ".gitignore") != ""
