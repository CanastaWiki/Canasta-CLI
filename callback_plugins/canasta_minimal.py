# -*- coding: utf-8 -*-

"""Minimal callback plugin for the Canasta CLI.

Suppresses all Ansible framework output and only displays:
- Messages from ansible.builtin.debug tasks (the command's actual output)
- Error/failure messages
- Fatal messages

This gives the wrapper script a clean CLI experience.
"""

from __future__ import absolute_import, division, print_function
__metaclass__ = type

DOCUMENTATION = """
    name: canasta_minimal
    type: stdout
    short_description: Minimal output for Canasta CLI
    description:
        - Only shows debug messages and errors.
"""

from ansible.plugins.callback import CallbackBase


class CallbackModule(CallbackBase):
    CALLBACK_VERSION = 2.0
    CALLBACK_TYPE = "stdout"
    CALLBACK_NAME = "canasta_minimal"

    def __init__(self):
        super().__init__()

    # --- Suppress everything by default ---

    def v2_playbook_on_play_start(self, play):
        pass

    def v2_playbook_on_task_start(self, task, is_conditional):
        pass

    def v2_playbook_on_handler_task_start(self, task):
        pass

    def v2_playbook_on_include(self, included_file):
        pass

    def v2_playbook_on_stats(self, stats):
        # Show nothing on success; on failure the error was already printed
        pass

    def v2_runner_on_start(self, host, task, *args, **kwargs):
        pass

    # Messages that should be displayed in green
    _GREEN_PREFIXES = (
        "Please note that mailing",
    )

    # Modules polled with `until` whose `output` is shown on every poll, so
    # a long wait shows its progress as it goes.
    _RELAYING_MODULES = ("canasta_web_boot",)

    def _relay_output(self, result):
        task = getattr(result, "_task", None)
        action = str(getattr(task, "action", "") or "")
        if action.rsplit(".", 1)[-1] not in self._RELAYING_MODULES:
            return False
        output = result._result.get("output")
        if output:
            self._display.display(str(output))
        return True

    def v2_runner_retry(self, result):
        self._relay_output(result)

    def v2_runner_on_ok(self, result, *args, **kwargs):
        if self._relay_output(result):
            return
        # Only show output from debug tasks (filter Ansible internal messages)
        # result may be a CallbackTaskResult or a Task for implicit tasks
        if hasattr(result, '_task'):
            if result._task.action in ("ansible.builtin.debug", "debug"):
                msg = result._result.get("msg")
                # A debug 'msg' may be a list (one element per line). Render
                # it line-by-line rather than as a Python list repr.
                if isinstance(msg, (list, tuple)):
                    msg = "\n".join(str(m) for m in msg)
                if msg and msg not in ("All items completed", "All items skipped"):
                    msg_str = str(msg)
                    if any(msg_str.startswith(p) for p in self._GREEN_PREFIXES):
                        self._display.display(msg_str, color="green")
                    else:
                        self._display.display(msg_str)

    def v2_runner_item_on_ok(self, result, *args, **kwargs):
        # A looped task reports each item here and then an aggregate through
        # v2_runner_on_ok whose msg is "All items completed", which is
        # filtered there, so each item's debug msg is shown exactly once.
        self.v2_runner_on_ok(result)

    def v2_runner_on_skipped(self, *args, **kwargs):
        # Ansible calls this with either (result) or (host, task, utr)
        # depending on whether it's a regular task or a meta task.
        # Accept any arguments and suppress all output.
        pass

    def v2_runner_on_unreachable(self, result, *args, **kwargs):
        self._display.display(
            "ERROR: Host unreachable: %s" % result._result.get("msg", ""),
            color="red",
            stderr=True,
        )

    def v2_runner_on_failed(self, result, *args, **kwargs):
        ignore_errors = kwargs.get("ignore_errors", False)
        if ignore_errors:
            return
        # Suppress the generic "One or more items failed" — the individual
        # item failures were already displayed via v2_runner_item_on_failed.
        if result._result.get("msg", "") == "One or more items failed":
            return
        self._display_failure(result)

    def _display_failure(self, result):
        """Render a failed command/task result: the message (with cmd +
        exception diagnostics for spawn failures), the command's stdout
        when the message is the generic 'non-zero return code', and
        stderr. Shared by task-level and loop-item failures so both
        surface the underlying command output, not just the opaque
        generic message."""
        msg = result._result.get("msg", "")
        stderr = result._result.get("stderr", "")
        stdout = result._result.get("stdout", "")
        cmd = result._result.get("cmd", "")
        exc = result._result.get("exception", "")
        # For command failures, msg is generic "non-zero return code"
        # but stdout/stderr have the actual error from the command.
        if stdout and msg and "non-zero return code" in msg:
            self._display.display("Error: %s" % stdout.strip(), color="red", stderr=True)
        elif msg:
            # Surface the command line and the underlying exception for
            # the OSError-on-spawn path (Ansible's command/shell module
            # emits msg="Error executing command." with empty stdout/
            # stderr when execve fails, e.g. binary not on PATH). Without
            # this the user sees only the opaque generic message.
            extra = self._format_cmd_diagnostics(cmd, exc)
            if extra:
                self._display.display(
                    "Error: %s%s" % (msg, extra),
                    color="red", stderr=True,
                )
            else:
                self._display.display("Error: %s" % msg, color="red", stderr=True)
        if stderr:
            self._display.display(stderr, color="red", stderr=True)

    @staticmethod
    def _format_cmd_diagnostics(cmd, exc):
        """Render the cmd + last-line-of-exception suffix for command
        module failures. Returns an empty string when neither is useful."""
        parts = []
        if cmd:
            cmd_str = cmd if isinstance(cmd, str) else " ".join(str(c) for c in cmd)
            cmd_str = cmd_str.strip()
            if cmd_str:
                parts.append("cmd: %s" % cmd_str)
        if exc:
            # Tracebacks are multi-line; the most actionable line is the
            # final non-empty one (e.g. "FileNotFoundError: [Errno 2] No
            # such file or directory: 'git-crypt'").
            for line in reversed(str(exc).splitlines()):
                line = line.strip()
                if not line:
                    continue
                # Ansible sets exception="(traceback unavailable)" for
                # task types that have no real traceback (notably
                # ansible.builtin.fail). Skip — surfacing it as
                # diagnostic text just produces "Error: real-msg
                # ((traceback unavailable))" which adds noise without
                # information.
                if line == "(traceback unavailable)":
                    continue
                parts.append(line)
                break
        if not parts:
            return ""
        return " (%s)" % "; ".join(parts)

    def v2_runner_item_on_failed(self, result, *args, **kwargs):
        # Respect the task's ignore_errors. Unlike v2_runner_on_failed,
        # item callbacks are not handed ignore_errors as a kwarg, and the
        # per-item _ansible_ignore_errors marker is consumed during loop
        # aggregation before the callback runs (it is absent from the item
        # result). The reliable signal across ansible-core versions is the
        # task's own ignore_errors. Without this check, a failed loop item
        # in an ignore_errors task (e.g. the "OK if dir already moved" mv
        # in the directory-structure migration) leaks a bare "Error: ..."
        # into the upgrade output even though the failure is being ignored.
        if (kwargs.get("ignore_errors")
                or result._result.get("_ansible_ignore_errors")
                or getattr(getattr(result, "_task", None), "ignore_errors", None)):
            return
        # Display the specific item's failure the same way as a task-level
        # failure: the message plus the command's stdout/stderr. A looped
        # command that fails (e.g. 'git add' on a path outside the repo)
        # otherwise surfaces only the opaque generic "non-zero return
        # code", dropping git's own reason on stderr.
        self._display_failure(result)

    def v2_playbook_on_no_hosts_matched(self):
        self._display.display("Error: No matching hosts found", color="red", stderr=True)
