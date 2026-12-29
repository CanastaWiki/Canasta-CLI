#!/usr/bin/env python3
"""Canasta CLI wrapper -- translates CLI invocations into ansible-playbook calls.

Reads command definitions from meta/command_definitions.yml and builds
argparse subcommands with proper type-aware flag parsing, replacing the
original bash wrapper script.
"""

import argparse
import datetime
import fcntl
import grp
import json
import os
import pwd
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile

import yaml


SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DEFINITIONS_PATH = os.path.join(SCRIPT_DIR, "meta", "command_definitions.yml")
CANASTA_YML = os.path.join(SCRIPT_DIR, "canasta.yml")
ANSIBLE_CFG = os.path.join(SCRIPT_DIR, "ansible.cfg")

# Exit codes a wrapping script can branch on. 0 success; 1 unexpected
# error; 2 usage error (argparse). 3 flags an expected precondition
# refusal — the target already exists — so CI can special-case it
# instead of treating it like a crash. 4 means the instance is busy.
EXIT_ALREADY_EXISTS = 3
# Another command that changes the same instance is still running.
EXIT_INSTANCE_BUSY = 4

# Registry-location and lookup helpers are shared with the
# canasta_registry Ansible module (which reads/writes conf.json), so the
# CLI and the module never disagree about where the registry lives. The
# helpers live under the role's module_utils dir; append it to the path
# so `import canasta_config` resolves the same file Ansible ships.
sys.path.append(os.path.join(SCRIPT_DIR, "roles", "common", "module_utils"))
import canasta_config  # noqa: E402
from direct_commands._helpers import (  # noqa: E402
    forward_agent_option,
    _compose_profile_args,
    _install_repair_commands,
    _is_k8s,
    _is_local_target,
    _k8s_first_live_pod,
    _read_env,
    _read_env_file,
    _read_registry,
    K8S_POD_JSONPATH,
    K8S_POD_PICK_SHELL,
    _resolve_compose_cmd,
)

# Ensure Ansible uses the repo's config regardless of working directory
os.environ.setdefault("ANSIBLE_CONFIG", ANSIBLE_CFG)


def _ca_bundle_override(environ, verify_paths, path_exists, certifi_where):
    """Decide whether to point SSL_CERT_FILE at certifi's CA bundle.

    Returns the certifi bundle path when the interpreter has no usable
    system CA store, or None to leave the environment untouched.

    python.org's macOS Python ships without a working CA store, so the
    venv's `ansible-galaxy` fails to verify TLS to galaxy.ansible.com with
    CERTIFICATE_VERIFY_FAILED. We fall back to certifi, but only when:
      * the user hasn't set SSL_CERT_FILE themselves (corporate CA / custom
        trust store wins), and
      * the interpreter has no usable system CA store — so Linux and
        Homebrew Python, which verify against the OS trust store, are left
        alone (avoids overriding a system store that trusts internal CAs).

    `certifi_where` is passed in as a callable so the policy stays pure and
    import-free for unit tests.
    """
    if environ.get("SSL_CERT_FILE"):
        return None
    cafile = verify_paths.cafile
    capath = verify_paths.capath
    if (cafile and path_exists(cafile)) or (capath and path_exists(capath)):
        return None
    return certifi_where()


def _ensure_ca_bundle():
    """Export SSL_CERT_FILE/REQUESTS_CA_BUNDLE for interpreters lacking a
    system CA store (see _ca_bundle_override). No-op on Linux / when the
    user configured their own bundle, and silently skipped if certifi isn't
    installed yet (e.g. before the first dependency refresh)."""
    try:
        import ssl
        import certifi
    except ImportError:
        return
    override = _ca_bundle_override(
        os.environ, ssl.get_default_verify_paths(), os.path.exists, certifi.where
    )
    if override:
        os.environ["SSL_CERT_FILE"] = override
        os.environ.setdefault("REQUESTS_CA_BUNDLE", override)


_ensure_ca_bundle()

# Commands that have subcommands (e.g., "config get" -> "config_get")
SUBCOMMAND_GROUPS = {
    "config": ["get", "set", "unset", "refresh-template"],
    "extension": ["list", "enable", "disable", "set-version", "add", "remove"],
    "skin": ["list", "enable", "disable", "add", "remove"],
    "maintenance": ["update", "script", "extension", "exec"],
    "crowdsec": [
        "bouncer-enroll", "console-enroll", "reload",
        "status", "scenarios", "alerts", "metrics",
        "ban", "unban",
    ],
    "devmode": ["enable", "disable"],
    "sitemap": ["generate", "remove"],
    "backup": [
        "init", "list", "create", "restore", "delete",
        "unlock", "files", "check", "diff", "purge",
    ],
    "gitops": [
        "init", "join", "add", "rm", "push", "pull", "resolve",
        "status", "diff", "fix-submodules", "sync", "set-role",
        "remove-host",
    ],
    "storage": ["setup", "list"],
    "host": ["add", "remove", "list"],
    "argocd": ["ui", "password", "apps"],
    "sidecar": ["add", "list", "remove", "migrate"],
    "schedule": ["add", "list", "remove", "run"],
    "image": [
        "push", "prune", "build-args", "set-build-arg", "unset-build-arg",
    ],
}

# Nested subcommand groups (backup schedule set|list|remove)
NESTED_SUBCOMMAND_GROUPS = {
    "backup": {
        "schedule": ["set", "list", "remove"],
        "databases": ["add", "remove", "list"],
    },
    "storage": {
        "setup": ["nfs", "efs"],
    },
}


def _hostname_hint(value):
    """Extra guidance when a rejected hostname carries a scheme or a port —
    the most common reason --domain-name validation fails (users expect to
    pass a URL or host:port). Ports/schemes are configured elsewhere."""
    text = str(value)
    if "://" in text or re.search(r":[0-9]+$", text):
        return (
            " Do not include a scheme or port here: pass --domain-name as a "
            "bare hostname (e.g. 'example.com') and set HTTP_PORT/HTTPS_PORT "
            "(and TLS_MODE=off for plain HTTP) in your .env file."
        )
    return ""


# Named regex validators for parameters tagged with `validator: <name>`
# in meta/command_definitions.yml. Each entry is
# (compiled_regex, error_template[, hint_fn]). The error template is
# appended after the offending value, e.g.
# "Error: --domain-name 'foo' is not a valid hostname …". The optional
# hint_fn(value) returns extra, value-specific guidance to append.
#
# Validation runs after argparse but before any Ansible invocation, so
# bad values fail in milliseconds instead of after Argo CD/helm/image
# pull steps have already done work.
_VALIDATORS = {
    # RFC 1123 subdomain. Same regex k8s uses to validate
    # Ingress.spec.rules[].host. Lowercase letters/digits, '-' and '.'
    # only; each label starts and ends with an alphanumeric character.
    "hostname": (
        re.compile(
            r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?"
            r"(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*$"
        ),
        "is not a valid hostname. Expected lowercase letters, digits, "
        "'-' and '.' only, with each label starting and ending with an "
        "alphanumeric character (e.g. 'example.com').",
        _hostname_hint,
    ),
    # Docker image reference without a registry host: repository path
    # components per the distribution spec, plus an optional tag. The
    # registry host is not accepted — image push prepends the in-cluster
    # registry's address itself.
    "image_ref": (
        re.compile(
            r"^[a-z0-9]+((\.|_|__|-+)[a-z0-9]+)*"
            r"(/[a-z0-9]+((\.|_|__|-+)[a-z0-9]+)*)*"
            r"(:[A-Za-z0-9_][A-Za-z0-9._-]{0,127})?$"
        ),
        "is not a valid image name. Expected a lowercase repository name "
        "with an optional :tag (e.g. 'myapp-elasticsearch' or "
        "'custom-web:v2'), without a registry host.",
    ),
    # restic reads a comma as a separator between tags.
    "backup_tag": (
        re.compile(r"^[A-Za-z0-9_.:-]+$"),
        "is not a valid backup tag. Expected letters, digits, '_', '.', "
        "':' and '-' only (e.g. 'before-upgrade').",
    ),
}


# Parameter validation runs at two layers by design. These functions are
# the CLI's fast-fail half: they run after argparse but before any Ansible
# work, so a typo (comma-vs-period domain, a missing required_unless
# partner) fails in milliseconds instead of after Argo CD/helm/image-pull
# steps have already done work. The playbook re-validates the same
# command_definitions.yml metadata in roles/common/tasks/validate_params.yml
# so values that bypass the CLI (CANASTA_FORCE_ANSIBLE, a raw
# ansible-playbook run) are still caught. Both layers read the same
# definition fields; neither is authoritative alone. Each function returns
# a list of (exit_code, message) so the caller decides how to surface them.


def _validate_required_unless(cmd_def, get_value):
    """Flag params whose required_unless partner is also unset."""
    errors = []
    for param in cmd_def.get("parameters", []):
        ru = param.get("required_unless")
        if not ru:
            continue
        if not get_value(param["name"]) and not get_value(ru):
            errors.append((
                1,
                "Error: --%s is required unless --%s is provided"
                % (param["name"].replace("_", "-"), ru.replace("_", "-")),
            ))
    return errors


def _validate_orchestrator_only(cmd_def, get_value):
    """Flag params restricted to one orchestrator when another is selected."""
    errors = []
    orchestrator = get_value("orchestrator")
    if not orchestrator:
        return errors
    for param in cmd_def.get("parameters", []):
        orch_only = param.get("orchestrator_only")
        if not orch_only:
            continue
        value = get_value(param["name"])
        if value is None or value == param.get("default"):
            continue
        if orchestrator != orch_only:
            errors.append((
                1,
                "Error: --%s can only be used with --orchestrator %s"
                % (param["name"].replace("_", "-"), orch_only),
            ))
    return errors


def _validate_mutual_exclusion(cmd_def, get_value):
    """Flag params set together with their declared mutual_exclusion partner.

    Both partners typically declare the relationship, so the conflicting
    pair is reported once (keyed on the sorted name pair).
    """
    errors = []
    params_by_name = {p["name"]: p for p in cmd_def.get("parameters", [])}

    def _is_set(param):
        if param is None:
            return False
        value = get_value(param["name"])
        if value is None or value == "":
            return False
        # A param left at its default (e.g. a bool flag not passed) is
        # not "provided" and so does not conflict.
        return value != param.get("default")

    seen = set()
    for param in cmd_def.get("parameters", []):
        partner_name = param.get("mutual_exclusion")
        if not partner_name:
            continue
        pair = tuple(sorted((param["name"], partner_name)))
        if pair in seen:
            continue
        if _is_set(param) and _is_set(params_by_name.get(partner_name)):
            seen.add(pair)
            errors.append((
                1,
                "Error: --%s cannot be combined with --%s"
                % (pair[0].replace("_", "-"), pair[1].replace("_", "-")),
            ))
    return errors


def _validate_named_validators(cmd_def, get_value, validators=None):
    """Check params tagged `validator: <name>` against the named regex.

    An unknown validator name is a bug in command_definitions.yml, not a
    user error, so it surfaces as an internal error (exit 2).
    """
    if validators is None:
        validators = _VALIDATORS
    errors = []
    for param in cmd_def.get("parameters", []):
        validator_name = param.get("validator")
        if not validator_name:
            continue
        value = get_value(param["name"])
        if value is None or value == "":
            continue
        validator = validators.get(validator_name)
        if validator is None:
            errors.append((
                2,
                "Internal error: parameter '%s' references unknown "
                "validator '%s'" % (param["name"], validator_name),
            ))
            continue
        regex, error_template = validator[0], validator[1]
        hint_fn = validator[2] if len(validator) > 2 else None
        if not regex.match(str(value)):
            hint = hint_fn(value) if hint_fn else ""
            errors.append((
                1,
                "Error: --%s %r %s%s"
                % (
                    param["name"].replace("_", "-"),
                    str(value),
                    error_template,
                    hint,
                ),
            ))
    return errors


def collect_cli_param_errors(cmd_def, args):
    """Run the CLI-layer parameter validations and return a list of
    (exit_code, message) tuples, in evaluation order. Empty when valid.

    `args` is the parsed argparse Namespace; orchestrator-alias
    normalization (k8s -> kubernetes) is expected to have run already.
    """
    def get_value(name):
        return getattr(args, name, None)

    return (
        _validate_required_unless(cmd_def, get_value)
        + _validate_orchestrator_only(cmd_def, get_value)
        + _validate_mutual_exclusion(cmd_def, get_value)
        + _validate_named_validators(cmd_def, get_value)
    )


def load_definitions():
    """Load command definitions from YAML."""
    try:
        with open(DEFINITIONS_PATH) as f:
            return yaml.safe_load(f)
    except FileNotFoundError:
        print("Error: Command definitions not found at %s" % DEFINITIONS_PATH,
              file=sys.stderr)
        sys.exit(1)
    except yaml.YAMLError as e:
        print("Error: Failed to parse %s: %s" % (DEFINITIONS_PATH, e),
              file=sys.stderr)
        sys.exit(1)


def find_ansible_playbook():
    """Find the ansible-playbook executable."""
    venv_path = os.path.join(SCRIPT_DIR, ".venv", "bin", "ansible-playbook")
    if os.path.isfile(venv_path) and os.access(venv_path, os.X_OK):
        return venv_path
    system_path = shutil.which("ansible-playbook")
    if system_path:
        return system_path
    print(
        "Error: ansible-playbook not found. Install Ansible or run:\n"
        "  python3 -m venv .venv && .venv/bin/pip install -r requirements.txt",
        file=sys.stderr,
    )
    sys.exit(1)


_RELEASE_TAG_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")


