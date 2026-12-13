"""Direct command implementations that bypass Ansible.

Commands registered here run as pure Python, avoiding the ~3-5s
overhead of ansible-playbook startup for simple operations.
"""

import http.client
import json
import os
import re
import shlex
import ssl
import subprocess
import sys
import time
import urllib.parse
import urllib.request

import canasta_atomic_write
import canasta_caddyfile
import canasta_config
import canasta_edge_render
import canasta_env_keys
import canasta_env_quote
import canasta_web_cause
import yaml


DIRECT_COMMANDS = {}


def register(command_name):
    """Decorator to register a direct command handler."""
    def decorator(func):
        DIRECT_COMMANDS[command_name] = func
        return func
    return decorator


FALLBACK = object()


def _load_vars(name):
    """The parsed vars/<name>.yml, which the Ansible play also loads."""
    path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "vars", name)
    with open(path) as f:
        return yaml.safe_load(f)


class AnsibleHandoff:
    """Returned by a handler that has done its own part and wants the run
    finished by another command's playbook, with the same arguments."""

    def __init__(self, command):
        self.command = command


def is_direct_command(command_name):
    return command_name in DIRECT_COMMANDS


def run_direct_command(command_name, args):
    handler = DIRECT_COMMANDS[command_name]
    return handler(args)


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

def _get_config_dir():
    from canasta import get_config_dir
    return get_config_dir()


def _get_script_dir():
    from canasta import SCRIPT_DIR
    return SCRIPT_DIR


def _install_repair_commands(install_dir, group_shared, user="$(id -un)"):
    """Commands that make every file in a native install writable again
    and finish its checkout. A group-shared install (the system install,
    group 'canasta') is repaired by group; a per-user install by owner."""
    d = shlex.quote(install_dir)
    if group_shared:
        cmds = [
            "sudo chgrp -R canasta %s" % d,
            "sudo chmod -R g+w %s" % d,
            "sudo find %s -path %s -prune -o -type d -exec chmod g+s {} +"
            % (d, shlex.quote(os.path.join(install_dir, ".venv"))),
        ]
    else:
        cmds = ["sudo chown -R %s %s" % (user, d)]
    return cmds + ["git -C %s checkout -- ." % d]


def _is_k8s(inst):
    """Return True when the registry entry `inst` runs on Kubernetes."""
    return canasta_config.is_k8s_orchestrator(inst.get("orchestrator"))


def _resolve_instance(args):
    """Resolve instance from --id flag or cwd. Returns (id, inst_dict) or exits.

    Side effect: when the resolved instance has a `dockerHost` in the
    registry (set by `canasta create --docker-host=…` or by the
    runtime auto-detect at create time), exports it as DOCKER_HOST
    in the process environment so any subsequent local `docker` /
    `docker compose` subprocess inherits it. Remote SSH-wrapped docker
    calls pick up the same value via _ssh_run's prefix logic.
    """
    from canasta import resolve_instance
    instance_id = getattr(args, "id", None)
    inst = resolve_instance(instance_id)
    docker_host = inst.get("dockerHost")
    if docker_host:
        os.environ["DOCKER_HOST"] = docker_host
    return inst["id"], inst


def _resolve_instance_by_cwd(args):
    """Resolve (id, inst) from --id, else by walking UP from the working
    directory to a registered instance path.

    Honors CANASTA_HOST_PWD (the dockerized CLI passes the host's working
    directory there) before os.getcwd(), and walks up parent directories so
    the instance is detected from any subdirectory — not just its top level.
    Returns (None, None) on no match so callers can emit their own error
    message, unlike canasta.resolve_instance() which exits. Shared by
    `status`, `doctor`, and `version` so they detect instances identically.

    Side effect: like _resolve_instance, exports the resolved instance's
    registry dockerHost as DOCKER_HOST so subsequent local docker /
    docker compose subprocesses and SSH-wrapped remote calls target the
    right (e.g. rootless) socket.
    """
    def _resolved(iid, inst):
        if inst:
            docker_host = inst.get("dockerHost")
            if docker_host:
                os.environ["DOCKER_HOST"] = docker_host
        return (iid, inst)

    inst_id = getattr(args, "id", None)
    conf_path = os.path.join(_get_config_dir(), "conf.json")
    instances = _read_registry(conf_path)
    if inst_id:
        return _resolved(inst_id, instances.get(inst_id))
    search = os.path.abspath(os.environ.get("CANASTA_HOST_PWD") or os.getcwd())
    while True:
        for iid, inst in instances.items():
            if os.path.abspath(inst.get("path", "")) == search:
                return _resolved(iid, inst)
        parent = os.path.dirname(search)
        if parent == search:
            break
        search = parent
    return (None, None)


def _read_instance_file(path, host, relpath):
    """Read a file in the instance directory. Returns '' if missing or
    unreadable."""
    file_path = os.path.join(path, relpath)
    if _is_localhost(host):
        try:
            with open(file_path) as f:
                return f.read()
        except OSError:
            return ""
    rc, content = _ssh_run(host, "cat %s 2>/dev/null" % _shell_quote(file_path))
    return content if rc == 0 else ""


def _read_env_content(path, host):
    """Read raw .env file content. Returns '' if missing or unreadable."""
    return _read_instance_file(path, host, ".env")


def _read_secret_key_names(path, host):
    """Names of the keys set with `config set --secret` on Compose."""
    return set(_read_instance_file(
        path, host, os.path.join("config", "secret-keys")).split())


def _instance_has_sidecars(inst):
    """True if the instance declares app sidecars in config/sidecars.yaml.

    The Ansible start/stop path renders the sidecar override layer and
    includes it in the compose -f list; this fast direct path does not, so
    the lifecycle commands fall back to Ansible when sidecars exist."""
    path = inst.get("path", "")
    host = inst.get("host") or "localhost"
    sidecars_path = os.path.join(path, "config", "sidecars.yaml")
    if _is_localhost(host):
        try:
            with open(sidecars_path) as f:
                content = f.read()
        except OSError:
            return False
    else:
        rc, content = _ssh_run(
            host, "cat %s 2>/dev/null" % _shell_quote(sidecars_path))
        if rc != 0:
            return False
    if not (content or "").strip():
        return False
    try:
        data = yaml.safe_load(content) or {}
    except yaml.YAMLError:
        return False
    return bool(data.get("sidecars"))


def _lint_env_content(content):
    """True if .env uses CRLF line endings, which reach `docker --env-file`
    literally. Mirrors canasta_env.lint_env_file() in the Ansible module."""
    return "\r" in content


def _parse_env_entries(content):
    """Parse .env content into ordered (key, value, is_comment) tuples.

    Values are unquoted the way Compose reads them. Mirrors
    canasta_env.parse_env_file() in the Ansible module.
    """
    entries = []
    for line in content.split("\n"):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            entries.append((None, line, True))
            continue
        parts = stripped.split("=", 1)
        if len(parts) == 2:
            key = parts[0].strip()
            entries.append(
                (key, canasta_env_quote.unquote_value(parts[1]), False))
        else:
            entries.append((None, line, True))
    return entries


def _env_key_of(line):
    """Key defined by a raw .env line, or None for comments, blanks, and
    malformed lines. Tolerates a trailing CR. Mirrors canasta_env._key_of()."""
    stripped = line.rstrip("\r").strip()
    if not stripped or stripped.startswith("#"):
        return None
    parts = stripped.split("=", 1)
    if len(parts) != 2:
        return None
    return parts[0].strip()


def _set_env_lines(lines, key, value):
    """Rewrite the first line defining `key` as 'key=value', the value
    quoted only if Compose would otherwise change it, dropping later
    duplicates and appending if absent. Untouched lines are kept verbatim so
    their quoting (and any inline '#') survives. Mirrors
    canasta_env.set_line(), including its ValueErrors."""
    if "\n" in value or "\r" in value:
        raise ValueError(
            "The value of %s contains a line break; .env values must be "
            "a single line." % key)
    try:
        value = canasta_env_quote.quote_value(value)
    except ValueError as e:
        raise ValueError("The value of %s cannot be stored in .env: %s."
                         % (key, e))
    found = False
    new_lines = []
    for line in lines:
        if _env_key_of(line) == key:
            if not found:
                new_lines.append("%s=%s" % (key, value))
                found = True
            # Drop duplicate definitions of the same key.
        else:
            new_lines.append(line)
    if not found:
        # A trailing "" is the file's final newline; the new line goes
        # before it.
        at = len(new_lines)
        if at and new_lines[-1] == "":
            at -= 1
        new_lines.insert(at, "%s=%s" % (key, value))
    return new_lines


def _write_env_content(path, host, content):
    """Write content to .env, ending it with a newline. Returns True on
    success. A failed write leaves the previous .env as it was.

    Remote writes pipe the content over SSH on stdin, which avoids
    escaping the entire file content into a command line.
    """
    if content and not content.endswith("\n"):
        content += "\n"
    env_path = os.path.join(path, ".env")
    if _is_localhost(host):
        try:
            canasta_atomic_write.replace_file(env_path, content)
            return True
        except OSError as e:
            print("Error writing %s: %s" % (env_path, e), file=sys.stderr)
            return False

    # Map short host names to their real SSH target, like the read path.
    target = _resolve_ssh_target(host)
    ssh_cmd = (
        ["ssh"] + _ssh_args()
        + [target, "sh -c %s sh %s" % (
            _shell_quote(canasta_atomic_write.REMOTE_REPLACE_SCRIPT),
            _shell_quote(env_path))]
    )
    try:
        result = subprocess.run(
            ssh_cmd, input=content, text=True,
            capture_output=True, timeout=30,
        )
    except (subprocess.TimeoutExpired, OSError) as e:
        print("Error writing remote %s: %s" % (env_path, e), file=sys.stderr)
        return False
    if result.returncode != 0:
        print(
            "Error writing remote %s: %s"
            % (env_path, (result.stderr or "").strip()),
            file=sys.stderr,
        )
        return False
    return True


def _read_env_file(path, host):
    """Read and parse a .env file, returning a dict of key=value pairs,
    with renamed keys also under their new names."""
    content = _read_env_content(path, host)
    return canasta_env_keys.modernize_values(
        {k: v for k, v, c in _parse_env_entries(content) if not c and k})


def _compose_file_args(path, host, devmode=False, include_sidecars=False):
    """Build docker compose -f flags based on available files.

    include_sidecars layers docker-compose.sidecars.yml (when present)
    between the base file and the override — the same order the Ansible
    path uses, so a service-name clash lets the operator's override win.
    Callers must pass it only when config/sidecars.yaml declares
    sidecars: the rendered file can linger after `sidecar remove`, and
    layering it into `up -d` would recreate the removed sidecar.

    docker-compose.web-env.yml is layered whenever present: every change
    to its key list re-renders or removes it, and so is
    docker-compose.edge.yml, which the edge sync writes or removes.
    """
    def _exists(name):
        full = os.path.join(path, name)
        if _is_localhost(host):
            return os.path.isfile(full)
        rc, _ = _ssh_run(host, "test -f %s" % _shell_quote(full))
        return rc == 0

    files = ["docker-compose.yml"]
    if include_sidecars and _exists("docker-compose.sidecars.yml"):
        files.append("docker-compose.sidecars.yml")
    if _exists("docker-compose.web-env.yml"):
        files.append("docker-compose.web-env.yml")
    if _exists("docker-compose.edge.yml"):
        files.append("docker-compose.edge.yml")
    if _exists("docker-compose.override.yml"):
        files.append("docker-compose.override.yml")
    if devmode:
        files.append("docker-compose.dev.yml")
    result = []
    for f in files:
        result.extend(["-f", f])
    return result


def _run_compose(inst_id, inst, action_args, include_sidecars=False,
                 quiet=False):
    """Run a compose command for an instance. Returns exit code.

    Output streams to the terminal and there is NO timeout: the actions
    routed here (`up -d` with image pulls, `down`, `build` from rebuild)
    legitimately run for minutes. (A prior 120s local / 30s remote cap
    falsely reported failure on slow pulls/builds while the work kept
    running.) On a remote host these actions are idempotent, so a
    connection-level reset (ssh exit 255) is retried.

    With ``quiet``, output is captured instead and printed to stderr only
    when the command fails.
    """
    host = inst.get("host") or "localhost"
    path = inst.get("path", "")
    devmode = inst.get("devMode", False)
    file_args = _compose_file_args(path, host, devmode, include_sidecars)
    compose_cmd = _resolve_compose_cmd(inst)
    profile_args = _compose_profile_args(inst)

    def _call(argv, cwd=None):
        if not quiet:
            return subprocess.call(argv, cwd=cwd)
        result = subprocess.run(
            argv, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True,
        )
        if result.returncode != 0 and result.stdout:
            print(result.stdout.rstrip(), file=sys.stderr)
        return result.returncode

    if _is_localhost(host):
        cmd = compose_cmd + file_args + profile_args + action_args
        try:
            return _call(cmd, cwd=path)
        except OSError as e:
            print("Error: %s" % e, file=sys.stderr)
            return 1

    file_str = " ".join(file_args)
    profile_str = " ".join(profile_args)
    action_str = " ".join(action_args)
    compose_str = " ".join(compose_cmd)
    remote_cmd = "cd %s && %s %s %s %s" % (
        _shell_quote(path), compose_str, file_str, profile_str, action_str,
    )
    remote_cmd = _with_docker_host(remote_cmd, inst.get("dockerHost"))
    target = _resolve_ssh_target(host)
    argv = ["ssh"] + _ssh_args() + [target, remote_cmd]

    def _attempt():
        try:
            return _call(argv)
        except OSError as e:
            print("Error: %s" % e, file=sys.stderr)
            return 1

    return _retry_on_ssh_reset(_attempt)


