"""extension/skin add on a checkout that is already in the instance.

Runs _add_one.yml through the existing-checkout handling against real git
repositories.
"""

import os
import subprocess
import sys

import yaml

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
ADD_ONE = os.path.join(REPO_ROOT, "roles", "extensions_skins", "tasks", "_add_one.yml")


def _git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com",
         *args], check=True, capture_output=True, text=True).stdout.strip()


def _checkout(tmp_path):
    """An upstream with REL1_47 and the instance's clone of it."""
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    _git(upstream, "init", "-q", "-b", "REL1_47")
    _git(upstream, "commit", "-q", "--allow-empty", "-m", "one")
    inst = tmp_path / "inst"
    (inst / "extensions").mkdir(parents=True)
    clone = inst / "extensions" / "Foo"
    subprocess.run(["git", "clone", "-q", str(upstream), str(clone)], check=True)
    return upstream, inst, clone


def _run(tmp_path, inst, branch="REL1_47"):
    with open(ADD_ONE) as f:
        tasks = yaml.safe_load(f)
    names = [t.get("name") for t in tasks]
    end = names.index("Warn when the expected branch is unknown (existing checkout)")
    play = tmp_path / "play.yml"
    play.write_text(yaml.safe_dump([{
        "hosts": "localhost", "connection": "local", "gather_facts": False,
        "vars": {"ansible_python_interpreter": sys.executable,
                 "instance_path": str(inst), "_item_type": "extensions",
                 "_item_dir": "extensions", "is_gitops": False,
                 "item": {"name": "Foo", "branch": branch}},
        "tasks": tasks[:end + 1] + [{"ansible.builtin.debug": {"msg": "ADD CONTINUED"}}],
    }]))
    env = dict(os.environ, ANSIBLE_NOCOLOR="1", ANSIBLE_LOCALHOST_WARNING="0")
    playbook = os.path.join(os.path.dirname(sys.executable), "ansible-playbook")
    proc = subprocess.run([playbook, "-i", "localhost,", str(play)],
                          capture_output=True, text=True, env=env, cwd=tmp_path)
    return proc, proc.stdout + proc.stderr


def test_a_checkout_on_another_branch_is_left_on_it(tmp_path):
    _, inst, clone = _checkout(tmp_path)
    _git(clone, "checkout", "-q", "-b", "local-dev")
    _git(clone, "commit", "-q", "--allow-empty", "-m", "local work")
    head = _git(clone, "rev-parse", "HEAD")
    # origin has no local-dev, and cannot be reached either.
    _git(clone, "remote", "set-url", "origin", str(tmp_path / "gone"))

    proc, out = _run(tmp_path, inst)

    assert proc.returncode == 0, out
    assert "ADD CONTINUED" in out
    assert _git(clone, "rev-parse", "--abbrev-ref", "HEAD") == "local-dev"
    assert _git(clone, "rev-parse", "HEAD") == head
    assert "is on branch 'local-dev', not the expected REL1_47" in out
    assert "canasta extension set-version Foo --ref REL1_47" in out


def test_a_failed_fetch_is_a_canasta_error_and_changes_nothing(tmp_path):
    _, inst, clone = _checkout(tmp_path)
    _git(clone, "checkout", "-q", "--detach")
    _git(clone, "commit", "-q", "--allow-empty", "-m", "off the branch")
    head = _git(clone, "rev-parse", "HEAD")
    gone = str(tmp_path / "gone")
    _git(clone, "remote", "set-url", "origin", gone)

    proc, out = _run(tmp_path, inst)

    assert proc.returncode != 0
    assert "ADD CONTINUED" not in out
    assert ("could not be fetched from its origin (%s). The checkout was not changed."
            % gone) in out
    assert "does not appear to be a git repository" not in out
    assert "non-zero return code" not in out
    assert _git(clone, "rev-parse", "HEAD") == head


def test_a_detached_checkout_off_the_branch_is_switched_to_it(tmp_path):
    upstream, inst, clone = _checkout(tmp_path)
    _git(clone, "checkout", "-q", "--detach")
    _git(clone, "commit", "-q", "--allow-empty", "-m", "off the branch")

    proc, out = _run(tmp_path, inst)

    assert proc.returncode == 0, out
    assert _git(clone, "rev-parse", "--abbrev-ref", "HEAD") == "REL1_47"
    assert _git(clone, "rev-parse", "HEAD") == _git(upstream, "rev-parse", "HEAD")


def test_a_branch_starting_with_a_dash_never_reaches_the_checkout(tmp_path):
    _, inst, clone = _checkout(tmp_path)
    _git(clone, "checkout", "-q", "--detach")
    _git(clone, "commit", "-q", "--allow-empty", "-m", "off the branch")
    head = _git(clone, "rev-parse", "HEAD")
    marker = tmp_path / "ran"

    proc, out = _run(tmp_path, inst, "--upload-pack=touch %s;" % marker)

    assert proc.returncode != 0, out
    assert "could not be fetched from its origin" in out
    assert not marker.exists()
    assert _git(clone, "rev-parse", "HEAD") == head
