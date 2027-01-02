"""In-process tests for canasta.py main(): dispatch, exits and prompts."""

import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
import canasta
import direct_commands

_REAL_ACQUIRE = canasta.acquire_instance_lock


class _Execed(Exception):
    """Raised in place of os.execvp so the Ansible hand-off is observable."""


class _Harness:
    def __init__(self):
        self.direct_calls = []
        self.ansible_calls = []
        self.exec_calls = []
        self.direct_result = 0
        self.exec_cwd = None


@pytest.fixture
def harness(monkeypatch, tmp_path):
    h = _Harness()
    monkeypatch.chdir(tmp_path)  # puts the directory back after the test
    monkeypatch.setenv("CANASTA_CONFIG_DIR", str(tmp_path))
    monkeypatch.delenv("CANASTA_FORCE_ANSIBLE", raising=False)
    monkeypatch.delenv("CANASTA_CONTAINER_RUNTIME", raising=False)
    monkeypatch.setattr(canasta, "acquire_instance_lock", lambda *a: None)
    monkeypatch.setattr(
        canasta, "check_docker_mode_can_reach_runtime", lambda a: None)
    monkeypatch.setattr(canasta, "check_create_precondition", lambda a: None)

    def run_direct(name, args):
        h.direct_calls.append((name, args))
        return h.direct_result

    monkeypatch.setattr(direct_commands, "run_direct_command", run_direct)
    monkeypatch.setattr(canasta, "find_ansible_playbook",
                        lambda: "ansible-playbook")

    def build(playbook, name, args, data, extra=None):
        h.ansible_calls.append((name, args))
        h.extra = extra
        return [playbook, "canasta.yml"]

    monkeypatch.setattr(canasta, "build_ansible_args", build)

    def fake_execvp(path, argv):
        h.exec_cwd = os.getcwd()
        raise _Execed(argv)

    monkeypatch.setattr(canasta.os, "execvp", fake_execvp)
    monkeypatch.setattr(canasta, "self_update_cli", lambda **kw: None)
    return h


def _register(config_dir, **releases):
    instances = {}
    for iid, release in releases.items():
        path = config_dir / iid
        path.mkdir()
        (path / ".env").write_text(
            "CANASTA_IMAGE=ghcr.io/canastawiki/canasta:%s\n" % release)
        instances[iid] = {"path": str(path), "host": "localhost"}
    (config_dir / "conf.json").write_text(json.dumps({"Instances": instances}))


def _run(monkeypatch, argv):
    """Run main() with argv; return the exit code, or 'exec' on hand-off."""
    monkeypatch.setattr(sys, "argv", ["canasta"] + argv)
    try:
        canasta.main()
    except SystemExit as e:
        return e.code
    except _Execed:
        return "exec"
    raise AssertionError("main() returned without exiting or exec'ing")