def _missing_db_password(inst, env=None):
    """True when .env has no usable MYSQL_PASSWORD.

    Healing needs to know whether a database volume already exists before
    deciding whether generating a replacement is safe. That check lives
    in the Ansible path (orchestrator/tasks/heal_mysql_password.yml)
    rather than being duplicated here, so this only has to detect the
    condition.

    Pass ``env`` when the caller has already read .env, to avoid a second
    read; omit it to read here.
    """
    if env is None:
        env = _read_env_file(
            inst.get("path", ""), inst.get("host") or "localhost")
    if not env:
        # Unreadable or absent .env is a different problem, and treating
        # it as this one would swallow the compose failure the caller is
        # about to report. A real instance's .env has many keys.
        return False
    return not (env.get("MYSQL_PASSWORD") or "").strip()


_BUNDLED_DB_DEFAULTS = tuple(
    (d["key"], d["value"])
    for d in _load_vars("mysql_defaults.yml")["canasta_bundled_db_defaults"]
)


def _wiki_db_account_updates(env):
    """The WIKI_DB_USER / WIKI_DB_PASSWORD settings .env needs.

    MediaWiki's account defaults to the administrator account (MYSQL_USER,
    root on the bundled database). While it is that account, its password
    is MYSQL_PASSWORD, copied every time so a rotated root password or a
    restored .env never leaves MediaWiki a stale copy.
    CANASTA_DB_ROOT_ACCOUNT=true keeps (or puts) MediaWiki on the
    administrator account.
    """
    admin = (env.get("MYSQL_USER") or "").strip() or "root"
    wiki_user = (env.get("WIKI_DB_USER") or "").strip()
    keep_admin = (env.get("CANASTA_DB_ROOT_ACCOUNT") or "").strip().lower() == "true"
    updates = []
    if not wiki_user or (keep_admin and wiki_user != admin):
        wiki_user = admin
        updates.append(("WIKI_DB_USER", admin))
    admin_password = env.get("MYSQL_PASSWORD") or ""
    if (wiki_user == admin and admin_password
            and env.get("WIKI_DB_PASSWORD") != admin_password):
        updates.append(("WIKI_DB_PASSWORD", admin_password))
    return updates


def _uses_wiki_db_account(env):
    """True when MediaWiki has its own database account, not the
    administrator's (root, or MYSQL_USER on an external database)."""
    if not env:
        return False
    admin = (env.get("MYSQL_USER") or "").strip() or "root"
    return (env.get("WIKI_DB_USER") or "").strip() not in ("", "root", admin)


# The .env keys that decide whether MediaWiki still waits to move off the
# database administrator account.
_DB_ACCOUNT_KEYS = ("USE_EXTERNAL_DB", "MYSQL_USER", "WIKI_DB_USER",
                    "CANASTA_DB_ROOT_ACCOUNT")


def _db_account_env_grep(qpath):
    """Shell command printing the _DB_ACCOUNT_KEYS lines of the .env of the
    instance at qpath (already quoted), and none of its secrets."""
    return "grep -E '^[[:space:]]*(%s)[[:space:]]*=' %s/.env 2>/dev/null" % (
        "|".join(_DB_ACCOUNT_KEYS), qpath)


def _parse_db_account_env(text):
    return {k: v for k, v, c in _parse_env_entries(text or "")
            if not c and k in _DB_ACCOUNT_KEYS}


def _wiki_db_move_pending(env, k8s):
    """True when `canasta upgrade` would still move MediaWiki off the
    database administrator account. Mirrors
    roles/upgrade/tasks/check_wiki_db_account.yml."""
    if not env:
        return False
    external = (env.get("USE_EXTERNAL_DB") or "").strip().lower() == "true"
    if external and k8s:
        return False
    if (env.get("CANASTA_DB_ROOT_ACCOUNT") or "").strip().lower() == "true":
        return False
    admin = ((env.get("MYSQL_USER") or "").strip() or "root") if external else "root"
    return ((env.get("WIKI_DB_USER") or "").strip() or admin) == admin


def _backfill_db_defaults(inst):
    """Add the bundled-DB MYSQL_* defaults missing from .env, and the
    WIKI_DB_ account keys every instance needs.

    podman-compose passes ${MYSQL_HOST:-db} through literally instead of
    expanding it, so an instance whose .env predates create pinning these
    keys hangs waiting for a host named "${MYSQL_HOST:-db}". Only absent or
    empty MYSQL_* keys are set, and an external-DB instance keeps its own.
    """
    host = inst.get("host") or "localhost"
    path = inst.get("path", "")
    content = _read_env_content(path, host)
    if not content:
        return
    env = {k: v for k, v, c in _parse_env_entries(content) if not c and k}
    missing = []
    if (env.get("USE_EXTERNAL_DB") or "").strip().lower() != "true":
        missing = [(k, v) for k, v in _BUNDLED_DB_DEFAULTS
                   if not (env.get(k) or "").strip()]
    missing += _wiki_db_account_updates(env)
    if not missing:
        return
    lines = content.rstrip("\n").split("\n")
    for key, value in missing:
        lines = _set_env_lines(lines, key, value)
    _write_env_content(path, host, "\n".join(lines) + "\n")


_COMPOSE_PROFILES_VARS = _load_vars("compose_profiles.yml")

# (profile_name, flag_name, default_when_flag_unset)
_MANAGED_PROFILES = [
    (p["profile"], p["flag"], p["default"])
    for p in _COMPOSE_PROFILES_VARS["canasta_managed_profiles"]
]

# Service names declared under each managed profile, used to tear down
# containers left running when a feature flag is turned off.
_MANAGED_PROFILE_SERVICES = {
    profile: list(services) for profile, services
    in _COMPOSE_PROFILES_VARS["canasta_managed_profile_services"].items()
}

_CADDY_PLUGIN_IMAGE = _load_vars("images.yml")["canasta_caddy_plugin_image"]

# Trusted-proxy modes that need the cdn_ranges plugin (and so the plugin
# image). An explicit CIDR list uses Caddy's built-in 'static' source and
# runs on stock Caddy. Mirrors rewrite_caddy.yml / sync_compose_profiles.yml.
_CADDY_PLUGIN_TRUSTED_PROXY_MODES = ("cloudflare", "imperva")

# Profile names sync derives from the env (feature flags + DB mode). internal-db
# is included (it is derived too) but is intentionally absent from
# _MANAGED_PROFILE_SERVICES, so the teardown never removes the db container.
_MANAGED_PROFILE_NAMES = (
    {p for p, _flag, _default in _MANAGED_PROFILES} | {"internal-db"}
)


def _reconcile_compose_profiles(env, current):
    """The COMPOSE_PROFILES that sync derives for `env`: unmanaged profiles in
    `current` preserved, managed feature profiles whose CANASTA_ENABLE_* flag is
    true, and internal-db unless an external DB is configured. Shared by
    _sync_compose_profiles and the doctor consistency check so the checker can
    never disagree with the syncer."""
    desired = [p for p in current if p not in _MANAGED_PROFILE_NAMES]
    for profile, flag, default in _MANAGED_PROFILES:
        # `or default` rather than dict.get's default: a key present with
        # an empty value is this host storing no opinion, not "off".
        # CANASTA_ENABLE_VARNISH= otherwise read as false and dropped
        # varnish from COMPOSE_PROFILES while its container kept running.
        if (env.get(flag) or default).strip().lower() == "true":
            desired.append(profile)
    if (env.get("USE_EXTERNAL_DB") or "false").strip().lower() != "true":
        desired.append("internal-db")
    return desired


def _caddy_publish(env):
    """The addresses the caddy service publishes: random loopback ports,
    since the HAProxy edge owns the instance's ports. Mirror
    sync_compose_profiles.yml."""
    return {"CANASTA_CADDY_HTTP_PUBLISH": "127.0.0.1:",
            "CANASTA_CADDY_HTTPS_PUBLISH": "127.0.0.1:"}


def _sync_compose_profiles(inst):
    """Align COMPOSE_PROFILES (and the CrowdSec Caddy image) in .env with
    the CANASTA_ENABLE_* feature flags.

    Called before 'docker compose up' so hand-edited .env files, gitops
    pulls, or any other drift between the managed flags and
    COMPOSE_PROFILES gets reconciled before compose is invoked. Mirrors
    roles/orchestrator/tasks/sync_compose_profiles.yml — canasta config
    set has its own copy that fires on the relevant keys.

    Returns the parsed .env (empty when there is none) so a caller that
    needs another key from it does not pay for a second read — on a
    remote instance that is a second SSH round trip.
    """
    host = inst.get("host") or "localhost"
    path = inst.get("path", "")
    content = _read_env_content(path, host)
    if not content:
        return {}  # No .env to sync

    entries = _parse_env_entries(content)
    env = canasta_env_keys.modernize_values(
        {k: v for k, v, c in entries if not c and k})
    managed_names = _MANAGED_PROFILE_NAMES  # for the teardown below

    current_raw = env.get("COMPOSE_PROFILES", "")
    current = [p.strip() for p in current_raw.split(",") if p.strip()]
    desired = _reconcile_compose_profiles(env, current)

    profiles_changed = sorted(desired) != sorted(current)

    # Point the caddy service at the plugin image when a plugin feature is
    # on — CrowdSec, or a provider trusted-proxy mode (cloudflare/imperva).
    # CANASTA_CADDY_IMAGE is managed only when empty or already the managed
    # value; a custom override the operator set is left alone.
    crowdsec_on = (
        (env.get("CANASTA_ENABLE_CROWDSEC") or "false").strip().lower() == "true"
    )
    tp_mode = env.get("TRUSTED_PROXIES", "").strip().lower()
    plugin_needed = crowdsec_on or tp_mode in _CADDY_PLUGIN_TRUSTED_PROXY_MODES
    current_caddy_image = env.get("CANASTA_CADDY_IMAGE", "")
    desired_caddy_image = _CADDY_PLUGIN_IMAGE if plugin_needed else ""
    # Managed when empty or ANY tag of the managed repo, so an instance on an
    # older managed tag is recognized as managed and bumped rather than
    # stranded. Mirror sync_compose_profiles.yml.
    _managed_caddy_prefix = _CADDY_PLUGIN_IMAGE.rsplit(":", 1)[0] + ":"
    image_managed = current_caddy_image == "" or current_caddy_image.startswith(
        _managed_caddy_prefix
    )
    image_changed = image_managed and current_caddy_image != desired_caddy_image

    publish_changes = {
        key: value for key, value in _caddy_publish(env).items()
        if env.get(key, "") != value
    }

    if not profiles_changed and not image_changed and not publish_changes:
        return env  # No change needed

    # Rewrite only the keys that changed, keeping every other line verbatim so
    # quoting (and any inline '#' inside quotes) on unrelated keys survives.
    new_lines = content.split("\n")
    if profiles_changed:
        new_lines = _set_env_lines(
            new_lines, "COMPOSE_PROFILES", ",".join(desired),
        )
    if image_changed:
        new_lines = _set_env_lines(
            new_lines, "CANASTA_CADDY_IMAGE", desired_caddy_image,
        )
    for key, value in publish_changes.items():
        new_lines = _set_env_lines(new_lines, key, value)
    _write_env_content(path, host, "\n".join(new_lines))

    # A feature flag flipped off drops its profile from COMPOSE_PROFILES, but
    # docker compose up/down only act on active profiles — a container still
    # running under the now-inactive profile is an untouched orphan. Stop and
    # remove those containers so disabling a feature tears it down. Mirrors
    # the teardown in sync_compose_profiles.yml.
    if profiles_changed:
        removed = [
            p for p in current if p in managed_names and p not in desired
        ]
        # internal-db is in managed_names but not in _MANAGED_PROFILE_SERVICES:
        # switching to an external DB drops it from the profile set, but the
        # database container is intentionally never torn down here.
        stale_services = [
            svc for p in removed if p in _MANAGED_PROFILE_SERVICES
            for svc in _MANAGED_PROFILE_SERVICES[p]
        ]
        if stale_services:
            profile_flags = []
            for p in removed:
                profile_flags += ["--profile", p]
            if _is_podman_compose(inst):
                _remove_podman_service_containers(inst, stale_services)
            else:
                _run_compose(
                    inst.get("id"), inst,
                    profile_flags + ["rm", "-sf"] + stale_services,
                )

    return env


