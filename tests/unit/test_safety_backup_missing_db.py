"""Guard: the pre-restore safety backup tolerates a missing wiki database.

The safety backup used to dump every wiki in wikis.yaml, so a single missing
database (the very disaster a restore recovers from) failed mariadb-dump and
aborted the whole restore. The dump must run only over wikis whose database is
present, and warn about the rest. A database that is present but cannot be
dumped is left out of the safety snapshot, which is then tagged INCOMPLETE.
"""

import os

import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.template import Templar, trust_as_template

REPO_ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
COMPOSE = os.path.join(
    REPO_ROOT, "roles", "compose", "tasks", "restore_instance.yml")


def _flatten(tasks):
    for t in tasks or []:
        if not isinstance(t, dict):
            continue
        yield t
        for key in ("block", "rescue", "always"):
            if key in t:
                yield from _flatten(t[key])


def _tasks():
    with open(COMPOSE) as f:
        return list(_flatten(yaml.safe_load(f)))


def _by_name(name):
    return next((t for t in _tasks() if t.get("name") == name), None)


def test_safety_dump_loops_only_over_present_wikis():
    dump = _by_name(
        "Dump each present wiki's database group for safety backup")
    assert dump is not None, "safety dump task missing/renamed"
    assert dump.get("vars", {}).get("_backup_wikis") == {
        "db_groups": "{{ _safety_present_groups | default([]) }}"}, (
        "safety dump must cover groups built from wikis with a present DB, "
        "not all wiki_ids (a missing DB otherwise aborts the whole restore)")


def test_safety_dump_survives_a_database_that_cannot_be_dumped():
    dump = _by_name(
        "Dump each present wiki's database group for safety backup")
    assert dump.get("ansible.builtin.include_tasks") == \
        "backup_stage_db_dumps.yml", (
        "safety dump must use the backup dump, which retries a failed group "
        "one database at a time and records failures instead of failing — "
        "a broken view otherwise aborts the restore that would repair it")


def test_safety_snapshot_is_tagged_incomplete_when_a_dump_failed():
    tag = _by_name("Tag the safety snapshot")
    expr = tag["ansible.builtin.set_fact"]["_safety_tag"]
    assert "'safety-before-restore'" in expr
    assert "'INCOMPLETE'" in expr and "'missing-db:'" in expr
    assert "_backup_dump_failures | length > 0" in expr
    run = _by_name("Run safety backup with staged files")
    args = run["vars"]["backup_args"]
    assert args[args.index("--tag") + 1] == "{{ _safety_tag }}"


def test_safety_groups_drop_databases_that_do_not_exist():
    build = _by_name("Build safety dump groups from the databases that exist")
    assert build is not None, "safety group build task missing/renamed"
    facts = build["ansible.builtin.set_fact"]
    assert "select('in', _safety_existing_dbs)" in facts[
        "_safety_present_groups"], (
        "each group must be filtered to databases that exist — a declared "
        "extra database that was dropped otherwise aborts the safety backup")
    assert build.get("when") == "item.wiki in _safety_present_wikis"


def test_missing_extra_databases_are_warned_about():
    warn = _by_name("Warn about extra databases skipped from the safety backup")
    assert warn is not None and "_safety_missing_extras" in str(warn.get("when"))


def test_present_missing_partition_is_computed():
    part = _by_name("Partition wikis into present and missing databases")
    assert part is not None
    facts = part["ansible.builtin.set_fact"]
    assert "intersect" in facts["_safety_present_wikis"]
    assert "difference" in facts["_safety_missing_wikis"]


def test_missing_wikis_are_warned_about():
    warn = _by_name("Warn about wikis skipped from the safety backup")
    assert warn is not None and "_safety_missing_wikis" in str(warn.get("when"))


def _absent(db_groups, existing, failures=()):
    """The failures recorded once the databases that do not exist are added."""
    task = _by_name("Record the databases that do not exist")
    variables = {"_safety_wikis": {"db_groups": db_groups},
                 "_safety_existing_dbs": existing,
                 "_backup_dump_failures": list(failures)}
    variables["_safety_present_wikis"] = [
        g["wiki"] for g in db_groups if g["wiki"] in existing]
    out = list(failures)
    for group in db_groups:
        templar = Templar(loader=DataLoader(), variables=dict(
            variables, item=group, _backup_dump_failures=out))
        out = templar.template(trust_as_template(
            task["ansible.builtin.set_fact"]["_backup_dump_failures"]))
    return out


GROUPS = [{"wiki": "main", "databases": ["main", "main_cargo"]},
          {"wiki": "docs", "databases": ["docs", "docs_cargo"]}]


def _tag(failures):
    expr = _by_name("Tag the safety snapshot")[
        "ansible.builtin.set_fact"]["_safety_tag"]
    templar = Templar(loader=DataLoader(),
                      variables={"_backup_dump_failures": failures})
    return templar.template(trust_as_template(expr)).split(",")


def test_nothing_is_recorded_when_every_database_exists():
    names = ["main", "main_cargo", "docs", "docs_cargo"]
    assert _absent(GROUPS, names) == []
    assert _tag([]) == ["safety-before-restore"]


def test_a_missing_extra_database_is_tagged():
    failures = _absent(GROUPS, ["main", "docs", "docs_cargo"])
    assert _tag(failures) == [
        "safety-before-restore", "INCOMPLETE", "missing-db:main_cargo"]


def test_a_missing_wiki_database_is_tagged_with_all_its_group():
    """The group is not dumped at all then, so its extra database is not in
    the snapshot either, although it exists."""
    failures = _absent(GROUPS, ["main", "main_cargo", "docs_cargo"],
                       ["main_cargo: boom"])
    assert _tag(failures) == [
        "safety-before-restore", "INCOMPLETE", "missing-db:main_cargo",
        "missing-db:docs", "missing-db:docs_cargo"]


def test_absent_databases_are_recorded_between_the_dump_and_the_tag():
    names = [t.get("name") for t in _tasks()]
    dump = names.index(
        "Dump each present wiki's database group for safety backup")
    record = names.index("Record the databases that do not exist")
    check = names.index("Check that every safety dump is still there")
    tag = names.index("Tag the safety snapshot")
    assert dump < record < check < tag
    assert tag < names.index("Run safety backup with staged files")
