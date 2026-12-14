#!/usr/bin/python
# -*- coding: utf-8 -*-

"""Ansible module: one poll of the web container while it starts.

The canasta image runs update.php for every wiki before it starts Apache,
so web is not ready until update.php is done, and on a large wiki that can
take hours. Each call reads the log lines web wrote since the previous
call, relays those of the startup maintenance scripts, and reports whether
web is ready. It is meant to be retried with `until`; the state between
calls is kept in a small file named for the container.

The time limit does not run while the maintenance scripts do: a start that
is busy in update.php is not a start that hung.
"""

from __future__ import absolute_import, division, print_function
__metaclass__ = type

DOCUMENTATION = r"""
---
module: canasta_web_boot
short_description: Poll a starting web container and relay its update.php output
description:
  - Reads the web container's new log lines, returns those of the startup
    maintenance scripts in C(output), and reports whether web is ready.
  - Retry it with C(until: result.ready or result.timed_out).
options:
  inspect_command:
    description: The container runtime command, such as docker or podman.
    type: str
    default: docker
  container:
    description: The web container's id.
    type: str
    required: true
  check:
    description: >-
      health asks the runtime for the container's health status. answer
      asks web for /server-status, for runtimes that report no health.
    type: str
    choices: [health, answer]
    default: health
  started_after:
    description: >-
      The host's clock (seconds since the epoch) just before the start. Log
      lines older than this are not relayed, so starting a running instance
      does not repeat an earlier start's output.
    type: float
    default: 0
  limit:
    description: >-
      Seconds web may take to become ready, not counting the time its
      maintenance scripts run.
    type: int
    default: 600
  heartbeat:
    description: >-
      Seconds of silence from a running maintenance script after which a
      still-running line is returned.
    type: int
    default: 60
"""

import json
import os
import re
import shlex
import subprocess
import tempfile
import time
from datetime import datetime, timedelta, timezone

# The canasta image's run-all.sh and run-maintenance-scripts.sh print these.
SECTION_START = "Check for the need to run maintenance scripts"
SCRIPT_START = "Run maintenance script:"
# "Running maintenance/update.php for wiki: main" names the wiki whose run
# follows. Lines before it are setup, including the trace of a multi-line
# command, whose continuation lines carry no trace prefix.
WIKI_START = "Running maintenance/"
SECTION_ENDS = (
    "Auto-update completed",
    "Auto update script is disabled",
    "An error occurred when auto-update script was running",
)
RELAY_HEADER = "web is running its startup maintenance scripts:"
# The image's scripts run with xtrace on. Its lines repeat every command,
# markers included ("+ echo 'Auto-update completed'"), so they are dropped.
_XTRACE = re.compile(r"^\++ ")

# Docker writes 2026-12-14T01:05:56.410059639Z, Podman
# 2026-12-13T19:06:01.408177000-06:00. Podman's StartedAt is
# 2026-12-13 19:06:01.40749187 -0600 CST.
_TIME = re.compile(
    r"^(\d{4})-(\d\d)-(\d\d)[T ](\d\d):(\d\d):(\d\d)(?:\.(\d+))?"
    r"\s?(Z|[+-]\d\d:?\d\d)")


def parse_time(text):
    """An aware datetime for a runtime's timestamp, or None."""
    match = _TIME.match(text.strip())
    if not match:
        return None
    year, month, day, hour, minute, second, frac, zone = match.groups()
    micro = int((frac or "0")[:6].ljust(6, "0"))
    if zone == "Z":
        tz = timezone.utc
    else:
        sign = -1 if zone[0] == "-" else 1
        digits = zone[1:].replace(":", "")
        tz = timezone(sign * timedelta(hours=int(digits[:2]),
                                       minutes=int(digits[2:])))
    return datetime(int(year), int(month), int(day), int(hour), int(minute),
                    int(second), micro, tzinfo=tz)


# Podman logs a line written without a newline in parts and prints the
# next part's timestamp in the middle of it: "Purging caches...<stamp> ".
_EMBEDDED_STAMP = re.compile(
    r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d) ")


def parse_log(text):
    """[(datetime, timestamp, line)] for each timestamped log line, oldest
    first. Lines without a timestamp, such as the runtime's own warnings,
    are dropped."""
    entries = []
    for raw in text.splitlines():
        stamp, _, line = raw.partition(" ")
        when = parse_time(stamp)
        if when is not None:
            entries.append((when, stamp, _EMBEDDED_STAMP.sub("", line)))
    entries.sort(key=lambda entry: entry[0])
    return entries


def new_state(container, now, started):
    return {
        "container": container,
        "first_poll": now,
        "clock": now,
        "started": started,
        "section": "before",
        "relaying": False,
        "buffer": [],
        "last_stamp": "",
        "last_time": None,
        "seen_at_last": 0,
        "last_output": now,
        "scripts_since": None,
    }


