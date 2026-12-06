"""The database connection is host-specific in gitops, and never shared.

A staging host that joins a repository initialized on production must keep
its own database server: a shared MYSQL_HOST would run its restores, imports
and update.php against production's database.

The real task files run here against temporary gitops checkouts.
"""

import yaml

from test_gitops_staging_certs_host_specific import (
    JOIN, _classifier, _git, _play, _repo, _sync, _vars)

DB_KEYS = {"USE_EXTERNAL_DB": "false", "MYSQL_HOST": "db", "MYSQL_PORT": "3306",
           "MYSQL_USER": "root", "MYSQL_SSL": "false"}

PROD_TEMPLATE = (
    "HTTP_PORT=80\n"
    "USE_EXTERNAL_DB=true\n"
    "MYSQL_HOST=db-a.example.com\n"
    "MYSQL_PORT=3306\n"
    "MYSQL_USER=admin\n"
    "MYSQL_SSL=true\n"
    "MYSQL_PASSWORD={{mysql_password}}\n")

STAGING_ENV = {"HTTP_PORT": "80", "USE_EXTERNAL_DB": "true",
               "MYSQL_HOST": "db-b.example.com", "MYSQL_PORT": "3307",
               "MYSQL_USER": "staging_admin", "MYSQL_SSL": "false",
               "MYSQL_PASSWORD": "pw-b"}


def test_database_keys_are_host_specific_and_never_shared():
    c = _classifier()
    for key, unset in DB_KEYS.items():
        assert key in c["canasta_host_specific_nonsecret"]
        assert c["canasta_host_specific_never_shared"][key] == unset


def _render(inst, host):
    return {"ansible.builtin.copy": {
        "dest": str(inst / ("%s.env" % host)),
        "content": "{{ lookup('file', instance_path ~ '/env.template')"
                   " | canasta_env_render(lookup('file', instance_path"
                   " ~ '/hosts/%s/vars.yaml') | from_yaml) }}" % host}}


def _env(inst, host):
    return dict(line.split("=", 1)
                for line in (inst / ("%s.env" % host)).read_text().splitlines()
                if "=" in line)


def test_join_keeps_the_joining_hosts_database(tmp_path):
    # Join has already written the staging host's own values to its vars.
    inst = _repo(tmp_path, PROD_TEMPLATE, {
        "prod": {"mysql_password": "pw-a"},
        "staging": {k.lower(): v for k, v in STAGING_ENV.items()
                    if k != "HTTP_PORT"}})
    with open(JOIN) as f:
        ensure = next(t for t in yaml.safe_load(f) if t.get("name") == (
            "Ensure env.template has placeholders for this host's own keys"))
    _play(tmp_path, inst, [
        {"ansible.builtin.set_fact": {"_join_env": {"variables": STAGING_ENV}}},
        ensure, _render(inst, "staging"), _render(inst, "prod")])

    template = (inst / "env.template").read_text().splitlines()
    for key in DB_KEYS:
        assert "%s={{%s}}" % (key, key.lower()) in template
    assert "HTTP_PORT=80" in template

    staging = _env(inst, "staging")
    assert staging["MYSQL_HOST"] == "db-b.example.com"
    assert staging["MYSQL_PORT"] == "3307"
    assert staging["MYSQL_USER"] == "staging_admin"
    assert staging["MYSQL_SSL"] == "false"

    # Production keeps what it had: each literal other than the unset value
    # moved into its vars.
    prod = _env(inst, "prod")
    assert prod["MYSQL_HOST"] == "db-a.example.com"
    assert prod["USE_EXTERNAL_DB"] == "true"
    assert prod["MYSQL_USER"] == "admin"
    assert prod["MYSQL_SSL"] == "true"
    assert "mysql_port" not in _vars(inst, "prod")


def test_a_hand_edit_of_a_shared_database_host_stays_on_this_host(tmp_path):
    inst = _repo(tmp_path, "HTTP_PORT=80\nMYSQL_HOST=db-a.example.com\n",
                 {"prod": {}, "staging": {}})
    (inst / ".gitops-host").write_text("staging\n")
    (inst / ".gitops-applied").write_text(_git(inst, "rev-parse", "HEAD"))
    (inst / ".env").write_text("HTTP_PORT=80\nMYSQL_HOST=db-b.example.com\n")
    _sync(tmp_path, inst)

    assert "MYSQL_HOST={{mysql_host}}" in (inst / "env.template").read_text().splitlines()
    assert _vars(inst, "staging") == {"mysql_host": "db-b.example.com"}
    assert _vars(inst, "prod") == {"mysql_host": "db-a.example.com"}