def _pick_latest_release_tag(tags, max_major=None):
    """Return the highest strict vX.Y.Z tag from `tags`, or None.

    Pre-releases (e.g. v5.0.0-rc1) and non-version tags are ignored so we
    only ever move to a real release. Comparison is by numeric (major,
    minor, patch) tuple, not lexical, so v4.0.10 sorts above v4.0.9.

    When `max_major` is set, tags whose major exceeds it are skipped, so
    the result never crosses into a higher major version than the caller
    permits (the default `canasta upgrade` stays within the current major).
    """
    best = None
    best_key = None
    for tag in tags:
        m = _RELEASE_TAG_RE.match(tag.strip())
        if not m:
            continue
        key = tuple(int(p) for p in m.groups())
        if max_major is not None and key[0] > max_major:
            continue
        if best_key is None or key > best_key:
            best, best_key = tag.strip(), key
    return best


def _version_major(version):
    """Return the integer major component of a vX.Y.Z / X.Y.Z string, or None."""
    m = re.match(r"^v?(\d+)\.", version.strip())
    return int(m.group(1)) if m else None


def _wrapper_target_major():
    """The major CANASTA_MAJOR_STEP names when it is above this CLI's own
    major, which only the canasta-docker wrapper sets, else None."""
    value = os.environ.get("CANASTA_MAJOR_STEP", "")
    if not value.isdigit():
        return None
    try:
        with open(os.path.join(SCRIPT_DIR, "VERSION")) as f:
            installed = _version_major(f.read())
    except OSError:
        installed = None
    if installed is None or int(value) <= installed:
        return None
    return int(value)


def _self_update_target(git, dev, allow_major, current_version):
    """The ref to move to and a hint about a newer major, or None (after
    saying why) when there is no release to move to."""
    # Resolve the ref this run should move to: head of main for --dev, or
    # the latest release tag otherwise. The release pick is capped to the
    # current major so 'canasta upgrade' never crosses a major boundary;
    # --allow-major (allow_major=True) lifts the cap to the latest overall.
    major_hint = ""
    if dev:
        target_ref = "origin/main"
        # The head of main is one release line; --dev never moves an
        # install to another major, which would skip the checks
        # 'upgrade --allow-major' runs before a major move.
        dev_version = git(["show", target_ref + ":VERSION"],
                          timeout=5).stdout.strip()
        dev_major = _version_major(dev_version)
        current_major = _version_major(current_version)
        if dev_major is None or dev_major != current_major:
            print(
                "WARNING: self-update skipped — the development branch "
                "(head of main) is version %s, and this CLI is version %s. "
                "--dev stays within the installed major, so the CLI was "
                "not moved." % (dev_version or "unknown", current_version),
                file=sys.stderr,
            )
            return None
    else:
        tags = git(["tag", "-l", "v*"], timeout=10).stdout.split()
        max_major = None if allow_major else _version_major(current_version)
        target_ref = _pick_latest_release_tag(tags, max_major=max_major)
        latest_overall = _pick_latest_release_tag(tags)
        if target_ref is None:
            if latest_overall is not None:
                # Tags exist but all sit above the current major and the cap
                # is in effect — point the operator at --allow-major.
                print(
                    "WARNING: self-update skipped — no release found at or "
                    "below the current major (v%s.x); the latest release is "
                    "%s.\nRun 'canasta upgrade --allow-major' to move to it "
                    "(may include breaking changes), or 'canasta upgrade "
                    "--dev' to track the development branch."
                    % (max_major, latest_overall),
                    file=sys.stderr,
                )
            else:
                print(
                    "WARNING: self-update skipped — no release tags found.\n"
                    "Use 'canasta upgrade --dev' to track the development "
                    "branch (head of main) instead.",
                    file=sys.stderr,
                )
            return None
        if latest_overall and latest_overall != target_ref:
            # A newer release exists beyond the current-major cap.
            major_hint = (
                "\nA newer major release (%s) is available. Run 'canasta "
                "upgrade --allow-major' to move to it (may include breaking "
                "changes)." % latest_overall
            )
    return target_ref, major_hint


def _self_update_dry_run(target_ref, target_commit, current_commit,
                         current_version):
    print(
        "Dry run - would update Canasta CLI from %s (%s) to %s (%s). "
        "This preview uses the installed version."
        % (current_version, current_commit, target_ref, target_commit)
    )


def _self_update_move(git, repo, dev, target_ref, current_commit,
                      current_version, major_hint, dry_run=False):
    """Move the checkout to target_ref and return git's stderr from the
    move. None (after saying why) when it is already current, the move
    failed, or dry_run says what the move would be instead."""
    target_commit = git(
        ["rev-parse", "--short", target_ref], timeout=5,
    ).stdout.strip()

    if dev:
        on_main = git(
            ["rev-parse", "--abbrev-ref", "HEAD"], timeout=5,
        ).stdout.strip() == "main"
        # Already on main at origin/main? Nothing to do. (Require being on
        # the main branch so a prior release upgrade's detached HEAD still
        # switches back.)
        if target_commit and target_commit == current_commit and on_main:
            print(
                "Canasta CLI is already up to date "
                "(version %s, commit %s, dev (main))."
                % (current_version, current_commit)
            )
            return None
        if dry_run:
            _self_update_dry_run(target_ref, target_commit, current_commit,
                                 current_version)
            return None
        # Restore the main branch first — a previous release upgrade may
        # have left a detached HEAD at a tag — then fast-forward.
        co = git(["checkout", "main"], timeout=30)
        pull = git(["pull", "--ff-only", "origin", "main"], timeout=60)
        move_failed = co.returncode != 0 or pull.returncode != 0
        stderr = (co.stderr or "") + (pull.stderr or "")
    else:
        # Release channel: only ever move forward. If the latest release
        # tag is already contained in HEAD — we're sitting on it, or on a
        # newer development build — checking it out would be a downgrade,
        # so stay put. 'canasta upgrade' must never travel backward in time.
        contained = git(
            ["merge-base", "--is-ancestor", target_ref, "HEAD"], timeout=5,
        ).returncode == 0
        if contained:
            if target_commit == current_commit:
                print(
                    "Canasta CLI is already up to date "
                    "(version %s, commit %s, release %s).%s"
                    % (current_version, current_commit, target_ref, major_hint)
                )
            else:
                print(
                    "Canasta CLI is already ahead of the latest release "
                    "(%s); keeping the current build (version %s, commit %s) "
                    "rather than moving backward.\nUse 'canasta upgrade --dev' "
                    "to keep tracking development builds, or re-run the "
                    "installer at https://get.canasta.wiki to return to the "
                    "latest release.%s"
                    % (target_ref, current_version, current_commit, major_hint)
                )
            return None
        # HEAD is behind the latest release (or on a divergent line that
        # doesn't contain it) — move to the release tag.
        if dry_run:
            _self_update_dry_run(target_ref, target_commit, current_commit,
                                 current_version)
            return None
        co = git(["checkout", target_ref], timeout=60)
        move_failed = co.returncode != 0
        stderr = co.stderr or ""

    if move_failed:
        print(
            "Could not move to %s "
            "(local checkout may have uncommitted changes or have "
            "diverged).\nResolve manually in %s (e.g. check 'git status')."
            % (target_ref, repo),
            file=sys.stderr,
        )
        return None
    return stderr


def _self_update_changed_files(git):
    """`git status --porcelain` lines for tracked files whose working copy
    differs from HEAD; empty when the tree is complete or git cannot say."""
    st = git(["status", "--porcelain", "--untracked-files=no"], timeout=30)
    if st.returncode != 0:
        return []
    return [line for line in st.stdout.splitlines() if line.strip()]


def _install_group_shared(repo):
    """True for the system install, shared by members of group canasta."""
    try:
        return grp.getgrgid(os.stat(repo).st_gid).gr_name == "canasta"
    except (OSError, KeyError):
        return False


def _install_walk(repo):
    """os.walk over the install, leaving out its virtualenv, which pip
    manages."""
    for root, dirs, files in os.walk(repo):
        if root == repo and ".venv" in dirs:
            dirs.remove(".venv")
        yield root, dirs, files


def _unwritable_dirs(repo):
    return [root for root, _, _ in _install_walk(repo)
            if not os.access(root, os.W_OK)]


def _repair_shared_install(repo):
    """As root, give everything in the shared install group canasta and
    group write, and every directory setgid, so nothing root created
    blocks the members' next update."""
    try:
        gid = grp.getgrnam("canasta").gr_gid
    except KeyError:
        return
    objects = os.path.join(repo, ".git", "objects")
    repaired = False
    try:
        for root, _, files in _install_walk(repo):
            # git's loose objects and Python's bytecode are written
            # read-only or 644 on purpose and replaced through their
            # directory, so their own modes stay as written.
            keep_file_modes = (
                root == objects or root.startswith(objects + os.sep)
                or "__pycache__" in root.split(os.sep)
            )
            for path in [root] + [os.path.join(root, f) for f in files]:
                st = os.lstat(path)
                if stat.S_ISLNK(st.st_mode):
                    continue
                mode = stat.S_IMODE(st.st_mode)
                if stat.S_ISDIR(st.st_mode):
                    mode |= stat.S_IWGRP | stat.S_ISGID
                elif not keep_file_modes:
                    mode |= stat.S_IWGRP
                # chown can clear the setgid bit, so chmod after it.
                if st.st_gid != gid:
                    os.chown(path, -1, gid)
                    os.chmod(path, mode)
                    repaired = True
                elif mode != stat.S_IMODE(st.st_mode):
                    os.chmod(path, mode)
                    repaired = True
    except OSError as e:
        print("Warning: could not repair the permissions of %s: %s"
              % (repo, e), file=sys.stderr)
        return
    if repaired:
        print("Repaired group ownership and permissions of %s." % repo)


def _in_group(name):
    try:
        gid = grp.getgrnam(name).gr_gid
    except KeyError:
        return False
    return gid == os.getegid() or gid in os.getgroups()


def _self_update_incomplete(repo, headline, details):
    """Report a native install whose files do not match its checkout,
    with the commands that repair it, and exit."""
    group_shared = _install_group_shared(repo)
    user = pwd.getpwuid(os.getuid()).pw_name
    shown = ["  " + d for d in details[:10]]
    if len(details) > 10:
        shown.append("  ... and %d more" % (len(details) - 10))
    msg = "Error: %s\n%s\n" % (headline, "\n".join(shown))
    if group_shared and os.geteuid() != 0 and not _in_group("canasta"):
        msg += (
            "You are not in the 'canasta' group. Add yourself with "
            "'sudo usermod -aG canasta %s' and log out and back in first.\n"
            % user
        )
    msg += "Repair the install, then re-run the command:\n%s" % "\n".join(
        "  " + c for c in _install_repair_commands(repo, group_shared, user))
    print(msg, file=sys.stderr)
    sys.exit(1)


def _self_update_record_build(git, repo):
    """Write BUILD_COMMIT/BUILD_DATE for the new checkout; return its
    (version, short commit)."""
    new_commit = git(
        ["rev-parse", "--short", "HEAD"], timeout=5,
    ).stdout.strip() or "unknown"
    new_date = git(
        ["log", "-1", "--format=%cd",
         "--date=format:%Y-%m-%d %H:%M:%S"],
        timeout=5,
    ).stdout.strip() or "unknown"
    try:
        with open(os.path.join(repo, "VERSION")) as f:
            new_version = f.read().strip()
    except OSError:
        new_version = "unknown"

    # BUILD_COMMIT/BUILD_DATE drive `canasta version` output for
    # native installs. Update them in lockstep with the pull so a
    # subsequent `canasta version` reflects the just-pulled commit.
    for filename, value in (
        ("BUILD_COMMIT", new_commit),
        ("BUILD_DATE", new_date),
    ):
        try:
            with open(os.path.join(repo, filename), "w") as f:
                f.write(value + "\n")
        except OSError as e:
            print(
                "Warning: could not update %s: %s" % (filename, e),
                file=sys.stderr,
            )
    return new_version, new_commit


def _self_update_refresh_deps(repo, umask=-1):
    """Reinstall Python requirements and Ansible collections; False when
    either failed (already reported)."""
    # Refresh Python and Ansible deps in case requirements.txt or
    # requirements.yml was bumped in the pull. Without this, dep pins
    # added to the new code don't actually land — operators see new
    # code with stale collections (Helm 4 / kubernetes.core 6.4 was
    # the last instance) and hit cryptic playbook errors.
    def _refresh_deps(label, cmd, timeout):
        try:
            subprocess.run(cmd, check=True, timeout=timeout, umask=umask)
            return True
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired,
                OSError) as e:
            print(
                "Warning: %s failed (%s).\nRe-run manually:\n  %s"
                % (label, e, " ".join(cmd)),
                file=sys.stderr,
            )
            return False

    pip_ok = _refresh_deps(
        "pip install -r requirements.txt",
        [sys.executable, "-m", "pip", "install", "--quiet",
         "-r", os.path.join(repo, "requirements.txt")],
        timeout=180,
    )
    galaxy = os.path.join(os.path.dirname(sys.executable), "ansible-galaxy")
    galaxy_ok = _refresh_deps(
        "ansible-galaxy collection install",
        [galaxy, "collection", "install", "--upgrade",
         "-r", os.path.join(repo, "requirements.yml")],
        timeout=300,
    )
    return pip_ok and galaxy_ok


def _self_update_reexec(marker="CANASTA_SELF_UPDATED"):
    """Restart this command in a fresh process on the new code.

    The re-exec'd process normally skips the update (CANASTA_SELF_UPDATED).
    After the step to the latest release of the current major it runs the
    update again instead (CANASTA_MAJOR_STEP), to go on to the new major.
    """
    # The pull just rewrote this process's own ansible roles, modules,
    # and module_utils on disk. Continuing to ansible-playbook in the
    # very process that did the pulling intermittently fails to resolve
    # a freshly written module_utils. Re-exec the CLI so the rest of the
    # command runs in a clean process against fully-settled code;
    # the CANASTA_SELF_UPDATED guard at the top of self_update_cli stops
    # the re-exec'd process from looping back through the update.
    os.environ[marker] = "1"
    sys.stdout.flush()
    sys.stderr.flush()
    os.execv(
        sys.executable,
        [sys.executable, os.path.abspath(__file__)] + sys.argv[1:],
    )


