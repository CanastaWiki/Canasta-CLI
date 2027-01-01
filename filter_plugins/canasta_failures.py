# Jinja filters that turn recorded failures into a summary.
#
# Loaded via the `filter_plugins` path in ansible.cfg (see canasta_crowdsec.py).

import re


def canasta_failure_reason(result, hidden=False):
    """Why a task failed, in one line, from its ansible_failed_result.

    `hidden` is the task's no_log. Ansible hides such a task's output from
    the screen but hands it to a rescue in full, so none of it is used.
    A command's stderr says more than its generic msg, and its last line is
    the error: what comes before can be progress or warnings. A message
    gives its first sentence; the full text, logs included, has already been
    printed with the failure."""
    if hidden:
        return "its output is hidden because it can hold passwords"
    result = result or {}
    failed = [r for r in result.get("results") or []
              if isinstance(r, dict) and r.get("failed")]
    if failed:
        result = failed[0]
    stderr = [line.strip() for line in str(result.get("stderr") or "").splitlines()
              if line.strip()]
    if stderr:
        return stderr[-1]
    words = []
    for line in str(result.get("msg") or "").strip().splitlines():
        if not line.strip() or line.strip().startswith("---"):
            break
        words.append(line.strip())
    first, sep, _ = " ".join(words).partition(". ")
    return first + sep.strip() or "unknown error"


def canasta_failure_count(failures):
    """How many instances or hosts `failures` covers. Each entry about an
    instance starts with its quoted ID, and one instance can have several."""
    return len({re.sub(r"(?s)^('[^']+': ).*", r"\1", str(f))
                for f in failures or []})


class FilterModule:
    def filters(self):
        return {
            "canasta_failure_count": canasta_failure_count,
            "canasta_failure_reason": canasta_failure_reason,
        }
