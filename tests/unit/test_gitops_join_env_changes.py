"""`gitops join` names the .env values its render replaced or dropped.

Join renders .env from the repository's env.template and host vars. That is
right for a freshly created instance, whose .env holds defaults. An instance
restored from another host's backup can carry values edited straight into
that host's .env, which the repository never recorded; the render replaced
them without a word, so an upload limit of 50M silently became the
template's 10M.
"""
import os
import sys

import jinja2
import yaml

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(REPO_ROOT, "filter_plugins"))
from canasta_gitops import canasta_env_join_changes as changes

JOIN = os.path.join(REPO_ROOT, "roles", "gitops", "tasks", "join.yml")
SECRET_REGEX = "(PASSWORD|SECRET|KEY)"

BEFORE = (
    "MW_SITE_SERVER=https://example.com\n"
    "PHP_UPLOAD_MAX_FILESIZE=50M\n"
    "PHP_POST_MAX_SIZE=50M\n"
    "MYSQL_PASSWORD=old\n"
    "COMPOSE_PROFILES=varnish\n"
)
AFTER = (
    "MW_SITE_SERVER=https://example.com\n"
    "PHP_UPLOAD_MAX_FILESIZE=10M\n"
    "PHP_POST_MAX_SIZE=10M\n"
    "MYSQL_PASSWORD=old\n"
)


class TestChanges:
    def test_replaced_literals_are_named_with_both_values(self):
        got = changes(BEFORE, AFTER, [], SECRET_REGEX)
        assert [(c["key"], c["before"], c["after"]) for c in got] == [
            ("PHP_POST_MAX_SIZE", "50M", "10M"),
            ("PHP_UPLOAD_MAX_FILESIZE", "50M", "10M"),
        ]

    def test_nothing_changed(self):
        assert changes(AFTER, AFTER, [], SECRET_REGEX) == []

    def test_cli_derived_keys_are_not_compared(self):
        # COMPOSE_PROFILES is in BEFORE only; it is re-derived on every start.
        assert "COMPOSE_PROFILES" not in [
            c["key"] for c in changes(BEFORE, AFTER, [], SECRET_REGEX)]

    def test_a_secret_carries_no_values(self):
        got = changes("MYSQL_PASSWORD=old\n", "MYSQL_PASSWORD=new\n",
                      [], SECRET_REGEX)
        assert got == [{"key": "MYSQL_PASSWORD", "secret": True,
                        "before": None, "after": None, "dropped": False}]

    def test_a_key_set_with_secret_carries_no_values(self):
        got = changes("TOKENISH=a\n", "TOKENISH=b\n", ["TOKENISH"],
                      SECRET_REGEX)
        assert got[0]["secret"] and got[0]["before"] is None

    def test_a_key_the_render_left_out_is_dropped(self):
        got = changes("MYSQL_SSL=true\n", "", [], SECRET_REGEX)
        assert got == [{"key": "MYSQL_SSL", "secret": False,
                        "before": "true", "after": None, "dropped": True}]

    def test_a_key_only_the_render_has_is_not_a_change(self):
        assert changes("", "CANASTA_ENABLE_VARNISH=true\n", [],
                       SECRET_REGEX) == []

    def test_quoting_alone_is_not_a_change(self):
        assert changes("MW_SITENAME='My Wiki'\n", 'MW_SITENAME="My Wiki"\n',
                       [], SECRET_REGEX) == []

    def test_cli_image_pins_compare_equal(self):
        before = "CANASTA_IMAGE=ghcr.io/canastawiki/canasta:5.0.2\n"
        after = "CANASTA_IMAGE=ghcr.io/canastawiki/canasta:5.0.3\n"
        assert changes(before, after, [], SECRET_REGEX) == []


def _tasks():
    with open(JOIN) as fh:
        return yaml.safe_load(fh)


def _index(name):
    for i, task in enumerate(_tasks()):
        if task.get("name") == name:
            return i
    raise AssertionError("no task named %r in join.yml" % name)


def test_env_is_read_before_the_render_and_compared_after_it():
    render = _index("Render .env and wikis.yaml from templates")
    assert _index("Read the instance's .env before the render") < render
    assert render < _index("Read the rendered .env")
    assert _index("Read the rendered .env") < _index(
        "Compare the rendered .env with the instance's own")


def test_reads_of_env_are_not_logged():
    for name in ("Read the instance's .env before the render",
                 "Read the rendered .env",
                 "Compare the rendered .env with the instance's own"):
        assert _tasks()[_index(name)].get("no_log") is True, name


def _message(name, env_changes):
    task = _tasks()[_index(name)]
    env = jinja2.Environment()
    when = task["when"]
    if not env.compile_expression(when)(_join_env_changes=env_changes):
        return None
    return env.from_string(task["ansible.builtin.debug"]["msg"]).render(
        _join_env_changes=env_changes)


def test_report_names_replaced_values_and_hides_secrets():
    env_changes = changes(
        BEFORE.replace("MYSQL_PASSWORD=old", "MYSQL_PASSWORD=x"),
        AFTER, [], SECRET_REGEX)
    msg = _message("Report the .env values the repository replaced",
                   env_changes)
    assert "PHP_UPLOAD_MAX_FILESIZE (50M, now 10M)" in msg
    assert "PHP_POST_MAX_SIZE (50M, now 10M)" in msg
    assert "MYSQL_PASSWORD" in msg and "x," not in msg and "old" not in msg
    assert _message("Report the .env keys the repository does not set",
                    env_changes) is None


def test_report_names_dropped_keys():
    msg = _message("Report the .env keys the repository does not set",
                   changes("MYSQL_SSL=true\n", "", [], SECRET_REGEX))
    assert "MYSQL_SSL (true)" in msg