def self_update_cli(dev=False, allow_major=False, dry_run=False,
                    before_major=None):
    """Update the CLI code before invoking ansible-playbook.

    By default the CLI moves to the latest released version that does not
    cross into a higher major than the one currently installed — the
    highest vX.Y.Z git tag whose major matches the current VERSION — via a
    detached checkout. Pass ``allow_major=True`` to lift that cap and move
    to the latest release overall (which may be a new major with breaking
    changes). Pass ``dev=True`` to instead track the head of main
    (``git checkout main && git pull --ff-only``); ``allow_major`` has no
    effect with ``dev``. With ``dry_run=True`` the checkout is not moved:
    it reports the version it would move to, and the command runs on the
    installed code.

    A move to a higher major goes through the latest release of the
    current major first: the CLI moves there and runs again, so the
    checks before the major move are always the newest ones. Then
    ``before_major(target_major)`` runs (it upgrades the instances on
    that release and checks them for the new major), and the move goes
    ahead only if it returns True. A dry run moves nothing, and runs
    ``before_major`` only for its report.
    Release tags are used rather than the GitHub Releases API because the
    Releases API deliberately keeps v3.7.0 as 'latest' for legacy clients
    (see .github/workflows/docker.yml).

    Runs in the canasta.py process (i.e. before os.execvp swaps in
    ansible-playbook), so any changes the move lands on disk —
    ansible.cfg, module_utils, modules, playbook tasks — are visible
    to the ansible-playbook process from its very first config load.
    Used to live as the first task of upgrade.yml itself, but loading
    ansible.cfg at startup means an in-flight cfg change between
    pre- and post-move state would silently make ansible-playbook
    keep using stale values.

    Docker installs (no .git in the script dir) are no-ops here: the
    canasta-docker wrapper has already pulled the image before this
    process started.
    """
    if os.environ.get("CANASTA_SELF_UPDATED"):
        # This process is the re-exec spawned by the first invocation
        # after it pulled (see _self_update_reexec).
        # The code on disk is already current and settled, so skip the
        # update check entirely — including its "already up to date"
        # line — and let this fresh process run the command.
        return

    repo = SCRIPT_DIR
    if not os.path.isdir(os.path.join(repo, ".git")):
        return  # Docker install — image pull happened in the wrapper.

    # In the shared install, what the update creates must stay writable
    # by the other members of group canasta whatever this user's umask;
    # the setgid directories give it the group.
    shared = _install_group_shared(repo)
    umask = 0o002 if shared else -1
    if shared and os.geteuid() == 0:
        _repair_shared_install(repo)

    def _git(args, timeout=30, check=False):
        return subprocess.run(
            ["git"] + args, cwd=repo,
            capture_output=True, text=True, timeout=timeout, check=check,
            umask=umask,
        )

    try:
        current_commit = _git(
            ["rev-parse", "--short", "HEAD"], timeout=5, check=True,
        ).stdout.strip()
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired,
            OSError) as e:
        print("Warning: could not check current commit: %s" % e,
              file=sys.stderr)
        return

    try:
        with open(os.path.join(repo, "VERSION")) as f:
            current_version = f.read().strip()
    except OSError:
        current_version = "unknown"

    # BUILD_COMMIT is written only by the installer and by this update, so
    # its presence tells a self-update-managed install from a developer's
    # clone, whose local edits are its own business.
    managed = os.path.isfile(os.path.join(repo, "BUILD_COMMIT"))
    # A member of group canasta who cannot write a directory of the shared
    # install has a damaged install; a non-member is told how to join when
    # the fetch below fails.
    if shared and os.geteuid() != 0 and _in_group("canasta"):
        unwritable = _unwritable_dirs(repo)
        if unwritable:
            _self_update_incomplete(
                repo,
                "you cannot write these directories of the Canasta CLI "
                "install at %s, so it cannot be updated:" % repo,
                unwritable,
            )
    if managed:
        changed = _self_update_changed_files(_git)
        if changed:
            _self_update_incomplete(
                repo,
                "the Canasta CLI install at %s is incomplete; these files "
                "do not match version %s (commit %s):"
                % (repo, current_version, current_commit),
                changed,
            )

    try:
        _git(["fetch", "--tags", "origin"], check=True)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired,
            OSError) as e:
        # `e.stderr` is bytes/None on TimeoutExpired/OSError — guard.
        detail = (getattr(e, "stderr", "") or str(e)).strip()
        msg = (
            "WARNING: self-update skipped — could not fetch from origin "
            "(%s).\nThe CLI was NOT updated; this run uses the existing "
            "version (%s, %s)." % (detail, current_version, current_commit)
        )
        if "ermission denied" in detail:
            msg += (
                "\nThe install dir (%s) is not writable by you — you are "
                "likely not in the 'canasta' group. Fix with:\n"
                "  sudo usermod -aG canasta $(id -un)\n"
                "then log out and back in (or run 'newgrp canasta') and "
                "re-run." % repo
            )
        print(msg, file=sys.stderr)
        return

    target = _self_update_target(_git, dev, allow_major, current_version)
    if target is None:
        return
    target_ref, major_hint = target
    marker = "CANASTA_SELF_UPDATED"

    current_major = _version_major(current_version)
    target_major = _version_major(target_ref)
    if (not dev and current_major is not None and target_major is not None
            and target_major > current_major):
        step_ref = _major_step_ref(_git, current_major)
        if step_ref and not dry_run and not os.environ.get("CANASTA_MAJOR_STEP"):
            print("Moving to %s, the latest %d.x release, before %s."
                  % (step_ref, current_major, target_ref))
            target_ref, major_hint, marker = step_ref, "", "CANASTA_MAJOR_STEP"
        else:
            if step_ref and dry_run:
                print("The checks below are this version's (%s); the upgrade "
                      "runs those of %s, the latest %d.x release."
                      % (current_version, step_ref, current_major))
            ok = before_major is None or before_major(target_major)
            if not ok and not dry_run:
                print("Canasta CLI stays on %s, and no instance moved to %d.x."
                      % (current_version, target_major), file=sys.stderr)
                sys.exit(1)

    move_stderr = _self_update_move(_git, repo, dev, target_ref,
                                    current_commit, current_version,
                                    major_hint, dry_run)
    if move_stderr is None:
        return
    # git checkout exits 0 even when it could not write some files, so a
    # complete move is judged by the tree, not the exit code.
    changed = _self_update_changed_files(_git) if managed else []

    # Recorded and refreshed even for an incomplete move: HEAD has moved,
    # and once repaired the next run finds it up to date and does neither.
    new_version, new_commit = _self_update_record_build(_git, repo)
    deps_ok = _self_update_refresh_deps(repo, umask)

    if changed:
        errors = [
            line for line in move_stderr.splitlines()
            if line.startswith(("error:", "fatal:"))
        ]
        _self_update_incomplete(
            repo,
            "the update to %s is incomplete; git could not write these "
            "files in %s:" % (target_ref, repo),
            errors or changed,
        )

    print(
        "Updated Canasta CLI from %s (%s) to %s (%s).%s"
        % (current_version, current_commit, new_version, new_commit, major_hint)
    )
    if not deps_ok:
        print(
            "Error: the CLI's dependencies could not be installed; see above. "
            "No instance was upgraded. Run the commands above once their "
            "errors are fixed, then run the upgrade again.",
            file=sys.stderr,
        )
        sys.exit(1)

    _self_update_reexec(marker)


def _major_step_ref(git, current_major):
    """The latest release of `current_major` when the checkout is behind
    it, else None."""
    tags = git(["tag", "-l", "v*"], timeout=10).stdout.split()
    step_ref = _pick_latest_release_tag(tags, max_major=current_major)
    if step_ref is None:
        return None
    contained = git(
        ["merge-base", "--is-ancestor", step_ref, "HEAD"], timeout=5,
    ).returncode == 0
    return None if contained else step_ref


def internal_name(display_name):
    """Convert display command name to internal name (e.g., 'fix-submodules' -> 'fix_submodules')."""
    return display_name.replace("-", "_")


def display_name(internal):
    """Convert internal name to display name (e.g., 'fix_submodules' -> 'fix-submodules')."""
    return internal.replace("_", "-")


_REMAINDER_HOIST_FLAGS = {
    "-w": "wiki", "--wiki": "wiki",
    "-i": "id", "--id": "id",
}


def hoist_flags_from_remainder(args):
    """Lift canasta subcommand flags out of a REMAINDER positional.

    Example: ``canasta maintenance script showJobs.php -w main`` — argparse
    sees ``showJobs.php`` as the first positional of ``script_args``
    (nargs=REMAINDER), so ``-w main`` gets eaten into the list instead of
    being recognized as the ``--wiki`` flag. Walk the list and lift any
    recognized flag (``-w``/``--wiki``, ``-i``/``--id``, or the single-token
    ``--wiki=X``/``--id=X``) plus its value out, setting the corresponding
    attribute on ``args`` if unset.

    Only applies to REMAINDER positionals (list values). Passthrough args
    supplied after ``--`` arrive as a pre-joined string and are not
    rewritten here — users who need a literal ``-w`` passed through to the
    inner script can use ``--`` explicitly.
    """
    for pos_name in ("script_args", "exec_args"):
        val = getattr(args, pos_name, None)
        if not isinstance(val, list):
            continue
        new_args = []
        i = 0
        while i < len(val):
            tok = val[i]
            flag, eq, inline = tok.partition("=")
            if eq and flag.startswith("--"):
                dest = _REMAINDER_HOIST_FLAGS.get(flag)
                if (dest and hasattr(args, dest)
                        and not getattr(args, dest, None)):
                    setattr(args, dest, inline)
                    i += 1
                    continue
                new_args.append(tok)
                i += 1
                continue
            dest = _REMAINDER_HOIST_FLAGS.get(tok)
            # Hoist only when the canasta flag isn't already set. If the user
            # typed the flag twice, preserve the second occurrence in the
            # positional list so it can be passed through to the inner script.
            # A flag the command does not define (maintenance exec has no
            # --wiki) belongs to the inner command and stays in the list.
            if (dest and hasattr(args, dest) and i + 1 < len(val)
                    and not getattr(args, dest, None)):
                setattr(args, dest, val[i + 1])
                i += 2
                continue
            new_args.append(tok)
            i += 1
        setattr(args, pos_name, new_args)


class _DynamicChoices:
    """argparse choices that accept a fixed list plus a prefix pattern.

    Used for `canasta install` where the base packages are fixed
    (docker, podman, etc.) but `uv:<tool>` is an open-ended prefix
    (e.g. `uv:podman-compose`).  argparse calls `__contains__` for
    validation and `__iter__` for --help output.

    `pattern`, when given, constrains the tail after the prefix. It
    mirrors the playbook's own validation (install.yml rejects a
    `uv:` target whose tail has other characters), so argparse fails
    fast on the same values instead of letting them through to a
    post-SSH playbook error.
    """

    def __init__(self, base, prefix, pattern=None):
        self._base = list(base)
        self._prefix = prefix
        self._pattern = re.compile(pattern) if pattern else None

    def __contains__(self, item):
        if item in self._base:
            return True
        if not isinstance(item, str) or not item.startswith(self._prefix):
            return False
        tail = item[len(self._prefix):]
        if not tail:
            return False
        if self._pattern:
            return bool(self._pattern.fullmatch(tail))
        return True

    def __iter__(self):
        return iter(self._base)


def _positional_choices(param, name):
    """argparse kwargs constraining a positional to a fixed set of values.

    A positional with `choices` deliberately drops `metavar`: argparse
    prints the choice set in the usage line only when no metavar shadows
    it, and advertising the valid values is the point. Without choices,
    the uppercase metavar is kept.
    """
    choices = param.get("choices")
    if choices:
        prefix = param.get("choices_dynamic_prefix")
        if prefix:
            return {"choices": _DynamicChoices(
                choices, prefix, param.get("choices_dynamic_pattern"))}
        return {"choices": choices}
    return {"metavar": name.upper()}


def is_required_flag(param):
    """True for a non-positional param the user must (or usually must) pass."""
    if param.get("positional"):
        return False
    return bool(param.get("required") or param.get("required_unless"))