_CROWDSEC_BIND_FILES = ("acquis.yaml", "whitelists.yaml")


def _crowdsec_setup_pending(inst, env):
    """True when CrowdSec is enabled and the Ansible start still has
    CrowdSec setup to do: no bouncer key is stored, or a file the crowdsec
    container bind-mounts is not a regular file yet (Docker would create a
    directory in its place). Mirrors the conditions under which
    ensure_crowdsec_config.yml and crowdsec_autoenroll.yml change anything.
    """
    if not env:
        return False
    if (env.get("CANASTA_ENABLE_CROWDSEC") or "false").strip().lower() != "true":
        return False
    if not (env.get("CROWDSEC_BOUNCER_API_KEY") or "").strip():
        return True
    path = inst.get("path", "")
    host = inst.get("host") or "localhost"
    files = [os.path.join(path, "config", "crowdsec", f)
             for f in _CROWDSEC_BIND_FILES]
    if _is_localhost(host):
        return not all(os.path.isfile(f) for f in files)
    rc, _ = _ssh_run(
        host, " && ".join("test -f %s" % _shell_quote(f) for f in files))
    return rc != 0


def _remove_podman_service_containers(inst, services):
    """Stop and remove the instance's containers for `services`.

    podman-compose has no `rm`, so the containers are found by their
    compose labels. Podman ANDs repeated label filters, hence one query
    per service.
    """
    runtime = _resolve_inspect_cmd(inst)
    project = _compose_project(inst.get("path", ""))
    ids = []
    for svc in services:
        rc, out = _runtime_capture(inst, [
            runtime, "ps", "-aq",
            "--filter", "label=com.docker.compose.project=%s" % project,
            "--filter", "label=com.docker.compose.service=%s" % svc,
        ])
        if rc == 0:
            ids += [i for i in out.split() if i not in ids]
    if ids:
        _runtime_capture(inst, [runtime, "rm", "-f"] + ids, timeout=120)


def _dump_compose_failure(inst, include_sidecars=False):
    """Print compose ps + logs to stderr after a failed 'up'.

    Matches the diagnostic block in roles/orchestrator/tasks/start.yml:
    the caller usually rolls back (compose down) on failure, which wipes
    the containers — so capturing ps/logs here, right after the failed
    'up' and before the rollback, is the only reliable way to see why a
    container was unhealthy.
    """
    host = inst.get("host") or "localhost"
    path = inst.get("path", "")
    devmode = inst.get("devMode", False)
    file_args = _compose_file_args(path, host, devmode, include_sidecars)
    compose_cmd = _resolve_compose_cmd(inst)
    compose_label = " ".join(compose_cmd)

    steps = [
        (["ps", "-a"], "%s ps -a" % compose_label),
        (["logs", "--tail=200", "--no-color"], "%s logs (last 200)" % compose_label),
    ]
    for action, label in steps:
        if _is_localhost(host):
            try:
                result = subprocess.run(
                    compose_cmd + file_args + action,
                    cwd=path, capture_output=True, text=True, timeout=30,
                )
                output = result.stdout or result.stderr
            except (subprocess.TimeoutExpired, OSError) as e:
                output = "(failed to capture: %s)" % e
        else:
            action_str = " ".join(action)
            file_str = " ".join(file_args)
            compose_str = " ".join(compose_cmd)
            _rc, output = _ssh_run(
                host,
                "cd %s && %s %s %s" % (
                    _shell_quote(path), compose_str, file_str, action_str,
                ),
            )
        print("--- %s ---" % label, file=sys.stderr)
        print(output.strip() if output else "(empty)", file=sys.stderr)

    _dump_db_error_log(inst)


def _web_logs(inst, tail):
    """web's own logs, or a note saying why they could not be captured."""
    host = inst.get("host") or "localhost"
    path = inst.get("path", "")
    compose_cmd = _resolve_compose_cmd(inst)
    file_args = _compose_file_args(path, host, inst.get("devMode", False))
    action = ["logs", "--tail=%d" % tail, "--no-color", "web"]
    if _is_localhost(host):
        try:
            result = subprocess.run(
                compose_cmd + file_args + action,
                cwd=path, capture_output=True, text=True, timeout=30,
            )
            return result.stdout or result.stderr
        except (subprocess.TimeoutExpired, OSError) as e:
            return "(failed to capture: %s)" % e
    _rc, output = _ssh_run(host, "cd %s && %s %s %s" % (
        _shell_quote(path), " ".join(compose_cmd),
        " ".join(file_args), " ".join(action),
    ))
    return output


def _dump_web_logs(inst, tail=60, output=None):
    """Print the last `tail` lines of web's own logs, fetching them unless
    `output` already holds them. Composer failing is the other common cause."""
    if output is None:
        if not inst.get("path", ""):
            return
        output = _web_logs(inst, tail)
    lines = (output or "").strip().splitlines()[-tail:]
    print("--- web logs (last %d) ---" % tail, file=sys.stderr)
    print("\n".join(lines) if lines else "(empty)", file=sys.stderr)


def _dump_db_error_log(inst):
    """Print the tail of MariaDB's error log after a failed start.

    Mirrors roles/orchestrator/tasks/_capture_db_error_log.yml. The db service
    tees its log to stdout, but a container restarting every couple of seconds
    may hold nothing useful there by the time this runs, and an instance
    started before that change has none there at all. The volume-backed copy
    outlives both.
    """
    path = inst.get("path", "")
    if not path:
        return
    runtime = _resolve_inspect_cmd(inst)
    volume = "%s_mysql-logs" % _compose_project(path)

    # `run -v` auto-creates a missing named volume, so an external-database
    # instance would collect a stray empty one on every failed start.
    rc, _out = _runtime_capture(inst, [runtime, "volume", "inspect", volume])
    if rc != 0:
        return

    rc, output = _runtime_capture(inst, [
        runtime, "run", "--rm", "-v", "%s:/l:ro" % volume,
        "docker.io/library/mariadb:11.4", "tail", "-n", "100", "/l/error.log",
    ], timeout=60)
    if rc != 0 or not (output or "").strip():
        return
    print("--- database error log (last 100) ---", file=sys.stderr)
    print(output.strip(), file=sys.stderr)


# Readiness gate after `up -d`. Mirrors roles/orchestrator/tasks/start.yml:
# 60 x 10s = 10 min, comfortably above the canasta-base healthcheck's 5 min
# --start-period plus a slow first-time composer install. The Podman fallback
# probe's 30 x 10s matches the --start-period alone.
_WEB_HEALTH_RETRIES = 60
_WEB_HEALTH_DELAY = 10
_WEB_PROBE_RETRIES = 30
_WEB_PROBE_DELAY = 10
# How much of web's log to search for a startup error, and how much of it to
# show once one is found.
_WEB_CAUSE_SCAN_LINES = 200
_WEB_CAUSE_DUMP_LINES = 20


def _runtime_capture(inst, argv, timeout=30):
    """Run a native runtime (docker/podman) command for an instance, on the
    controller or over ssh. Returns (rc, stdout)."""
    host = inst.get("host") or "localhost"
    docker_host = inst.get("dockerHost")
    if _is_localhost(host):
        try:
            result = subprocess.run(
                argv, capture_output=True, text=True, timeout=timeout,
                env=_docker_env(docker_host),
            )
            return result.returncode, result.stdout
        except (subprocess.TimeoutExpired, OSError):
            return 1, ""
    cmd = " ".join(_shell_quote(a) for a in argv)
    return _ssh_run(host, cmd, docker_host=docker_host, timeout=timeout)


def _compose_containers_up(inst):
    """True unless the runtime reports no running, restarting or paused
    container in the instance's compose project. An unreadable answer
    counts as up."""
    runtime = _resolve_inspect_cmd(inst)
    rc, out = _runtime_capture(inst, [
        runtime, "ps",
        "--filter", "label=com.docker.compose.project=%s"
                    % _compose_project(inst.get("path", "")),
        "--format", "{{.ID}}",
    ])
    return rc != 0 or out.strip() != ""


def _web_container_id(inst):
    """The web container's id, or "" when the stack is not up.

    `ps` without -a lists running, restarting and paused containers. A
    daemon-level call, so
    the project label — not cwd — is what keeps it from matching another
    instance's web container.
    """
    runtime = _resolve_inspect_cmd(inst)
    rc, out = _runtime_capture(inst, [
        runtime, "ps",
        "--filter", "label=com.docker.compose.project=%s"
                    % _compose_project(inst.get("path", "")),
        "--filter", "label=com.docker.compose.service=web",
        "--format", "{{.ID}}",
    ])
    if rc != 0:
        return ""
    return out.strip().split("\n")[0].strip()


def _web_health_status(inst, cid):
    """The web container's health status, or "" when it reports none.

    Runtimes disagree on what "no health data" looks like: Podman 4.9.3
    reports a non-nil .State.Health whose Status is empty, older Podman omits
    .State.Health entirely, and Docker reports a real status. So the probe
    renders the status itself rather than testing the struct for presence —
    an empty render means "nothing to wait on" on every runtime.
    """
    rc, out = _runtime_capture(inst, [
        _resolve_inspect_cmd(inst), "inspect", "-f",
        "{{if .State.Health}}{{.State.Health.Status}}{{end}}", cid,
    ])
    return out.strip() if rc == 0 else ""


def _compose_web_startup_cause(inst_id, inst):
    """(web_startup_cause result, web log text) for a Compose instance."""
    path = inst.get("path", "")
    logs, composer = None, []
    if path:
        logs = _web_logs(inst, _WEB_CAUSE_SCAN_LINES)
        composer = _read_instance_file(
            path, inst.get("host") or "localhost",
            COMPOSER_FAILED_RELPATH).strip().splitlines()
    cause = canasta_web_cause.web_startup_cause(
        logs, inst_id, composer[0] if composer else "")
    return cause, logs


