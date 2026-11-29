"""docker.yml publishes no X.Y image tag for a pre-release VERSION.

The "Read VERSION" step is run as written in the workflow, against a
VERSION file in a temporary directory.
"""

import os
import subprocess

import pytest
import yaml

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
WORKFLOW = os.path.join(REPO_ROOT, ".github", "workflows", "docker.yml")


def _workflow():
    with open(WORKFLOW) as f:
        return yaml.safe_load(f)


def _outputs(tmp_path, version):
    step = next(s for s in _workflow()["jobs"]["version"]["steps"]
                if s.get("id") == "read")
    (tmp_path / "VERSION").write_text(version + "\n")
    out = tmp_path / "out"
    subprocess.run(["bash", "-e", "-c", step["run"]], cwd=tmp_path, check=True,
                   env={"PATH": os.environ["PATH"], "GITHUB_OUTPUT": str(out)})
    return dict(line.split("=", 1) for line in out.read_text().splitlines())


@pytest.mark.parametrize("version,major_minor", [
    ("4.35.0", "4.35"),
    ("5.0.0", "5.0"),
    ("5.1.0-rc.1", ""),
])
def test_major_minor(tmp_path, version, major_minor):
    outputs = _outputs(tmp_path, version)
    assert outputs["version"] == version
    assert outputs["major_minor"] == major_minor


def test_an_empty_major_minor_publishes_no_tag():
    tags = _workflow()["jobs"]["build"]["steps"]
    meta = next(s for s in tags if s.get("id") == "meta")["with"]["tags"]
    line = next(t for t in meta.splitlines() if "outputs.major_minor" in t)
    assert "major_minor != ''" in line