class TestDirectDispatch:
    def test_direct_result_is_the_exit_code(self, harness, monkeypatch):
        harness.direct_result = 4
        assert _run(monkeypatch, ["stop", "-i", "mysite"]) == 4
        assert [c[0] for c in harness.direct_calls] == ["stop"]
        assert harness.ansible_calls == []

    def test_fallback_reaches_ansible(self, harness, monkeypatch):
        harness.direct_result = direct_commands.FALLBACK
        assert _run(monkeypatch, ["stop", "-i", "mysite"]) == "exec"
        assert [c[0] for c in harness.direct_calls] == ["stop"]
        assert [c[0] for c in harness.ansible_calls] == ["stop"]

    def test_force_ansible_skips_fast_path(self, harness, monkeypatch):
        monkeypatch.setenv("CANASTA_FORCE_ANSIBLE", "1")
        assert _run(monkeypatch, ["stop", "-i", "mysite"]) == "exec"
        assert harness.direct_calls == []
        assert [c[0] for c in harness.ansible_calls] == ["stop"]

    def test_force_ansible_ignored_for_direct_only(self, harness, monkeypatch):
        monkeypatch.setenv("CANASTA_FORCE_ANSIBLE", "1")
        assert _run(monkeypatch, ["version"]) == 0
        assert [c[0] for c in harness.direct_calls] == ["version"]
        assert harness.ansible_calls == []

    def test_direct_only_fallback_exits_1(self, harness, monkeypatch, capsys):
        harness.direct_result = direct_commands.FALLBACK
        assert _run(monkeypatch, ["version"]) == 1
        err = capsys.readouterr().err
        assert "command 'version' is direct_only" in err
        assert "no Ansible playbook to fall back to" in err
        assert harness.ansible_calls == []

    def test_handoff_runs_the_named_playbook(self, harness, monkeypatch):
        locks = []
        monkeypatch.setattr(canasta, "acquire_instance_lock",
                            lambda name, args: locks.append(name))
        harness.direct_result = direct_commands.AnsibleHandoff("restart")
        assert _run(monkeypatch, ["rebuild", "-i", "mysite"]) == "exec"
        assert [c[0] for c in harness.direct_calls] == ["rebuild"]
        assert [c[0] for c in harness.ansible_calls] == ["restart"]
        assert harness.ansible_calls[0][1].id == "mysite"
        assert locks == ["rebuild", "restart"]

    def test_handoff_keeps_the_lock_already_held(
            self, harness, monkeypatch, tmp_path):
        (tmp_path / "conf.json").write_text(
            '{"Instances": {"mysite": {"path": "%s", "host": "localhost",'
            ' "orchestrator": "compose"}}}' % tmp_path)
        monkeypatch.setattr(canasta, "acquire_instance_lock",
                            _REAL_ACQUIRE)
        harness.direct_result = direct_commands.AnsibleHandoff("restart")
        assert _run(monkeypatch, ["rebuild", "-i", "mysite"]) == "exec"
        assert [c[0] for c in harness.ansible_calls] == ["restart"]
        assert "rebuild" in (tmp_path / "locks" / "mysite.lock").read_text()

    def test_non_direct_command_goes_to_ansible(self, harness, monkeypatch):
        assert _run(monkeypatch, ["restart", "-i", "mysite"]) == "exec"
        assert harness.direct_calls == []
        assert [c[0] for c in harness.ansible_calls] == ["restart"]


class TestUnknownCommands:
    def test_no_command_exits_1(self, harness, monkeypatch, capsys):
        assert _run(monkeypatch, []) == 1
        assert "usage: canasta" in capsys.readouterr().out

    def test_invalid_command_exits_2_with_suggestion(
            self, harness, monkeypatch, capsys):
        assert _run(monkeypatch, ["strat"]) == 2
        err = capsys.readouterr().err
        assert "invalid choice: 'strat'" in err
        assert "Did you mean 'start'?" in err

    def test_bare_group_lists_subcommands_exits_2(
            self, harness, monkeypatch, capsys):
        assert _run(monkeypatch, ["gitops"]) == 2
        out = capsys.readouterr().out
        assert "status" in out and "diff" in out

    def test_bare_nested_group_exits_2(self, harness, monkeypatch, capsys):
        assert _run(monkeypatch, ["backup", "schedule"]) == 2
        out = capsys.readouterr().out
        assert "set" in out and "list" in out and "remove" in out

    def test_command_missing_from_definitions_exits_1(
            self, harness, monkeypatch, capsys):
        monkeypatch.setattr(canasta, "resolve_command_name",
                            lambda args: "no_such_command")
        assert _run(monkeypatch, ["version"]) == 1
        assert "Unknown command: no_such_command" in capsys.readouterr().err
        assert harness.direct_calls == []


class TestConfirmationPrompt:
    def _answer(self, monkeypatch, value):
        def fake_input(prompt):
            if isinstance(value, BaseException):
                raise value
            return value
        monkeypatch.setattr("builtins.input", fake_input)

    def test_yes_proceeds_with_yes_set(self, harness, monkeypatch):
        self._answer(monkeypatch, "Y ")
        assert _run(monkeypatch, ["delete", "-i", "mysite"]) == "exec"
        assert [c[0] for c in harness.ansible_calls] == ["delete"]
        assert harness.ansible_calls[0][1].yes is True

    @pytest.mark.parametrize("answer", ["", "n", "yes", "no"])
    def test_other_answers_cancel_with_0(
            self, harness, monkeypatch, capsys, answer):
        self._answer(monkeypatch, answer)
        assert _run(monkeypatch, ["delete", "-i", "mysite"]) == 0
        assert "Operation canceled." in capsys.readouterr().out
        assert harness.ansible_calls == []

    @pytest.mark.parametrize("exc", [EOFError(), KeyboardInterrupt()])
    def test_eof_or_interrupt_cancels_with_1(
            self, harness, monkeypatch, capsys, exc):
        self._answer(monkeypatch, exc)
        assert _run(monkeypatch, ["delete", "-i", "mysite"]) == 1
        assert "Operation canceled." in capsys.readouterr().out
        assert harness.ansible_calls == []

    def test_prompt_names_the_instance(self, harness, monkeypatch):
        prompts = []

        def fake_input(prompt):
            prompts.append(prompt)
            return "n"
        monkeypatch.setattr("builtins.input", fake_input)
        _run(monkeypatch, ["delete", "-i", "mysite"])
        assert len(prompts) == 1
        assert "'mysite'" in prompts[0]
        assert prompts[0].endswith("Continue? [y/N] ")

    def test_yes_flag_skips_prompt(self, harness, monkeypatch):
        def fail_input(prompt):
            raise AssertionError("prompted despite --yes")
        monkeypatch.setattr("builtins.input", fail_input)
        assert _run(monkeypatch, ["delete", "-i", "mysite", "--yes"]) == "exec"