def add_params_to_parser(parser, params):
    """Add command parameters to an argparse parser based on definitions.

    Required flags are listed first, under a "required arguments"
    heading shown above the "options" heading.
    """
    required_group = None
    if any(is_required_flag(p) for p in params):
        required_group = parser.add_argument_group("required arguments")
        # argparse prints groups in creation order; move this one from
        # the end to just after "positional arguments".
        parser._action_groups.insert(1, parser._action_groups.pop())

    for param in sorted(params, key=lambda p: not is_required_flag(p)):
        target = required_group if is_required_flag(param) else parser
        name = param["name"]
        ptype = param.get("type", "string")
        short = param.get("short")
        desc = param.get("description", "")
        default = param.get("default")
        required = param.get("required", False)
        positional = param.get("positional", False)

        if param.get("sensitive") and "auto-generated" not in desc:
            desc += " (auto-generated if not provided)"

        # Surface required_unless in --help output so the user sees the
        # conditional requirement before they run the command. argparse
        # has no native expression for "X is required unless Y is set",
        # so we encode the constraint in the description.
        ru = param.get("required_unless")
        if ru and "(required unless" not in desc:
            desc += " (required unless --%s is provided)" % ru.replace("_", "-")

        long_name = param.get("long", name)
        flag_name = "--" + long_name.replace("_", "-")
        flags = [flag_name]
        if short:
            flags.insert(0, "-" + short)

        if positional:
            # exec_args/script_args consume all remaining args
            # (e.g., "maintenance exec -i x php -v" -> "php -v")
            if name in ("exec_args", "script_args"):
                target.add_argument(
                    name,
                    nargs=argparse.REMAINDER,
                    default=default,
                    help=desc,
                    metavar=name.upper(),
                )
            elif param.get("multi"):
                target.add_argument(
                    name,
                    # `required: true` on a positional multi means at least
                    # one value must be given (argparse errors on none).
                    nargs="+" if required else "*",
                    default=default,
                    help=desc,
                    **_positional_choices(param, name)
                )
            else:
                target.add_argument(
                    name,
                    nargs="?",
                    default=default,
                    help=desc,
                    **_positional_choices(param, name)
                )
        elif ptype == "bool":
            target.add_argument(
                *flags,
                action="store_true",
                default=False,
                help=desc,
                dest=name,
            )
            # Deprecated spellings keep working but stay out of --help.
            if param.get("aliases"):
                target.add_argument(
                    *param["aliases"],
                    action="store_true",
                    default=False,
                    help=argparse.SUPPRESS,
                    dest=name,
                )
        elif ptype == "choice":
            choices = param.get("choices", [])
            target.add_argument(
                *flags,
                choices=choices,
                default=default,
                help=desc,
                dest=name,
            )
        elif param.get("multi"):
            # Repeatable flag: --foo X --foo Y collects into a list.
            # Use action='append' so each occurrence appends to the
            # named dest, rather than the default which would store
            # only the last value (and Ansible-side filters that
            # expect a list would iterate over the string's chars).
            target.add_argument(
                *flags,
                action="append",
                default=default if default is not None else [],
                required=required,
                help=desc,
                dest=name,
            )
        else:
            target.add_argument(
                *flags,
                default=default,
                required=required,
                help=desc,
                dest=name,
            )


def get_config_dir():
    """Return the user config directory (where conf.json lives).

    Delegates to the shared helper so the CLI resolves the same location
    the canasta_registry module writes to.
    """
    return canasta_config.get_config_dir()


def get_config_file_path():
    """Return the path to conf.json."""
    return canasta_config.config_path(get_config_dir())


def resolve_instance(instance_id=None, required=True):
    """Resolve an instance from the registry by ID or working directory.

    Returns a dict with id, path, orchestrator keys, or exits on error.

    With required=False, a failed lookup returns None instead of
    reporting and exiting. Best-effort callers must use it: the error
    text is printed before the exit, so catching SystemExit suppresses
    the exit but still leaves a spurious "Error:" line on stderr for a
    command that neither needs nor uses an instance.
    """
    def _unresolved(message):
        if not required:
            return None
        print(message, file=sys.stderr)
        sys.exit(1)

    conf_file = get_config_file_path()
    if not os.path.isfile(conf_file):
        return _unresolved("Error: no registry found at %s" % conf_file)
    instances = canasta_config.read_config(get_config_dir()).get("Instances", {})

    if instance_id:
        if instance_id not in instances:
            return _unresolved(
                "Error: instance '%s' not found in registry" % instance_id
            )
        inst = instances[instance_id]
        inst["id"] = instance_id
        return inst

    # Walk up from cwd to find a matching instance path. Honor
    # CANASTA_HOST_PWD (the dockerized CLI passes the host's working
    # directory there) before falling back to the process cwd.
    search = os.environ.get("CANASTA_HOST_PWD") or os.getcwd()
    iid, inst = canasta_config.find_by_path(instances, search)
    if iid is not None:
        inst["id"] = iid
        return inst

    return _unresolved("Error: no instance found for current directory")


ORCHESTRATOR_LABELS = {"compose": "Compose", "kubernetes": "Kubernetes"}


def command_display_name(command_name):
    """'extension_add' -> 'extension add', 'config_refresh_template' ->
    'config refresh-template'."""
    group, _, rest = command_name.partition("_")
    if rest and group in SUBCOMMAND_GROUPS:
        return "%s %s" % (group, display_name(rest))
    return display_name(command_name)


def orchestrator_refusal(cmd_def, command_name, orchestrator):
    """The refusal for running a command on an instance of `orchestrator`.

    None when the command declares no `orchestrators:` restriction or the
    orchestrator is one it supports.
    """
    allowed = cmd_def.get("orchestrators")
    if not allowed:
        return None
    orchestrator = canasta_config.normalize_orchestrator(orchestrator) or "compose"
    if orchestrator in allowed:
        return None
    message = "Error: 'canasta %s' is only supported on %s instances." % (
        command_display_name(command_name),
        " and ".join(ORCHESTRATOR_LABELS.get(o, o) for o in allowed),
    )
    note = (cmd_def.get("orchestrators_note") or "").strip()
    if note:
        message += " " + " ".join(note.split())
    return message


def check_command_orchestrator(cmd_def, command_name, args):
    """Refuse a command on an instance whose orchestrator it does not support.

    Runs before both the direct path and the Ansible path. An instance
    that does not resolve is left to the command to report.
    """
    if not cmd_def.get("orchestrators"):
        return
    inst = resolve_instance(getattr(args, "id", None), required=False)
    if not inst:
        return
    message = orchestrator_refusal(
        cmd_def, command_name, inst.get("orchestrator"))
    if message:
        print(message, file=sys.stderr)
        sys.exit(1)


# Commands that change an instance wholesale or start and stop it. Each holds
# an exclusive per-instance lock for its whole run, so two of them never
# interleave on one instance.
LOCKED_COMMANDS = {
    "backup_restore": "restore",
    "delete": "delete",
    "start": "start",
    "stop": "stop",
    "restart": "restart",
    "rebuild": "rebuild",
    "image_set_build_arg": "rebuild",
    "image_unset_build_arg": "rebuild",
}


def _user_name(uid):
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return "uid %d" % uid


def check_root_in_foreign_config_dir():
    """Refuse to run as root in a config directory another user owns, before
    anything in it is written: what root creates there, such as instance
    locks and the HAProxy edge's files, its owner could not change."""
    if os.getuid() != 0:
        return
    config_dir = get_config_dir()
    try:
        uid = os.stat(config_dir).st_uid
    except OSError:
        return
    if uid != 0:
        owner = _user_name(uid)
        print(
            "Error: canasta is running as root, but its config directory %s "
            "belongs to %s. Run canasta as %s: as root it would write files "
            "%s could not change." % (config_dir, owner, owner, owner),
            file=sys.stderr,
        )
        sys.exit(1)


def warn_root_on_shared_install():
    """Warn once per run when root runs the native CLI from the install
    shared by group canasta."""
    if (os.geteuid() != 0
            or os.environ.get("CANASTA_RUN_MODE") == "docker"
            # The re-exec after a self-update has already warned.
            or os.environ.get("CANASTA_SELF_UPDATED")
            or not _install_group_shared(SCRIPT_DIR)):
        return
    print(
        "Warning: canasta is running as root. The CLI install is meant to be "
        "run as a member of the canasta group; files root creates here can "
        "block later updates for that user.",
        file=sys.stderr,
    )


KUBERNETES_DEPRECATION_WARNING = (
    "Warning: Kubernetes support in the Canasta CLI is deprecated. Canasta "
    "for MediaWiki 1.47 will not include it, and it ends with the last "
    "Canasta release for MediaWiki 1.43. If you run Canasta on Kubernetes, "
    "please let us know at "
    "https://github.com/CanastaWiki/Canasta-CLI/issues/2510"
)

KUBERNETES_PACKAGES = {"k8s-cp", "k8s-worker"}
KUBERNETES_COMMAND_GROUPS = {"argocd", "storage"}


def uses_kubernetes(command_name, cmd_def, args):
    """Whether this run sets up, or acts on, Kubernetes."""
    if command_name == "create":
        return canasta_config.is_k8s_orchestrator(
            getattr(args, "orchestrator", None))
    if KUBERNETES_PACKAGES & set(getattr(args, "packages", None) or []):
        return True
    if (cmd_def.get("orchestrators") == ["kubernetes"]
            or command_name.partition("_")[0] in KUBERNETES_COMMAND_GROUPS):
        return True
    if any(p.get("name") == "id" for p in cmd_def.get("parameters", [])):
        inst = resolve_instance(getattr(args, "id", None), required=False)
        return bool(inst) and _is_k8s(inst)
    # Commands across every registered instance, such as list and upgrade.
    if not os.path.isfile(get_config_file_path()):
        return False
    instances = canasta_config.read_config(get_config_dir()).get(
        "Instances", {})
    return any(_is_k8s(i) for i in instances.values())


def warn_kubernetes_deprecated(command_name, cmd_def, args):
    # The re-exec after a self-update has already warned.
    if os.environ.get("CANASTA_SELF_UPDATED"):
        return
    if uses_kubernetes(command_name, cmd_def, args):
        print(KUBERNETES_DEPRECATION_WARNING, file=sys.stderr)


def acquire_instance_lock(command_name, args):
    """Hold the instance's command lock for the rest of this run.

    The lock is an flock on <config dir>/locks/<id>.lock, a directory the
    Dockerized CLI shares through its config mount. The descriptor stays
    open and inheritable, so it passes through the exec into
    ansible-playbook and the kernel releases it when the run ends, however
    it ends. An unresolvable instance is left to the command to report.
    """
    action = LOCKED_COMMANDS.get(command_name)
    if action is None:
        return None
    inst = resolve_instance(getattr(args, "id", None), required=False)
    if not inst:
        return None
    lock_dir = os.path.join(get_config_dir(), "locks")
    lock_path = os.path.join(lock_dir, "%s.lock" % inst["id"])
    try:
        os.makedirs(lock_dir, exist_ok=True)
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    except PermissionError:
        user = _user_name(os.getuid())
        print(
            "Error: %s cannot open the instance lock %s. Make %s its owner "
            "again (for example, sudo chown %s %s) and try again."
            % (user, lock_path, user, user, lock_path),
            file=sys.stderr,
        )
        sys.exit(1)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        try:
            holder = json.loads(os.read(fd, 4096) or b"{}")
        except ValueError:
            holder = {}
        os.close(fd)
        print(
            "Error: a %s of instance '%s' is in progress (started %s on %s). "
            "Wait for it to finish, then try again."
            % (holder.get("command", "command"), inst["id"],
               holder.get("started", "at an unknown time"),
               holder.get("host", "this controller")),
            file=sys.stderr,
        )
        sys.exit(EXIT_INSTANCE_BUSY)
    os.ftruncate(fd, 0)
    os.write(fd, json.dumps({
        "command": action,
        "started": datetime.datetime.now(datetime.timezone.utc)
        .strftime("%Y-%m-%dT%H:%M:%SZ"),
        "host": os.environ.get("CANASTA_HOST_NAME") or socket.gethostname(),
    }).encode())
    os.set_inheritable(fd, True)
    return fd


def check_create_precondition(args):
    """For `create`, refuse a duplicate instance ID before Ansible runs.

    Mirrors the `_validate_inputs.yml` registry check so an existing ID
    fails in milliseconds with exit code 3 (EXIT_ALREADY_EXISTS) — a
    distinct, expected refusal a wrapping script can branch on, rather
    than the generic Ansible task-failure code. The playbook's own
    `fail:` stays as the backstop. Returns without acting when the
    registry is absent or the ID is free.
    """
    instance_id = getattr(args, "id", None)
    if not instance_id:
        return
    conf_file = get_config_file_path()
    if not os.path.isfile(conf_file):
        return
    instances = canasta_config.read_config(get_config_dir()).get("Instances", {})
    existing = instances.get(instance_id)
    if existing is None:
        return
    print(
        "Error: Instance '%s' already exists in the registry "
        "(path: %s, host: %s). "
        "Run 'canasta delete --id %s' to remove it first."
        % (
            instance_id,
            existing.get("path", "unknown"),
            existing.get("host", "localhost"),
            instance_id,
        ),
        file=sys.stderr,
    )
    sys.exit(EXIT_ALREADY_EXISTS)


def _runs_under_podman(instance):
    """True when this instance's compose calls need Podman tooling.

    Asks the same resolver the compose calls go through rather than
    testing the registry fields directly. Those fields are a precedence
    chain — an explicit composeCommand wins over .env, which wins over
    inspectCommand, which wins over the dockerHost socket — so reading
    them as a set disagrees with reality at both ends: an instance
    recorded as `docker compose` against a Podman socket really does run
    `docker compose` (which the container has), and one whose only
    statement is `compose_command` in .env really does need
    podman-compose.
    """
    return "podman" in " ".join(_resolve_compose_cmd(instance))


def check_docker_mode_can_reach_runtime(args):
    """Refuse a Podman instance that is local to a Docker-mode controller.

    In Docker mode the CLI runs inside the canasta-ansible container,
    which ships docker and `docker compose` but no podman-compose. For a
    *remote* instance that does not matter — compose runs on the target
    over SSH, where podman-compose lives. For an instance local to the
    controller the compose call runs in the container and dies partway
    through with a bare `rc=127`, after stack files have already been
    rewritten.

    Installing podman-compose on the host does not help: the command
    runs inside the container, and only the socket, the registry, $HOME
    and the working directory are mounted — not host binaries. So the
    honest answer is to refuse up front and name the native CLI.
    """
    if os.environ.get("CANASTA_RUN_MODE") != "docker":
        return
    conf_file = get_config_file_path()
    if not os.path.isfile(conf_file):
        return
    instances = canasta_config.read_config(
        get_config_dir()).get("Instances", {})

    # Scope to the instance the command names; commands that take no
    # target (upgrade) act on every registered instance, so check them
    # all rather than letting one bad record fail the run halfway.
    inst_id = getattr(args, "id", None)
    if inst_id:
        candidates = {inst_id: instances[inst_id]} if inst_id in instances else {}
    else:
        inst_path = getattr(args, "path", None)
        if inst_path:
            target = os.path.abspath(inst_path)
            candidates = {
                k: v for k, v in instances.items()
                if os.path.abspath(v.get("path", "")) == target
            }
        else:
            candidates = instances

    blocked = sorted(
        k for k, v in candidates.items()
        if not _is_k8s(v)
        and v.get("host") in ("localhost", "", None)
        and _runs_under_podman(v)
    )
    if not blocked:
        return

    print(
        "Error: %s runs under Podman on this controller, which the "
        "Docker-mode CLI cannot manage.\n"
        "The CLI runs inside a container that has no podman-compose, and "
        "installing one on the host does not reach it.\n"
        "Install the native CLI to manage %s:\n"
        "  curl -fsSL https://get.canasta.wiki | bash -s -- --native\n"
        "Instances on remote hosts are unaffected — their compose "
        "commands run on the target."
        % (
            "instance '%s'" % blocked[0] if len(blocked) == 1
            else "instances %s" % ", ".join("'%s'" % b for b in blocked),
            "it" if len(blocked) == 1 else "them",
        ),
        file=sys.stderr,
    )
    sys.exit(1)