def _report_web_unhealthy(inst_id, inst, status):
    """Explain a web container that never reported healthy.

    Leads with the startup error web logged when there is one; otherwise
    falls back to the usual suspects, composer and the database.
    """
    timeout = (
        "did not report healthy within %d minutes; its last status was '%s'."
        % (_WEB_HEALTH_RETRIES * _WEB_HEALTH_DELAY // 60, status or "(none)"))
    cause, logs = _compose_web_startup_cause(inst_id, inst)
    if cause:
        print("Error: %s\n%s\nThe 'web' container for instance '%s' %s"
              % (cause["cause"], cause["hint"], inst_id, timeout),
              file=sys.stderr)
        _dump_web_logs(inst, tail=_WEB_CAUSE_DUMP_LINES, output=logs)
        return
    print(
        "Error: the 'web' container for instance '%s' %s The image's "
        "healthcheck probes /server-status, which answers only once "
        "composer and apache have both finished — so this usually means "
        "composer is still running or failed, or the database web waits "
        "on never came up." % (inst_id, timeout),
        file=sys.stderr,
    )
    # `up` returning 0 while the database crash-loops is the commoner
    # failure, and the one no diagnostic covered: compose reports every
    # container started, so nothing before this point failed.
    _dump_web_logs(inst, output=logs)
    _dump_db_error_log(inst)


def _wait_web_ready(inst_id, inst):
    """Block until the instance's web container is ready. Returns an exit code.

    /run-all.sh in the canasta image runs `composer update` synchronously
    before starting apache, so a `canasta maintenance` (or any other
    `compose exec web php …`) issued the moment `up -d` returns races composer
    and crashes on a half-written vendor/. The image's HEALTHCHECK probes
    /server-status, which answers only once composer AND apache have finished
    — so "healthy" is the right gate. An image that declares no healthcheck
    defines its own readiness contract and is not waited on.
    """
    cid = _web_container_id(inst)
    if not cid:
        print(
            "Error: started the containers, but no running 'web' container is "
            "present for instance '%s'. The instance is not up — check "
            "'canasta list' and the container logs on the host. On rootless "
            "Podman this is usually lingering: without 'sudo loginctl "
            "enable-linger <user>', systemd stops the containers as soon as "
            "the session that started them ends." % inst_id,
            file=sys.stderr,
        )
        return 1

    status = _web_health_status(inst, cid)
    if status:
        for attempt in range(_WEB_HEALTH_RETRIES):
            if status == "healthy":
                return 0
            if attempt == 0:
                print("Waiting for web to become ready...")
            time.sleep(_WEB_HEALTH_DELAY)
            status = _web_health_status(inst, cid)
        _report_web_unhealthy(inst_id, inst, status)
        return 1

    runtime = _resolve_inspect_cmd(inst)
    if "podman" not in runtime:
        return 0

    # Podman renders an empty status for the stock image — the published
    # image is OCI-format and podman ignores Healthcheck in an OCI config,
    # and podman runs healthchecks from systemd transient timers that compose
    # never creates. So ask the container the question the healthcheck would
    # ask, which depends on nothing but `exec`. 127.0.0.1, not localhost:
    # localhost resolves to ::1 first under rootless podman, and CanastaBase
    # before 1.3.19 served /server-status only to 127.0.0.1.
    #
    # Best-effort on purpose: a custom image that never serves /server-status
    # must not turn a missing signal into a failed start.
    print("Waiting for web to become ready...")
    for attempt in range(_WEB_PROBE_RETRIES):
        rc, _out = _runtime_capture(inst, [
            runtime, "exec", cid,
            "wget", "-q", "--method=HEAD", "127.0.0.1/server-status",
        ])
        if rc == 0:
            return 0
        if attempt < _WEB_PROBE_RETRIES - 1:
            time.sleep(_WEB_PROBE_DELAY)
    print(
        "web did not answer /server-status within %d minutes, so the "
        "readiness gate is being skipped. A custom image that does not serve "
        "/server-status is expected here. On the stock image this means web "
        "is still starting, and a command that runs php in the container may "
        "race composer."
        % (_WEB_PROBE_RETRIES * _WEB_PROBE_DELAY // 60),
        file=sys.stderr,
    )
    return 0


# (path relative to the instance, recurse)
_ROOTLESS_OPERATOR_DIRS = tuple(
    (d["path"], d["recurse"]) for d in
    _load_vars("rootless_operator_dirs.yml")["canasta_rootless_operator_dirs"]
)


def _rootless_operator_chown(inst):
    """Hand the operator-managed directories back to the operator on
    rootless Podman.

    The web container's startup rsync re-owns config/, extensions/ and
    skins/ to www-data, which rootless Podman maps to a host subuid, so
    every start locks the operator out of them again. Inside
    `podman unshare` namespace root is the operator. Directories the
    containers write into (images/, config/persistent, ...) are left alone.
    """
    if "podman" not in _resolve_inspect_cmd(inst):
        return
    rc, out = _runtime_capture(inst, [
        "podman", "info", "--format", "{{.Host.Security.Rootless}}",
    ])
    if rc != 0 or out.strip() != "true":
        return
    path = inst.get("path", "")
    script = " ".join(
        "[ ! -d %s ] || chown %s0:0 %s;" % (q, "-R " if recurse else "", q)
        for q, recurse in (
            (_shell_quote(os.path.join(path, rel)), recurse)
            for rel, recurse in _ROOTLESS_OPERATOR_DIRS
        )
    )
    rc, _ = _runtime_capture(inst, ["podman", "unshare", "sh", "-c", script])
    if rc != 0:
        print(
            "Warning: could not return %s/{config,extensions,skins,...} to "
            "the operator; they may stay owned by the container's subuid."
            % path,
            file=sys.stderr,
        )


def _k8s_namespace(instance_id):
    return "canasta-%s" % instance_id


# A pod being deleted keeps phase Running while it drains, so each Running
# pod is listed with its deletionTimestamp and only one without it is used.
K8S_POD_JSONPATH = ('jsonpath={range .items[*]}{.metadata.name}{" "}'
                    '{.metadata.deletionTimestamp}{"\\n"}{end}')
K8S_POD_PICK_SHELL = "awk 'NF==1{print $1; exit}'"


def _k8s_first_live_pod(stdout):
    """The first pod in K8S_POD_JSONPATH output that is not being deleted."""
    for line in (stdout or "").splitlines():
        fields = line.split()
        if len(fields) == 1:
            return fields[0]
    return None


def _k8s_get_pod(namespace, component="web"):
    """Get the name of a running pod by component label."""
    try:
        result = subprocess.run(
            ["kubectl", "get", "pods", "-n", namespace,
             "-l", "app.kubernetes.io/component=%s" % component,
             "--field-selector=status.phase=Running",
             "-o", K8S_POD_JSONPATH],
            capture_output=True, text=True, timeout=10,
        )
        if result.returncode != 0:
            return None
        return _k8s_first_live_pod(result.stdout)
    except (subprocess.TimeoutExpired, OSError):
        return None


def _k8s_remote_exec_cmd(inst_id, service, command, forward_stdin=True,
                         user=None):
    """Shell command that resolves a Running pod and execs `command` in it,
    for running on the instance's host via ssh — the controller has no
    kubeconfig for a remote cluster, so both the pod lookup and the exec
    must happen on the host. Pod selection matches _k8s_get_pod."""
    ns = _k8s_namespace(inst_id)
    lookup = (
        "kubectl get pods -n %s -l app.kubernetes.io/component=%s "
        "--field-selector=status.phase=Running "
        "-o '%s' | %s" % (ns, service, K8S_POD_JSONPATH, K8S_POD_PICK_SHELL)
    )
    return (
        'pod="$(%s 2>/dev/null)"; '
        'if [ -z "$pod" ]; then '
        "echo \"Error: no running pod found for service '%s'\" >&2; "
        "exit 1; fi; "
        'exec kubectl exec%s "$pod" -n %s -c %s -- %s'
        % (lookup, service, " -i" if forward_stdin else "",
           ns, service, " ".join(
               [shlex.quote(a) for a in _k8s_user_argv(user)]
               + ["/bin/bash", "-c", _shell_quote(command)]))
    )


# The web container's Apache, PHP-FPM, and job runner user. Maintenance
# scripts run as it so the files they create stay changeable by the web
# server.
WEB_USER = "www-data"


def _k8s_user_argv(user):
    """Prefix that runs the rest of a pod command as user. kubectl exec has
    no user option and runs as the container's user, root in the web
    container, so the switch happens inside the pod. runuser -u execs the
    command directly, so the target's nologin shell does not matter."""
    return ["runuser", "-u", user, "--"] if user else []


def _compose_exec_args(service, user=None):
    """The `exec -T [--user USER] SERVICE` part of a compose exec argv.
    Both docker compose and podman-compose accept --user."""
    args = ["exec", "-T"]
    if user:
        args += ["--user", user]
    return args + [service]


def _exec_in_container(inst_id, inst, command, service="web", user=None,
                       timeout=30):
    """Execute a command inside a container/pod. Returns (rc, stdout).

    user runs the command as that container user."""
    host = inst.get("host") or "localhost"
    path = inst.get("path", "")
    if _is_k8s(inst):
        if not _is_localhost(host):
            return _ssh_run(host, _k8s_remote_exec_cmd(
                inst_id, service, command, forward_stdin=False, user=user),
                timeout=timeout)
        ns = _k8s_namespace(inst_id)
        pod = _k8s_get_pod(ns, service)
        if not pod:
            return 1, ""
        try:
            result = subprocess.run(
                ["kubectl", "exec", pod, "-n", ns, "-c", service, "--"]
                + _k8s_user_argv(user) + ["/bin/bash", "-c", command],
                capture_output=True, text=True, timeout=timeout,
            )
            return result.returncode, result.stdout
        except (subprocess.TimeoutExpired, OSError):
            return 1, ""

    compose_cmd = _resolve_compose_cmd(inst)
    if _is_localhost(host):
        try:
            result = subprocess.run(
                compose_cmd + _compose_exec_args(service, user) + [
                    "/bin/bash", "-c", command],
                cwd=path, capture_output=True, text=True, timeout=timeout,
            )
            return result.returncode, result.stdout
        except (subprocess.TimeoutExpired, OSError):
            return 1, ""

    compose_str = " ".join(compose_cmd)
    rc, stdout = _ssh_run(
        host,
        "cd %s && %s %s /bin/bash -c %s" % (
            _shell_quote(path), compose_str,
            " ".join(_compose_exec_args(service, user)),
            _shell_quote(command),
        ),
        timeout=timeout,
    )
    return rc, stdout


# Written by the image's startup composer update when it fails and removed
# when a later one succeeds; older images never write it.
COMPOSER_FAILED_PATH = "/mediawiki/config/persistent/composer-update.failed"
# The same file on the Compose host, through the ./config bind mount.
COMPOSER_FAILED_RELPATH = "config/persistent/composer-update.failed"


def _composer_failure_summary(inst_id, inst):
    """First line of the web container's composer failure record, or None
    when there is none or the container cannot be read."""
    rc, out = _exec_in_container(
        inst_id, inst,
        "if [ -f %s ]; then head -n 1 %s; fi"
        % (COMPOSER_FAILED_PATH, COMPOSER_FAILED_PATH))
    if rc != 0:
        return None
    return out.strip() or None


def _composer_failure_details_hint(inst_id):
    return "Details: canasta maintenance exec -i %s -- cat %s" % (
        inst_id, COMPOSER_FAILED_PATH)


def _warn_composer_failure(inst_id, inst):
    """Print one warning when the last startup composer update failed."""
    summary = _composer_failure_summary(inst_id, inst)
    if summary:
        print("Warning: %s %s" % (summary, _composer_failure_details_hint(inst_id)),
              file=sys.stderr)


def _stream_in_container(inst_id, inst, command, service="web",
                         retry_on_reset=False, user=None):
    """Run a command inside a container/pod, streaming its stdout and
    stderr to the CLI's stdout and stderr as they arrive. Returns the
    process return code. The streams stay separate so redirecting stdout
    (e.g. `dumpBackup.php > dump.xml`) captures only the script's output.

    Used by long-running maintenance commands (update.php, runJobs.php,
    rebuildData.php, ad-hoc maintenance scripts) so the operator can
    distinguish 'still working' from 'stuck' without having to drop
    down to `docker compose exec` directly.

    retry_on_reset re-streams from the start on an SSH connection reset
    (ssh exit 255). The command already started keeps running in the
    container, so the retry runs alongside it. Only pass it for IDEMPOTENT
    commands that tolerate a concurrent copy (runJobs.php,
    rebuildData.php). It must stay false for arbitrary
    operator-supplied scripts, which may be destructive and non-idempotent
    (deleteBatch.php, nukePage.php, importDump.php) — re-running those
    after a mid-run reset would double-apply the work.

    `stdbuf -oL` is prepended to force line-buffered stdout from any
    coreutils-style child the script spawns; PHP CLI is line-buffered
    by default but pipelines through grep/sed/awk are not, and a
    single un-flushed pipe ruins the stream.

    user runs the command as that container user.
    """
    host = inst.get("host") or "localhost"
    path = inst.get("path", "")
    wrapped = "stdbuf -oL %s" % command

    if _is_k8s(inst):
        if not _is_localhost(host):
            # kubectl and the cluster live on the instance's host — run
            # the pod lookup and the exec there via ssh, mirroring the
            # remote Compose branch below. ssh forwards stdin, so
            # `... < probe.php` redirects still reach the pod.
            target = _resolve_ssh_target(host)
            argv = ["ssh"] + _ssh_args() + [
                target, _k8s_remote_exec_cmd(inst_id, service, wrapped,
                                             user=user),
            ]
            cwd = None
        else:
            ns = _k8s_namespace(inst_id)
            pod = _k8s_get_pod(ns, service)
            if not pod:
                print(
                    "Error: no running pod found for service '%s'" % service,
                    file=sys.stderr,
                )
                return 1
            # -i forwards the CLI's stdin, matching `docker compose exec`
            # on the Compose paths, so redirects like
            # `canasta maintenance script eval < probe.php` work on K8s
            # too.
            argv = [
                "kubectl", "exec", "-i", pod, "-n", ns, "-c", service, "--",
            ] + _k8s_user_argv(user) + ["/bin/bash", "-c", wrapped]
            cwd = None
    elif _is_localhost(host):
        compose_cmd = _resolve_compose_cmd(inst)
        argv = compose_cmd + _compose_exec_args(service, user) + [
            "/bin/bash", "-c", wrapped,
        ]
        cwd = path or None
    else:
        compose_cmd = _resolve_compose_cmd(inst)
        compose_str = " ".join(compose_cmd)
        target = _resolve_ssh_target(host)
        argv = ["ssh"] + _ssh_args() + [
            target,
            _with_docker_host("cd %s && %s %s /bin/bash -c %s" % (
                _shell_quote(path), compose_str,
                " ".join(_compose_exec_args(service, user)),
                _shell_quote(wrapped),
            ), inst.get("dockerHost")),
        ]
        cwd = None

    def _run():
        try:
            proc = subprocess.Popen(
                argv,
                cwd=cwd,
                stdout=subprocess.PIPE,
                text=True,
                bufsize=1,
            )
        except OSError as e:
            print("Error: %s" % e, file=sys.stderr)
            return 1

        try:
            for line in iter(proc.stdout.readline, ""):
                sys.stdout.write(line)
                sys.stdout.flush()
        except KeyboardInterrupt:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
            return 130
        return proc.wait()

    # When streaming over SSH to a remote host, retry on a connection-level
    # reset (ssh exit 255) ONLY when the caller opted in (idempotent command)
    # — re-streaming a non-idempotent operator script would double-apply it.
    # localhost and in-cluster `kubectl exec` never return 255.
    is_remote_ssh = (
        not _is_k8s(inst) and not _is_localhost(host)
    )
    if is_remote_ssh and retry_on_reset:
        return _retry_on_ssh_reset(_run)
    return _run()


def _script_arg_tokens(args):
    """Return the maintenance script name and its arguments as a token list.

    A REMAINDER positional arrives already split into a list; the ``--``
    passthrough path pre-joins it into a single string, which we re-tokenize
    with shlex. Keeping the tokens separate lets us validate only the script
    name and shell-quote each argument individually, so argument *values*
    (passwords, page titles, etc.) may contain any characters."""
    val = getattr(args, "script_args", None)
    if val is None:
        return []
    if isinstance(val, list):
        return list(val)
    s = str(val).strip()
    if not s:
        return []
    try:
        return shlex.split(s)
    except ValueError:
        return s.split()


# Guard on the maintenance script NAME only (the first token): it must look
# like a php file path relative to maintenance/ — alnum, slash, dot,
# underscore, hyphen, colon (the last for the extension `Ext:script` form).
# Argument values are not matched against this; they are shell-quoted instead.
_MAINT_PATH_RE = re.compile(r"^[a-zA-Z0-9/_.:-]+$")


def _maint_run_command(tokens, wiki):
    """Build the `php maintenance/run.php ...` command line for a validated
    token list. Every token is shell-quoted so special characters in
    arguments are passed through literally and cannot inject shell syntax."""
    parts = ["php maintenance/run.php"] + [shlex.quote(t) for t in tokens]
    if wiki:
        parts.append("--wiki=%s" % _shell_quote(wiki))
    return " ".join(parts)


def _read_registry(conf_path):
    if not os.path.isfile(conf_path):
        return {}
    with open(conf_path) as f:
        data = json.load(f)
    instances = data.get("Instances", data.get("Installations", {}))
    return instances


def _write_registry(conf_path, instances):
    if os.path.isfile(conf_path):
        with open(conf_path) as f:
            data = json.load(f)
    else:
        data = {}
    data["Instances"] = instances
    canasta_config.write_config(os.path.dirname(conf_path), data)


def _host_matches(stored, target):
    bare = stored.split("@", 1)[-1] if "@" in stored else stored
    return bare == target or stored == target


def _filter_by_host(instances, host):
    if not host:
        return instances
    return {
        k: v for k, v in instances.items()
        if _host_matches(v.get("host", "localhost"), host)
    }


def forward_agent_option():
    """The ssh -o ForwardAgent setting: yes unless CANASTA_FORWARD_AGENT
    turns it off."""
    value = os.environ.get("CANASTA_FORWARD_AGENT", "").strip().lower()
    off = value in ("0", "no", "false", "off")
    return "ForwardAgent=%s" % ("no" if off else "yes")


def _ssh_args():
    # ForwardAgent in the fallback matches the default canasta.py
    # plants when running through Ansible — direct commands that SSH
    # to a remote should expose the same agent so any forge auth
    # (gitops one-shots, future scripts) works the same way.
    # ServerAliveInterval keeps long-running commands (e.g.
    # `helm upgrade --wait --timeout 15m` from `canasta scale`) from
    # tripping a NAT / firewall idle drop and reporting a bogus
    # "Broken pipe" while the remote is still working.
    extra = os.environ.get(
        "ANSIBLE_SSH_ARGS",
        "-o StrictHostKeyChecking=accept-new -o %s "
        "-o ServerAliveInterval=30 -o ServerAliveCountMax=20"
        % forward_agent_option(),
    )
    return extra.split() if extra else []


def _with_docker_host(cmd, docker_host=None):
    """Prefix a remote shell command so every command in it, not just the
    first, uses docker_host (default: this process's DOCKER_HOST). SSH does
    not pass env vars to the remote."""
    docker_host = docker_host or os.environ.get("DOCKER_HOST")
    if not docker_host:
        return cmd
    return "export DOCKER_HOST=%s; %s" % (_shell_quote(docker_host), cmd)


def _ssh_run(host, cmd, docker_host=None, timeout=30):
    # `host` may be a canasta short name registered via `canasta host
    # add` rather than something ~/.ssh/config or DNS knows about.
    # _resolve_ssh_target maps short names to their actual SSH target
    # (user@hostname) via hosts.yml; if there's no match it returns
    # `host` unchanged, so real hostnames/IPs/user@host strings keep
    # working. Without this, `canasta argocd password --host node1`
    # ends up running `ssh node1 …` which fails with "Could not
    # resolve hostname node1" even though canasta knows the mapping.
    target = _resolve_ssh_target(host)
    # docker_host defaults to DOCKER_HOST, which _resolve_instance sets from
    # the registry's dockerHost field.
    cmd = _with_docker_host(cmd, docker_host)
    full_cmd = ["ssh"] + _ssh_args() + [target, cmd]
    try:
        result = subprocess.run(
            full_cmd, capture_output=True, text=True, timeout=timeout,
        )
        if result.returncode != 0 and result.stderr.strip():
            print(result.stderr.strip(), file=sys.stderr)
        return result.returncode, result.stdout
    # A timeout or a failure to run ssh at all says nothing about the remote
    # command, so report it as ssh's own transport failure.
    except subprocess.TimeoutExpired:
        print("Error: SSH connection to %s timed out" % host, file=sys.stderr)
        return _SSH_CONN_FAILURE_RC, ""
    except OSError as e:
        print("Error: %s" % e, file=sys.stderr)
        return _SSH_CONN_FAILURE_RC, ""


# ssh exits 255 on a connection-level failure (reset / broken pipe /
# unreachable) — distinct from any exit code the remote command itself
# returns. Idempotent remote operations retry on this so a transient
# controller-to-target reset doesn't abort a command that was progressing.
_SSH_CONN_FAILURE_RC = 255


def _retry_on_ssh_reset(run, attempts=3):
    """Run `run` (a callable returning an int exit code) and retry while it
    returns 255, the code ssh produces on a connection-level failure. `run`
    MUST be idempotent. Returns the final exit code."""
    rc = _SSH_CONN_FAILURE_RC
    for attempt in range(1, attempts + 1):
        rc = run()
        if rc != _SSH_CONN_FAILURE_RC:
            return rc
        if attempt < attempts:
            print(
                "SSH connection to the target was reset; retrying "
                "(attempt %d of %d)…" % (attempt + 1, attempts),
                file=sys.stderr,
            )
    return rc


def _read_env(path, key):
    """Read a single value from an instance's .env file.

    Parses KEY=VALUE lines and strips surrounding quotes, matching the
    read semantics of roles/common/library/canasta_env.py — the module
    that writes these files. Returns None if the key is not found.
    """
    env_file = os.path.join(path, ".env")
    try:
        with open(env_file, "r") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                if "=" in line:
                    k, v = line.split("=", 1)
                    if k.strip() == key:
                        return _unquote(v.strip())
    except (OSError, IOError):
        pass
    return None


def _unquote(value):
    """A raw .env value as canasta_env reads it."""
    return canasta_env_quote.unquote_value(value)


# Cache per (host, path, key): _resolve_compose_cmd is called on every
# compose invocation, and an ssh round-trip each time would be felt in
# `canasta list` across several remote instances.
_REMOTE_ENV_CACHE = {}


def _read_env_for(inst, key):
    """Read a key from an instance's .env, wherever that instance lives.
    A renamed key is also found under its old name."""
    value = _read_env_key_for(inst, key)
    names = canasta_env_keys.old_names(key)
    if value is None and names:
        found = {n: _read_env_key_for(inst, n) for n in names}
        value = canasta_env_keys.modernize_values(
            {k: v for k, v in found.items() if v is not None}).get(key)
    return value


def _read_env_key_for(inst, key):
    """Read a key from an instance's .env, wherever that instance lives.

    The file sits on the instance's host, so a remote instance has to be
    read over ssh. Reading the controller's filesystem for a remote path
    silently returns nothing, which the caller cannot distinguish from
    "not set" — that is how remote podman instances lost their compose
    profiles entirely.
    """
    path = inst.get("path", "")
    if not path:
        return None
    host = inst.get("host") or "localhost"
    if _is_localhost(host):
        return _read_env(path, key)

    ck = (host, path, key)
    if ck in _REMOTE_ENV_CACHE:
        return _REMOTE_ENV_CACHE[ck]
    rc, out = _ssh_run(host, "sed -n %s %s 2>/dev/null" % (
        _shell_quote("s/^%s=//p" % key),
        _shell_quote(path.rstrip("/") + "/.env"),
    ))
    value = None
    if rc == 0 and out.strip():
        value = _unquote(out.strip().split("\n")[0].strip()) or None
    _REMOTE_ENV_CACHE[ck] = value
    return value


def _compose_project(path):
    """The compose project name for an instance directory.

    Compose derives it from the directory basename, lowercased — and
    rejects uppercase outright, so the lowering is not optional. The
    CLI creates instance directories named after the instance id, whose
    other permitted characters are already valid to compose.
    """
    if not path:
        return ""
    return os.path.basename(os.path.abspath(path)).lower()


def _is_podman_compose(inst):
    """Check if the instance uses podman-compose instead of docker compose."""
    cmd = _resolve_compose_cmd(inst)
    return "podman-compose" in cmd


def _compose_profile_args(inst):
    """Return --profile flags for the active COMPOSE_PROFILES.

    podman-compose ignores COMPOSE_PROFILES from .env, so we must pass
    --profile flags explicitly. Returns a list like
    ["--profile", "internal-db", "--profile", "varnish"].
    """
    if not _is_podman_compose(inst):
        return []
    raw = _read_env_for(inst, "COMPOSE_PROFILES")
    if not raw:
        return []
    profiles = [p.strip() for p in raw.split(",") if p.strip()]
    args = []
    for p in profiles:
        args += ["--profile", p]
    return args


def _resolve_compose_cmd(inst):
    """Resolve the compose command for an instance.

    Returns the command as a list of tokens (e.g. ["docker", "compose"]
    or ["podman-compose"]). The instance's ``composeCommand`` registry
    field overrides the default; when absent, the instance's ``.env``
    file is checked for ``compose_command=``. Falls back to the classic
    Docker form. The value is split on whitespace so that a single-token
    override like ``podman-compose`` works, while the default
    ``docker compose`` naturally yields two tokens.
    """
    raw = inst.get("composeCommand")
    if raw:
        return raw.split()
    # The .env fallback is deliberately local-only. These resolvers run
    # on every compose invocation, so they must not do I/O; and reading
    # the controller's filesystem for a remote instance's path is at
    # best useless, at worst the wrong file. Remote instances carry the
    # value in the registry.
    if _is_localhost(inst.get("host") or "localhost"):
        raw = _read_env(inst.get("path", ""), "compose_command")
        if raw:
            return raw.split()
    # An instance whose inspectCommand is recorded as podman but whose
    # composeCommand was never written shares the same runtime.
    if inst.get("inspectCommand") == "podman":
        return ["podman-compose"]
    # A legacy instance whose dockerHost names a podman socket is
    # the best evidence we have — the runtime fields didn't exist
    # when it was created.
    docker_host = inst.get("dockerHost") or ""
    if "podman" in docker_host:
        return ["podman-compose"]
    return ["docker", "compose"]


def _resolve_inspect_cmd(inst):
    """Resolve the inspect (docker/podman) command for an instance.

    Returns the command as a string (e.g. ``"docker"`` or ``"podman"``).
    The instance's ``inspectCommand`` registry field overrides the
    default; when absent, the instance's ``.env`` file is checked for
    ``inspect_command=``.
    """
    raw = inst.get("inspectCommand")
    if raw:
        return raw
    # The .env fallback is deliberately local-only. These resolvers run
    # on every compose invocation, so they must not do I/O; and reading
    # the controller's filesystem for a remote instance's path is at
    # best useless, at worst the wrong file. Remote instances carry the
    # value in the registry.
    if _is_localhost(inst.get("host") or "localhost"):
        raw = _read_env(inst.get("path", ""), "inspect_command")
        if raw:
            return raw
    # An instance whose composeCommand is recorded as podman-compose but
    # whose inspectCommand was never written shares the same runtime.
    if inst.get("composeCommand") == "podman-compose":
        return "podman"
    # A legacy instance whose dockerHost names a podman socket is
    # the best evidence we have.
    docker_host = inst.get("dockerHost") or ""
    if "podman" in docker_host:
        return "podman"
    return "docker"


def _is_localhost(host):
    return host in ("localhost", "", None)


def _is_local_target(host):
    """Local for the purposes of "can this run from inside the container?".

    Wider than _is_localhost, which answers "do we need ssh to reach this
    path?" and is load-bearing for every remote operation. The loopback
    literals belong here rather than there: naming one still means this
    machine, but adding them to _is_localhost would silently reroute an
    instance registered as 127.0.0.1 from ssh to local execution.
    """
    return _is_localhost(host) or (host or "").strip() in ("127.0.0.1", "::1")


def _check_dir_exists(path, host):
    if _is_localhost(host):
        return os.path.isdir(path)
    rc, _ = _ssh_run(host, "test -d %s" % _shell_quote(path))
    return rc == 0


def _shell_quote(s):
    """Shell-quote a string for use in SSH commands."""
    return "'" + s.replace("'", "'\\''") + "'"


def _read_wikis(path, host):
    wikis_path = os.path.join(path, "config", "wikis.yaml")
    try:
        if _is_localhost(host):
            with open(wikis_path) as f:
                data = yaml.safe_load(f)
        else:
            rc, stdout = _ssh_run(
                host, "cat %s" % _shell_quote(wikis_path),
            )
            if rc != 0 or not stdout.strip():
                return []
            data = yaml.safe_load(stdout)
        return data.get("wikis", []) if data else []
    except (OSError, yaml.YAMLError):
        return []


def _read_restore_marker(path, host):
    """The marker an unfinished restore left, or None.

    Its presence is the record: a restore that completes removes it, and a
    killed process never reaches any rescue that could report itself.
    """
    if not path:
        return None
    marker = os.path.join(path, RESTORE_MARKER)
    try:
        if _is_localhost(host):
            with open(marker) as f:
                return f.read().strip() or None
        rc, stdout = _ssh_run(host, "cat %s 2>/dev/null" % _shell_quote(marker))
        if rc != 0 or not stdout.strip():
            return None
        return stdout.strip()
    except OSError:
        return None


def _docker_env(docker_host):
    """Process env with DOCKER_HOST set to docker_host, or None to inherit.

    Used to target a specific instance's socket per-subprocess rather than
    mutating os.environ, so concurrent readers of different instances don't
    clobber each other."""
    if not docker_host:
        return None
    env = dict(os.environ)
    env["DOCKER_HOST"] = docker_host
    return env


def _check_running(instance_id, path, orchestrator, host, docker_host=None,
                    compose_cmd=None):
    if canasta_config.is_k8s_orchestrator(orchestrator):
        return _check_running_k8s(instance_id, host)
    return _check_running_compose(path, host, docker_host, compose_cmd)


def _capture_in_instance(path, host, docker_host, argv,
                         capture_stderr=False):
    """Run argv in the instance directory and return stdout, or None.

    capture_stderr returns the combined streams even on failure, for
    callers that need to report *why* a command failed rather than only
    act on its output.
    """
    if _is_localhost(host):
        try:
            result = subprocess.run(
                argv, cwd=path, capture_output=True, text=True, timeout=30,
                env=_docker_env(docker_host),
            )
            if capture_stderr:
                return (result.stdout or "") + (result.stderr or "")
            return result.stdout if result.returncode == 0 else None
        except (subprocess.TimeoutExpired, OSError):
            return None
    # Quote every token: the ps format string carries embedded quotes and
    # braces, which a bare join hands to the remote shell to mangle — the
    # listing then comes back empty and every service reads as missing.
    quoted = " ".join(_shell_quote(a) for a in argv)
    cmd = "cd %s && %s" % (_shell_quote(path), quoted)
    rc, stdout = _ssh_run(host, cmd + (" 2>&1" if capture_stderr else ""),
                          docker_host=docker_host)
    if capture_stderr:
        return stdout
    return stdout if rc == 0 else None


# Podman 4 has no .Label template method, and Docker's .Labels is a
# string that index cannot read.
_PS_SERVICE_FORMAT = {
    "podman": '{{index .Labels "com.docker.compose.service"}}',
    "docker": '{{.Label "com.docker.compose.service"}}',
}


def _compose_paused_services(inst):
    """Sorted names of the instance's paused Compose services, [] when
    none are paused or the runtime cannot be asked."""
    runtime = _resolve_inspect_cmd(inst)
    kind = "podman" if "podman" in os.path.basename(runtime) else "docker"
    rc, out = _runtime_capture(inst, [
        runtime, "ps", "--filter", "status=paused",
        "--filter", "label=com.docker.compose.project=%s"
                    % _compose_project(inst.get("path", "")),
        "--format", _PS_SERVICE_FORMAT[kind],
    ], timeout=10)
    if rc != 0:
        return []
    return sorted({ln.strip() for ln in out.splitlines() if ln.strip()})


def _missing_profile_services(inst, compose_cmd=None):
    """Services the active COMPOSE_PROFILES imply that are not running.

    A running web container is not the same as a converged instance: a
    profile added since the last converge (a feature just enabled, or
    COMPOSE_PROFILES repaired) names a service nothing has started, and
    `up -d` is the only step that would start it. Compose itself answers
    which services the active profiles imply, so this cannot drift from
    the profile map.

    An unreadable service list returns [] — the caller then behaves as it
    did before, skipping on a running web container rather than forcing a
    converge on a bad reading.
    """
    path = inst.get("path", "")
    host = inst.get("host") or "localhost"
    docker_host = inst.get("dockerHost")
    if compose_cmd is None:
        compose_cmd = _resolve_compose_cmd(inst)
    expected = _capture_in_instance(
        path, host, docker_host,
        list(compose_cmd) + _compose_profile_args(inst)
        + ["config", "--services"],
    )
    if expected is None:
        return []
    runtime = "podman" if "podman" in compose_cmd[0] else "docker"
    running = _capture_in_instance(
        path, host, docker_host,
        [runtime, "ps", "--filter", "status=running",
         "--filter",
         "label=com.docker.compose.project=%s" % _compose_project(path),
         "--format", _PS_SERVICE_FORMAT[runtime]],
    )
    return sorted(set(expected.split()) - set((running or "").split()))


_SECRET_CLASSIFICATION = None


def _secret_classification():
    """The canonical secret classification, read from the file that defines it.

    vars/secret_classification.yml is the one definition of "this key's
    value is a secret", already driving no_log, the gitops placeholders
    and the K8s Secret split. Reading it here keeps the CLI's own output
    from drifting into a second, quieter opinion.
    """
    global _SECRET_CLASSIFICATION
    if _SECRET_CLASSIFICATION is None:
        path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "vars", "secret_classification.yml")
        try:
            with open(path) as f:
                data = yaml.safe_load(f) or {}
        except (OSError, yaml.YAMLError):
            # Deny-by-default: without the file, treat the well-known
            # credential words as secret rather than printing everything.
            data = {}
        _SECRET_CLASSIFICATION = (
            data.get("canasta_secret_key_pattern")
            or "(PASSWORD|SECRET|TOKEN|KEY|CREDENTIAL"
               "|(^|_)(PASS|PASSWD|PWD|DSN|PRIVATE)($|_|=))",
            tuple(data.get("canasta_secret_prefixes") or ()),
            tuple(data.get("canasta_secret_explicit") or ()),
        )
    return _SECRET_CLASSIFICATION


def _is_secret_key(key):
    """True when this .env key's value is credential material."""
    pattern, prefixes, explicit = _secret_classification()
    name = (key or "").strip()
    if name in explicit:
        return True
    if any(name.startswith(prefix) for prefix in prefixes):
        return True
    return re.search(pattern, name) is not None


def redact(key, value, show_secrets=False, secret_keys=()):
    """The value to print for `key`, masked unless disclosure is asked for.
    `secret_keys` names keys that are secrets whatever they are called."""
    if show_secrets or not value:
        return value
    if key not in secret_keys and not _is_secret_key(key):
        return value
    return "********"


def _check_running_compose(path, host, docker_host=None, compose_cmd=None):
    if compose_cmd is None:
        compose_cmd = ["docker", "compose"]
    # podman-compose's `ps` takes no service argument, so query the
    # native runtime by label instead. `ps` is a daemon-level call —
    # cwd does not scope it — so the project filter is what keeps this
    # from matching another instance's web container.
    runtime = "podman" if "podman" in compose_cmd[0] else "docker"
    ps_cmd = [
        runtime, "ps",
        "--filter", "label=com.docker.compose.project=%s" % _compose_project(path),
        "--filter", "label=com.docker.compose.service=web",
        "--format", "{{.ID}}",
    ]
    if _is_localhost(host):
        try:
            result = subprocess.run(
                ps_cmd,
                cwd=path, capture_output=True, text=True, timeout=10,
                env=_docker_env(docker_host),
            )
            return result.returncode == 0 and result.stdout.strip() != ""
        except (subprocess.TimeoutExpired, OSError):
            return False
    else:
        ps_str = " ".join(ps_cmd)
        cmd = "cd %s && %s" % (_shell_quote(path), ps_str)
        rc, stdout = _ssh_run(host, cmd, docker_host=docker_host)
        return rc == 0 and stdout.strip() != ""


def _check_running_k8s(instance_id, host):
    """True if the instance's web deployment has ≥1 ready replica.

    For remote hosts, SSH and run kubectl on the host — its kubeconfig
    points at the cluster it's part of. Running kubectl on the laptop
    (the previous behavior) only worked when the laptop happened to
    have a kubeconfig for that cluster, otherwise the call hit
    whatever the laptop's KUBECONFIG pointed at (Docker Desktop, an
    unrelated cluster, ...) and reported STOPPED for instances that
    were running fine.
    """
    if _is_localhost(host):
        try:
            result = subprocess.run(
                [
                    "kubectl", "get",
                    "deployment/canasta-%s-web" % instance_id,
                    "-n", "canasta-%s" % instance_id,
                    "-o", "jsonpath={.status.readyReplicas}",
                ],
                capture_output=True, text=True, timeout=10,
            )
            return (
                result.returncode == 0
                and result.stdout.strip() not in ("", "0")
            )
        except (subprocess.TimeoutExpired, OSError):
            return False
    cmd = (
        "kubectl get deployment/canasta-%s-web "
        "-n canasta-%s -o jsonpath='{.status.readyReplicas}'"
        % (instance_id, instance_id)
    )
    rc, stdout = _ssh_run(host, cmd)
    return rc == 0 and stdout.strip() not in ("", "0")


# --- web container state (shared by list and doctor) ---
#
# Present-or-absent is not enough: a web container that crash-loops is still
# listed by `ps`, and a crash-looping pod is intermittently ready.

WEB_RUNNING = "RUNNING"
WEB_UNHEALTHY = "UNHEALTHY"
WEB_STOPPED = "STOPPED"
WEB_PAUSED = "PAUSED"

_WEB_PS_FORMAT = "{{.ID}}|{{.State}}|{{.Status}}"
_WEB_RESTART_COUNT_FORMAT = "{{.RestartCount}}"
# Up for under a minute with no health status ("Up 5 seconds"; older
# Podman appends " ago").
_WEB_JUST_UP = re.compile(r"up (less than a second|\d+ seconds?)( ago)?")
# The same statuses as the shell `case` patterns that pick which containers
# the remote list script inspects. A superset is harmless:
# _compose_web_state decides which counts it reads.
_WEB_STARTING_CASE = (
    "*'starting)'*|'Up Less than a second'*|'Up '[0-9]' second'*"
    "|'Up '[0-9]*' seconds'*")


def _compose_web_ps_argv(inst):
    """`ps` for the instance's web container, one line per container in
    _WEB_PS_FORMAT. `ps` without -a includes a restarting container."""
    return [
        _compose_web_runtime(inst), "ps",
        "--filter", "label=com.docker.compose.project=%s"
                    % _compose_project(inst.get("path", "")),
        "--filter", "label=com.docker.compose.service=web",
        "--format", _WEB_PS_FORMAT,
    ]


def _compose_web_runtime(inst):
    compose_cmd = _resolve_compose_cmd(inst)
    return "podman" if "podman" in compose_cmd[0] else "docker"


def _web_starting(status):
    """True when `ps` shows a container that has not yet proven healthy:
    its health check is starting, or it has none and came up under a
    minute ago. Between crashes a crash-looping container looks like this."""
    status = status.strip().lower()
    return "starting)" in status or bool(_WEB_JUST_UP.fullmatch(status))


def _compose_web_state(ps_out, restart_count):
    """WEB_RUNNING, WEB_UNHEALTHY, WEB_PAUSED or WEB_STOPPED from
    _WEB_PS_FORMAT lines.

    restart_count(container_id) returns the container's restart count, or
    None when unknown. It is asked only about a container that is starting,
    so a settled instance costs nothing beyond `ps`. `start` and `restart`
    reset the count, so a starting container with restarts is between
    crashes.
    """
    state = WEB_STOPPED
    for line in (ps_out or "").splitlines():
        if not line.strip():
            continue
        fields = line.split("|")
        cid = fields[0].strip()
        cstate = fields[1].strip().lower() if len(fields) > 1 else ""
        status = fields[2].strip().lower() if len(fields) > 2 else ""
        if cstate == "paused" or status == "paused" or "(paused)" in status:
            return WEB_PAUSED
        if (cstate == "restarting" or status.startswith("restarting")
                or "(unhealthy)" in status):
            return WEB_UNHEALTHY
        if _web_starting(status) and (restart_count(cid) or 0) > 0:
            return WEB_UNHEALTHY
        state = WEB_RUNNING
    return state


def _web_state_compose(inst):
    rc, out = _runtime_capture(inst, _compose_web_ps_argv(inst), timeout=10)
    if rc != 0:
        return WEB_STOPPED

    def restart_count(cid):
        rc, count = _runtime_capture(inst, [
            _compose_web_runtime(inst), "inspect", "--format",
            _WEB_RESTART_COUNT_FORMAT, cid,
        ], timeout=10)
        try:
            return int(count.strip()) if rc == 0 else None
        except ValueError:
            return None

    return _compose_web_state(out, restart_count)


def _remote_restart_counts(text):
    """{container id: restart count} from the remote list script's
    "id|count" lines."""
    counts = {}
    for line in (text or "").splitlines():
        cid, _, count = line.strip().partition("|")
        try:
            counts[cid] = int(count)
        except ValueError:
            continue
    return counts


# name|ready|restartCount|waiting reason|last exit code, per web pod.
_K8S_WEB_PODS_JSONPATH = (
    '{range .items[*]}{.metadata.name}|'
    '{range .status.containerStatuses[?(@.name=="web")]}'
    '{.ready}|{.restartCount}|{.state.waiting.reason}|'
    '{.lastState.terminated.exitCode}{end}{"\\n"}{end}'
)


def _k8s_web_pods_argv(instance_id):
    return [
        "kubectl", "get", "pods", "-n", "canasta-%s" % instance_id,
        "-l", "app.kubernetes.io/component=web",
        "-o", "jsonpath=%s" % _K8S_WEB_PODS_JSONPATH,
    ]


def _k8s_web_pods(out):
    """Parse _K8S_WEB_PODS_JSONPATH output into one dict per web pod."""
    pods = []
    for line in (out or "").splitlines():
        fields = line.strip().split("|")
        if len(fields) < 3 or not fields[0]:
            continue
        fields += [""] * (5 - len(fields))
        try:
            restarts = int(fields[2])
        except ValueError:
            restarts = 0
        pods.append({
            "name": fields[0],
            "ready": fields[1] == "true",
            "restarts": restarts,
            "reason": fields[3],
            "exit_code": fields[4],
        })
    return pods


def _k8s_pod_unhealthy(pod):
    """A web pod that is not ready and has crashed at least once."""
    return not pod["ready"] and (
        pod["reason"] == "CrashLoopBackOff" or pod["restarts"] > 0)


def _k8s_web_state(pods):
    """WEB_RUNNING, WEB_UNHEALTHY or WEB_STOPPED for a list of web pods.

    A pod that is still starting, never having crashed, is not yet RUNNING.
    """
    if any(_k8s_pod_unhealthy(p) for p in pods):
        return WEB_UNHEALTHY
    if any(p["ready"] for p in pods):
        return WEB_RUNNING
    return WEB_STOPPED


def _k8s_web_pods_query(instance_id, host):
    """(rc, stdout) of the web pod query, run where the cluster's
    kubeconfig is: locally, or on the instance's host."""
    argv = _k8s_web_pods_argv(instance_id)
    if _is_localhost(host):
        try:
            result = subprocess.run(
                argv, capture_output=True, text=True, timeout=10)
            return result.returncode, result.stdout
        except (subprocess.TimeoutExpired, OSError):
            return 1, ""
    return _ssh_run(host, " ".join(_shell_quote(a) for a in argv))


def _web_state_k8s(instance_id, host):
    rc, out = _k8s_web_pods_query(instance_id, host)
    return _k8s_web_state(_k8s_web_pods(out)) if rc == 0 else WEB_STOPPED


def _web_state(instance_id, inst):
    """WEB_RUNNING, WEB_UNHEALTHY or WEB_STOPPED for an instance's web."""
    if _is_k8s(inst):
        return _web_state_k8s(instance_id, inst.get("host") or "localhost")
    return _web_state_compose(inst)


# --- wiki liveness probe (shared by wiki-check and list) ---
#
# The orchestrator checks above answer "is the workload up"; this one
# answers "is the wiki actually serving MediaWiki", which is what a
# reader experiences. A container can be up while MediaWiki 500s.

WIKI_REACHABLE = "reachable"
WIKI_UNREACHABLE = "unreachable"
# The probe could not be run at all — nothing was learned about the wiki.
WIKI_INDETERMINATE = "indeterminate"

_WIKI_PROTOCOLS = ("https", "http")
_WIKI_LOCAL_DOMAINS = {"localhost", "127.0.0.1"}
_SITEINFO_QUERY = "/w/api.php?action=query&meta=siteinfo&format=json"


def _wiki_probe_urls(wiki_url):
    """Candidate siteinfo URLs for a wikis.yaml url, most likely first.

    A url with no scheme is tried over https then http.
    """
    base = wiki_url.rstrip("/")
    if base.startswith("http://") or base.startswith("https://"):
        return [base + _SITEINFO_QUERY]

    parsed = urllib.parse.urlsplit("http://" + base)
    host = parsed.netloc
    path = parsed.path.rstrip("/")
    if path:
        host = host + path

    return ["%s://%s%s" % (p, host, _SITEINFO_QUERY) for p in _WIKI_PROTOCOLS]


def _is_mediawiki_response(body):
    """True if body is a MediaWiki API reply.

    A wiki with a private read API answers `readapidenied`, which still
    proves MediaWiki is serving.
    """
    if not body:
        return False
    try:
        if isinstance(body, bytes):
            body = body.decode("utf-8", errors="ignore")
        data = json.loads(body)
        if "query" in data or "batchcomplete" in data:
            return True
        if (
            "error" in data
            and isinstance(data["error"], dict)
            and data["error"].get("code") == "readapidenied"
        ):
            return True
    except Exception:
        pass
    return False


def _loopback_opener(port, context):
    """An opener that connects here while addressing the wiki by name.

    TLS SNI is taken from the URL's hostname, not from the Host header, so
    a probe rewritten to https://localhost:<port> reaches a server holding
    no certificate for 'localhost' and the handshake is aborted before any
    header is read. Keeping the wiki's own domain in the URL leaves SNI,
    the Host header and redirect resolution all correct, and redirects
    only the socket to the port published on this machine.
    """
    address = ("127.0.0.1", port)

    class _HTTPConnection(http.client.HTTPConnection):
        def connect(self):
            self.sock = self._create_connection(
                address, self.timeout, self.source_address)

    class _HTTPSConnection(http.client.HTTPSConnection):
        def connect(self):
            self.sock = self._create_connection(
                address, self.timeout, self.source_address)
            self.sock = context.wrap_socket(
                self.sock, server_hostname=self.host)

    class _HTTPHandler(urllib.request.HTTPHandler):
        def http_open(self, req):
            return self.do_open(_HTTPConnection, req)

    class _HTTPSHandler(urllib.request.HTTPSHandler):
        def https_open(self, req):
            return self.do_open(_HTTPSConnection, req, context=context)

    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}), _HTTPHandler, _HTTPSHandler)