class TestGlobalFlagIsolation:
    """The global --verbose flag only consumes from before the command,
    so a post-command -v (e.g. 'php -v' in passthrough args) isn't
    hijacked."""

    @pytest.fixture
    def exec_args(self, harness, monkeypatch):
        seen = []

        def fake_exec(args):
            seen.append(args)
            raise SystemExit(0)
        monkeypatch.setattr(canasta, "handle_interactive_exec", fake_exec)
        return seen

    def test_v_after_command_not_consumed(self, monkeypatch, exec_args):
        assert _run(monkeypatch, [
            "maintenance", "exec", "-i", "mysite", "php", "-v"]) == 0
        args = exec_args[0]
        assert args.verbose is False
        assert args.id == "mysite"
        assert list(args.exec_args) == ["php", "-v"]

    def test_v_before_command_consumed(self, harness, monkeypatch):
        assert _run(monkeypatch, ["-v", "version"]) == 0
        assert harness.direct_calls[0][1].verbose is True

    def test_long_verbose_after_command_hoisted(self, harness, monkeypatch):
        assert _run(monkeypatch, ["version", "--verbose"]) == 0
        assert harness.direct_calls[0][1].verbose is True

    def test_verbose_after_double_dash_left_alone(
            self, monkeypatch, exec_args):
        assert _run(monkeypatch, [
            "maintenance", "exec", "-i", "mysite", "--",
            "php", "--verbose"]) == 0
        args = exec_args[0]
        assert args.verbose is False
        assert list(args.exec_args) == ["php", "--verbose"]

    def test_instance_named_like_command(self, harness, monkeypatch):
        """An instance ID matching a command name is not the command."""
        assert _run(monkeypatch, ["stop", "-i", "maintenance"]) == 0
        name, args = harness.direct_calls[0]
        assert name == "stop"
        assert args.id == "maintenance"
        assert args.verbose is False


class TestCommandOrchestrators:
    """A command declaring `orchestrators:` is refused on an instance of
    another orchestrator before either the direct or the Ansible path."""

    @staticmethod
    def _register(tmp_path, orchestrator):
        import json
        (tmp_path / "conf.json").write_text(json.dumps({"Instances": {
            "mysite": {"path": str(tmp_path / "mysite"), "host": "localhost",
                       "orchestrator": orchestrator},
        }}))

    def test_ansible_command_runs_on_compose(
            self, harness, monkeypatch, tmp_path):
        self._register(tmp_path, "compose")
        assert _run(monkeypatch, ["devmode", "enable", "-i", "mysite"]) \
            == "exec"


