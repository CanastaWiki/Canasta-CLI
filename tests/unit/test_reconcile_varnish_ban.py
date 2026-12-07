"""reconcile clears the Varnish cache; add and remove clear the wiki's host.

A configuration change can alter every rendered page (a wiki's display
name, the skin, the logo), and MediaWiki only purges pages it edits, so
reconcile bans every cached object when Varnish is in use. A wiki added or
removed changes only what its own host serves, so add and remove ban that
host's requests and leave the other hosts' cache alone.
"""

import os

import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.template import Templar, trust_as_template


REPO_ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
BAN = os.path.join(REPO_ROOT, "roles", "orchestrator", "tasks",
                   "varnish_ban.yml")
RECONCILE = os.path.join(REPO_ROOT, "roles", "instance_lifecycle", "tasks",
                         "reconcile.yml")


def _load(path):
    with open(path) as f:
        return yaml.safe_load(f)


def _by_name(tasks, name):
    return next(t for t in tasks if t.get("name") == name)


def _enabled(flag=None):
    expr = _by_name(_load(BAN), "Decide whether Varnish is in use")[
        "ansible.builtin.set_fact"]["_ban_varnish_enabled"]
    variables = {}
    if flag is not None:
        variables["_ban_varnish_flag"] = {"value": flag}
    templar = Templar(loader=DataLoader(), variables=variables)
    return str(templar.template(trust_as_template(expr))).strip() == "True"


class TestVarnishInUse:
    def test_defaults_to_enabled(self):
        assert _enabled(flag="")

    def test_flag_off(self):
        assert not _enabled(flag="false")


def _ban_command(**variables):
    ban = _by_name(_load(BAN), "Ban what Varnish has cached")["block"][0]
    templar = Templar(loader=DataLoader(), variables=variables)
    return str(templar.template(
        trust_as_template(ban["vars"]["exec_command"]))).strip()


class TestBan:
    def test_bans_every_object_in_the_varnish_container(self):
        block = _by_name(_load(BAN), "Ban what Varnish has cached")
        ban = block["block"][0]
        assert ban["vars"]["exec_service"] == "varnish"
        assert _ban_command() == "varnishadm 'ban req.url ~ .'"
        assert "_ban_varnish_enabled" in str(ban["when"])

    def test_bans_only_the_given_host(self):
        assert _ban_command(varnish_ban_host="docs.example.com") == (
            "varnishadm 'ban req.http.host == \"docs.example.com\"'")

    def test_keeps_the_hosts_port(self):
        assert _ban_command(varnish_ban_host="example.com:8443") == (
            "varnishadm 'ban req.http.host == \"example.com:8443\"'")

    def test_anything_but_a_host_name_bans_everything(self):
        for host in ("", "example.com/docs", "ex'ample.com", 'a"b.com'):
            assert _ban_command(varnish_ban_host=host) == (
                "varnishadm 'ban req.url ~ .'"), host

    def test_a_failed_ban_only_warns(self):
        block = _by_name(_load(BAN), "Ban what Varnish has cached")
        assert "when" not in block
        assert "ansible.builtin.debug" in block["rescue"][0]

    def test_reconcile_bans_after_applying_the_config(self):
        names = [t.get("name") for t in _load(RECONCILE)]
        assert (names.index("Apply Caddy config to the running server")
                < names.index("Clear the Varnish cache"))


def test_add_and_remove_ban_the_wikis_host_after_applying_it():
    for name, apply in (("add.yml", "Apply the new wiki to the running instance"),
                        ("remove.yml", "Apply the removal to the running instance")):
        tasks = _load(os.path.join(REPO_ROOT, "playbooks", name))
        names = [t.get("name") for t in tasks]
        ban = next(i for i, t in enumerate(tasks)
                   if (t.get("ansible.builtin.include_role") or {}).get(
                       "tasks_from") == "varnish_ban.yml")
        assert names.index(apply) < ban, name
        assert "varnish_ban_host" in tasks[ban]["vars"], name