def _fetch_is_mediawiki(url, loopback_port=None):
    """True if url answers with a MediaWiki API reply.

    loopback_port points the TCP connection at that port on this machine;
    the request still addresses the wiki by name. The probe asks whether
    MediaWiki is serving, not whether its certificate is trusted here, so
    the handshake is deliberately unverified.
    """
    context = ssl._create_unverified_context()
    opener = (
        _loopback_opener(loopback_port, context)
        if loopback_port
        else urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=context))
    )
    try:
        with opener.open(url, timeout=15) as resp:
            return _is_mediawiki_response(resp.read())
    except Exception:
        return False


def _probe_wiki_local(url, instance_path):
    """True if the wiki answers from this machine.

    An instance published on a non-default port is reached through that
    port on this machine — the instance's own domain need not resolve
    here — while the URL keeps naming the wiki, so the server sees the
    SNI it holds a certificate for.
    """
    parsed = urllib.parse.urlsplit(url)
    domain = parsed.netloc

    # Already a localhost URL with an explicit port: use it as-is.
    if domain.split(":")[0] in _WIKI_LOCAL_DOMAINS and ":" in domain:
        loopback_port = None
    else:
        env = (_read_env_file(instance_path, "localhost")
               if instance_path else {})
        port = (
            env.get("HTTPS_PORT", "") if parsed.scheme == "https"
            else env.get("HTTP_PORT", "")
        )

        try:
            loopback_port = int(str(port).strip())
        except (TypeError, ValueError):
            loopback_port = None

    if os.environ.get("CANASTA_RUN_MODE") == "docker":
        return _fetch_is_mediawiki_from_host(url, loopback_port, instance_path)
    return _fetch_is_mediawiki(url, loopback_port=loopback_port)