def check_docker_mode_install_target(args):
    """Refuse a *local* `canasta install` under the Docker-mode CLI.

    `canasta install` provisions host-level software (k3s as a systemd
    unit, the docker engine package, etc.), which the canasta-ansible
    container cannot do: it has no systemd and no privilege over the
    host package manager. A *remote* install is fine — the playbook runs
    over SSH on the target named by -H/--host, or resolved from -i/--id
    through the registry, where systemd and root exist.

    The decision lives here rather than in the canasta-docker wrapper
    because only argparse has already parsed the target: it handles the
    attached forms the wrapper had to scan for (-Hprod1.example.com,
    -imysite), and flags that appear before the command (e.g.
    'canasta -v install docker') never put 'install' in $1. The registry
    lookup also sees the shape `canasta create` actually writes: an
    instance registered without --host has no 'host' key at all, which
    means it is local.

    Called from main() for the `install` command only; every other
    command targets an existing instance's runtime and is covered by
    check_docker_mode_can_reach_runtime instead.
    """
    if os.environ.get("CANASTA_RUN_MODE") != "docker":
        return

    host = getattr(args, "host", None)
    inst_id = getattr(args, "id", None)
    if host:
        # -H/--host names the controller itself: local, refuse. Any other
        # host is remote and passes through. --host wins over --id if both
        # are given, so a -H here settles it without reading the registry.
        if _is_local_target(host):
            _refuse_local_docker_install()
        return

    if inst_id:
        instances = canasta_config.read_config(
            get_config_dir()).get("Instances", {})
        inst = instances.get(inst_id)
        if inst is None:
            print(
                "Error: instance '%s' is not registered, so there is no "
                "host to install on. Register it with 'canasta create' or "
                "'canasta host add'." % inst_id,
                file=sys.stderr,
            )
            sys.exit(1)
        if not _is_local_target(inst.get("host") or "localhost"):
            return

    _refuse_local_docker_install()


def check_docker_mode_key_path(args):
    """Refuse a gitops init --key that canasta-docker would lose.

    The canasta-docker container mounts the host's $HOME, the config
    directory and the working directory, each at the same path. A key
    exported anywhere else is written inside the container and discarded
    when the command exits, after init has already pushed the repository,
    so refuse it before init starts.
    """
    if os.environ.get("CANASTA_RUN_MODE") != "docker":
        return
    key = getattr(args, "key", None)
    if not key:
        return
    path = os.path.realpath(os.path.expanduser(key))
    roots = [os.environ.get("HOME"), get_config_dir(), os.getcwd()]
    for root in filter(None, roots):
        root = os.path.realpath(root)
        if path == root or path.startswith(root + os.sep):
            return
    print(
        "Error: --key %s is outside the directories canasta-docker shares "
        "with this machine (your home directory, %s, and the current "
        "directory), so the key would be lost when the command exits. Use a "
        "path under your home directory, for example "
        "--key ~/canasta-gitops.key." % (key, get_config_dir()),
        file=sys.stderr,
    )
    sys.exit(1)


def _refuse_local_docker_install():
    """Explain why a local install cannot run in Docker mode, then exit 1."""
    print(
        "Error: 'canasta install' is not supported in canasta-docker mode.\n"
        "\n"
        "These commands install system packages on the host (k3s as a "
        "systemd unit, docker engine, etc.) which can't run from inside a "
        "container.\n"
        "\n"
        "Either:\n"
        "  - Use canasta-native:\n"
        "      curl -fsSL https://get.canasta.wiki | bash -s -- --native\n"
        "  - Or install the dependency manually on the host (e.g.\n"
        "      curl -sfL https://get.k3s.io | sh -\n"
        "    for k3s) and use canasta-docker for the rest of the workflow\n"
        "    (create, start, backup, restore, etc.).\n"
        "\n"
        "Or install on a remote host with:\n"
        "      canasta install <package> -i <instance-id>\n"
        "which runs the install over SSH on the host where the instance "
        "lives.",
        file=sys.stderr,
    )
    sys.exit(1)


def _redirect_stdin_from_file(path):
    """Point fd 0 at `path` so the about-to-be-exec'd command reads it as
    stdin. Used by `maintenance exec --stdin-file`. No-op when path is unset.

    This runs in the direct-exec path (handle_interactive_exec os.execvp's
    docker/kubectl/ssh, replacing this process), so there is no shell to do
    a `< file` redirect — we dup the file onto stdin ourselves.
    """
    if not path:
        return
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError as exc:
        print(
            "Error: cannot read --stdin-file '%s': %s" % (path, exc),
            file=sys.stderr,
        )
        sys.exit(1)
    os.dup2(fd, 0)
    os.close(fd)


def handle_interactive_exec(args):
    """Handle maintenance exec by running docker/kubectl exec directly.

    Dispatch rules:
      - No -s, no command  -> list services (fall through to Ansible)
      - No -s, with command -> exec in web service
      - -s given, no command -> interactive /bin/bash in that service
      - -s given, with command -> exec in that service
    """
    import shlex
    # The local Compose branch chdirs into the instance before the file is
    # opened, so a relative --stdin-file must be resolved against the
    # operator's directory now.
    if getattr(args, "stdin_file", None):
        args.stdin_file = os.path.abspath(args.stdin_file)
    service = getattr(args, "service", None) or ""
    exec_args = getattr(args, "exec_args", None) or []
    if isinstance(exec_args, list):
        command = exec_args
    else:
        # exec_args arrives as a string when main() collected it from a `--`
        # passthrough. Split it like a shell would so quoted arguments (a
        # --summary with spaces, a page title with spaces) survive as single
        # argv elements — a naive .split() would shred them on whitespace.
        command = shlex.split(exec_args) if exec_args else []

    # No service flag AND no command -> list services (let Ansible handle it)
    if not service and not command:
        return False

    inst = resolve_instance(getattr(args, "id", None))

    if not service:
        service = "web"
    if not command:
        # Interactive shell: prefer bash, but fall back to sh so a slim sidecar
        # image (alpine, *-slim) without bash still opens a usable shell. A
        # command (the else branch above) is exec'd directly and needs no shell.
        command = ["/bin/sh", "-c",
                   "if command -v bash >/dev/null 2>&1; then exec bash; "
                   "else exec sh; fi"]

    if _is_k8s(inst):
        ns = "canasta-%s" % inst["id"]
        # With --stdin-file the exec is non-interactive: keep stdin open
        # (-i) but drop the TTY (-t), which would otherwise mangle a piped
        # payload. Without it, preserve the interactive -it behavior.
        stdin_file = getattr(args, "stdin_file", None)
        tty_flags = "-i" if stdin_file else "-it"
        host = inst.get("host", "localhost")
        if host and host != "localhost":
            # kubectl and the cluster live on the instance's host, not the
            # controller — run the pod lookup and the exec there via ssh,
            # mirroring the Compose branch below. ssh forwards our stdin,
            # so a --stdin-file payload flows through to `kubectl exec -i`.
            import shlex
            lookup = (
                "kubectl get pods -n %s "
                "-l app.kubernetes.io/component=%s "
                "--field-selector=status.phase=Running "
                "-o '%s' | %s"
                % (shlex.quote(ns), shlex.quote(service),
                   K8S_POD_JSONPATH, K8S_POD_PICK_SHELL)
            )
            remote_cmd = (
                'pod="$(%s 2>/dev/null)"; '
                'if [ -z "$pod" ]; then '
                "echo \"Error: no running pod found for service '%s'\" >&2; "
                "exit 1; fi; "
                'exec kubectl exec %s "$pod" -n %s -c %s -- %s'
                % (lookup, service, tty_flags, shlex.quote(ns),
                   shlex.quote(service),
                   " ".join(shlex.quote(a) for a in command))
            )
            try:
                ssh_args = ["ssh", "-T" if stdin_file else "-t",
                            "-o", "LogLevel=ERROR"]
                # Include any custom SSH args (e.g. from ANSIBLE_SSH_ARGS)
                extra_ssh = os.environ.get("ANSIBLE_SSH_ARGS", "")
                if extra_ssh:
                    ssh_args.extend(extra_ssh.split())
                ssh_args.extend([host, remote_cmd])
                _redirect_stdin_from_file(stdin_file)
                os.execvp("ssh", ssh_args)
            except FileNotFoundError:
                print("Error: ssh not found on PATH", file=sys.stderr)
                sys.exit(1)
            return True  # unreachable: execvp replaced the process
        # Find the pod for this service.
        # Select only a Running pod that is not being deleted, matching
        # roles/orchestrator/tasks/k8s_get_pod.yml. During a rollout, scale
        # or crash loop the first pod can be Pending, Failed or draining, so
        # the exec would target the wrong replica or fail outright.
        result = subprocess.run(
            [
                "kubectl", "get", "pods", "-n", ns,
                "-l", "app.kubernetes.io/component=%s" % service,
                "--field-selector=status.phase=Running",
                "-o", K8S_POD_JSONPATH,
            ],
            capture_output=True, text=True,
        )
        pod = (_k8s_first_live_pod(result.stdout)
               if result.returncode == 0 else None)
        if not pod:
            print(
                "Error: no running pod found for service '%s'" % service,
                file=sys.stderr,
            )
            sys.exit(1)
        exec_args = ["kubectl", "exec", tty_flags, pod, "-n", ns,
                     "-c", service, "--"]
        exec_args.extend(command)
        _redirect_stdin_from_file(stdin_file)
        try:
            os.execvp("kubectl", exec_args)
        except FileNotFoundError:
            print("Error: kubectl not found on PATH", file=sys.stderr)
            sys.exit(1)
    else:
        host = inst.get("host", "localhost")
        # With --stdin-file the exec must be non-interactive so the piped
        # payload reaches the command: `docker compose exec -T` (no TTY).
        # Without it, omit -T to preserve the interactive shell behavior.
        stdin_file = getattr(args, "stdin_file", None)
        docker_cmd = (_resolve_compose_cmd(inst)
                      + _compose_profile_args(inst) + ["exec"])
        if stdin_file:
            docker_cmd.append("-T")
        docker_cmd += [service] + command
        docker_host = inst.get("dockerHost")
        if host and host != "localhost":
            # Run via SSH on the remote host. ssh forwards our stdin to the
            # remote command, so the --stdin-file payload (dup'd onto fd 0
            # below) flows through to `docker compose exec -T`. Use -T (no
            # remote TTY) when piping; -t for interactive sessions.
            import shlex
            remote_cmd = "cd %s && %s" % (
                shlex.quote(inst["path"]),
                " ".join(shlex.quote(a) for a in docker_cmd),
            )
            if docker_host:
                remote_cmd = "export DOCKER_HOST=%s; %s" % (
                    shlex.quote(docker_host), remote_cmd)
            try:
                ssh_args = ["ssh", "-T" if stdin_file else "-t",
                            "-o", "LogLevel=ERROR"]
                # Include any custom SSH args (e.g. from ANSIBLE_SSH_ARGS)
                extra_ssh = os.environ.get("ANSIBLE_SSH_ARGS", "")
                if extra_ssh:
                    ssh_args.extend(extra_ssh.split())
                ssh_args.extend([host, remote_cmd])
                _redirect_stdin_from_file(stdin_file)
                os.execvp("ssh", ssh_args)
            except FileNotFoundError:
                print("Error: ssh not found on PATH", file=sys.stderr)
                sys.exit(1)
        else:
            try:
                os.chdir(inst["path"])
            except FileNotFoundError:
                print(
                    "Error: instance path '%s' not found" % inst["path"],
                    file=sys.stderr,
                )
                sys.exit(1)
            if docker_host:
                os.environ["DOCKER_HOST"] = docker_host
            try:
                _redirect_stdin_from_file(stdin_file)
                os.execvp(docker_cmd[0], docker_cmd)
            except FileNotFoundError:
                print("Error: %s not found on PATH" % docker_cmd[0],
                      file=sys.stderr)
                sys.exit(1)


class CanastaArgumentParser(argparse.ArgumentParser):
    """ArgumentParser that augments the standard 'invalid choice' error
    with a 'Did you mean …?' suggestion when the user's input is close
    to a valid option.

    Argparse's stock error for an unknown subcommand is, e.g.:
        argument subcommand: invalid choice: 'up'
        (choose from ui, password, apps)
    Helpful but easy to miss. With this subclass:
        argument subcommand: invalid choice: 'up'
        (choose from ui, password, apps). Did you mean 'ui'?
    """

    # Match argparse's "invalid choice" message. The argument name
    # may be empty (e.g. when a parser uses metavar=""), so accept
    # zero-or-more chars before the colon. Capture the bad value and
    # the choices list.
    _INVALID_CHOICE_RE = re.compile(
        r"argument [^:]*: invalid choice: '([^']*)' \(choose from ([^)]+)\)"
    )

    def error(self, message):
        m = self._INVALID_CHOICE_RE.search(message)
        if m:
            import difflib
            bad = m.group(1)
            # Argparse emits the choice list comma-separated; some
            # Python versions quote individual choices, others don't.
            # Strip quotes after the split so both forms work.
            choices = [c.strip().strip("'\"") for c in m.group(2).split(",")]
            close = difflib.get_close_matches(bad, choices, n=1, cutoff=0.5)
            if close:
                message = message + " Did you mean '%s'?" % close[0]
        super().error(message)


