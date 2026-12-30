"""The major move's playbooks leave out `upgrade_skip_instances`, the
instances already on the new major: this release would move them back."""

import json
import os
import subprocess
import sys

import pytest
import yaml

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
PLAYBOOKS = os.path.join(REPO_ROOT, "playbooks")
LOOPS = ("include_tasks", "include_role")


def _record(task):
    """Replace a per-instance include with a record of the ids it is run for."""
    key = next((k for k in task if k.rsplit(".", 1)[-1] in LOOPS), None)
    if "block" in task:
        task["block"] = [_record(t) for t in task["block"]]
    elif key:
        target = task.pop(key)
        name = target if isinstance(target, str) else target["name"]
        var = task.get("loop_control", {}).get("loop_var", "item")
        item = ("%s.value | map(attribute='key') | list" % var
                if var == "_edge_host" else
                "[%s.key]" % var if var == "_inst" else "[%s]" % var)
        task.pop("vars", None)
        task["ansible.builtin.set_fact"] = {
            "_reached": "{{ _reached | combine({%r: _reached[%r] | default([]) + %s}) }}"
                        % (name, name, item)}
    return task


def _run(tmp_path, playbook, instances, skip, **extra):
    config = tmp_path / "config"
    config.mkdir()
    (config / "conf.json").write_text(json.dumps({"Instances": instances}))
    with open(os.path.join(PLAYBOOKS, playbook)) as f:
        tasks = [_record(t) for t in yaml.safe_load(f)]
    # The includes at the top run only when their variable is set, and
    # end_play would end this play before it reports.
    tasks = [t for t in tasks if "ansible.builtin.meta" not in t
             and "is defined" not in str(t.get("when", ""))]
    out = tmp_path / "out.json"
    play = tmp_path / "play.yml"
    play.write_text(yaml.safe_dump([{
        "hosts": "localhost", "connection": "local", "gather_facts": False,
        "vars": {"ansible_python_interpreter": sys.executable,
                 "canasta_root": REPO_ROOT, "_reached": {},
                 "compose_command": "docker compose", "inspect_command": "docker",
                 **({"upgrade_skip_instances": skip} if skip else {}), **extra},
        "tasks": [{"ansible.builtin.add_host": {"name": "canasta_controller"}}]
        + tasks + [{"ansible.builtin.copy": {
            "content": "{{ _reached | to_json }}", "dest": str(out)}}],
    }], sort_keys=False))
    env = {k: v for k, v in os.environ.items() if not k.startswith("ANSIBLE_")}
    env.update(ANSIBLE_NOCOLOR="1", ANSIBLE_LOCALHOST_WARNING="0",
               ANSIBLE_HOME=str(tmp_path / "ansible-home"),
               ANSIBLE_LIBRARY=os.path.join(REPO_ROOT, "roles", "common", "library"),
               ANSIBLE_MODULE_UTILS=os.path.join(
                   REPO_ROOT, "roles", "common", "module_utils"),
               ANSIBLE_FILTER_PLUGINS=os.path.join(REPO_ROOT, "filter_plugins"),
               CANASTA_CONFIG_DIR=str(config))
    ansible = os.path.join(os.path.dirname(sys.executable), "ansible-playbook")
    proc = subprocess.run([ansible, "-i", "localhost,", str(play)],
                          capture_output=True, text=True, env=env, cwd=tmp_path)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return json.loads(out.read_text()), proc.stdout


INSTANCES = {
    "old": {"path": "/x/old", "host": "localhost"},
    "new": {"path": "/x/new"},
    "elsewhere": {"path": "/x/elsewhere", "host": "admin@wiki.example.com"},
}


@pytest.mark.parametrize("dry_run", [False, True])
def test_upgrade_leaves_them_out(tmp_path, dry_run):
    reached, stdout = _run(tmp_path, "upgrade.yml", INSTANCES,
                           ["new", "elsewhere"], dry_run=dry_run)
    if dry_run:
        assert reached == {"_check_host.yml": ["localhost"],
                           "_edge_dry_run_host.yml": ["old", "new"],
                           "_upgrade_dry_run_instance.yml": ["old"]}
        assert "would upgrade 1 instance(s): old" in stdout
    else:
        # The host's edge plan still sees every instance that shares it.
        assert reached == {"_check_host.yml": ["localhost"],
                           "_edge_move_host.yml": ["old", "new"],
                           "_upgrade_instance.yml": ["old"],
                           "_prune_host.yml": ["localhost"]}
        assert "Upgraded 1 instance(s)." in stdout


def test_a_refused_host_does_not_count_them(tmp_path):
    _, stdout = _run(tmp_path, "upgrade.yml",
                     dict(INSTANCES, other={"path": "/x/other",
                                            "host": "wiki2.example.com"}),
                     ["new"], _edge_refused=["old", "new"], _edge_refusals=1,
                     _upgrade_failures=[])
    # other and elsewhere upgraded; the refusal itself adds one failure.
    assert "Upgraded 3 instance(s)." in stdout


def test_without_a_skip_every_instance_upgrades(tmp_path):
    reached, _ = _run(tmp_path, "upgrade.yml", INSTANCES, None)
    assert sorted(reached["_upgrade_instance.yml"]) == ["elsewhere", "new", "old"]


def test_the_checks_leave_them_out(tmp_path):
    reached, _ = _run(tmp_path, "_major_preflight.yml", INSTANCES, ["new"],
                      upgrade_preflight_major=5)
    assert sorted(reached["_major_preflight_instance.yml"]) == ["elsewhere", "old"]


def test_the_backups_leave_them_out(tmp_path):
    reached, _ = _run(tmp_path, "_major_backup.yml", INSTANCES, ["new"],
                      upgrade_backup_major=5)
    assert sorted(reached["backup"]) == ["elsewhere", "old"]
