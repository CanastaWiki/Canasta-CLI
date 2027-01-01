"""backup list command."""

import json
import os
import re
import subprocess
import sys


from . import _helpers
from ._helpers import register


# Pulling the restic image and listing a remote repository can take longer
# than an ordinary remote command, so local and remote runs share one limit.
_RESTIC_TIMEOUT = 60

# A repository that restic reads as a folder relative to its working
# directory. Keep in step with roles/compose/tasks/run_backup.yml.
_RELATIVE_REPO = re.compile(r"local:(?!/)|[^A-Za-z/]|[A-Za-z]:|(?!/)[^:]+$")


def _run(host, cmd):
    """Run `cmd` on `host`; return (rc, stdout, stderr)."""
    if _helpers._is_localhost(host):
        try:
            result = subprocess.run(
                ["bash", "-c", cmd],
                capture_output=True, text=True, timeout=_RESTIC_TIMEOUT,
            )
        except (subprocess.TimeoutExpired, OSError) as e:
            return 1, "", "Error: %s" % e
        return result.returncode, result.stdout, result.stderr
    # _ssh_run prints the remote stderr itself on failure. The command uses
    # process substitution, so it needs bash whatever the login shell is.
    rc, stdout = _helpers._ssh_run(
        host, "bash -c %s" % _helpers._shell_quote(cmd),
        timeout=_RESTIC_TIMEOUT)
    return rc, stdout, ""


def env_warning(path, content):
    """Return the warning for CRLF endings in .env, which reach restic
    literally through --env-file, or "" when there are none."""
    if not _helpers._lint_env_content(content):
        return ""
    return (
        "Warning: %s/.env has CRLF line endings. Docker --env-file passes "
        "the CR to restic literally (unlike 'canasta config get', which "
        "strips it) — a common cause of restic 'wrong password' or backend "
        "auth failures. Use LF line endings." % path
    )


def incomplete_warning(snapshots_json):
    """Return the warning for `restic snapshots --json --tag INCOMPLETE`
    output, or "" when there is nothing to warn about."""
    try:
        snapshots = json.loads(snapshots_json or "[]")
    except ValueError:
        return ""
    if not snapshots:
        return ""
    lines = [
        "WARNING: %d INCOMPLETE snapshot(s):"
        % len(snapshots)
    ]
    for snap in sorted(snapshots, key=lambda s: s.get("time", "")):
        tags = snap.get("tags") or []
        missing = [t[len("missing-db:"):] for t in tags
                   if t.startswith("missing-db:")]
        if "missing-files" in tags:
            missing.append("files that could not be read")
        half = "half-restored" in tags
        flaws = []
        if missing or not half:
            flaws.append("missing: " + (", ".join(missing) or "(unrecorded)"))
        if half:
            flaws.append("taken of a half-restored instance")
        lines.append("  %s  %s  %s" % (
            snap.get("short_id", snap.get("id", "")[:8]),
            snap.get("time", "")[:19].replace("T", " "),
            "; ".join(flaws),
        ))
    return "\n".join(lines)


@register("backup_list")
def cmd_backup_list(args):
    inst_id, inst = _helpers._resolve_instance(args)
    host = inst.get("host") or "localhost"
    path = inst.get("path", "")

    bvol = "canasta-backup-%s" % os.path.basename(path)
    env_content = _helpers._read_env_content(path, host)
    env_vars = {k: v for k, v, c in _helpers._parse_env_entries(env_content)
                if not c and k}
    local_repo = env_vars.get("RESTIC_REPOSITORY", "")
    if not local_repo or not env_vars.get("RESTIC_PASSWORD", ""):
        print("RESTIC_REPOSITORY and RESTIC_PASSWORD must be set in .env.",
              file=sys.stderr)
        return 1
    if _RELATIVE_REPO.match(local_repo):
        print("RESTIC_REPOSITORY is a relative path, which restic cannot "
              "keep. Set it to an absolute path, such as "
              "/srv/backups/wiki.", file=sys.stderr)
        return 1
    warning = env_warning(path, env_content)
    if warning:
        print(warning, file=sys.stderr)
    local_mount = ""
    # Docker creates a missing bind-mount source; Podman refuses it.
    mkdir_repo = ""
    # restic reads local:/path as the folder /path too.
    repo_dir = local_repo[len("local:"):] if local_repo.startswith(
        "local:/") else local_repo
    if repo_dir.startswith("/"):
        qrepo = _helpers._shell_quote(repo_dir)
        local_mount = "-v %s:%s" % (qrepo, qrepo)
        mkdir_repo = "mkdir -p -m 0755 %s || exit; " % qrepo

    qpath = _helpers._shell_quote(path)
    runtime = _helpers._resolve_inspect_cmd(inst)

    restic_image = _helpers._load_vars("tool_versions.yml")["restic_image"]

    def restic(restic_args):
        return (
            "%(mkdir)s"
            "%(rt)s volume create %(vol)s >/dev/null 2>&1; "
            "%(rt)s run --rm -i "
            "--env-file <(%(decode)s) "
            "-v %(vol)s:/currentsnapshot "
            "%(local_mount)s "
            "%(image)s "
            "--cache-dir /tmp/restic-cache "
            "%(args)s"
        ) % {"vol": _helpers._shell_quote(bvol),
             "decode": _helpers.canasta_env_quote.decode_sed_command(
                 qpath + "/.env"),
             "local_mount": local_mount, "rt": runtime,
             "mkdir": mkdir_repo,
             "image": restic_image,
             "args": restic_args}

    rc, stdout, stderr = _run(host, restic("snapshots"))
    if stdout.strip():
        print(stdout.strip())
    # restic writes its diagnostics to stderr, so dropping them
    # leaves a failure (unreachable repository, wrong password,
    # locked repo) indistinguishable from a repository with no
    # snapshots.
    if rc != 0:
        if stderr.strip():
            print(stderr.strip(), file=sys.stderr)
        return rc

    # The table shows INCOMPLETE as just another tag, so spell out what
    # each INCOMPLETE snapshot is missing below it.
    if "INCOMPLETE" in stdout:
        jrc, jout, _ = _run(
            host, restic("snapshots --json --tag INCOMPLETE"))
        warning = incomplete_warning(jout) if jrc == 0 else (
            "WARNING: snapshots tagged INCOMPLETE do not hold a whole "
            "instance.")
        if warning:
            print()
            print(warning)
    return rc