def build_parser(data):
    """Build the full argparse parser from command definitions."""
    parser = CanastaArgumentParser(
        prog="canasta",
        description="Canasta MediaWiki management tool (Ansible edition).",
        epilog="Config file: %s" % get_config_file_path(),
    )

    # Global flags
    parser.add_argument(
        "--verbose", "-v",
        action="store_true",
        default=False,
        help="Enable verbose output",
    )

    subparsers = parser.add_subparsers(
        dest="command",
        title="Commands",
        metavar="",
        parser_class=CanastaArgumentParser,
    )

    # Index commands by internal name for lookup
    cmd_index = {c["name"]: c for c in data["commands"]}

    # Top-level commands (no subcommands)
    grouped_prefixes = set(SUBCOMMAND_GROUPS.keys())
    top_level_cmds = []
    for cmd in data["commands"]:
        name = cmd["name"]
        # Skip commands that belong to a subcommand group
        prefix = name.split("_")[0] if "_" in name else None
        if prefix in grouped_prefixes:
            continue
        top_level_cmds.append(cmd)

    for cmd in top_level_cmds:
        name = cmd["name"]
        sp = subparsers.add_parser(
            display_name(name),
            help=cmd.get("description", ""),
            description=cmd.get("long_description", cmd.get("description", "")),
        )
        add_params_to_parser(sp, cmd.get("parameters", []))

    # Subcommand groups
    for group, subcmds in SUBCOMMAND_GROUPS.items():
        group_parser = subparsers.add_parser(
            group,
            help="Manage %s" % group,
        )
        group_subs = group_parser.add_subparsers(
            dest="subcommand",
            help="%s subcommand" % group,
            parser_class=CanastaArgumentParser,
        )

        for sub in subcmds:
            internal = "%s_%s" % (group, internal_name(sub))
            cmd_def = cmd_index.get(internal)
            if not cmd_def:
                continue
            sub_parser = group_subs.add_parser(
                sub,
                help=cmd_def.get("description", ""),
                description=cmd_def.get(
                    "long_description", cmd_def.get("description", "")
                ),
            )
            add_params_to_parser(sub_parser, cmd_def.get("parameters", []))

        # Handle nested subcommand groups (backup schedule)
        nested = NESTED_SUBCOMMAND_GROUPS.get(group, {})
        for nested_group, nested_subcmds in nested.items():
            nested_parser = group_subs.add_parser(
                nested_group,
                help="Manage %s %s" % (group, nested_group),
            )
            nested_subs = nested_parser.add_subparsers(
                dest="nested_subcommand",
                help="%s %s subcommand" % (group, nested_group),
                parser_class=CanastaArgumentParser,
            )
            for nsub in nested_subcmds:
                internal = "%s_%s_%s" % (
                    group, nested_group, internal_name(nsub)
                )
                cmd_def = cmd_index.get(internal)
                if not cmd_def:
                    continue
                nsub_parser = nested_subs.add_parser(
                    nsub,
                    help=cmd_def.get("description", ""),
                    description=cmd_def.get(
                        "long_description",
                        cmd_def.get("description", ""),
                    ),
                )
                add_params_to_parser(
                    nsub_parser, cmd_def.get("parameters", [])
                )

    return parser


def print_subcommand_help(group, data):
    """Print subcommands available for a group with one-line descriptions."""
    cmd_index = {c["name"]: c for c in data["commands"]}
    subcmds = SUBCOMMAND_GROUPS.get(group, [])
    nested = NESTED_SUBCOMMAND_GROUPS.get(group, {})

    rows = []
    for sub in subcmds:
        internal = "%s_%s" % (group, internal_name(sub))
        desc = cmd_index.get(internal, {}).get("description", "") or ""
        rows.append((sub, desc))
    # Include nested subcommand names (e.g., 'schedule' under 'backup')
    for nested_name in nested:
        if nested_name not in subcmds:
            # The nested group itself; describe it succinctly
            rows.append((nested_name, "(subcommand group; run 'canasta %s %s' for subcommands)" % (group, nested_name)))

    width = max((len(r[0]) for r in rows), default=0)
    print("Available '%s' subcommands:" % group)
    for name, desc in rows:
        print("  %-*s  %s" % (width, name, desc))
    print("")
    print("Run 'canasta %s <subcommand> --help' for details." % group)


def nested_group_for(command_name):
    """If command_name names a bare nested group (e.g. 'backup_schedule' or
    'storage_setup'), return (group, nested_group); otherwise None.

    Lets the dispatcher treat a nested group invoked without a leaf
    subcommand the same way it treats a bare top-level group — by listing
    its subcommands rather than erroring with "Unknown command".
    """
    for group, nested_map in NESTED_SUBCOMMAND_GROUPS.items():
        for nested_group in nested_map:
            if command_name == "%s_%s" % (group, internal_name(nested_group)):
                return (group, nested_group)
    return None


def print_nested_subcommand_help(group, nested_group, data):
    """Print the subcommands of a nested group (e.g. 'backup schedule')."""
    cmd_index = {c["name"]: c for c in data["commands"]}
    subcmds = NESTED_SUBCOMMAND_GROUPS.get(group, {}).get(nested_group, [])
    rows = []
    for sub in subcmds:
        internal = "%s_%s_%s" % (
            group, internal_name(nested_group), internal_name(sub)
        )
        desc = cmd_index.get(internal, {}).get("description", "") or ""
        rows.append((sub, desc))

    width = max((len(r[0]) for r in rows), default=0)
    print("Available '%s %s' subcommands:" % (group, nested_group))
    for name, desc in rows:
        print("  %-*s  %s" % (width, name, desc))
    print("")
    print(
        "Run 'canasta %s %s <subcommand> --help' for details."
        % (group, nested_group)
    )


def resolve_command_name(args):
    """Resolve the internal command name from parsed args."""
    cmd = args.command
    if not cmd:
        return None

    cmd = internal_name(cmd)
    sub = getattr(args, "subcommand", None)
    if sub:
        sub = internal_name(sub)
        nested = getattr(args, "nested_subcommand", None)
        if nested:
            nested = internal_name(nested)
            return "%s_%s_%s" % (cmd, sub, nested)
        return "%s_%s" % (cmd, sub)
    return cmd


def _cleanup_stale_vars_files():
    """Remove canasta-vars-*.json temp files older than 1 hour.

    canasta.yml removes its own vars file, but a run that fails before
    its first task (or never reaches execvp) leaves one behind. Each
    canasta invocation cleans up files left by previous invocations.
    """
    import glob
    import time
    cutoff = time.time() - 3600  # 1 hour
    for f in glob.glob(os.path.join(tempfile.gettempdir(), "canasta-vars-*.json")):
        try:
            if os.path.getmtime(f) < cutoff:
                os.unlink(f)
        except OSError:
            pass


def ssh_control_path_dir(base="/tmp"):
    """Return a directory for SSH control sockets, or None.

    Per user, because Ansible refuses a control directory it cannot
    write to, and private, because whoever can replace a socket in it
    can stand in for the SSH connection. Kept under /tmp because the
    socket path must fit in sun_path.
    """
    path = os.path.join(base, ".canasta-ssh-%d" % os.getuid())
    try:
        os.makedirs(path, mode=0o700, exist_ok=True)
        st = os.lstat(path)
    except OSError:
        return None
    if (not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid()
            or st.st_mode & 0o077):
        return None
    return path


def instance_host_for_paths(cmd_def, args):
    """Return the host whose filesystem a path_kind: instance_host value names.

    A command that declares --host targets that host (or this machine);
    any other command acts on a registered instance, whose host is in the
    registry on this machine.
    """
    if any(p["name"] == "host" for p in cmd_def.get("parameters", [])):
        return getattr(args, "host", None) or "localhost"
    if not os.path.isfile(get_config_file_path()):
        return "localhost"
    inst = resolve_instance(getattr(args, "id", None), required=False)
    return (inst or {}).get("host") or "localhost"


def resolve_instance_host_path(name, value, host):
    """Resolve a path on the instance's host, or exit if it cannot be.

    On this machine the value is expanded and anchored to the working
    directory. On another host it is passed through for that host to
    expand, so it must not depend on a working directory there.
    """
    value = str(value)
    if _is_local_target(host):
        return os.path.abspath(os.path.expanduser(value))
    if os.path.isabs(value) or value.startswith("~"):
        return value
    print(
        "Error: --%s is relative ('%s'), but the instance is on %s. "
        "Give an absolute path on %s, or one starting with a quoted '~' "
        "(for example '~/x')."
        % (name.replace("_", "-"), value, host, host),
        file=sys.stderr,
    )
    sys.exit(1)


def apply_instance_host_paths(cmd_def, args):
    """Resolve every path_kind: instance_host parameter set on args."""
    host = None
    for param in cmd_def.get("parameters", []):
        if param.get("path_kind") != "instance_host":
            continue
        value = getattr(args, param["name"], None)
        if value is None:
            continue
        if host is None:
            host = instance_host_for_paths(cmd_def, args)
        setattr(args, param["name"],
                resolve_instance_host_path(param["name"], value, host))


def _add_param_extra_vars(params, args, host_value, extra_vars):
    """Add each command parameter the user set to `extra_vars`, in the
    form the playbooks read it."""
    # Command parameters
    for param in params:
        name = param["name"]
        value = getattr(args, name, None)
        if value is None:
            continue
        # Non-positional multi-valued flags (e.g. --public-ip) and
        # as_list positionals (config set's KEY=VALUE settings, whose
        # values may contain spaces) come from argparse as a list and
        # must reach Ansible as a list,
        # so playbook filters like `| join(', ')` operate over
        # elements rather than iterating a joined string char-by-char.
        if (
            isinstance(value, list)
            and param.get("multi")
            and (param.get("as_list") or not param.get("positional"))
        ):
            if not value:
                continue
            extra_vars[name] = value
            continue
        # Positional multi (packages) and REMAINDER args (exec_args/
        # script_args) are consumed Ansible-side via .split(), so
        # collapse them to a space-joined string.
        if isinstance(value, list):
            value = " ".join(value)
            if not value:
                continue
        ptype = param.get("type", "string")
        if ptype == "bool":
            if value:
                extra_vars[name] = "true"
        elif ptype == "path":
            # path_kind: remote means the value is a path on the
            # target host (e.g. `create --path` is the new instance
            # dir on the remote). With --host set, we must NOT
            # rewrite it against the laptop's filesystem — that's how
            # `--path .` ended up as `/Users/<u>/...` on a Linux cp
            # host.
            #
            # path_kind: local (the default) is for paths that name a
            # file on the laptop the user wants uploaded to the
            # remote (--envfile, --database, --global-settings, etc.)
            # or for the no-host case. Those still resolve against
            # the laptop cwd as before.
            path_kind = param.get("path_kind", "local")
            if path_kind == "instance_host":
                # Already resolved by apply_instance_host_paths.
                extra_vars[name] = str(value)
            elif host_value and path_kind == "remote":
                # Default "." (or empty) becomes the canonical
                # remote default. Ansible expands ~ on the target.
                if str(value) in (".", ""):
                    extra_vars[name] = "~/canasta"
                elif os.path.isabs(str(value)) or str(value).startswith("~"):
                    extra_vars[name] = str(value)
                else:
                    print(
                        "Error: --%s is relative ('%s') but --host is "
                        "set. With --host, --%s must be an absolute "
                        "path on the remote host (or a path starting "
                        "with '~'). Omit --%s to use the default "
                        "'~/canasta'."
                        % (
                            name.replace("_", "-"),
                            value,
                            name.replace("_", "-"),
                            name.replace("_", "-"),
                        ),
                        file=sys.stderr,
                    )
                    sys.exit(1)
            else:
                # Local resolution: expand ~ and resolve relatives
                # against the laptop cwd. Ansible otherwise resolves
                # relative paths against playbook_dir, which is the
                # canasta.py install directory — not what users
                # expect when they pass `-p .`.
                expanded = os.path.expanduser(str(value))
                if host_value and os.path.isabs(expanded):
                    extra_vars[name] = expanded
                else:
                    extra_vars[name] = os.path.abspath(expanded)
        else:
            extra_vars[name] = str(value)