def _fetch_is_mediawiki_from_host(url, loopback_port, instance_path):
    """_fetch_is_mediawiki for the CLI running under canasta-docker.

    Inside the CLI container, 127.0.0.1 and localhost are the container's
    own loopback, not the host the instance publishes its ports on, so
    every local wiki was reported unreachable. curl runs instead in a
    container on the host's network, from the image the HAProxy edge
    already uses, and --connect-to does what the loopback opener does:
    the request still names the wiki, so SNI and the Host header stay
    correct.
    """
    curl_args = ["-sSLk", "--max-time", "15"]
    if loopback_port:
        parsed = urllib.parse.urlsplit(url)
        url_port = parsed.port or (443 if parsed.scheme == "https" else 80)
        curl_args += ["--connect-to", "%s:%d:127.0.0.1:%d"
                      % (parsed.hostname, url_port, loopback_port)]
    inst = {"path": instance_path, "host": "localhost"}
    rc, stdout = _runtime_capture(inst, [
        _resolve_inspect_cmd(inst), "run", "--rm", "--network", "host",
        "--entrypoint", "curl", canasta_edge_render.ACME_IMAGE,
    ] + curl_args + [url], timeout=60)
    return rc == 0 and _is_mediawiki_response(stdout)


def _probe_wiki(wiki_url, host, instance_path=""):
    """Liveness verdict for one wiki: does it answer the MediaWiki API?

    Returns WIKI_REACHABLE, WIKI_UNREACHABLE or WIKI_INDETERMINATE.
    INDETERMINATE covers an SSH transport failure reaching the instance's
    host, where nothing was learned about the wiki — callers must not
    report that as down.
    """
    if not (wiki_url or "").strip():
        return WIKI_INDETERMINATE

    if _is_localhost(host):
        for url in _wiki_probe_urls(wiki_url):
            if _probe_wiki_local(url, instance_path):
                return WIKI_REACHABLE
        return WIKI_UNREACHABLE

    transport_failed = False
    for url in _wiki_probe_urls(wiki_url):
        rc, stdout = _ssh_run(host, "curl -sSLk " + _shell_quote(url))
        # OpenSSH reserves 255 for its own transport failures; any other
        # non-zero rc means curl ran and failed on its own terms.
        if rc == 255:
            transport_failed = True
            continue
        if rc == 0 and _is_mediawiki_response(stdout):
            return WIKI_REACHABLE

    return WIKI_INDETERMINATE if transport_failed else WIKI_UNREACHABLE


