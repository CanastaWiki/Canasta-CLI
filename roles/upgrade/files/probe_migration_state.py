#!/usr/bin/env python3
"""Probe migration-relevant state for `canasta upgrade` in one
SSH round-trip. The migration play registers this script's stdout
as a fact (_mig); each migration then reads its own decision off
the fact instead of running its own stat / find / canasta_env-read.

Defensive: missing or unparseable files always produce sensible
defaults rather than failing the probe.

Output JSON shape:
  {
    "env": {KEY: value-string-or-empty},
    "env_present": {KEY: bool},  # distinguish "set to empty" from "absent"
    "files": {flag-name: bool},
    "old_wiki_dirs": [str],
    "stray_php": [absolute-path-str],
    "host_dirs": [str],
    "override_services": [str],
    "sidecar_names": [str],
    "search_settings": {"only": [str], "mixed": [str]},
    "gitops_es_vars": {KEY: value-string}  # this host's Elasticsearch vars
  }
"""
import json
import os
import re
import sys


# .env keys consumed by individual migrations or by the post-migration
# Compose image-tag block in main.yml.
ENV_KEYS_OF_INTEREST = (
    "MW_SECRET_KEY",
    "CANASTA_IMAGE",
    "COMPOSE_PROFILES",
    "USE_EXTERNAL_DB",
    "CANASTA_ENABLE_EDGE",
    "CANASTA_ENABLE_REDIS",
    "CANASTA_ENABLE_ELASTICSEARCH",
    "CANASTA_ELASTICSEARCH_HEAP",
    "CANASTA_ELASTICSEARCH_IMAGE",
    "CANASTA_ENABLE_OPENSEARCH",
    "CANASTA_OPENSEARCH_HEAP",
)


# Read as canasta_env_quote.unquote_value does: this script runs on the
# host without the module_utils.
QUOTED = re.compile(
    r"""^(?:'([^'\\]*(?:\\.[^'\\]*)*)'|"([^"\\]*(?:\\.[^"\\]*)*)")\s*(?:#.*)?$""")


def unquote(raw):
    raw = raw.strip()
    match = QUOTED.match(raw)
    if match and match.group(1) is not None:
        return match.group(1).replace("\\'", "'")
    if match:
        return match.group(2)
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "'\"":
        return raw[1:-1]
    return re.sub(r"\s* #.*$", "", raw)


def parse_env(path):
    """Return (values, present) for ENV_KEYS_OF_INTEREST.

    `values` maps key → raw string (empty string when key is absent).
    `present` maps key → True iff the key appears in the .env file
    at all (even with an empty value, which is meaningful for
    COMPOSE_PROFILES on external-DB instances).
    """
    values = {k: "" for k in ENV_KEYS_OF_INTEREST}
    present = {k: False for k in ENV_KEYS_OF_INTEREST}
    try:
        with open(path) as f:
            for raw in f:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                if k not in ENV_KEYS_OF_INTEREST:
                    continue
                values[k] = unquote(v)
                present[k] = True
    except OSError:
        pass
    return values, present


def file_contains(path, needle):
    """True iff `needle` appears anywhere in the file's text. Used
    as a cheap "is this migration relevant?" gate — false positives
    are fine (the migration re-checks)."""
    try:
        with open(path) as f:
            return needle in f.read()
    except OSError:
        return False


def composer_local_empty_include(path):
    """True iff composer.local.json parses and has an empty
    extra.merge-plugin.include array. Anything else (missing,
    malformed, populated) returns False — the migration only fires
    on the empty-array case."""
    try:
        with open(path) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return False
    try:
        return len(data["extra"]["merge-plugin"]["include"]) == 0
    except (KeyError, TypeError):
        return False


def list_subdirs(path, exclude=()):
    if not os.path.isdir(path):
        return []
    return sorted(
        name for name in os.listdir(path)
        if name not in exclude
        and os.path.isdir(os.path.join(path, name))
    )


def list_files_matching(dir_path, suffix):
    if not os.path.isdir(dir_path):
        return []
    return sorted(
        os.path.join(dir_path, name)
        for name in os.listdir(dir_path)
        if name.endswith(suffix)
        and os.path.isfile(os.path.join(dir_path, name))
    )


def wiki_ids_from_yaml(path):
    """Wiki ids declared under the top-level `wikis:` key of wikis.yaml.

    Parsed without PyYAML (not guaranteed on the target host): scan the
    `wikis:` block for list-item `id:` values. wikis.yaml is machine-
    written with `id` as the first key of each entry; both `- id: x`
    and flush `- id: x` indent styles are handled. A missing or
    unreadable file yields [].
    """
    try:
        with open(path) as f:
            lines = f.readlines()
    except OSError:
        return []
    ids = []
    in_wikis = False
    wikis_indent = 0
    for raw in lines:
        line = raw.rstrip("\n")
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        if not in_wikis:
            if stripped == "wikis:" or stripped.startswith("wikis:"):
                in_wikis = True
                wikis_indent = indent
            continue
        # A new key at or below the `wikis:` indent ends the block.
        if indent <= wikis_indent and not stripped.startswith("-"):
            break
        m = re.match(r"-?\s*id:\s*(.+)$", stripped)
        if m:
            val = m.group(1).strip().strip('"').strip("'")
            if val:
                ids.append(val)
    return ids