def _add_runtime_extra_vars(args, host_value, extra_vars):
    """Add compose_command / inspect_command for the targeted instance
    when the registry or its .env records them."""
    # Runtime resolution: a registry entry (composeCommand /
    # inspectCommand) wins, then the instance's .env for instances
    # created before those fields existed.
    #
    # Nothing else is injected. An extra-var outranks every other
    # source, including the set_fact that create_preflight.yml's
    # runtime probe uses, so guessing a runtime here would silently
    # override a probe that actually asked the target what it runs.
    # Detection belongs to that probe; the play-scope default in
    # vars/compose_runtime.yml covers everything in between.
    if "compose_command" not in extra_vars:
        try:
            # required=False: this lookup is opportunistic — plenty of
            # commands legitimately run with no resolvable instance — so
            # it must not print an error the caller then swallows.
            inst = resolve_instance(
                getattr(args, "id", None), required=False
            ) if os.path.isfile(get_config_file_path()) else None
            inst = inst or {}
            # The registry is on the controller, so it reads the same
            # whatever host the instance runs on — unlike the .env below,
            # and it is where create records the runtime it probed.
            for _key, _field in (("compose_command", "composeCommand"),
                                 ("inspect_command", "inspectCommand")):
                reg_val = inst.get(_field)
                if reg_val:
                    extra_vars[_key] = reg_val
            path = inst.get("path", "")
            # The .env sits on the instance's host, so it is only
            # readable from here when that host is this machine. Kept as
            # a fallback for instances created before the registry
            # carried the runtime fields.
            is_local = (inst.get("host") or "localhost") in ("localhost", "")
            if path and is_local and not host_value:
                for _key in ("compose_command", "inspect_command"):
                    if _key in extra_vars:
                        continue
                    env_val = _read_env(path, _key)
                    if env_val:
                        extra_vars[_key] = env_val
        except (OSError, IOError, KeyError):
            pass

    # Infer compose_command from inspect_command or dockerHost. An
    # instance whose inspectCommand in the registry is 'podman' but
    # whose composeCommand was never recorded (e.g. from a state=update
    # that set only the former) would otherwise fall back to 'docker
    # compose'. A legacy instance that predates the runtime fields
    # entirely carries only the podman socket in dockerHost.
    if "compose_command" not in extra_vars:
        if extra_vars.get("inspect_command") == "podman":
            extra_vars["compose_command"] = "podman-compose"
        elif "compose_command" not in extra_vars:
            try:
                inst = resolve_instance(
                    getattr(args, "id", None), required=False
                ) if os.path.isfile(get_config_file_path()) else None
                inst = inst or {}
                docker_host = inst.get("dockerHost") or ""
                if "podman" in docker_host:
                    extra_vars["compose_command"] = "podman-compose"
                    extra_vars["inspect_command"] = "podman"
            except (OSError, IOError, KeyError):
                pass


def _add_host_targeting(ansible_args, host_value, vars_file_name):
    """Point ansible-playbook at --host (user@host accepted)."""
    # Parse user@host shorthand.
    host_spec = host_value
    ssh_user = None
    if "@" in host_spec:
        ssh_user, host_spec = host_spec.split("@", 1)

    # Update target_host in the vars file to use just the hostname,
    # not the user@host form (the hosts.yml or inline inventory
    # entry is keyed on hostname alone).
    with open(vars_file_name, "r") as f:
        _v = json.load(f)
    _v["target_host"] = host_spec
    with open(vars_file_name, "w") as f:
        json.dump(_v, f)

    # Inline inventory fallback — used if the host isn't in any
    # user-defined inventory file. Goes first so that hosts.yml
    # entries override it when present.
    ansible_args.extend(["-i", "%s," % host_spec])

    # Persistent user-level inventory in the config directory.
    # This survives Docker image pulls because the config dir
    # is mounted into the container.
    user_hosts = os.path.join(get_config_dir(), "hosts.yml")
    if os.path.isfile(user_hosts):
        ansible_args.extend(["-i", user_hosts])

    ansible_args.extend(["--limit", host_spec])

    # SSH user from user@host shorthand (hosts.yml ansible_user
    # still wins via inventory precedence).
    if ssh_user:
        ansible_args.extend(["-u", ssh_user])


def _export_connection_env():
    """Export the SSH options and config dir ansible-playbook inherits."""
    # Auto-accept new SSH host keys on first connection (matching
    # ssh's 'StrictHostKeyChecking=accept-new'). Applies to all
    # commands, not just -H commands — when the host is resolved from
    # the registry, the SSH connection still needs this. Known hosts
    # with changed keys are still rejected.
    #
    # ForwardAgent=yes lets `canasta gitops` (and any other command
    # whose remote-side work shells out to ssh — e.g. `git push` to a
    # private repo) reuse the operator's local ssh-agent on the
    # target host. With no agent loaded the option is a no-op; with
    # one loaded, the user's keys flow through to the remote without
    # having to provision deploy keys on every gitops host.
    # CANASTA_FORWARD_AGENT=no turns it off.
    #
    # ANSIBLE_SSH_ARGS replaces ansible.cfg's ssh_args outright, so the
    # connection-sharing options must be repeated here. Without them
    # every task opens a new SSH connection, and a phase of many short
    # tasks reaches sshd's connection-rate limits.
    ssh_args = (
        "-o StrictHostKeyChecking=accept-new "
        "-o UserKnownHostsFile=~/.ssh/known_hosts "
        "-o %s "
        # Long-running remote commands (helm upgrade --wait, gitops
        # init's git push, maintenance update) can outlast a NAT or
        # firewall idle timeout. ServerAliveInterval keeps the SSH
        # session warm so the parent doesn't see a "Broken pipe"
        # while the remote is still working.
        "-o ServerAliveInterval=30 -o ServerAliveCountMax=20"
    ) % forward_agent_option()
    control_dir = ssh_control_path_dir()
    if control_dir:
        ssh_args = "-o ControlMaster=auto -o ControlPersist=60s " + ssh_args
        os.environ.setdefault("ANSIBLE_SSH_CONTROL_PATH_DIR", control_dir)
    os.environ.setdefault("ANSIBLE_SSH_ARGS", ssh_args)

    # Hand the platform-correct config dir to Ansible. get_config_dir()
    # picks the macOS / Linux / root location; without exporting it,
    # YAML-side env lookups (e.g. roles/install/tasks/k3s_worker.yml)
    # fall through to a Linux-only fallback and miss hosts.yml on
    # macOS. setdefault preserves any pre-set value (canasta-docker
    # sets it explicitly, and tests use it for isolation).
    os.environ.setdefault("CANASTA_CONFIG_DIR", get_config_dir())


def build_ansible_args(ansible_playbook, command_name, args, data,
                       extra=None):
    """Build the ansible-playbook command line.

    Extra vars are passed via a temp JSON file (-e @file) to avoid
    Jinja2 injection and shell quoting issues. `extra` adds vars the
    command's parameters do not carry.
    """
    _cleanup_stale_vars_files()

    cmd_index = {c["name"]: c for c in data["commands"]}
    cmd_def = cmd_index.get(command_name, {})
    params = cmd_def.get("parameters", [])

    # Build extra vars as a dict, written to a JSON file
    extra_vars = {"command": command_name}

    apply_instance_host_paths(cmd_def, args)

    # Pass target_host when the command declares --host. Commands
    # without a --host parameter resolve the target from the instance
    # registry via -i; argparse already rejects --host on those.
    host_value = getattr(args, "host", None)
    if host_value:
        extra_vars["target_host"] = host_value

    # The wrapper records its own absolute path in CANASTA_CLI_BIN so
    # playbooks that re-invoke the CLI (e.g. the crontab entry written by
    # 'backup schedule set') can use a fully-qualified path rather than
    # relying on a minimal cron PATH. Absent when canasta.py is run
    # directly without a wrapper.
    cli_bin = os.environ.get("CANASTA_CLI_BIN")
    if cli_bin:
        extra_vars["canasta_cli_bin"] = cli_bin

    # Declaring the runtime takes it out of the hands of the socket probe,
    # which can only report what it finds. A host carrying both runtimes has
    # no way to express which one its instances belong to otherwise.
    #
    # Only create reads this: every later command resolves the runtime from
    # the registry entry create wrote. main() has already rejected a value
    # that is neither runtime.
    runtime = os.environ.get("CANASTA_CONTAINER_RUNTIME", "").strip()
    if runtime:
        extra_vars["container_runtime"] = runtime

    if args.verbose:
        extra_vars["verbose"] = "true"
    else:
        os.environ["ANSIBLE_STDOUT_CALLBACK"] = "canasta_minimal"

    _add_param_extra_vars(params, args, host_value, extra_vars)
    if cmd_def.get("unfinished_pull_ok"):
        extra_vars["canasta_unfinished_pull_ok"] = "true"

    _add_runtime_extra_vars(args, host_value, extra_vars)
    extra_vars.update(extra or {})

    # Write vars to temp file (bypasses Jinja2 interpolation).
    # delete=False because ansible-playbook needs to read it after
    # execvp replaces this process. canasta.yml removes it once
    # ansible-playbook has loaded it; _cleanup_stale_vars_files() catches
    # a run that never got that far.
    vars_file = tempfile.NamedTemporaryFile(
        mode="w", suffix=".json", prefix="canasta-vars-",
        delete=False,
    )
    extra_vars["canasta_vars_file"] = vars_file.name
    json.dump(extra_vars, vars_file)
    vars_file.close()
    os.chmod(vars_file.name, 0o600)

    ansible_args = [
        ansible_playbook,
        CANASTA_YML,
        "-e", "@%s" % vars_file.name,
    ]

    if host_value:
        _add_host_targeting(ansible_args, host_value, vars_file.name)

    _export_connection_env()

    return ansible_args


def before_major_upgrade(ansible_playbook, command_name, args, data, major):
    """Upgrade every instance on this release, check them for `major`,
    then back each one up unless --skip-backup is given.

    True when the move to `major` can go ahead. A dry run upgrades and
    backs up nothing and only reports the checks. Instances already on
    `major` are left alone.
    """
    dry_run = getattr(args, "dry_run", False)
    moved = check_newer_instances(major)
    if moved:
        print("Leaving instances already on %d.x as they are: %s"
              % (major, ", ".join(moved)))
    skip = _skip_instances(moved)
    if not dry_run:
        print("Upgrading the instances on this release before moving to %d.x..."
              % major)
        sys.stdout.flush()
        rc = subprocess.call(build_ansible_args(
            ansible_playbook, command_name, args, data,
            extra={"upgrade_before_major": major, **skip}))
        if rc != 0:
            print("The upgrade on this release failed, so the CLI did not "
                  "move to %d.x." % major, file=sys.stderr)
            return False
    print("Checking the instances for %d.x..." % major)
    sys.stdout.flush()
    rc = subprocess.call(build_ansible_args(
        ansible_playbook, command_name, args, data,
        extra={"upgrade_preflight_major": major, **skip}))
    if rc != 0 or dry_run:
        return rc == 0
    if not getattr(args, "skip_backup", False):
        print("Backing up the instances before moving to %d.x..." % major)
        sys.stdout.flush()
        rc = subprocess.call(build_ansible_args(
            ansible_playbook, command_name, args, data,
            extra={"upgrade_backup_major": major, **skip}))
        if rc != 0:
            print("A backup failed, so the CLI did not move to %d.x." % major,
                  file=sys.stderr)
            return False
    record_major_move(major)
    return True


MAJOR_MOVE_FILE = "major_move"

_CANASTA_RELEASE_PIN = re.compile(
    r"^ghcr\.io/canastawiki/(canasta|canasta-base):"
    r"([0-9]+)\.([0-9]+)\.([0-9]+)(?:-[0-9A-Za-z.]+)?$")
# canasta-base releases before this one have numbers of their own.
_FIRST_SHARED_BASE_RELEASE = (3, 6, 0)


def _release_version(image):
    """(major, minor, patch) of a Canasta release pin, a pre-release
    included, or None for any other image."""
    match = _CANASTA_RELEASE_PIN.match(image.strip().strip("\"'"))
    if not match:
        return None
    version = tuple(int(part) for part in match.groups()[1:])
    if match.group(1) == "canasta-base" and version < _FIRST_SHARED_BASE_RELEASE:
        return None
    return version


def _skip_instances(ids):
    """The extra vars that make upgrade.yml leave `ids` alone."""
    return {"upgrade_skip_instances": ids} if ids else {}


def check_newer_instances(moving_to=None):
    """Stop an upgrade by a CLI that targets an older Canasta release than an
    instance runs. Its upgrade would move the instance back to that release,
    whose MediaWiki and extensions cannot be trusted with a database the
    newer release already updated. Going back is a restore.

    Before a move to the major `moving_to`, an instance already on that
    major does not stop the others from getting there. Returns the ids of
    those instances, which this CLI must leave alone."""
    # From 5.0.0 on the CLI's own version is its target.
    for name in ("CANASTA_VERSION", "VERSION"):
        try:
            with open(os.path.join(SCRIPT_DIR, name)) as f:
                target = f.read().strip()
            break
        except OSError:
            continue
    else:
        return []
    target_version = _release_version("ghcr.io/canastawiki/canasta:" + target)
    if target_version is None:
        return []
    newer = []
    moved = []
    instances = _read_registry(get_config_file_path())
    for iid in sorted(instances):
        inst = instances[iid]
        image = _read_env_file(inst.get("path", ""),
                               inst.get("host") or "localhost").get("CANASTA_IMAGE", "")
        version = _release_version(image)
        if version is None or version <= target_version:
            continue
        if moving_to is not None and version[0] >= moving_to:
            moved.append(iid)
        else:
            newer.append("  %s: %s" % (iid, image))
    if not newer:
        return moved
    print("Error: these instances run a newer Canasta release than this CLI "
          "targets (%s):\n%s\nUpgrading them would move them back to %s. No "
          "instance was upgraded. Upgrade them with the CLI release they came "
          "from, or go back with 'canasta backup restore' to a snapshot taken "
          "before they moved." % (target, "\n".join(newer), target),
          file=sys.stderr)
    sys.exit(1)


def record_major_move(major):
    """Record in the config dir that every instance passed the checks for
    `major`. The CLI of that major upgrades an instance from an earlier
    line only when this says so, so a move that skipped the checks stops
    there."""
    path = os.path.join(get_config_dir(), MAJOR_MOVE_FILE)
    try:
        with open(path, "w") as f:
            f.write("%d\n" % major)
    except OSError as e:
        print("Warning: could not record the checks for %d.x in %s (%s); "
              "the %d.x CLI will refuse to upgrade the instances until it "
              "can." % (major, path, e, major), file=sys.stderr)


def should_prompt_confirmation(cmd_def, yes_passed):
    """Whether to show the generic destructive-confirmation prompt.

    The net fires for a command that declares a "yes" parameter and was
    invoked without --yes.
    """
    has_yes_param = any(
        p["name"] == "yes" for p in cmd_def.get("parameters", [])
    )
    return has_yes_param and not yes_passed