_SENTINEL = "---CANASTA_DELIM---"

# Left at the instance root by a restore that has not finished. Kept in step
# with vars/restore_marker.yml, which Ansible reads, by
# tests/unit/test_restore_marker.py.
RESTORE_MARKER = ".canasta-restore-in-progress"

# What a gitops pull whose conflicts are being resolved by hand leaves in the
# repository; the Ansible side checks the same paths
# (roles/common/tasks/check_unfinished_pull.yml).
UNFINISHED_PULL_PATHS = (".git/rebase-merge", ".git/rebase-apply",
                         ".git/MERGE_HEAD")


def _unfinished_pull_test(qpath):
    """Shell test that succeeds when the instance at qpath (already quoted)
    has an unfinished gitops pull."""
    return "{ %s; }" % " || ".join(
        "test -e %s/%s" % (qpath, p) for p in UNFINISHED_PULL_PATHS)


def _unfinished_pull(path, host):
    """The git command ('rebase' or 'merge') a hand-resolved gitops pull is
    in the middle of, or None."""
    if not path:
        return None
    if _is_localhost(host):
        found = [p for p in UNFINISHED_PULL_PATHS
                 if os.path.exists(os.path.join(path, p))]
    else:
        q = _shell_quote(path)
        rc, stdout = _ssh_run(host, "; ".join(
            "test -e %s/%s && echo %s" % (q, p, p) for p in UNFINISHED_PULL_PATHS)
            + "; true")
        found = [p for p in (stdout.split() if rc == 0 else [])
                 if p in UNFINISHED_PULL_PATHS]
    if not found:
        return None
    return "merge" if ".git/MERGE_HEAD" in found else "rebase"