def old_wiki_dirs(base):
    """Per-wiki config dirs still in the pre-migration location
    config/<id>/. The wiki set is the farm declared in
    config/wikis.yaml, NOT a scan of config/* — so non-wiki dirs
    (crowdsec, logstash, backup, …) can never be selected for the
    directory-structure migration.
    """
    config = os.path.join(base, "config")
    ids = wiki_ids_from_yaml(os.path.join(config, "wikis.yaml"))
    return sorted(
        wid for wid in ids
        if os.path.isdir(os.path.join(config, wid))
    )


def compose_service_names(path):
    """Service names under the top-level `services:` key of a Compose file.

    Parsed without PyYAML, like wikis.yaml: the first key indented under
    `services:` sets the indent every service name shares. A missing or
    unreadable file yields [].
    """
    try:
        with open(path) as f:
            lines = f.readlines()
    except OSError:
        return []
    names = []
    in_services = False
    service_indent = None
    for raw in lines:
        line = raw.rstrip("\n")
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        if not in_services:
            if indent == 0 and re.match(r"services:\s*(#.*)?$", stripped):
                in_services = True
            continue
        if indent == 0:
            break
        if service_indent is None:
            service_indent = indent
        if indent == service_indent:
            m = re.match(r"""["']?([A-Za-z0-9_.-]+)["']?:\s*(#.*)?$""", stripped)
            if m:
                names.append(m.group(1))
    return names


def sidecar_names(path):
    """Names of the sidecars in config/sidecars.yaml.

    Parsed without PyYAML: the first list item under `sidecars:` sets the
    indent every sidecar shares, and a sidecar's name is the `name:` on its
    item line or a `name:` key directly under it. A missing or unreadable
    file yields [].
    """
    try:
        with open(path) as f:
            lines = f.readlines()
    except OSError:
        return []
    names = []
    in_sidecars = False
    item_indent = None
    for raw in lines:
        line = raw.rstrip("\n")
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        if not in_sidecars:
            if indent == 0 and re.match(r"sidecars:\s*(#.*)?$", stripped):
                in_sidecars = True
            continue
        if indent == 0 and not stripped.startswith("-"):
            break
        if item_indent is None and stripped.startswith("-"):
            item_indent = indent
        if item_indent is None:
            continue
        key_line = None
        if indent == item_indent and stripped.startswith("-"):
            key_line = stripped[1:].strip()
        elif indent == item_indent + 2:
            key_line = stripped
        if key_line:
            m = re.match(r"""name:\s*["']?([A-Za-z0-9-]+)["']?\s*(#.*)?$""", key_line)
            if m:
                names.append(m.group(1))
    return names


# Statements of the hand-written search settings Canasta's documentation
# had operators add for Elasticsearch, all of which Canasta now writes or
# does itself.
_SEARCH_STATEMENTS = (
    re.compile(r"\$wgCirrusSearchServers\s*=[^;]*", re.S),
    re.compile(r"""\$wgSearchType\s*=\s*["']CirrusSearch["']"""),
    re.compile(r"""wfLoadExtensions?\s*\((?:[\s,\[\]]|["'](?:CirrusSearch|Elastica)["'])*\)"""),
)
_SEARCH_MENTION = re.compile(
    r"""\$wgCirrusSearchServers|\$wgSearchType\s*=\s*["']CirrusSearch["']"""
    r"""|wfLoadExtensions?\s*\([^)]*["'](?:CirrusSearch|Elastica)["']""")
_PHP_COMMENT = re.compile(r"/\*.*?\*/|(?://|#)[^\n]*", re.S)


def search_settings(base):
    """Settings files under config/settings that configure CirrusSearch the
    way Canasta's Elasticsearch documentation did.

    "only" lists the files holding nothing else, which the migration
    removes; "mixed" lists those that hold other settings too, which it
    leaves for the operator. Canasta's own rendered files are skipped.
    """
    found = {"only": [], "mixed": []}
    root = os.path.join(base, "config", "settings")
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for name in sorted(filenames):
            if not name.endswith(".php") or name.startswith("00-canasta-"):
                continue
            path = os.path.join(dirpath, name)
            try:
                with open(path) as f:
                    text = f.read()
            except (OSError, UnicodeDecodeError):
                continue
            code = _PHP_COMMENT.sub("", text)
            if not _SEARCH_MENTION.search(code):
                continue
            rest = re.sub(r"^\s*<\?php|\?>\s*$", "", code.strip())
            for statement in _SEARCH_STATEMENTS:
                rest = statement.sub("", rest)
            only = not rest.replace(";", "").strip()
            found["only" if only else "mixed"].append(path)
    return found