def split_passthrough(remaining):
    """Split argv at the first ``--``.

    Returns ``(args_before, passthrough_tokens)``. The passthrough tokens are
    kept as a list so a quoted argument containing spaces (a SQL string via
    ``-e``, a ``--summary``, a page title) stays a single argv element; joining
    them into one string here would lose the boundaries a later shell-split
    cannot recover.
    """
    if "--" in remaining:
        idx = remaining.index("--")
        return remaining[:idx], remaining[idx + 1:]
    return remaining, []


CONTAINER_RUNTIMES = ("docker", "podman")


# ansible-core in requirements.txt needs it.
MIN_PYTHON = (3, 12)


def check_python_version(version_info=None):
    """Stop when this Python is older than the requirements need.

    pip cannot install the requirements into an older interpreter, so a venv
    created with one keeps running the CLI against dependencies that never
    update.
    """
    version_info = version_info or sys.version_info
    if tuple(version_info[:2]) >= MIN_PYTHON:
        return
    venv = os.path.join(SCRIPT_DIR, ".venv")
    needed = "%d.%d" % MIN_PYTHON
    print(
        "Error: the Canasta CLI needs Python {needed} or newer, but it is "
        "running on Python {found} ({exe}).\nRecreate its virtual environment "
        "with a newer Python:\n"
        "  python{needed} -m venv --clear {venv}\n"
        "  {venv}/bin/pip install -r {repo}/requirements.txt\n"
        "  {venv}/bin/ansible-galaxy collection install -r "
        "{repo}/requirements.yml".format(
            needed=needed,
            found=".".join(str(n) for n in version_info[:3]),
            exe=sys.executable, venv=venv, repo=SCRIPT_DIR),
        file=sys.stderr,
    )
    sys.exit(1)


def validate_container_runtime():
    """Reject an unrecognized CANASTA_CONTAINER_RUNTIME.

    In main() rather than on the Ansible dispatch: direct_commands never
    build extra vars, so a value checked there was accepted or rejected
    depending on which command happened to read it.
    """
    runtime = os.environ.get("CANASTA_CONTAINER_RUNTIME", "").strip()
    if runtime and runtime not in CONTAINER_RUNTIMES:
        print(
            "Error: CANASTA_CONTAINER_RUNTIME is '%s'. Valid values are %s."
            % (runtime, " and ".join("'%s'" % r for r in CONTAINER_RUNTIMES)),
            file=sys.stderr,
        )
        sys.exit(1)


def split_global_args(raw_args, data):
    """Split argv into the global flags and the rest.

    Returns (global_args, remaining, passthrough).
    """
    # Extract --verbose from args BEFORE the subcommand only. Prevents
    # "-v" in "maintenance exec -i x php -v" from being consumed as
    # --verbose; a pre-command --verbose goes into a global parser, a
    # post-command --verbose (long form) is also hoisted, and -v after
    # a subcommand is left alone so passthrough scripts keep their -v.
    pre_cmd = []
    post_cmd = []
    found_cmd = False
    cmd_names = {c["name"].split("_")[0] for c in data["commands"]}
    cmd_names |= {display_name(n) for n in cmd_names}
    for arg in raw_args:
        if found_cmd:
            post_cmd.append(arg)
        elif not arg.startswith("-") and arg in cmd_names:
            found_cmd = True
            post_cmd.append(arg)
        else:
            pre_cmd.append(arg)

    # Hoist post-command --verbose into pre_cmd so the global parser
    # catches it. Stop at "--" so passthrough args are untouched. Only
    # the long form — "-v" after a subcommand is ambiguous (could be
    # "php -v") and stays where it is.
    post_filtered = []
    i = 0
    while i < len(post_cmd):
        arg = post_cmd[i]
        if arg == "--":
            post_filtered.extend(post_cmd[i:])
            break
        if arg == "--verbose":
            pre_cmd.append(arg)
            i += 1
            continue
        post_filtered.append(arg)
        i += 1
    post_cmd = post_filtered

    global_parser = argparse.ArgumentParser(add_help=False)
    global_parser.add_argument("--verbose", "-v", action="store_true",
                               default=False)
    global_args, pre_remaining = global_parser.parse_known_args(pre_cmd)

    # Recombine: unused pre-command args + all post-command args
    remaining = pre_remaining + post_cmd

    # Handle -- separator for pass-through args. Consumers already accept a list
    # (the exec handler uses it directly; the Ansible path space-joins it to the
    # same string a string passthrough would have produced).
    remaining, passthrough = split_passthrough(remaining)
    return global_args, remaining, passthrough


def inject_passthrough(args, data, passthrough):
    """Put the args after -- into the command's first positional."""
    if not passthrough:
        return
    cmd_name = resolve_command_name(args) if args.command else None
    # Derive positional param name from definitions
    cmd_index = {c["name"]: c for c in data["commands"]}
    cmd_def = cmd_index.get(cmd_name, {})
    pos_params = [p["name"] for p in cmd_def.get("parameters", [])
                  if p.get("positional")]
    if pos_params:
        setattr(args, pos_params[0], passthrough)


def resolve_command_or_exit(parser, args, data):
    """The invoked command's internal name; prints help or an error and
    exits when there is none.
    """
    if not args.command:
        parser.print_help()
        sys.exit(1)

    command_name = resolve_command_name(args)
    if not command_name:
        parser.print_help()
        sys.exit(1)

    # Verify command exists in definitions
    all_cmd_names = {c["name"] for c in data["commands"]}
    if command_name not in all_cmd_names:
        # Subcommand group invoked without a subcommand (e.g. 'canasta gitops'):
        # list the subcommands with descriptions instead of erroring.
        if command_name in SUBCOMMAND_GROUPS:
            print_subcommand_help(command_name, data)
            sys.exit(2)
        # Same for a bare nested group (e.g. 'canasta backup schedule',
        # 'canasta storage setup'): list its leaf subcommands.
        nested = nested_group_for(command_name)
        if nested:
            print_nested_subcommand_help(nested[0], nested[1], data)
            sys.exit(2)
        print("Unknown command: %s" % command_name, file=sys.stderr)
        sys.exit(1)
    return command_name


def validate_command_args(cmd_def, args):
    """Normalize and validate the parsed arguments before dispatch."""
    # Normalize orchestrator alias: k8s → kubernetes.
    if getattr(args, "orchestrator", None) is not None:
        args.orchestrator = canasta_config.normalize_orchestrator(
            args.orchestrator)

    # CLI-layer parameter validation (required_unless, orchestrator_only,
    # named regex validators). Runs before Ansible so typos fail in
    # milliseconds; the playbook re-validates the same metadata as a
    # backstop. Exit on the first error in evaluation order.
    for code, message in collect_cli_param_errors(cmd_def, args):
        print(message, file=sys.stderr)
        sys.exit(code)


def run_preflight_checks(command_name, args):
    """Refusals that apply before either the direct or the Ansible path."""
    check_root_in_foreign_config_dir()
    warn_root_on_shared_install()

    # Pre-flight: a duplicate instance ID is an expected refusal, not a
    # crash. Catch it here so it exits with EXIT_ALREADY_EXISTS instead
    # of the opaque Ansible task-failure code (the playbook still checks
    # as a backstop).
    if command_name == "create":
        check_create_precondition(args)

    # Pre-flight: the Docker-mode CLI cannot drive a Podman instance that
    # is local to this controller. Refuse before either path starts, so
    # the operator gets the reason instead of a mid-operation rc=127.
    # `install` is exempt: it never drives an instance's compose stack —
    # it provisions host-level software, and a local install cannot run
    # from the container. See check_docker_mode_install_target below.
    if command_name != "install":
        check_docker_mode_can_reach_runtime(args)

    # Pre-flight: `canasta install` provisions software on the target
    # host, which the container cannot do for the controller itself.
    # Refuse local installs (no target, localhost, or -i resolving to a
    # local instance) up front; remote targets run over SSH on the
    # target.
    if command_name == "install":
        check_docker_mode_install_target(args)

    # Pre-flight: a gitops init key exported outside a mounted directory
    # is lost with the container, after the repository has been pushed.
    if command_name == "gitops_init":
        check_docker_mode_key_path(args)

    # Interactive exec: bypass Ansible for TTY support.
    if command_name == "maintenance_exec":
        if handle_interactive_exec(args):
            # handle_interactive_exec calls os.execvp and never returns
            # when it handles the command; returns False to fall through
            # to Ansible for the service-listing case.
            pass


def run_direct_path(command_name, cmd_def, cmd_index, args, lock_fd):
    """Run the command on the direct path when it has a handler.

    Exits with the handler's result; returns the (command name, definition)
    to hand to Ansible otherwise, which an AnsibleHandoff may change.
    """
    # Direct command bypass: run simple commands without Ansible overhead.
    # direct_only commands always run via direct_commands and never fall
    # through to Ansible — CANASTA_FORCE_ANSIBLE has no effect on them
    # because they have no playbook. A handler may still hand the rest of
    # its run to another command's playbook (AnsibleHandoff).
    direct_only = cmd_def.get("direct_only", False)
    if direct_only or not os.environ.get("CANASTA_FORCE_ANSIBLE"):
        import direct_commands
        if direct_commands.is_direct_command(command_name):
            result = direct_commands.run_direct_command(command_name, args)
            if isinstance(result, direct_commands.AnsibleHandoff):
                command_name = result.command
                cmd_def = cmd_index.get(command_name, {})
                # A second flock on the held lock file would refuse this
                # run as busy, so keep the lock the first command took.
                if lock_fd is None:
                    acquire_instance_lock(command_name, args)
            elif result is not direct_commands.FALLBACK:
                sys.exit(result)
            elif direct_only:
                print(
                    "Error: command '%s' is direct_only but its handler "
                    "returned FALLBACK — no Ansible playbook to fall back to."
                    % command_name,
                    file=sys.stderr,
                )
                sys.exit(1)
    return command_name, cmd_def


def confirm_destructive_command(cmd_def, command_name, args):
    """Ask before running a command that has a --yes parameter without it."""
    # If the command defines a "yes" parameter and the user did not pass it,
    # prompt interactively rather than making them re-run with --yes.
    if should_prompt_confirmation(cmd_def, getattr(args, "yes", False)):
        description = cmd_def.get("description", command_name)
        instance_id = getattr(args, "id", None)
        host = getattr(args, "host", None)
        if instance_id:
            target = " '%s'" % instance_id
        elif host:
            target = " '%s'" % host
        else:
            target = ""
        try:
            answer = input(
                "%s%s. Continue? [y/N] "
                % (description, target)
            )
        except (EOFError, KeyboardInterrupt):
            print("\nOperation canceled.")
            sys.exit(1)
        if answer.strip().lower() != "y":
            print("Operation canceled.")
            sys.exit(0)
        # Tell the playbook to skip its own confirmation check
        args.yes = True


def main():
    check_python_version()
    validate_container_runtime()
    data = load_definitions()
    parser = build_parser(data)

    global_args, remaining, passthrough = split_global_args(
        sys.argv[1:], data)

    # Parse with the full parser (subcommands + flags)
    args = parser.parse_args(remaining)

    # Merge global verbose into args
    args.verbose = global_args.verbose or args.verbose

    inject_passthrough(args, data, passthrough)
    hoist_flags_from_remainder(args)

    command_name = resolve_command_or_exit(parser, args, data)
    cmd_index = {c["name"]: c for c in data["commands"]}
    cmd_def = cmd_index.get(command_name, {})

    validate_command_args(cmd_def, args)
    # Before the direct-command dispatch, so both paths read these the same.
    apply_instance_host_paths(cmd_def, args)

    check_command_orchestrator(cmd_def, command_name, args)
    run_preflight_checks(command_name, args)
    warn_kubernetes_deprecated(command_name, cmd_def, args)

    lock_fd = acquire_instance_lock(command_name, args)

    command_name, cmd_def = run_direct_path(
        command_name, cmd_def, cmd_index, args, lock_fd)

    confirm_destructive_command(cmd_def, command_name, args)

    ansible_playbook = find_ansible_playbook()
    ansible_args = build_ansible_args(
        ansible_playbook, command_name, args, data
    )

    # Run the self-update before exec so the playbook process sees
    # the pulled code (ansible.cfg, module_utils, modules, playbooks)
    # at startup. Used to be the first task of upgrade.yml itself,
    # but running it inside the playbook means ansible-playbook's
    # in-memory config goes stale on cfg changes.
    if command_name == "upgrade":
        # Set by the canasta-docker wrapper for 'upgrade --allow-major' to
        # a higher major: this run only upgrades, checks and backs up the
        # instances, and the wrapper moves the CLI if it succeeds. A native
        # install re-runs itself with it set to 1 after stepping to the
        # latest release of its major; that run goes on to the new major.
        step_major = _wrapper_target_major()
        if step_major is not None:
            sys.exit(0 if before_major_upgrade(
                ansible_playbook, command_name, args, data,
                step_major) else 1)
        checked_majors = []

        def before_major(major):
            checked_majors.append(major)
            return before_major_upgrade(
                ansible_playbook, command_name, args, data, major)

        self_update_cli(
            dev=getattr(args, "dev", False),
            allow_major=getattr(args, "allow_major", False),
            dry_run=getattr(args, "dry_run", False),
            before_major=before_major,
        )
        # Only a dry run is still here after checking for a new major.
        skip = _skip_instances(check_newer_instances(*checked_majors))
        if skip:
            ansible_args = build_ansible_args(
                ansible_playbook, command_name, args, data, extra=skip)

    sys.stdout.flush()
    sys.stderr.flush()
    os.execvp(ansible_args[0], ansible_args)


if __name__ == "__main__":
    main()