class TestUpgradeSelfUpdate:
    @pytest.mark.parametrize("argv,dry_run", [
        (["upgrade"], False), (["upgrade", "--dry-run"], True),
    ])
    def test_dry_run_reaches_the_self_update(self, harness, monkeypatch, argv, dry_run):
        seen = []
        monkeypatch.setattr(canasta, "self_update_cli", lambda **kw: seen.append(kw))
        assert _run(monkeypatch, argv) == "exec"
        before_major = seen[0].pop("before_major")
        assert seen == [{"dev": False, "allow_major": False, "dry_run": dry_run}]
        assert callable(before_major)

    _UPGRADE = {"upgrade_before_major": 5, "upgrade_busy": {}}

    @pytest.mark.parametrize("dry_run,skip_backup,rcs,ok,extras", [
        # Upgrade on this release, check, back up, then move.
        (False, False, [0, 0, 0], True,
         [_UPGRADE, {"upgrade_preflight_major": 5}, {"upgrade_backup_major": 5}]),
        (False, False, [0, 0, 2], False,
         [_UPGRADE, {"upgrade_preflight_major": 5}, {"upgrade_backup_major": 5}]),
        (False, False, [0, 2], False, [_UPGRADE, {"upgrade_preflight_major": 5}]),
        (False, False, [2], False, [_UPGRADE]),
        (False, True, [0, 0], True, [_UPGRADE, {"upgrade_preflight_major": 5}]),
        # A dry run only checks.
        (True, False, [0], True, [{"upgrade_preflight_major": 5}]),
        (True, False, [2], False, [{"upgrade_preflight_major": 5}]),
    ])
    def test_before_major_upgrades_checks_then_backs_up(
            self, monkeypatch, capsys, tmp_path, dry_run, skip_backup, rcs,
            ok, extras):
        monkeypatch.setenv("CANASTA_CONFIG_DIR", str(tmp_path))
        built = []
        monkeypatch.setattr(
            canasta, "build_ansible_args",
            lambda pb, name, args, data, extra=None: built.append(extra) or [name])
        rcs = iter(rcs)
        monkeypatch.setattr(canasta.subprocess, "call", lambda argv: next(rcs))
        monkeypatch.setattr(canasta, "_call", canasta.subprocess.call)
        args = type("A", (), {"dry_run": dry_run, "skip_backup": skip_backup})()
        assert canasta.before_major_upgrade("ap", "upgrade", args, {}, 5) is ok
        assert built == extras
        # Only a move that passed records it for the new major's CLI.
        marker = tmp_path / canasta.MAJOR_MOVE_FILE
        if ok and not dry_run:
            assert marker.read_text() == "5\n"
        else:
            assert not marker.exists()

    def test_before_major_leaves_an_instance_on_the_new_major_alone(
            self, monkeypatch, capsys, tmp_path):
        monkeypatch.setenv("CANASTA_CONFIG_DIR", str(tmp_path))
        _register(tmp_path, new="6.0.0", old="5.0.0")
        built = []
        monkeypatch.setattr(
            canasta, "build_ansible_args",
            lambda pb, name, args, data, extra=None: built.append(extra) or [name])
        monkeypatch.setattr(canasta.subprocess, "call", lambda argv: 0)
        monkeypatch.setattr(canasta, "_call", canasta.subprocess.call)
        args = type("A", (), {"dry_run": False, "skip_backup": False})()
        assert canasta.before_major_upgrade("ap", "upgrade", args, {}, 6) is True
        assert [e["upgrade_skip_instances"] for e in built] == [["new"]] * 3
        assert "already on 6.x as they are: new\n" in capsys.readouterr().out

    @pytest.mark.parametrize("held,ok", [("new", True), ("old", False)])
    def test_before_major_does_not_wait_for_an_instance_it_leaves_alone(
            self, monkeypatch, tmp_path, held, ok):
        monkeypatch.setenv("CANASTA_CONFIG_DIR", str(tmp_path))
        _register(tmp_path, new="6.0.0", old="5.0.0")

        def take(inst, action, need_host=True):
            if inst["id"] == held:
                raise canasta.LockRefused("a backup is running")
            return os.open(os.devnull, os.O_RDONLY)

        built = []
        monkeypatch.setattr(canasta, "take_instance_lock", take)
        monkeypatch.setattr(
            canasta, "build_ansible_args",
            lambda pb, name, args, data, extra=None: built.append(extra) or [name])
        monkeypatch.setattr(canasta.subprocess, "call", lambda argv: 0)
        monkeypatch.setattr(canasta, "_call", canasta.subprocess.call)
        args = type("A", (), {"dry_run": False, "skip_backup": False})()
        if ok:
            assert canasta.before_major_upgrade("ap", "upgrade", args, {}, 6)
        else:
            with pytest.raises(SystemExit):
                canasta.before_major_upgrade("ap", "upgrade", args, {}, 6)
        assert built[0]["upgrade_busy"] == (
            {} if ok else {"old": "a backup is running"})

    def test_a_native_dry_run_leaves_them_out_of_its_report(
            self, harness, monkeypatch, tmp_path):
        _register(tmp_path, new="6.0.0", old="5.0.0")
        extras = []

        def build(playbook, name, args, data, extra=None):
            extras.append(extra)
            return [playbook]

        monkeypatch.setattr(canasta, "build_ansible_args", build)
        monkeypatch.setattr(canasta, "before_major_upgrade", lambda *a: True)
        monkeypatch.setattr(canasta, "self_update_cli",
                            lambda **kw: kw["before_major"](6))
        assert _run(monkeypatch,
                    ["upgrade", "--allow-major", "--dry-run"]) == "exec"
        assert extras[-1] == {"upgrade_skip_instances": ["new"]}

    def test_a_plain_upgrade_still_refuses_them(
            self, harness, monkeypatch, tmp_path):
        _register(tmp_path, new="6.0.0", old="5.0.0")
        assert _run(monkeypatch, ["upgrade"]) == 1

    @pytest.mark.parametrize("passed,code", [(True, 0), (False, 1)])
    def test_the_docker_step_only_checks_and_backs_up(
            self, harness, monkeypatch, passed, code):
        # canasta-docker sets CANASTA_MAJOR_STEP and moves the CLI itself.
        monkeypatch.setenv("CANASTA_MAJOR_STEP", "6")
        steps = []
        monkeypatch.setattr(canasta, "self_update_cli",
                            lambda **kw: steps.append("self-update"))
        monkeypatch.setattr(
            canasta, "before_major_upgrade",
            lambda pb, name, args, data, major: steps.append(major) or passed)
        assert _run(monkeypatch, ["upgrade", "--allow-major"]) == code
        assert steps == [6]

    @pytest.mark.parametrize("dry_run", [False, True])
    def test_an_upgrade_locks_the_instances_unless_it_is_a_dry_run(
            self, harness, monkeypatch, dry_run):
        monkeypatch.setattr(canasta, "lock_for_upgrade",
                            lambda args: ([], {"demo": "a backup is running"}))
        argv = ["upgrade"] + (["--dry-run"] if dry_run else [])
        assert _run(monkeypatch, argv) == "exec"
        assert harness.extra == ({} if dry_run else {
            "upgrade_busy": {"demo": "a backup is running"}})

    def test_the_run_after_a_native_step_goes_on_to_the_new_major(
            self, harness, monkeypatch):
        # A native install re-runs itself with CANASTA_MAJOR_STEP=1 after
        # stepping to the latest release of its major.
        monkeypatch.setenv("CANASTA_MAJOR_STEP", "1")
        steps = []
        monkeypatch.setattr(
            canasta, "self_update_cli",
            lambda **kw: steps.append(("self-update", kw["allow_major"])))
        monkeypatch.setattr(
            canasta, "before_major_upgrade",
            lambda pb, name, args, data, major: steps.append(major) or True)
        assert _run(monkeypatch, ["upgrade", "--allow-major"]) == "exec"
        assert steps == [("self-update", True)]

    @pytest.mark.parametrize("value,target", [
        ("", None), ("1", None), ("5", None), ("6", 6), ("six", None),
    ])
    def test_only_a_higher_major_is_the_wrappers_target(
            self, monkeypatch, value, target):
        monkeypatch.setenv("CANASTA_MAJOR_STEP", value)
        with open(os.path.join(canasta.SCRIPT_DIR, "VERSION")) as f:
            assert f.read().startswith("5.")
        assert canasta._wrapper_target_major() == target