# The gitops placeholders of the Elasticsearch keys, by .env key.
ES_PLACEHOLDERS = {
    "CANASTA_ENABLE_ELASTICSEARCH": "canasta_enable_elasticsearch",
    "CANASTA_ELASTICSEARCH_HEAP": "canasta_elasticsearch_heap",
    "CANASTA_ELASTICSEARCH_IMAGE": "canasta_elasticsearch_image",
}


def gitops_es_vars(base):
    """This gitops host's Elasticsearch values in hosts/<host>/vars.yaml,
    by .env key. Only these keys are read, since the file holds secrets."""
    try:
        with open(os.path.join(base, ".gitops-host")) as f:
            host = f.read().strip()
        with open(os.path.join(base, "hosts", host, "vars.yaml")) as f:
            text = f.read()
    except (OSError, UnicodeDecodeError):
        return {}
    found = {}
    for key, placeholder in ES_PLACEHOLDERS.items():
        m = re.search(r"^%s:[ \t]*(.*?)[ \t]*$" % re.escape(placeholder),
                      text, re.M)
        if m:
            found[key] = m.group(1).strip("'\"")
    return found


def env_has_bare_dollar(path):
    """True if a bare (unquoted) .env value contains a `$` other than the
    `$$` escape, which Compose expands."""
    try:
        with open(path) as f:
            for raw in f:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                v = line.split("=", 1)[1].strip()
                if "$" in v.replace("$$", "") and v[:1] not in ("'", '"'):
                    return True
    except OSError:
        pass
    return False


def restic_value_has_comment(path):
    """True if RESTIC_PASSWORD or RESTIC_REPOSITORY holds ` #`, or a `#`
    after a quoted value. False positives are fine (the migration
    re-checks)."""
    try:
        with open(path) as f:
            return any(re.match(r"\s*RESTIC_(PASSWORD|REPOSITORY)\s*=.*[\s'\"]#", line)
                       for line in f)
    except OSError:
        return False


def env_readable_beyond_owner(path):
    """True if .env carries any group or other permission bit.

    It holds MYSQL_PASSWORD, RESTIC_PASSWORD, MW_SECRET_KEY and the
    CrowdSec bouncer API key, so anything past the owner is too much.
    """
    try:
        return bool(os.stat(path).st_mode & 0o077)
    except OSError:
        return False


def main():
    if len(sys.argv) != 2:
        print(json.dumps(
            {"error": "usage: probe_migration_state.py <instance_path>"}
        ))
        sys.exit(1)
    base = sys.argv[1]

    env_path = os.path.join(base, ".env")
    vector_php = os.path.join(base, "config", "settings", "global", "Vector.php")
    footer_icon_php = os.path.join(base, "config", "settings", "global",
                                   "CanastaFooterIcon.php")
    composer_local = os.path.join(base, "config", "composer.local.json")
    mycnf = os.path.join(base, "my.cnf")
    gitops_host = os.path.join(base, ".gitops-host")
    legacy_git = os.path.join(base, ".git")
    hosts_yaml = os.path.join(base, "hosts", "hosts.yaml")
    backup_schedule = os.path.join(base, "config", "backup-schedule.yml")

    env_values, env_present = parse_env(env_path)

    state = {
        "env": env_values,
        "env_present": env_present,
        "files": {
            "vector_php": os.path.isfile(vector_php),
            "vector_php_has_default_skin": file_contains(vector_php, "wgDefaultSkin"),
            "footer_icon_in_poweredby": file_contains(
                footer_icon_php, "$wgFooterIcons['poweredby']['canasta']"),
            "composer_local": os.path.isfile(composer_local),
            "composer_local_empty_include": composer_local_empty_include(composer_local),
            "mycnf": os.path.isfile(mycnf),
            "mycnf_has_skip_binary_as_hex": file_contains(mycnf, "skip-binary-as-hex"),
            "gitops_host": os.path.isfile(gitops_host),
            "legacy_git": os.path.isdir(legacy_git),
            "legacy_gitignore": any(
                os.path.isfile(os.path.join(base, d, ".gitignore"))
                for d in ("extensions", "skins", "config")
            ),
            "hosts_yaml": os.path.isfile(hosts_yaml),
            "env_readable_beyond_owner": env_readable_beyond_owner(env_path),
            "env_has_bare_dollar": env_has_bare_dollar(env_path),
            "restic_value_has_comment": restic_value_has_comment(env_path),
            "backup_schedule_has_purge_older_than": file_contains(
                backup_schedule, "purge_older_than"),
        },
        "old_wiki_dirs": old_wiki_dirs(base),
        "stray_php": list_files_matching(
            os.path.join(base, "config", "settings"), ".php",
        ),
        "host_dirs": list_subdirs(
            os.path.join(base, "hosts"), exclude=("_shared",),
        ),
        "override_services": compose_service_names(
            os.path.join(base, "docker-compose.override.yml"),
        ),
        "sidecar_names": sidecar_names(
            os.path.join(base, "config", "sidecars.yaml"),
        ),
        "search_settings": search_settings(base),
        "gitops_es_vars": gitops_es_vars(base),
    }

    print(json.dumps(state))


if __name__ == "__main__":
    main()
