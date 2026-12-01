"""A config set followed by a config unset in the same play.

The Elasticsearch-to-OpenSearch upgrade migration sets
CANASTA_ENABLE_OPENSEARCH and then unsets the Elasticsearch keys. The set's
key and value must not outlive its loop, or the unset validates the
Elasticsearch keys as if setting them and refuses them.
"""

import os
import shutil
import subprocess
import sys

import yaml

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
TASKS = os.path.join(REPO_ROOT, "roles", "config", "tasks")
DEFAULTS = os.path.join(REPO_ROOT, "roles", "config", "defaults", "main.yml")
CLASSIFIER = os.path.join(REPO_ROOT, "vars", "secret_classification.yml")
COMMON = os.path.join(REPO_ROOT, "roles", "common")
# What touches containers, the database or other files; the validation and
# the .env writes run for real.
STUBBED = ("_side_effects.yml", "_unapply_side_effects.yml",
           "_rotate_db_password.yml")


def _task(path, name):
    with open(path) as f:
        return next(t for t in yaml.safe_load(f) if t.get("name") == name)


def _run(tmp_path, settings, keys):
    tasks = tmp_path / "tasks"
    shutil.copytree(TASKS, tasks)
    for name in STUBBED:
        (tasks / name).write_text("- ansible.builtin.meta: noop\n")
    inst = tmp_path / "inst"
    inst.mkdir()
    (inst / ".env").write_text("CANASTA_ENABLE_ELASTICSEARCH=true\n")
    play = tasks / "play.yml"
    play.write_text(yaml.safe_dump([{
        "hosts": "localhost",
        "connection": "local",
        "gather_facts": False,
        "vars_files": [DEFAULTS, CLASSIFIER],
        "vars": {"ansible_python_interpreter": sys.executable,
                 "instance_path": str(inst),
                 "_config_settings": settings,
                 "keys": keys,
                 "_config_web_env_keys": []},
        "tasks": [
            _task(tasks / "_set_config.yml",
                  "Validate, apply side effects, and set each key"),
            _task(tasks / "_unset_config.yml",
                  "Validate, unapply, and remove each key"),
        ],
    }]))
    env = {k: v for k, v in os.environ.items() if not k.startswith("ANSIBLE_")}
    env.update(ANSIBLE_NOCOLOR="1", ANSIBLE_LOCALHOST_WARNING="0",
               ANSIBLE_HOME=str(tmp_path / "ansible-home"),
               ANSIBLE_LIBRARY=os.path.join(COMMON, "library"),
               ANSIBLE_MODULE_UTILS=os.path.join(COMMON, "module_utils"),
               ANSIBLE_FILTER_PLUGINS=os.path.join(REPO_ROOT, "filter_plugins"))
    playbook = os.path.join(os.path.dirname(sys.executable), "ansible-playbook")
    proc = subprocess.run([playbook, "-i", "localhost,", str(play)],
                          capture_output=True, text=True, env=env, cwd=tasks)
    return proc, (inst / ".env").read_text()


def test_unset_after_set_removes_a_key_the_set_would_refuse(tmp_path):
    proc, env = _run(tmp_path, ["CANASTA_ENABLE_OPENSEARCH=true"],
                     "CANASTA_ENABLE_ELASTICSEARCH")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "CANASTA_ENABLE_OPENSEARCH=true" in env
    assert "CANASTA_ENABLE_ELASTICSEARCH" not in env


def test_set_still_refuses_an_elasticsearch_key(tmp_path):
    proc, _ = _run(tmp_path, ["CANASTA_ENABLE_ELASTICSEARCH=true"], "")
    assert proc.returncode != 0
    assert "is not supported" in proc.stdout + proc.stderr
