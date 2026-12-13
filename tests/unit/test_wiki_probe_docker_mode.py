"""Under canasta-docker, the local wiki probe has to run on the host's network.

The CLI then runs in a container, where 127.0.0.1 is the container's own
loopback, not the host that publishes the instance's ports. Probing there
found nothing listening, so `canasta wiki-check` and
`canasta list --check-wikis` reported every local wiki as unreachable,
private or not.
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))

from direct_commands import _helpers  # noqa: E402

PRIVATE_WIKI_REPLY = (
    '{"error":{"code":"readapidenied",'
    '"info":"You need read permission to use this module."}}'
)


@pytest.fixture
def docker_mode(monkeypatch):
    """canasta-docker sets CANASTA_RUN_MODE; record what the probe runs."""
    monkeypatch.setenv("CANASTA_RUN_MODE", "docker")
    monkeypatch.setattr(
        _helpers, "_read_env_file",
        lambda path, host: {"HTTP_PORT": "8080", "HTTPS_PORT": "8443"},
    )
    monkeypatch.setattr(_helpers, "_resolve_inspect_cmd", lambda inst: "docker")

    def _container_loopback(url, loopback_port=None):
        raise AssertionError("probed the CLI container's own loopback")

    monkeypatch.setattr(_helpers, "_fetch_is_mediawiki", _container_loopback)
    calls = []

    def _runtime_capture(inst, argv, timeout=30):
        calls.append(argv)
        return 0, PRIVATE_WIKI_REPLY

    monkeypatch.setattr(_helpers, "_runtime_capture", _runtime_capture)
    return calls


class TestDockerModeProbe:
    def test_private_wiki_is_reachable(self, docker_mode):
        verdict = _helpers._probe_wiki("wiki.example.org", "localhost",
                                       instance_path="/srv/inst")

        assert verdict == _helpers.WIKI_REACHABLE

    def test_curl_runs_on_the_host_network(self, docker_mode):
        _helpers._probe_wiki("https://wiki.example.org", "localhost",
                             instance_path="/srv/inst")

        argv = docker_mode[0]
        assert argv[:5] == ["docker", "run", "--rm", "--network", "host"]
        assert argv[-1] == ("https://wiki.example.org"
                            + _helpers._SITEINFO_QUERY)

    def test_connection_goes_to_the_published_port(self, docker_mode):
        _helpers._probe_wiki("https://wiki.example.org", "localhost",
                             instance_path="/srv/inst")

        argv = docker_mode[0]
        i = argv.index("--connect-to")
        assert argv[i + 1] == "wiki.example.org:443:127.0.0.1:8443"

    def test_localhost_url_with_port_is_used_as_is(self, docker_mode):
        _helpers._probe_wiki("https://localhost:8443", "localhost",
                             instance_path="/srv/inst")

        argv = docker_mode[0]
        assert "--connect-to" not in argv
        assert argv[-1] == ("https://localhost:8443"
                            + _helpers._SITEINFO_QUERY)

    def test_failed_curl_is_unreachable(self, docker_mode, monkeypatch):
        monkeypatch.setattr(_helpers, "_runtime_capture",
                            lambda inst, argv, timeout=30: (7, ""))

        verdict = _helpers._probe_wiki("https://wiki.example.org",
                                       "localhost", instance_path="/srv/inst")

        assert verdict == _helpers.WIKI_UNREACHABLE


def test_native_mode_keeps_the_loopback_opener(monkeypatch):
    monkeypatch.delenv("CANASTA_RUN_MODE", raising=False)
    monkeypatch.setattr(
        _helpers, "_read_env_file",
        lambda path, host: {"HTTPS_PORT": "8443"},
    )
    seen = []
    monkeypatch.setattr(
        _helpers, "_fetch_is_mediawiki",
        lambda url, loopback_port=None: seen.append(loopback_port) or True,
    )

    def _runtime_capture(inst, argv, timeout=30):
        raise AssertionError("native mode must not start a container")

    monkeypatch.setattr(_helpers, "_runtime_capture", _runtime_capture)

    assert _helpers._probe_wiki("https://wiki.example.org", "localhost",
                                instance_path="/srv/inst") \
        == _helpers.WIKI_REACHABLE
    assert seen == [8443]