def _unfinished_pull_message(inst_id, path, verb):
    head = ("Instance '%s': its gitops repository is in the middle of a pull "
            "whose conflicts are not resolved, so its configuration is "
            "half-merged. " % inst_id)
    if verb == "merge":
        return head + ("In %s, resolve the conflicts and run 'git merge "
                       "--continue', or go back to where the pull started "
                       "with 'git merge --abort'." % path)
    return head + ("Finish it with 'canasta gitops resolve -i %s --continue', "
                   "or go back to where the pull started with 'canasta gitops "
                   "resolve -i %s --abort'." % (inst_id, inst_id))


def _refuse_unfinished_pull(inst_id, inst):
    """Print why a command that reads or writes the configuration cannot run,
    and return True, when the instance's gitops pull is unfinished."""
    path = inst.get("path", "")
    verb = _unfinished_pull(path, inst.get("host") or "localhost")
    if not verb:
        return False
    print("Error: " + _unfinished_pull_message(inst_id, path, verb),
          file=sys.stderr)
    return True


def _caddy_tls_directives(inst):
    """'file:line' for each tls directive in a Compose instance's
    Caddyfile.site and Caddyfile.global, which Caddy cannot use behind the
    HAProxy edge. [] for an instance not behind it yet: its Caddyfile on
    disk is still the one where Caddy handles TLS itself."""
    path = inst.get("path", "")
    host = inst.get("host") or "localhost"
    if not _read_instance_file(path, host, "docker-compose.edge.yml"):
        return []
    return canasta_caddyfile.instance_tls_directives(
        lambda rel: _read_instance_file(path, host, rel))


def _refuse_caddy_tls(inst_id, inst):
    """Print why the instance's Caddy cannot be recreated, and return True,
    when its Caddyfile.site or Caddyfile.global has a tls directive."""
    found = _caddy_tls_directives(inst)
    if not found:
        return False
    print("Error: Instance '%s' %s." % (
        inst_id, canasta_caddyfile.tls_directives_problem(found)), file=sys.stderr)
    return True


def _refuse_pre_edge(inst_id, inst):
    """Print why the instance cannot start, and return True, when its
    docker-compose.yml predates the HAProxy edge."""
    compose = _read_instance_file(
        inst.get("path", ""), inst.get("host") or "localhost", "docker-compose.yml")
    if not canasta_edge_render.compose_predates_edge(compose or None):
        return False
    print("Error: %s" % canasta_edge_render.predates_edge_problem(inst_id), file=sys.stderr)
    return True


def _gather_instance_info(inst_id, inst):
    """Gather dir existence, wikis, and running status in one operation.

    For remote hosts this batches all checks into a single SSH call.
    Returns a details dict ready for _print_table.
    """
    host = inst.get("host") or "localhost"
    path = inst.get("path", "")
    orchestrator = inst.get("orchestrator", "compose")
    # Per-instance socket: many instances are gathered concurrently, so target
    # this one's rootless socket via a per-command DOCKER_HOST rather than the
    # process-global env another thread might read.
    docker_host = inst.get("dockerHost")
    qpath = _shell_quote(path)

    if _is_localhost(host):
        return _gather_local(inst_id, inst)

    if _is_k8s(inst):
        return _gather_k8s(inst_id, path, host)

    env_prefix = (
        "DOCKER_HOST=%s " % _shell_quote(docker_host) if docker_host else "")
    compose_ps = (
        env_prefix
        + " ".join(_shell_quote(a) for a in _compose_web_ps_argv(inst))
        + " 2>/dev/null")
    restart_count = env_prefix + " ".join(_shell_quote(a) for a in [
        _compose_web_runtime(inst), "inspect", "--format",
        _WEB_RESTART_COUNT_FORMAT])
    script = (
        "test -d %(p)s && echo DIR_OK || echo DIR_MISSING; "
        "echo '%(d)s'; "
        "cat %(p)s/config/wikis.yaml 2>/dev/null || echo WIKIS_MISSING; "
        "echo '%(d)s'; "
        "web_ps=$(" + compose_ps + "); "
        "[ -n \"$web_ps\" ] && echo \"$web_ps\"; "
        "echo '%(d)s'; "
        "test -f %(p)s/%(m)s && echo RESTORE_INTERRUPTED; "
        + _unfinished_pull_test(qpath) + " && echo PULL_UNFINISHED; true; "
        "echo '%(d)s'; "
        "echo \"$web_ps\" | while IFS='|' read -r cid cstate status; do "
        "case \"$status\" in " + _WEB_STARTING_CASE + ") "
        "echo \"$cid|$(" + restart_count + " \"$cid\" 2>/dev/null)\";; "
        "esac; done; true; "
        "echo '%(d)s'; "
        + _db_account_env_grep(qpath) + "; true"
    ) % {"p": qpath, "d": _SENTINEL, "m": RESTORE_MARKER}

    rc, stdout = _ssh_run(host, script)
    if rc == _SSH_CONN_FAILURE_RC:
        return _make_detail(inst_id, host, path, orchestrator, "UNREACHABLE",
                            [])
    if rc != 0 and not stdout.strip():
        return _make_detail(inst_id, host, path, orchestrator, "NOT FOUND", [])

    parts = stdout.split(_SENTINEL + "\n")
    dir_ok = parts[0].strip() == "DIR_OK" if len(parts) > 0 else False
    wikis_raw = parts[1] if len(parts) > 1 else ""
    running_raw = parts[2].strip() if len(parts) > 2 else ""
    flags = parts[3].split() if len(parts) > 3 else []
    interrupted = "RESTORE_INTERRUPTED" in flags
    pull_unfinished = "PULL_UNFINISHED" in flags
    restart_counts = _remote_restart_counts(parts[4] if len(parts) > 4 else "")
    db_env = _parse_db_account_env(parts[5] if len(parts) > 5 else "")

    wikis = []
    if dir_ok and wikis_raw.strip() != "WIKIS_MISSING":
        try:
            parsed = yaml.safe_load(wikis_raw)
            wikis = parsed.get("wikis", []) if parsed else []
        except yaml.YAMLError:
            pass

    status = (_compose_web_state(running_raw, restart_counts.get)
              if dir_ok else "NOT FOUND")

    return _make_detail(inst_id, host, path, orchestrator, status, wikis,
                       interrupted, pull_unfinished,
                       dir_ok and _wiki_db_move_pending(db_env, False))


def _gather_local(inst_id, inst):
    host = inst.get("host") or "localhost"
    path = inst.get("path", "")
    orchestrator = inst.get("orchestrator", "compose")
    dir_exists = os.path.isdir(path)
    wikis = _read_wikis(path, host) if dir_exists else []
    status = _web_state(inst_id, inst) if dir_exists else "NOT FOUND"

    interrupted = dir_exists and os.path.exists(
        os.path.join(path, RESTORE_MARKER))
    return _make_detail(inst_id, host, path, orchestrator, status, wikis,
                       interrupted,
                       dir_exists and _unfinished_pull(path, host) is not None,
                       dir_exists and _wiki_db_move_pending(
                           _read_env_file(path, host), _is_k8s(inst)))


def _gather_k8s(inst_id, path, host):
    if _is_localhost(host):
        dir_exists = _check_dir_exists(path, host)
        db_env = _read_env_file(path, host) if dir_exists else {}
    else:
        qpath = _shell_quote(path)
        rc, stdout = _ssh_run(host, "test -d %s || exit 1; %s; true" % (
            qpath, _db_account_env_grep(qpath)))
        if rc == _SSH_CONN_FAILURE_RC:
            return _make_detail(inst_id, host, path, "kubernetes",
                                "UNREACHABLE", [])
        dir_exists = rc == 0
        db_env = _parse_db_account_env(stdout) if dir_exists else {}
    wikis = _read_wikis(path, host) if dir_exists else []

    status = _web_state_k8s(inst_id, host) if dir_exists else "NOT FOUND"

    return _make_detail(inst_id, host, path, "kubernetes", status, wikis,
                       dir_exists and _read_restore_marker(path, host) is not None,
                       dir_exists and _unfinished_pull(path, host) is not None,
                       _wiki_db_move_pending(db_env, True))


def _make_detail(inst_id, host, path, orchestrator, status, wikis,
                 interrupted_restore=False, unfinished_pull=False,
                 db_move_pending=False):
    # An interrupted restore or an unfinished gitops pull leaves the instance
    # running on half-applied config, which otherwise reads here as plain
    # RUNNING.
    if interrupted_restore:
        status = "%s  [RESTORE INTERRUPTED]" % status
    if unfinished_pull:
        status = "%s  [GITOPS PULL UNFINISHED]" % status
    if db_move_pending:
        status = "%s  [DB ACCOUNT MOVE PENDING]" % status
    return {
        "id": inst_id,
        "host": host,
        "path": path,
        "orchestrator": orchestrator.upper(),
        "status": status,
        "wikis": wikis,
    }


_LIVENESS_LABELS = {
    WIKI_REACHABLE: "REACHABLE",
    WIKI_UNREACHABLE: "NOT REACHABLE",
    WIKI_INDETERMINATE: "UNKNOWN",
}


def _print_table(details):
    host_lengths = [len(d["host"]) for d in details] + [16]
    hw = max(host_lengths) + 2

    print("%-16s%-*s%s" % ("Canasta ID", hw, "Host", "Instance Path"))
    print("  %-14s%s" % ("Orchestrator", "Status"))
    print("  %-14s%s" % ("Wiki ID", "Wiki URL"))
    print("\u2500" * (16 + hw + 20))

    for i, d in enumerate(details):
        print(
            "%-16s%-*s%s" % (d["id"], hw, d["host"], d["path"])
        )
        print("  %-14s%s" % (d["orchestrator"], d["status"]))
        if d["wikis"]:
            for w in d["wikis"]:
                url = w.get("url") or ""
                if "/" not in url:
                    url = url + "/"
                liveness = w.get("liveness")
                if liveness:
                    url = "%s  [%s]" % (
                        url, _LIVENESS_LABELS.get(liveness, liveness)
                    )
                print("  %-14s%s" % (w.get("id", "?"), url))
        else:
            print("  (no wikis)")
        if i < len(details) - 1:
            print()


# --- hosts.yml registry (shared by host commands and SSH targeting) ---

def _hosts_yml_path():
    return os.path.join(_get_config_dir(), "hosts.yml")


def _read_hosts_yml():
    path = _hosts_yml_path()
    if not os.path.isfile(path):
        return None
    try:
        with open(path) as f:
            data = yaml.safe_load(f)
        return data if data else None
    except (OSError, yaml.YAMLError):
        return None


def _write_hosts_yml(data):
    path = _hosts_yml_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        yaml.dump(data, f, default_flow_style=False, sort_keys=False, indent=2)


# --- SSH target resolution + remote-file helpers (used widely) ---

def _resolve_ssh_target(host):
    """Map a registered host short name to its SSH target.

    If `host` matches an entry in hosts.yml, return user@host (or
    bare host if no ansible_user). Otherwise return `host` unchanged
    — the caller can rely on ~/.ssh/config to resolve it.
    """
    if not host or _is_localhost(host):
        return host
    data = _read_hosts_yml()
    if data is None:
        return host
    entry = (data.get("all", {}) or {}).get("hosts", {}).get(host) or {}
    target = entry.get("ansible_host") or host
    user = entry.get("ansible_user")
    return ("%s@%s" % (user, target)) if user else target


def _read_remote_or_local_file(path, host):
    """Read a file from localhost or a remote host. Returns content or
    None on error."""
    if _is_localhost(host):
        try:
            with open(path) as f:
                return f.read()
        except OSError as e:
            print("Error reading %s: %s" % (path, e), file=sys.stderr)
            return None
    rc, content = _ssh_run(host, "cat %s 2>/dev/null" % _shell_quote(path))
    if rc != 0:
        print("Error reading remote %s" % path, file=sys.stderr)
        return None
    return content


def _write_remote_or_local_file(path, host, content):
    """Write content to path on localhost or a remote host. Returns True
    on success."""
    if _is_localhost(host):
        try:
            with open(path, "w") as f:
                f.write(content)
            return True
        except OSError as e:
            print("Error writing %s: %s" % (path, e), file=sys.stderr)
            return False
    target = _resolve_ssh_target(host)
    ssh_cmd = ["ssh"] + _ssh_args() + [target, "cat > %s" % _shell_quote(path)]
    try:
        result = subprocess.run(
            ssh_cmd, input=content, text=True,
            capture_output=True, timeout=30,
        )
    except (subprocess.TimeoutExpired, OSError) as e:
        print("Error writing remote %s: %s" % (path, e), file=sys.stderr)
        return False
    if result.returncode != 0:
        print(
            "Error writing remote %s: %s"
            % (path, (result.stderr or "").strip()),
            file=sys.stderr,
        )
        return False
    return True