class TestDeleteFromInsideTheInstance:
    """Ansible fails once its working directory is gone, and delete removes
    the instance's directory."""

    def test_ansible_does_not_run_in_the_instance_directory(
            self, harness, monkeypatch, tmp_path):
        inside = tmp_path / "mysite" / "images" / "sub"
        inside.mkdir(parents=True)
        monkeypatch.chdir(inside)
        monkeypatch.setenv("PWD", str(inside))
        assert _run(monkeypatch, ["delete", "-y"]) == "exec"
        assert harness.exec_cwd == "/"
        # The playbook finds the instance by this.
        assert os.environ["PWD"] == str(inside)

    def test_the_lock_is_taken_from_the_instance_directory(
            self, harness, monkeypatch, tmp_path):
        """Without --id, the working directory names the instance to lock."""
        locked_from = []
        monkeypatch.setattr(canasta, "acquire_instance_lock",
                            lambda *a: locked_from.append(os.getcwd()))
        assert _run(monkeypatch, ["delete", "-y"]) == "exec"
        assert locked_from == [str(tmp_path)]

    def test_a_relative_config_directory_still_resolves(
            self, harness, monkeypatch, tmp_path):
        monkeypatch.setenv("CANASTA_CONFIG_DIR", "conf")
        assert _run(monkeypatch, ["delete", "-i", "mysite", "-y"]) == "exec"
        assert os.environ["CANASTA_CONFIG_DIR"] == str(tmp_path / "conf")

    def test_other_commands_keep_the_working_directory(
            self, harness, monkeypatch, tmp_path):
        assert _run(monkeypatch, ["restart", "-i", "mysite"]) == "exec"
        assert harness.exec_cwd == str(tmp_path)
