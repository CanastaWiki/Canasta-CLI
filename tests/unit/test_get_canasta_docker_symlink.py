"""A Docker-mode install leaves a native checkout's files alone.

A native install makes canasta-docker in the bin directory a symlink to
the checkout's own canasta-docker. The Docker-mode install replaces that
link with the downloaded wrapper rather than writing through it.
"""

import os
import re
import subprocess

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
INSTALLER = os.path.join(REPO_ROOT, "get-canasta.sh")


def _install_docker(bin_dir):
    with open(INSTALLER) as f:
        body = re.sub(r'\nmain "\$@"\s*$', "\n", f.read())
    stubs = f"""
BIN_DIR="{bin_dir}"
latest_release_tag() {{ printf v4.34.1; }}
check_docker() {{ :; }}
need_cmd() {{ :; }}
need_sudo() {{ SUDO=""; }}
pin_docker_channel() {{ :; }}
curl() {{
    local out=""
    while [[ $# -gt 0 ]]; do
        [[ "$1" == -o ]] && {{ out="$2"; shift; }}
        shift
    done
    echo "downloaded wrapper" > "$out"
}}
parse_args --docker
install_docker_mode
"""
    return subprocess.run(
        ["bash", "-c", body + stubs, "get-canasta.sh"],
        capture_output=True, text=True,
        env={"PATH": os.environ["PATH"], "HOME": "/home/tester"},
    )


def test_a_native_symlink_is_replaced_not_written_through(tmp_path):
    checkout = tmp_path / "opt" / "canasta-ansible"
    checkout.mkdir(parents=True)
    native_wrapper = checkout / "canasta-docker"
    native_wrapper.write_text("checkout wrapper\n")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "canasta-docker").symlink_to(native_wrapper)

    result = _install_docker(bin_dir)
    assert result.returncode == 0, result.stderr

    assert native_wrapper.read_text() == "checkout wrapper\n"
    wrapper = bin_dir / "canasta-docker"
    assert not wrapper.is_symlink()
    assert wrapper.read_text() == "downloaded wrapper\n"
    assert os.access(wrapper, os.X_OK)
    assert not (bin_dir / "canasta-docker.new").exists()
    assert os.readlink(bin_dir / "canasta") == str(wrapper)


def test_a_fresh_bin_directory_gets_the_wrapper(tmp_path):
    result = _install_docker(tmp_path)
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "canasta-docker").read_text() == "downloaded wrapper\n"
