"""`get-canasta.sh --version` installs the release it names.

The installer's functions are sourced with the network and system steps
stubbed out: the tag lookups answer from a fixed list of tags, and the
Docker-mode download and pin only print what they would fetch.
"""

import os
import re
import subprocess

import pytest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
INSTALLER = os.path.join(REPO_ROOT, "get-canasta.sh")

TAGS = "v4.34.0 v4.34.1 v5.0.0-rc.1"


def _run(snippet, *args):
    with open(INSTALLER) as f:
        body = re.sub(r'\nmain "\$@"\s*$', "\n", f.read())
    stubs = f"""
latest_release_tag() {{ printf v4.34.1; }}
release_tag_exists() {{ [[ " {TAGS} " == *" $1 "* ]]; }}
check_docker() {{ :; }}
need_cmd() {{ :; }}
need_sudo() {{ SUDO=""; }}
curl() {{ echo "fetch ${{@: -1}}"; }}
chmod() {{ :; }}
mv() {{ :; }}
ln() {{ :; }}
pin_docker_channel() {{ echo "pin $1"; }}
parse_args "$@"
{snippet}
"""
    return subprocess.run(
        ["bash", "-c", body + stubs, "get-canasta.sh", *args],
        capture_output=True, text=True,
        env={"PATH": os.environ["PATH"], "HOME": "/home/tester"},
    )


def _selected(*args):
    return _run('echo "tag=$(selected_release_tag)"', *args)


@pytest.mark.parametrize("args", [
    ("--version", "5.0.0-rc.1"),
    ("--version", "v5.0.0-rc.1"),
    ("--version=5.0.0-rc.1",),
])
def test_the_named_release_is_selected(args):
    result = _selected(*args)
    assert result.returncode == 0, result.stderr
    assert "tag=v5.0.0-rc.1" in result.stdout


def test_without_it_the_latest_release_is_selected():
    assert "tag=v4.34.1" in _selected().stdout


def test_a_release_that_does_not_exist_is_refused():
    result = _run('selected_release_tag >/dev/null || exit 1',
                  "--version", "4.99.0")
    assert result.returncode == 1
    assert "v4.99.0 does not exist" in result.stderr


@pytest.mark.parametrize("version", ["main", "4.34", "4.34.1; rm"])
def test_a_value_that_is_not_a_version_is_refused(version):
    result = _run("", "--version", version)
    assert result.returncode == 1
    assert "Not a release version" in result.stderr


@pytest.mark.parametrize("args", [("--version",), ("--version", ""), ("--version=",)])
def test_a_missing_value_is_refused(args):
    result = _run("", *args)
    assert result.returncode == 1
    assert "needs a release version" in result.stderr


def test_it_is_not_combined_with_dev():
    result = _run("", "--dev", "--version", "4.34.0")
    assert result.returncode == 1
    assert "cannot be combined" in result.stderr


def test_docker_mode_installs_the_named_release():
    result = _run("install_docker_mode", "--docker", "--version", "4.34.0")
    assert result.returncode == 0, result.stderr
    assert "/Canasta-CLI/v4.34.0/canasta-docker" in result.stdout
    assert "pin 4.34.0" in result.stdout


def test_native_mode_checks_out_the_named_release():
    result = _run('git() { echo "git $*"; }; set_native_channel /opt/x ""',
                  "--native", "--version", "5.0.0-rc.1")
    assert result.returncode == 0, result.stderr
    assert "checkout --quiet v5.0.0-rc.1" in result.stdout


def _latest(tag_lines, git=True):
    """latest_release_tag() against stubbed git ls-remote or tags API output."""
    with open(INSTALLER) as f:
        body = re.sub(r'\nmain "\$@"\s*$', "\n", f.read())
    if git:
        stub = f"git() {{ printf '%s\\n' {tag_lines}; }}\n"
    else:
        stub = (f"command() {{ [[ $2 == curl ]]; }}\n"
                f"curl() {{ printf '%s\\n' {tag_lines}; }}\n")
    return subprocess.run(
        ["bash", "-c", body + stub + 'echo "tag=$(latest_release_tag)"'],
        capture_output=True, text=True, env={"PATH": os.environ["PATH"]},
    ).stdout


def test_the_default_is_the_latest_release_of_the_default_major():
    refs = " ".join(f"'0 refs/tags/{t}'" for t in
                    ["v4.9.0", "v4.35.1", "v5.0.0-rc.2", "v5.0.0", "v5.1.0"])
    assert "tag=v4.35.1" in _latest(refs)


def test_the_tags_api_fallback_keeps_the_default_major():
    names = " ".join(f"'\"name\": \"{t}\",'" for t in ["v5.0.0", "v4.35.1", "v4.9.0"])
    assert "tag=v4.35.1" in _latest(names, git=False)
