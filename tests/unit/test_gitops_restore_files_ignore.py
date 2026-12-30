"""What an interrupted restore leaves in an instance, this host's database
password among it, is not staged by 'canasta gitops add .'."""

import os
import subprocess

import yaml

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


def test_add_everything_leaves_them_out(tmp_path):
    with open(os.path.join(REPO_ROOT, "vars", "restore_marker.yml")) as f:
        names = [name for name in yaml.safe_load(f).values()
                 if name.startswith(".")]
    with open(os.path.join(REPO_ROOT, "roles", "gitops", "files",
                           "gitignore.default")) as f:
        (tmp_path / ".gitignore").write_text(f.read())
    for name in names + ["docker-compose.extra.yml"]:
        (tmp_path / name).write_text("x")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "--", "."], cwd=tmp_path, check=True)
    staged = subprocess.run(["git", "ls-files"], cwd=tmp_path, check=True,
                            capture_output=True, text=True).stdout.split()
    assert len(names) == 3
    assert staged == [".gitignore", "docker-compose.extra.yml"]