def advance(state, entries, now, started_after, heartbeat):
    """Feed new log entries through the state; return the lines to relay."""
    output = []
    last_time = state["last_time"]
    # --since includes lines at its own timestamp, and two lines can share
    # one, so the lines already seen at the last timestamp are counted.
    skip = state["seen_at_last"]
    for when, stamp, line in entries:
        moment = when.timestamp()
        if last_time is not None and moment < last_time:
            continue
        if last_time is not None and moment == last_time and skip > 0:
            skip -= 1
            continue
        if state["started"] is not None and moment < state["started"]:
            continue
        if moment == last_time:
            state["seen_at_last"] += 1
        else:
            state["seen_at_last"] = 1
            skip = 0
        last_time = moment
        state["last_stamp"] = stamp
        if _XTRACE.match(line):
            continue
        relay = moment >= started_after - 1
        emitted = []
        if SECTION_START in line:
            state["section"] = "in"
            state["relaying"] = False
            state["buffer"] = [line]
            continue
        if state["section"] != "in":
            continue
        if state["relaying"]:
            emitted.append(line)
        else:
            state["buffer"].append(line)
            if line.startswith(SCRIPT_START):
                state["relaying"] = True
                state["scripts_since"] = now
                buffered = state["buffer"]
                starts = [i for i, text in enumerate(buffered)
                          if text.startswith(WIKI_START)]
                emitted = [RELAY_HEADER] + buffered[starts[-1] if starts
                                                    else len(buffered) - 1:]
                state["buffer"] = []
        if any(end in line for end in SECTION_ENDS):
            state["section"] = "after"
            state["relaying"] = False
            state["buffer"] = []
            # The limit starts again once the scripts are done.
            state["clock"] = now
        if relay and emitted:
            output.extend(emitted)
    state["last_time"] = last_time
    if output:
        state["last_output"] = now
    elif (state["relaying"] and state["section"] == "in"
          and now - state["last_output"] >= heartbeat):
        minutes = int((now - state["scripts_since"]) // 60)
        output.append("(maintenance scripts still running, %d minute%s so far)"
                      % (minutes, "" if minutes == 1 else "s"))
        state["last_output"] = now
    return output


def timed_out(state, now, limit):
    return state["section"] != "in" and now - state["clock"] > limit


def state_path(container):
    return os.path.join(tempfile.gettempdir(),
                        "canasta-web-boot-%s.json" % re.sub(r"\W", "", container))


def load_state(path, container):
    try:
        with open(path) as handle:
            state = json.load(handle)
    except (OSError, ValueError):
        return None
    return state if state.get("container") == container else None


def poll(run, inspect, container, check, started_after, limit, heartbeat,
         now, path):
    """One poll. run(argv) -> (rc, stdout, stderr)."""
    base = shlex.split(inspect)
    state = load_state(path, container)
    if state is None:
        rc, out, _ = run(base + ["inspect", "-f",
                                 "{{.State.StartedAt}}", container])
        started = parse_time(out) if rc == 0 else None
        state = new_state(container, now,
                          started.timestamp() if started else None)
    argv = base + ["logs", "--timestamps"]
    if state["last_stamp"]:
        argv += ["--since", state["last_stamp"]]
    rc, out, err = run(argv + [container])
    entries = parse_log(out + "\n" + err) if rc == 0 else []
    output = advance(state, entries, now, started_after, heartbeat)

    if check == "health":
        rc, out, _ = run(base + ["inspect", "-f",
                                 "{{.State.Health.Status}}", container])
        status = out.strip() if rc == 0 else ""
        ready = status == "healthy"
    else:
        rc, _, _ = run(base + ["exec", container, "wget", "-q",
                               "--method=HEAD", "127.0.0.1/server-status"])
        ready = rc == 0
        status = "answering" if ready else "not answering"

    expired = not ready and timed_out(state, now, limit)
    if ready or expired:
        try:
            os.remove(path)
        except OSError:
            pass
    else:
        with open(path, "w") as handle:
            json.dump(state, handle)
    return {
        "ready": ready,
        "status": status,
        "timed_out": expired,
        "maintenance": state["section"] == "in",
        "output": "\n".join(output),
        "waited": int(now - state["first_poll"]),
    }


def _run(argv):
    proc = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          universal_newlines=True, errors="replace")
    return proc.returncode, proc.stdout, proc.stderr


def run_module():
    from ansible.module_utils.basic import AnsibleModule
    module = AnsibleModule(
        argument_spec=dict(
            inspect_command=dict(type="str", default="docker"),
            container=dict(type="str", required=True),
            check=dict(type="str", choices=["health", "answer"],
                       default="health"),
            started_after=dict(type="float", default=0),
            limit=dict(type="int", default=600),
            heartbeat=dict(type="int", default=60),
        ),
        supports_check_mode=True,
    )
    params = module.params
    result = poll(_run, params["inspect_command"], params["container"],
                  params["check"], params["started_after"], params["limit"],
                  params["heartbeat"], time.time(),
                  state_path(params["container"]))
    module.exit_json(changed=False, **result)


def main():
    run_module()


if __name__ == "__main__":
    main()
