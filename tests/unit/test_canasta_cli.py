"""Tests for the canasta.py CLI wrapper."""

import os
import shlex
import sys
import types

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
import canasta as canasta_cli
import canasta_self_update as self_update


@pytest.fixture
def data():
    """Load command definitions."""
    return canasta_cli.load_definitions()


@pytest.fixture
def parser(data):
    """Build the argparse parser."""
    return canasta_cli.build_parser(data)


class TestLoadDefinitions:
    def test_loads_commands(self, data):
        assert "commands" in data
        assert len(data["commands"]) > 0

    def test_loads_global_flags(self, data):
        assert "global_flags" in data
        names = [f["name"] for f in data["global_flags"]]
        assert "verbose" in names
        # --host is a per-command flag; it lives
        # on create/list/version/doctor/install/uninstall now, not
        # in global_flags.
        assert "host" not in names


class TestBuildParser:
    def test_top_level_commands(self, parser):
        # Should parse top-level commands
        args = parser.parse_args(["version"])
        assert args.command == "version"

    def test_version_bare(self, parser):
        args = parser.parse_args(["version"])
        assert args.id is None
        assert args.cli_only is False

    def test_version_with_id(self, parser):
        args = parser.parse_args(["version", "-i", "mysite"])
        assert args.id == "mysite"
        assert args.cli_only is False

    def test_version_with_cli_only_flag(self, parser):
        args = parser.parse_args(["version", "--cli-only"])
        assert args.id is None
        assert args.cli_only is True

    def test_version_with_cli_only_short_flag(self, parser):
        args = parser.parse_args(["version", "-c"])
        assert args.id is None
        assert args.cli_only is True

    def test_list_cleanup_flags(self, parser):
        args = parser.parse_args(["list", "--cleanup"])
        assert args.cleanup is True
        assert args.force is False
        assert args.dry_run is False

    def test_list_cleanup_with_force(self, parser):
        args = parser.parse_args(["list", "--cleanup", "--force"])
        assert args.cleanup is True
        assert args.force is True
        assert args.dry_run is False

    def test_list_cleanup_with_dry_run(self, parser):
        args = parser.parse_args(["list", "--cleanup", "--dry-run"])
        assert args.cleanup is True
        assert args.force is False
        assert args.dry_run is True

    def test_subcommand_group(self, parser):
        args = parser.parse_args(["config", "get", "-i", "mysite"])
        assert args.command == "config"
        assert args.subcommand == "get"
        assert args.id == "mysite"

    def test_nested_subcommand(self, parser):
        args = parser.parse_args([
            "backup", "schedule", "set", "-i", "mysite",
            "0 2 * * *"
        ])
        assert args.command == "backup"
        assert args.subcommand == "schedule"
        assert args.nested_subcommand == "set"

    def test_boolean_flag(self, parser):
        args = parser.parse_args(["delete", "-i", "mysite", "--yes"])
        assert args.yes is True

    def test_boolean_flag_default_false(self, parser):
        args = parser.parse_args(["delete", "-i", "mysite"])
        assert args.yes is False

    def test_string_flag_with_value(self, parser):
        args = parser.parse_args([
            "create", "-i", "mysite", "-w", "main", "-n", "example.com"
        ])
        assert args.id == "mysite"
        assert args.wiki == "main"

    def test_invalid_choice_rejected(self, parser):
        with pytest.raises(SystemExit):
            parser.parse_args([
                "create", "-i", "mysite", "-w", "main",
                "-o", "invalid"
            ])

    def test_config_get_single_positional_key(self, parser):
        args = parser.parse_args(
            ["config", "get", "-i", "mysite", "KEY"],
        )
        assert args.keys == ["KEY"]

    def test_config_get_multiple_positional_keys(self, parser):
        args = parser.parse_args(
            ["config", "get", "-i", "mysite", "KEY1", "KEY2"],
        )
        assert args.keys == ["KEY1", "KEY2"]

    def test_config_get_keys_optional(self, parser):
        args = parser.parse_args(["config", "get", "-i", "mysite"])
        assert args.keys == []

    def test_short_flags(self, parser):
        args = parser.parse_args(["create", "-i", "mysite", "-w", "main",
                                   "-n", "example.com"])
        assert args.id == "mysite"
        assert args.wiki == "main"
        assert args.domain_name == "example.com"

    def test_long_flags_with_hyphens(self, parser):
        args = parser.parse_args([
            "create", "-i", "mysite", "-w", "main",
            "--domain-name", "example.com",
            "--keep-config"
        ])
        assert args.domain_name == "example.com"
        assert args.keep_config is True

    def test_domain_name_localhost_accepted(self, parser):
        """Local-dev case: -n localhost is a valid value (no implicit default).

        Caddy handles localhost via its internal CA (no ACME), so no extra
        flags are needed.
        """
        args = parser.parse_args([
            "create", "-i", "mysite", "-w", "main", "-n", "localhost"
        ])
        assert args.domain_name == "localhost"

    def test_gitops_fix_submodules(self, parser):
        args = parser.parse_args([
            "gitops", "fix-submodules", "-i", "mysite"
        ])
        assert args.command == "gitops"
        assert args.subcommand == "fix-submodules"

    def test_flag_value_with_equals(self, parser):
        """Values with special chars work via --flag=value syntax."""
        args = parser.parse_args([
            "create", "-i", "mysite", "-w", "main",
            "--domain-name=example.com"
        ])
        assert args.domain_name == "example.com"

    def test_long_field_override(self, parser):
        """Parameters with 'long' field use that as the CLI flag name."""
        args = parser.parse_args([
            "gitops", "init", "-i", "mysite",
            "--name", "prod", "--repo", "git@example.com:org/cfg.git",
            "--key", "/tmp/gc.key"
        ])
        assert args.host_name == "prod"

    def test_long_field_short_flag(self, parser):
        """Short flag still works with long field override."""
        args = parser.parse_args([
            "gitops", "init", "-i", "mysite",
            "-n", "prod", "--repo", "git@example.com:org/cfg.git",
            "--key", "/tmp/gc.key"
        ])
        assert args.host_name == "prod"


class TestRequiredFlagsFirst:
    PARAMS = [
        {"name": "opt", "description": "Optional"},
        {"name": "req", "required": True, "description": "Required"},
        {"name": "cond", "required_unless": "opt", "description": "Conditional"},
        {"name": "pos", "positional": True, "description": "Positional"},
    ]

    def _help(self):
        from argparse import ArgumentParser
        p = ArgumentParser(prog="demo")
        canasta_cli.add_params_to_parser(p, self.PARAMS)
        return p.format_help()

    def test_required_group_above_options(self):
        text = self._help()
        assert (text.index("positional arguments:")
                < text.index("required arguments:")
                < text.index("options:"))

    def test_required_flags_in_definition_order(self):
        text = self._help()
        section = text[text.index("required arguments:"):text.index("options:")]
        assert section.index("--req") < section.index("--cond")
        assert "--opt OPT" not in section

    def test_no_required_group_without_required_flags(self):
        from argparse import ArgumentParser
        p = ArgumentParser(prog="demo")
        canasta_cli.add_params_to_parser(p, [self.PARAMS[0]])
        assert "required arguments:" not in p.format_help()


class TestResolveCommandName:
    def test_simple_command(self, parser):
        args = parser.parse_args(["version"])
        assert canasta_cli.resolve_command_name(args) == "version"

    def test_subcommand(self, parser):
        args = parser.parse_args(["config", "get"])
        assert canasta_cli.resolve_command_name(args) == "config_get"

    def test_nested_subcommand(self, parser):
        args = parser.parse_args(["backup", "schedule", "set", "* * * * *"])
        name = canasta_cli.resolve_command_name(args)
        assert name == "backup_schedule_set"

    def test_hyphenated_subcommand(self, parser):
        args = parser.parse_args(["gitops", "fix-submodules"])
        name = canasta_cli.resolve_command_name(args)
        assert name == "gitops_fix_submodules"


class TestGlobalFlags:
    def test_verbose_before_command(self):
        """--verbose before command should be parsed by the global parser."""
        from argparse import ArgumentParser
        global_parser = ArgumentParser(add_help=False)
        global_parser.add_argument("--verbose", "-v",
                                    action="store_true", default=False)

        global_args, remaining = global_parser.parse_known_args(
            ["-v", "version"]
        )
        assert global_args.verbose is True
        assert remaining == ["version"]

    def test_verbose_after_command(self):
        from argparse import ArgumentParser
        global_parser = ArgumentParser(add_help=False)
        global_parser.add_argument("--verbose", "-v",
                                    action="store_true", default=False)

        global_args, remaining = global_parser.parse_known_args(
            ["version", "-v"]
        )
        assert global_args.verbose is True
        assert remaining == ["version"]


class TestBuildAnsibleArgs:
    def _get_vars(self, result):
        """Extract extra vars from the JSON file referenced in -e @file."""
        import json
        for i, arg in enumerate(result):
            if arg == "-e" and i + 1 < len(result) and result[i + 1].startswith("@"):
                with open(result[i + 1][1:]) as f:
                    return json.load(f)
        return {}

    def test_basic_command(self, data):
        from argparse import Namespace
        args = Namespace(
            command="version", host=None, verbose=False,
        )
        result = canasta_cli.build_ansible_args(
            "/usr/bin/ansible-playbook", "version", args, data
        )
        assert result[0] == "/usr/bin/ansible-playbook"
        extra = self._get_vars(result)
        assert extra["command"] == "version"

    def test_host_flag_on_create(self, data):
        from argparse import Namespace
        args = Namespace(
            command="create", host="prod1", verbose=False, id="mysite",
            wiki="main", domain_name="example.com", site_name=None,
            database=None, path=None, orchestrator=None,
            admin_password=None, wiki_db_password=None,
            root_db_password=None,
        )
        result = canasta_cli.build_ansible_args(
            "ap", "create", args, data
        )
        extra = self._get_vars(result)
        assert extra["target_host"] == "prod1"
        assert "--limit" in result
        assert "prod1" in result

    def test_verbose_flag(self, data):
        from argparse import Namespace
        args = Namespace(
            command="version", host=None, verbose=True,
        )
        result = canasta_cli.build_ansible_args(
            "ap", "version", args, data
        )
        extra = self._get_vars(result)
        assert extra["verbose"] == "true"

    def test_boolean_param(self, data):
        from argparse import Namespace
        args = Namespace(
            command="delete", host=None, verbose=False,
            id="mysite", yes=True,
        )
        result = canasta_cli.build_ansible_args(
            "ap", "delete", args, data
        )
        extra = self._get_vars(result)
        assert extra["yes"] == "true"

    def test_string_param(self, data):
        from argparse import Namespace
        args = Namespace(
            command="start", host=None, verbose=False,
            id="mysite",
        )
        result = canasta_cli.build_ansible_args(
            "ap", "start", args, data
        )
        extra = self._get_vars(result)
        assert extra["id"] == "mysite"

    def test_maintenance_exec_stdin_file_path_abspath(self, data):
        """--stdin-file is a local path: resolved to an absolute path so the
        controller-side lookup('file', ...) finds it regardless of cwd."""
        import os
        from argparse import Namespace
        args = Namespace(
            command="maintenance_exec", host=None, verbose=False,
            id="mysite", service=None, wiki=None,
            stdin_file="page.wikitext", exec_args=["php", "run.php", "edit"],
        )
        result = canasta_cli.build_ansible_args(
            "ap", "maintenance_exec", args, data
        )
        extra = self._get_vars(result)
        assert extra["stdin_file"] == os.path.abspath(
            os.path.expanduser("page.wikitext")
        )

    def test_maintenance_exec_stdin_file_omitted(self, data):
        """No --stdin-file: the stdin_file var is absent (the play omits it)."""
        from argparse import Namespace
        args = Namespace(
            command="maintenance_exec", host=None, verbose=False,
            id="mysite", service=None, wiki=None,
            stdin_file=None, exec_args=["ls", "/var/www/mediawiki"],
        )
        result = canasta_cli.build_ansible_args(
            "ap", "maintenance_exec", args, data
        )
        extra = self._get_vars(result)
        assert "stdin_file" not in extra

    def test_host_name_param(self, data):
        """host_name parameter (with long: name) is passed correctly."""
        from argparse import Namespace
        args = Namespace(
            command="gitops", subcommand="init",
            host=None, verbose=False,
            id="mysite", host_name="prod",
            role="both", repo="git@example.com:org/cfg.git",
            key="/tmp/gc.key", force=False, pull_requests=False,
        )
        result = canasta_cli.build_ansible_args(
            "ap", "gitops_init", args, data
        )
        extra = self._get_vars(result)
        assert extra["host_name"] == "prod"

    def test_default_ansible_ssh_args_carries_required_options(
        self, data, monkeypatch,
    ):
        """build_ansible_args plants a default ANSIBLE_SSH_ARGS that has
        to include four things at once for remote operations to work
        without operator ceremony:

        - StrictHostKeyChecking=accept-new so first contact with a new
          host doesn't fail the play.
        - UserKnownHostsFile=~/.ssh/known_hosts so the accepted key
          actually persists for next time.
        - ForwardAgent=yes so the operator's local ssh-agent reaches
          the target host (gitops `git push` to a private repo on a
          remote then authenticates against the forge with the
          operator's keys).
        - ServerAliveInterval keeps long-running remote commands
          (gitops init's git push, maintenance update) from tripping
          a NAT or firewall idle drop and reporting a bogus "Broken
          pipe" while the remote is still working.

        Guard against any of those silently disappearing.
        """
        monkeypatch.delenv("ANSIBLE_SSH_ARGS", raising=False)
        monkeypatch.delenv("CANASTA_FORWARD_AGENT", raising=False)
        from argparse import Namespace
        args = Namespace(command="version", host=None, verbose=False)
        canasta_cli.build_ansible_args(
            "/usr/bin/ansible-playbook", "version", args, data,
        )
        ssh_args = os.environ.get("ANSIBLE_SSH_ARGS", "")
        assert "StrictHostKeyChecking=accept-new" in ssh_args
        assert "UserKnownHostsFile=" in ssh_args
        assert "ForwardAgent=yes" in ssh_args
        assert "ServerAliveInterval=" in ssh_args

    @pytest.mark.parametrize("value", ["no", "NO", "0", "false", "off"])
    def test_forward_agent_can_be_turned_off(self, data, monkeypatch, value):
        monkeypatch.delenv("ANSIBLE_SSH_ARGS", raising=False)
        monkeypatch.setenv("CANASTA_FORWARD_AGENT", value)
        from argparse import Namespace
        args = Namespace(command="version", host=None, verbose=False)
        canasta_cli.build_ansible_args(
            "/usr/bin/ansible-playbook", "version", args, data,
        )
        ssh_args = os.environ["ANSIBLE_SSH_ARGS"]
        assert "ForwardAgent=no" in ssh_args
        assert "ForwardAgent=yes" not in ssh_args

    def test_direct_commands_follow_the_same_setting(self, monkeypatch):
        from direct_commands import _helpers
        monkeypatch.delenv("ANSIBLE_SSH_ARGS", raising=False)
        monkeypatch.delenv("CANASTA_FORWARD_AGENT", raising=False)
        assert "ForwardAgent=yes" in _helpers._ssh_args()
        monkeypatch.setenv("CANASTA_FORWARD_AGENT", "no")
        assert "ForwardAgent=no" in _helpers._ssh_args()
        assert "ForwardAgent=yes" not in _helpers._ssh_args()

    @pytest.mark.parametrize("value", ["", "yes", "1", "true", "anything"])
    def test_forward_agent_stays_on_otherwise(self, monkeypatch, value):
        from direct_commands import _helpers
        monkeypatch.setenv("CANASTA_FORWARD_AGENT", value)
        assert _helpers.forward_agent_option() == "ForwardAgent=yes"

    def test_canasta_docker_passes_the_setting_into_the_container(self):
        with open(os.path.join(os.path.dirname(canasta_cli.__file__),
                               "canasta-docker")) as f:
            wrapper = f.read()
        assert '-e "CANASTA_FORWARD_AGENT=$CANASTA_FORWARD_AGENT"' in wrapper

    def test_default_ansible_ssh_args_share_one_connection(
        self, data, monkeypatch, tmp_path,
    ):
        """ANSIBLE_SSH_ARGS replaces ansible.cfg's ssh_args, so the
        default must carry ControlMaster/ControlPersist itself. Without
        them a phase of many short tasks (create's template copy) opens
        one SSH connection per operation and trips sshd rate limits."""
        monkeypatch.delenv("ANSIBLE_SSH_ARGS", raising=False)
        monkeypatch.delenv("ANSIBLE_SSH_CONTROL_PATH_DIR", raising=False)
        monkeypatch.setattr(
            canasta_cli, "ssh_control_path_dir",
            lambda: str(tmp_path / "cp"),
        )
        from argparse import Namespace
        args = Namespace(command="version", host=None, verbose=False)
        canasta_cli.build_ansible_args(
            "/usr/bin/ansible-playbook", "version", args, data,
        )
        ssh_args = os.environ["ANSIBLE_SSH_ARGS"]
        assert "ControlMaster=auto" in ssh_args
        assert "ControlPersist=" in ssh_args
        assert os.environ["ANSIBLE_SSH_CONTROL_PATH_DIR"] == str(
            tmp_path / "cp")

    def test_no_connection_sharing_without_a_private_control_dir(
        self, data, monkeypatch,
    ):
        monkeypatch.delenv("ANSIBLE_SSH_ARGS", raising=False)
        monkeypatch.delenv("ANSIBLE_SSH_CONTROL_PATH_DIR", raising=False)
        monkeypatch.setattr(canasta_cli, "ssh_control_path_dir", lambda: None)
        from argparse import Namespace
        args = Namespace(command="version", host=None, verbose=False)
        canasta_cli.build_ansible_args(
            "/usr/bin/ansible-playbook", "version", args, data,
        )
        assert "ControlMaster" not in os.environ["ANSIBLE_SSH_ARGS"]
        assert "ANSIBLE_SSH_CONTROL_PATH_DIR" not in os.environ


class TestSshControlPathDir:
    def test_creates_a_private_per_user_dir(self, tmp_path):
        path = canasta_cli.ssh_control_path_dir(str(tmp_path))
        assert path == str(tmp_path / (".canasta-ssh-%d" % os.getuid()))
        assert os.stat(path).st_mode & 0o777 == 0o700

    def test_rejects_a_dir_others_can_reach(self, tmp_path):
        d = tmp_path / (".canasta-ssh-%d" % os.getuid())
        d.mkdir()
        d.chmod(0o777)
        assert canasta_cli.ssh_control_path_dir(str(tmp_path)) is None

    def test_rejects_a_symlink(self, tmp_path):
        real = tmp_path / "real"
        real.mkdir(mode=0o700)
        (tmp_path / (".canasta-ssh-%d" % os.getuid())).symlink_to(real)
        assert canasta_cli.ssh_control_path_dir(str(tmp_path)) is None

    def test_unwritable_base_disables_sharing(self, tmp_path):
        base = tmp_path / "ro"
        base.mkdir()
        base.chmod(0o500)
        try:
            assert canasta_cli.ssh_control_path_dir(str(base)) is None
        finally:
            base.chmod(0o700)


class TestHostCommandsBehavior:
    """Test that --host is passed through for commands that declare it
    and is rejected by argparse on commands that don't."""

    def _get_vars(self, result):
        import json
        for i, arg in enumerate(result):
            if arg == "-e" and i + 1 < len(result) and result[i + 1].startswith("@"):
                with open(result[i + 1][1:]) as f:
                    return json.load(f)
        return {}

    def test_host_flag_on_list(self, data):
        """--host should be passed through for the 'list' command."""
        from argparse import Namespace
        args = Namespace(
            command="list", host="prod1", verbose=False,
        )
        result = canasta_cli.build_ansible_args(
            "ap", "list", args, data
        )
        extra = self._get_vars(result)
        assert extra["target_host"] == "prod1"
        assert "--limit" in result
        assert "prod1" in result

    @pytest.mark.parametrize("cmd", ["start", "stop", "restart", "add", "delete"])
    def test_host_flag_rejected_by_argparse(self, parser, cmd):
        """Commands that don't declare --host should have argparse
        reject the flag outright — there's no silent 'ignored' fallback
        anymore."""
        argv = [cmd, "--host", "prod1"]
        # Most of these need an -i to parse at all; tack it on.
        if cmd in ("start", "stop", "restart", "delete"):
            argv.extend(["-i", "mysite"])
        elif cmd == "add":
            argv.extend(["-i", "mysite", "-w", "w", "-u", "u"])
        with pytest.raises(SystemExit):
            parser.parse_args(argv)

    def test_host_flag_on_doctor(self, data):
        """-H should be passed through for 'doctor' so users can check a
        remote host's dependencies before creating an instance."""
        from argparse import Namespace
        args = Namespace(
            command="doctor", host="newhost.example.com", verbose=False,
        )
        result = canasta_cli.build_ansible_args(
            "ap", "doctor", args, data
        )
        extra = self._get_vars(result)
        assert extra["target_host"] == "newhost.example.com"
        assert "--limit" in result
        assert "newhost.example.com" in result

    def test_host_flag_absent_on_doctor_runs_locally(self, data):
        """Without -H, doctor runs on localhost (no target_host set)."""
        from argparse import Namespace
        args = Namespace(
            command="doctor", host=None, verbose=False,
        )
        result = canasta_cli.build_ansible_args(
            "ap", "doctor", args, data
        )
        extra = self._get_vars(result)
        assert "target_host" not in extra
        assert "--limit" not in result


class TestRemainderArgs:
    """Test that exec_args/script_args consume flags after command."""

    def test_exec_args_with_flag(self, parser):
        """php -v should not be consumed as --verbose."""
        args = parser.parse_args([
            "maintenance", "exec", "-i", "mysite", "php", "-v"
        ])
        assert args.exec_args == ["php", "-v"]

    def test_exec_args_multiple_flags(self, parser):
        args = parser.parse_args([
            "maintenance", "exec", "-i", "mysite",
            "ls", "-la", "/var/www"
        ])
        assert args.exec_args == ["ls", "-la", "/var/www"]

    def test_script_args_with_flag(self, parser):
        args = parser.parse_args([
            "maintenance", "script", "-i", "mysite",
            "rebuildall.php", "--quick"
        ])
        assert args.script_args == ["rebuildall.php", "--quick"]

    def test_exec_args_empty(self, parser):
        args = parser.parse_args([
            "maintenance", "exec", "-i", "mysite"
        ])
        assert args.exec_args == []


class TestSplitPassthrough:
    """Args after `--` must keep their word boundaries, so a quoted argument
    with spaces stays one argv element instead of being shredded."""

    def test_quoted_arg_stays_one_token(self):
        before, passthrough = canasta_cli.split_passthrough(
            ["-s", "db", "--", "mariadb", "-e", "CREATE DATABASE foo; GRANT x;"])
        assert before == ["-s", "db"]
        assert passthrough == ["mariadb", "-e", "CREATE DATABASE foo; GRANT x;"]

    def test_no_separator(self):
        assert canasta_cli.split_passthrough(["a", "b"]) == (["a", "b"], [])

    def test_separator_at_end(self):
        assert canasta_cli.split_passthrough(["a", "--"]) == (["a"], [])

    def test_only_first_separator_splits(self):
        _, passthrough = canasta_cli.split_passthrough(["--", "sh", "-c", "a -- b"])
        assert passthrough == ["sh", "-c", "a -- b"]


class TestRemainderFlagHoisting:
    """Canasta flags trapped inside script_args/exec_args by REMAINDER
    should be lifted back out."""

    def _parse_and_hoist(self, parser, argv):
        args = parser.parse_args(argv)
        canasta_cli.hoist_flags_from_remainder(args)
        return args

    def test_wiki_flag_after_script_name(self, parser):
        args = self._parse_and_hoist(parser, [
            "maintenance", "script", "-i", "mysite",
            "showJobs.php", "-w", "main"
        ])
        assert args.wiki == "main"
        assert args.script_args == ["showJobs.php"]

    def test_long_wiki_flag_after_script_name(self, parser):
        args = self._parse_and_hoist(parser, [
            "maintenance", "script", "-i", "mysite",
            "showJobs.php", "--wiki", "main"
        ])
        assert args.wiki == "main"
        assert args.script_args == ["showJobs.php"]

    def test_wiki_equals_form_after_script_name(self, parser):
        args = self._parse_and_hoist(parser, [
            "maintenance", "script", "-i", "mysite",
            "showJobs.php", "--wiki=main"
        ])
        assert args.wiki == "main"
        assert args.script_args == ["showJobs.php"]

    def test_wiki_equals_form_after_extension_script(self, parser):
        args = self._parse_and_hoist(parser, [
            "maintenance", "extension", "-i", "mysite",
            "SemanticMediaWiki", "rebuildData.php", "--wiki=main"
        ])
        assert args.wiki == "main"
        assert "--wiki=main" not in args.script_args

    def test_id_equals_form_after_script_name(self, parser):
        args = self._parse_and_hoist(parser, [
            "maintenance", "script", "showJobs.php", "--id=mysite"
        ])
        assert args.id == "mysite"
        assert args.script_args == ["showJobs.php"]

    def test_duplicate_wiki_equals_form_stays_in_passthrough(self, parser):
        args = self._parse_and_hoist(parser, [
            "maintenance", "script", "-i", "mysite", "-w", "main",
            "myScript.php", "--wiki=other"
        ])
        assert args.wiki == "main"
        assert args.script_args == ["myScript.php", "--wiki=other"]

    def test_exec_wiki_equals_form_stays_with_the_inner_command(self, parser):
        args = self._parse_and_hoist(parser, [
            "maintenance", "exec", "-i", "mysite",
            "php", "maintenance/run.php", "showSiteStats", "--wiki=draft"
        ])
        assert not hasattr(args, "wiki")
        assert args.exec_args[-1] == "--wiki=draft"

    def test_wiki_flag_before_script_name_unchanged(self, parser):
        args = self._parse_and_hoist(parser, [
            "maintenance", "script", "-i", "mysite",
            "-w", "main", "showJobs.php"
        ])
        assert args.wiki == "main"
        assert args.script_args == ["showJobs.php"]

    def test_duplicate_wiki_flag_preserves_second_in_passthrough(self, parser):
        # -w main is for canasta; -w other stays in script_args
        # so it can be passed through to the inner script.
        args = self._parse_and_hoist(parser, [
            "maintenance", "script", "-i", "mysite",
            "-w", "main", "myScript.php", "-w", "other"
        ])
        assert args.wiki == "main"
        assert args.script_args == ["myScript.php", "-w", "other"]

    def test_id_flag_after_positional(self, parser):
        args = self._parse_and_hoist(parser, [
            "maintenance", "exec", "php", "-v", "-i", "mysite"
        ])
        assert args.id == "mysite"
        assert args.exec_args == ["php", "-v"]

    def test_exec_args_with_no_canasta_flags(self, parser):
        args = self._parse_and_hoist(parser, [
            "maintenance", "exec", "-i", "mysite", "ls", "-la", "/var/www"
        ])
        assert args.id == "mysite"
        assert args.exec_args == ["ls", "-la", "/var/www"]

    def test_exec_wiki_flag_stays_with_the_inner_command(self, parser):
        args = self._parse_and_hoist(parser, [
            "maintenance", "exec", "-i", "mysite",
            "php", "maintenance/run.php", "showSiteStats", "--wiki", "draft"
        ])
        assert not hasattr(args, "wiki")
        assert args.exec_args == [
            "php", "maintenance/run.php", "showSiteStats", "--wiki", "draft"
        ]

    def test_exec_refuses_wiki_flag(self, parser):
        with pytest.raises(SystemExit):
            parser.parse_args([
                "maintenance", "exec", "-i", "mysite", "-w", "draft",
                "--", "ls",
            ])

    def test_hoist_noop_on_non_remainder_commands(self, parser):
        # config set uses a non-REMAINDER positional; hoist should leave it
        # alone.
        args = self._parse_and_hoist(parser, [
            "config", "set", "-i", "mysite", "KEY=value"
        ])
        assert args.id == "mysite"
        assert args.settings == ["KEY=value"]


class TestPassthrough:
    """Test -- separator pass-through."""

    def test_passthrough_captured(self):
        """Args after -- should be captured as passthrough."""
        raw = ["maintenance", "exec", "-i", "x", "--", "php", "-v"]
        passthrough = ""
        if "--" in raw:
            idx = raw.index("--")
            passthrough = " ".join(raw[idx + 1:])
            raw = raw[:idx]
        assert passthrough == "php -v"
        assert "--" not in raw

    def test_no_passthrough(self):
        raw = ["maintenance", "exec", "-i", "x", "php"]
        passthrough = ""
        if "--" in raw:
            idx = raw.index("--")
            passthrough = " ".join(raw[idx + 1:])
        assert passthrough == ""


class TestBuildAnsibleArgsQuoting:
    """Test that values with spaces and special chars are handled."""

    def _get_vars(self, result):
        import json
        for i, arg in enumerate(result):
            if arg == "-e" and i + 1 < len(result) and result[i + 1].startswith("@"):
                with open(result[i + 1][1:]) as f:
                    return json.load(f)
        return {}

    def test_space_in_value_preserved(self, data):
        from argparse import Namespace
        args = Namespace(
            command="maintenance", subcommand="exec",
            host=None, verbose=False,
            id="mysite", wiki=None,
            exec_args=["php", "-v"],
        )
        result = canasta_cli.build_ansible_args(
            "ap", "maintenance_exec", args, data
        )
        extra = self._get_vars(result)
        assert extra["exec_args"] == "php -v"

    def test_special_chars_in_value(self, data):
        """Values with quotes and Jinja2 chars are safely passed via JSON."""
        from argparse import Namespace
        args = Namespace(
            command="config", subcommand="set",
            host=None, verbose=False,
            id="mysite",
            settings=['MY_KEY=value with "quotes" and {{ braces }}'],
        )
        result = canasta_cli.build_ansible_args(
            "ap", "config_set", args, data
        )
        extra = self._get_vars(result)
        assert extra["settings"] == [
            'MY_KEY=value with "quotes" and {{ braces }}']

    def test_config_settings_reach_ansible_as_a_list(self, data):
        """Each KEY=VALUE stays one element, spaces and all."""
        from argparse import Namespace
        args = Namespace(
            command="config", subcommand="set",
            host=None, verbose=False,
            id="mysite",
            settings=["MW_SITE_NAME=My Wiki", "X=a b=c"],
        )
        result = canasta_cli.build_ansible_args(
            "ap", "config_set", args, data
        )
        extra = self._get_vars(result)
        assert extra["settings"] == ["MW_SITE_NAME=My Wiki", "X=a b=c"]


class TestCreateFlags:
    """Test create command flags."""

    def test_skip_tls_accepted_with_compose(self, parser):
        args = parser.parse_args([
            "create", "-i", "mysite", "-w", "main", "-n", "example.com",
            "--skip-tls"
        ])
        assert args.skip_tls is True

    def test_service_flag_on_maintenance_exec(self, parser):
        args = parser.parse_args([
            "maintenance", "exec", "-i", "mysite", "-s", "db",
            "mariadb", "--version"
        ])
        assert args.service == "db"
        assert args.exec_args == ["mariadb", "--version"]

    def test_service_flag_default(self, parser):
        args = parser.parse_args([
            "maintenance", "exec", "-i", "mysite"
        ])
        assert args.service is None


class TestOrchestratorValidation:
    """Test that orchestrator_only params are rejected for wrong orchestrator."""

    def test_skip_tls_not_orchestrator_restricted(self, data):
        """--skip-tls should work with any orchestrator."""
        cmd_index = {c["name"]: c for c in data["commands"]}
        cmd_def = cmd_index["create"]
        for param in cmd_def.get("parameters", []):
            if param["name"] == "skip_tls":
                assert "orchestrator_only" not in param


class TestHelperFunctions:
    def test_internal_name(self):
        assert canasta_cli.internal_name("fix-submodules") == "fix_submodules"
        assert canasta_cli.internal_name("create") == "create"

    def test_display_name(self):
        assert canasta_cli.display_name("fix_submodules") == "fix-submodules"
        assert canasta_cli.display_name("create") == "create"


class TestPathResolution:
    """Path-type args should be anchored to the caller's CWD, not
    playbook_dir, so 'canasta create -p .' lands in the user's working
    directory instead of the canasta.py install directory."""

    def _get_vars(self, result):
        import json
        for i, arg in enumerate(result):
            if arg == "-e" and i + 1 < len(result) and result[i + 1].startswith("@"):
                with open(result[i + 1][1:]) as f:
                    return json.load(f)
        return {}

    def test_path_dot_resolves_to_cwd(self, data, tmp_path, monkeypatch):
        from argparse import Namespace
        monkeypatch.chdir(tmp_path)
        args = Namespace(
            command="create", host=None, verbose=False, id="mysite",
            wiki="main", domain_name=None, site_name=None,
            database=None, path=".", orchestrator=None,
            admin_password=None, wiki_db_password=None,
            root_db_password=None,
        )
        result = canasta_cli.build_ansible_args("ap", "create", args, data)
        extra = self._get_vars(result)
        assert extra["path"] == str(tmp_path)

    def test_path_absolute_passthrough(self, data):
        from argparse import Namespace
        args = Namespace(
            command="create", host=None, verbose=False, id="mysite",
            wiki="main", domain_name=None, site_name=None,
            database=None, path="/srv/canasta", orchestrator=None,
            admin_password=None, wiki_db_password=None,
            root_db_password=None,
        )
        result = canasta_cli.build_ansible_args("ap", "create", args, data)
        extra = self._get_vars(result)
        assert extra["path"] == "/srv/canasta"

    def test_path_tilde_expands(self, data):
        from argparse import Namespace
        args = Namespace(
            command="create", host=None, verbose=False, id="mysite",
            wiki="main", domain_name=None, site_name=None,
            database=None, path="~", orchestrator=None,
            admin_password=None, wiki_db_password=None,
            root_db_password=None,
        )
        result = canasta_cli.build_ansible_args("ap", "create", args, data)
        extra = self._get_vars(result)
        assert extra["path"] == os.path.expanduser("~")
        assert not extra["path"].startswith("~")


class TestPathKindRemote:
    """With --host, `create --path` is path_kind: remote — default '.'
    becomes the canonical remote default '~/canasta', absolute paths
    pass through, and relative paths are rejected up front instead of
    being silently abspath'd against the laptop."""

    def _get_vars(self, result):
        import json
        for i, arg in enumerate(result):
            if arg == "-e" and i + 1 < len(result) and result[i + 1].startswith("@"):
                with open(result[i + 1][1:]) as f:
                    return json.load(f)
        return {}

    def test_path_dot_with_host_becomes_remote_canasta(self, data):
        from argparse import Namespace
        args = Namespace(
            command="create", host="cp", verbose=False, id="mysite",
            wiki="main", domain_name=None, site_name=None,
            database=None, path=".", orchestrator=None,
            admin_password=None, wiki_db_password=None,
            root_db_password=None,
        )
        result = canasta_cli.build_ansible_args("ap", "create", args, data)
        extra = self._get_vars(result)
        assert extra["path"] == "~/canasta"

    def test_path_absolute_with_host_passthrough(self, data):
        from argparse import Namespace
        args = Namespace(
            command="create", host="cp", verbose=False, id="mysite",
            wiki="main", domain_name=None, site_name=None,
            database=None, path="/home/admin/canasta", orchestrator=None,
            admin_password=None, wiki_db_password=None,
            root_db_password=None,
        )
        result = canasta_cli.build_ansible_args("ap", "create", args, data)
        extra = self._get_vars(result)
        assert extra["path"] == "/home/admin/canasta"

    def test_path_tilde_with_host_passthrough_unexpanded(self, data):
        """Don't expanduser against the laptop when targeting a remote
        host — Ansible expands ~ on the remote user's home."""
        from argparse import Namespace
        args = Namespace(
            command="create", host="cp", verbose=False, id="mysite",
            wiki="main", domain_name=None, site_name=None,
            database=None, path="~/instances", orchestrator=None,
            admin_password=None, wiki_db_password=None,
            root_db_password=None,
        )
        result = canasta_cli.build_ansible_args("ap", "create", args, data)
        extra = self._get_vars(result)
        assert extra["path"] == "~/instances"

    def test_path_relative_with_host_errors(self, data, capsys):
        from argparse import Namespace
        args = Namespace(
            command="create", host="cp", verbose=False, id="mysite",
            wiki="main", domain_name=None, site_name=None,
            database=None, path="instances/site", orchestrator=None,
            admin_password=None, wiki_db_password=None,
            root_db_password=None,
        )
        with pytest.raises(SystemExit) as exc:
            canasta_cli.build_ansible_args("ap", "create", args, data)
        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert "instances/site" in err
        assert "absolute" in err.lower()


class TestDidYouMean:
    """canasta.py uses CanastaArgumentParser to augment argparse's
    'invalid choice' error with a 'Did you mean …?' hint when the
    user's typo is close to a valid option."""

    def _run(self, parser, argv, capsys):
        with pytest.raises(SystemExit):
            parser.parse_args(argv)
        return capsys.readouterr().err

    def test_typo_in_subcommand_group_suggests(self, parser, capsys):
        err = self._run(parser, ["host", "lst"], capsys)
        assert "invalid choice: 'lst'" in err
        assert "Did you mean 'list'?" in err

    def test_typo_in_subcommand_group_misspelling_suggests(self, parser, capsys):
        err = self._run(parser, ["host", "remvoe"], capsys)
        assert "Did you mean 'remove'?" in err

    def test_top_level_typo_suggests(self, parser, capsys):
        err = self._run(parser, ["sidecr"], capsys)
        assert "Did you mean 'sidecar'?" in err

    def test_far_off_typo_no_suggestion(self, parser, capsys):
        """Suggestion suppressed when nothing is close enough — better
        no hint than a misleading one."""
        err = self._run(parser, ["host", "totallybogus"], capsys)
        assert "Did you mean" not in err
        assert "invalid choice: 'totallybogus'" in err


class TestSubcommandGroupHelp:
    """Invoking a subcommand group with no subcommand should list
    subcommands, not error with 'Unknown command'."""

    def test_prints_subcommands_for_gitops(self, data, capsys):
        canasta_cli.print_subcommand_help("gitops", data)
        out = capsys.readouterr().out
        assert "Available 'gitops' subcommands:" in out
        assert "init" in out
        assert "fix-submodules" in out
        assert "Run 'canasta gitops <subcommand> --help'" in out

    def test_prints_subcommands_for_config(self, data, capsys):
        canasta_cli.print_subcommand_help("config", data)
        out = capsys.readouterr().out
        assert "refresh-template" in out
        assert "regenerate" not in out

    def test_prints_nested_group_marker_for_backup(self, data, capsys):
        canasta_cli.print_subcommand_help("backup", data)
        out = capsys.readouterr().out
        assert "schedule" in out
        assert "subcommand group" in out


class TestInstallCommand:
    """Test the 'canasta install' command parsing."""

    def test_install_single_package(self, parser):
        args = parser.parse_args(["install", "docker"])
        assert args.command == "install"
        assert args.packages == ["docker"]

    def test_install_rejects_an_unknown_package(self, parser, capsys):
        # argparse rejects it outright: before, anything parsed and only
        # the playbook caught it, after a venv + Ansible startup.
        with pytest.raises(SystemExit):
            parser.parse_args(["install", "dokcer"])
        assert "invalid choice" in capsys.readouterr().err

    def test_install_accepts_uv_prefixed_package(self, parser):
        # uv:<tool> is accepted by the dynamic choices prefix.
        args = parser.parse_args(["install", "uv:podman-compose"])
        assert args.packages == ["uv:podman-compose"]

    @pytest.mark.parametrize("bad", [
        "uv:",              # empty tail
        "uv:podman==1.5",   # version specifiers: the role pins versions
        "uv:foo/bar",       # path-like names
        "uv:a b",           # whitespace
    ])
    def test_install_rejects_malformed_uv_prefix(self, parser, capsys, bad):
        # argparse must reject the same tails the playbook's
        # `^uv:[a-zA-Z0-9_-]+$` check rejects, so the failure lands
        # before Ansible starts instead of after it SSHes.
        with pytest.raises(SystemExit):
            parser.parse_args(["install", bad])
        assert "invalid choice" in capsys.readouterr().err

    def test_install_usage_names_every_package(self, parser, capsys):
        # The point of the choices list: `canasta install` with no
        # arguments has to answer "what can I install?".
        with pytest.raises(SystemExit):
            parser.parse_args(["install"])
        err = capsys.readouterr().err
        for pkg in ("docker", "git-crypt", "podman", "docker-rootless",
                    "canasta", "uv"):
            assert pkg in err, (
                "usage must list %s; an opaque PACKAGES metavar leaves the "
                "valid values undiscoverable" % pkg
            )

    def test_install_with_host(self, data):
        from argparse import Namespace
        args = Namespace(
            command="install", host="prod1", verbose=False,
            packages=["docker"],
        )
        result = canasta_cli.build_ansible_args("ap", "install", args, data)
        # install declares --host as a per-command param, so target_host
        # should be set when args.host is provided.
        import json
        for i, arg in enumerate(result):
            if arg == "-e" and i + 1 < len(result) and result[i + 1].startswith("@"):
                with open(result[i + 1][1:]) as f:
                    extra = json.load(f)
                break
        assert extra["target_host"] == "prod1"

    def test_install_resolves_to_correct_command(self, parser):
        args = parser.parse_args(["install", "docker"])
        assert canasta_cli.resolve_command_name(args) == "install"


# ----------------------------------------------------------------
# self_update_cli — pre-exec git pull on the install dir
# ----------------------------------------------------------------

import subprocess as _subprocess


class TestSelfUpdateCli:
    """self_update_cli runs in canasta.py before exec'ing
    ansible-playbook so the playbook process always sees the post-pull
    state of ansible.cfg / module_utils / etc."""

    @pytest.fixture(autouse=True)
    def _isolate_self_updated_flag(self, monkeypatch):
        """self_update_cli sets CANASTA_SELF_UPDATED before it re-execs;
        keep that out of the rest of the suite."""
        monkeypatch.delenv("CANASTA_SELF_UPDATED", raising=False)
        yield
        os.environ.pop("CANASTA_SELF_UPDATED", None)

    def _patch_repo(self, monkeypatch, tmp_path, has_git=True, version="4.0.0"):
        """Set up a fake install dir at tmp_path. Returns the dir path."""
        if has_git:
            (tmp_path / ".git").mkdir()
        (tmp_path / "VERSION").write_text(version + "\n")
        monkeypatch.setattr(self_update, "SCRIPT_DIR", str(tmp_path))
        return tmp_path

    def _make_runner(self, side_effects):
        """Return a fake subprocess.run that pops responses from a list.
        Each side_effect is dict(stdout=..., returncode=..., stderr=...).
        """
        calls = []

        def fake_run(argv, **kwargs):
            calls.append(argv)
            if not side_effects:
                raise AssertionError(
                    "unexpected subprocess.run after %d calls: %r"
                    % (len(calls), argv)
                )
            spec = side_effects.pop(0)
            return type("R", (), {
                "returncode": spec.get("returncode", 0),
                "stdout": spec.get("stdout", ""),
                "stderr": spec.get("stderr", ""),
            })()

        return fake_run, calls

    def test_pick_latest_release_tag(self):
        tags = ("v3.7.0 v4.0.0 v4.0.2 v4.0.10 v5.0.0-rc1 main "
                "not-a-tag").split()
        # Numeric (not lexical) ordering: v4.0.10 > v4.0.2; pre-release and
        # non-version refs are ignored.
        assert self_update._pick_latest_release_tag(tags) == "v4.0.10"
        assert self_update._pick_latest_release_tag([]) is None
        assert self_update._pick_latest_release_tag(["v5.0.0-rc1"]) is None

    def test_pick_latest_release_tag_max_major(self):
        tags = "v4.2.1 v4.2.3 v4.3.1 v5.0.0 v6.1.0".split()
        # Uncapped: highest overall, crossing majors.
        assert self_update._pick_latest_release_tag(tags) == "v6.1.0"
        # Capped to major 4: never crosses into v5/v6.
        assert self_update._pick_latest_release_tag(
            tags, max_major=4) == "v4.3.1"
        # max_major=0 (no eligible tag) → None even though tags exist.
        assert self_update._pick_latest_release_tag(
            tags, max_major=0) is None
        # An earlier major is never picked, with or without the cap.
        assert self_update._pick_latest_release_tag(
            tags, max_major=5, min_major=5) == "v5.0.0"
        assert self_update._pick_latest_release_tag(
            "v4.3.1".split(), min_major=5) is None

    def test_version_major(self):
        assert self_update._version_major("4.2.1") == 4
        assert self_update._version_major("v5.0.0") == 5
        assert self_update._version_major("10.0.0") == 10
        assert self_update._version_major("unknown") is None
        assert self_update._version_major("") is None

    def test_no_op_when_not_a_git_repo(
        self, monkeypatch, tmp_path, capsys,
    ):
        self._patch_repo(monkeypatch, tmp_path, has_git=False)

        def fail_run(*a, **kw):
            raise AssertionError("subprocess.run should not be called")

        monkeypatch.setattr(_subprocess, "run", fail_run)
        self_update.self_update_cli()
        out = capsys.readouterr()
        assert out.out == ""
        assert out.err == ""

    def test_skips_silently_when_already_self_updated(
        self, monkeypatch, tmp_path, capsys,
    ):
        """The re-exec'd process (CANASTA_SELF_UPDATED set) returns
        immediately — no git calls, no 'already up to date' line — even
        though the install dir is a real git repo."""
        self._patch_repo(monkeypatch, tmp_path)  # has_git=True
        monkeypatch.setenv("CANASTA_SELF_UPDATED", "1")

        def fail_run(*a, **kw):
            raise AssertionError("subprocess.run should not be called")

        monkeypatch.setattr(_subprocess, "run", fail_run)
        self_update.self_update_cli()
        out = capsys.readouterr()
        assert out.out == ""
        assert out.err == ""

    def test_already_up_to_date(self, monkeypatch, tmp_path, capsys):
        # Default (released) channel: latest tag's commit already == HEAD.
        self._patch_repo(monkeypatch, tmp_path)
        runner, calls = self._make_runner([
            {"stdout": "abc1234\n"},        # rev-parse current HEAD
            {"stdout": ""},                  # fetch --tags
            {"stdout": "v3.7.0\nv4.0.0\n"},  # tag -l v* → latest is v4.0.0
            {"stdout": "abc1234\n"},         # rev-parse v4.0.0 == HEAD
            {"returncode": 0},               # merge-base --is-ancestor (contained)
        ])
        monkeypatch.setattr(_subprocess, "run", runner)
        self_update.self_update_cli()
        out = capsys.readouterr().out
        assert "already up to date" in out
        assert "release v4.0.0" in out
        assert "4.0.0" in out
        assert "abc1234" in out

    def test_release_ahead_does_not_downgrade(
        self, monkeypatch, tmp_path, capsys,
    ):
        # On a development build ahead of the latest release tag: the
        # release tag is contained in HEAD, so 'canasta upgrade' must NOT
        # check it out (no traveling backward in time).
        self._patch_repo(monkeypatch, tmp_path)
        execv_calls = []
        monkeypatch.setattr(
            canasta_cli.os, "execv", lambda *a: execv_calls.append(a),
        )
        runner, calls = self._make_runner([
            {"stdout": "newbuild\n"},        # rev-parse current HEAD (ahead)
            {"stdout": ""},                   # fetch --tags
            {"stdout": "v4.0.0\nv4.0.4\n"},   # tag -l v* → latest is v4.0.4
            {"stdout": "old4044\n"},          # rev-parse v4.0.4 (behind HEAD)
            {"returncode": 0},                # merge-base: tag IS ancestor of HEAD
        ])
        monkeypatch.setattr(_subprocess, "run", runner)
        self_update.self_update_cli()
        out = capsys.readouterr().out
        assert "already ahead of the latest release" in out
        assert "v4.0.4" in out
        # The hint points to the installer URL (operators pick their own
        # options) rather than a bare command that would default to Docker.
        assert "get.canasta.wiki" in out
        # No checkout, no re-exec — we stayed on the current build.
        assert not any("checkout" in c for c in calls)
        assert execv_calls == []

    def test_dry_run_reports_the_release_without_moving(
        self, monkeypatch, tmp_path, capsys,
    ):
        self._patch_repo(monkeypatch, tmp_path)
        execv_calls = []
        monkeypatch.setattr(
            canasta_cli.os, "execv", lambda *a: execv_calls.append(a),
        )
        runner, calls = self._make_runner([
            {"stdout": "old1234\n"},          # rev-parse current HEAD
            {"stdout": ""},                     # fetch --tags
            {"stdout": "v4.0.0\nv4.1.0\n"},    # tag -l v* → latest is v4.1.0
            {"stdout": "new1234\n"},          # rev-parse v4.1.0
            {"returncode": 1},                  # merge-base: not contained
        ])
        monkeypatch.setattr(_subprocess, "run", runner)
        self_update.self_update_cli(dry_run=True)
        out = capsys.readouterr().out
        assert ("Dry run - would update Canasta CLI from 4.0.0 (old1234) to "
                "v4.1.0 (new1234). This preview uses the installed version.") in out
        assert "Updated Canasta CLI" not in out
        assert not any("checkout" in c for c in calls)
        assert execv_calls == []

    def test_dry_run_on_dev_does_not_pull(self, monkeypatch, tmp_path, capsys):
        self._patch_repo(monkeypatch, tmp_path)
        execv_calls = []
        monkeypatch.setattr(
            canasta_cli.os, "execv", lambda *a: execv_calls.append(a),
        )
        runner, calls = self._make_runner([
            {"stdout": "old1234\n"},   # rev-parse current HEAD
            {"stdout": ""},              # fetch --tags
            {"stdout": "4.1.0\n"},     # show origin/main:VERSION
            {"stdout": "new1234\n"},   # rev-parse origin/main
            {"stdout": "main\n"},      # rev-parse --abbrev-ref HEAD
        ])
        monkeypatch.setattr(_subprocess, "run", runner)
        self_update.self_update_cli(dev=True, dry_run=True)
        out = capsys.readouterr().out
        assert "would update Canasta CLI from 4.0.0 (old1234) to origin/main (new1234)" in out
        assert not any("checkout" in c or "pull" in c for c in calls)
        assert execv_calls == []

    def test_dev_already_up_to_date(self, monkeypatch, tmp_path, capsys):
        # --dev tracks origin/main; up to date only when on main and at HEAD.
        self._patch_repo(monkeypatch, tmp_path)
        runner, calls = self._make_runner([
            {"stdout": "abc1234\n"},   # rev-parse current HEAD
            {"stdout": ""},             # fetch --tags
            {"stdout": "4.0.0\n"},      # show origin/main:VERSION
            {"stdout": "abc1234\n"},    # rev-parse origin/main == HEAD
            {"stdout": "main\n"},       # rev-parse --abbrev-ref HEAD
        ])
        monkeypatch.setattr(_subprocess, "run", runner)
        self_update.self_update_cli(dev=True)
        out = capsys.readouterr().out
        assert "already up to date" in out
        assert "dev (main)" in out

    @pytest.mark.parametrize("main_version", ["5.0.0", "3.9.0", ""])
    def test_dev_does_not_cross_into_another_major(
        self, monkeypatch, tmp_path, capsys, main_version,
    ):
        self._patch_repo(monkeypatch, tmp_path)
        execv_calls = []
        monkeypatch.setattr(
            canasta_cli.os, "execv", lambda *a: execv_calls.append(a),
        )
        runner, calls = self._make_runner([
            {"stdout": "abc1234\n"},              # rev-parse current HEAD
            {"stdout": ""},                         # fetch --tags
            {"stdout": main_version + "\n"},       # show origin/main:VERSION
        ])
        monkeypatch.setattr(_subprocess, "run", runner)
        canasta_cli.self_update_cli(dev=True)
        err = capsys.readouterr().err
        assert "stays within the installed major" in err
        assert "this CLI is version 4.0.0" in err
        assert not any("checkout" in c or "pull" in c for c in calls)
        assert execv_calls == []

    def test_pulls_and_updates_build_files(
        self, monkeypatch, tmp_path, capsys,
    ):
        self._patch_repo(monkeypatch, tmp_path, version="4.0.0")
        # Default (released) channel sequence: rev-parse current, fetch,
        # tag -l, rev-parse target, rev-parse abbrev-ref, checkout tag,
        # rev-parse new, log -1 date, pip install, galaxy install.
        runner, calls = self._make_runner([
            {"stdout": "old1234\n"},                # rev-parse HEAD
            {"stdout": ""},                          # fetch --tags
            {"stdout": "v4.0.0\nv4.1.0\n"},          # tag -l → latest v4.1.0
            {"stdout": "new1234\n"},                 # rev-parse v4.1.0
            {"returncode": 1},                       # merge-base: not contained → move
            {"stdout": ""},                          # checkout v4.1.0
            {"stdout": "new1234\n"},                 # rev-parse new HEAD
            {"stdout": "2026-05-05 10:00:00\n"},     # log -1 date
            {"stdout": ""},                          # pip install
            {"stdout": ""},                          # ansible-galaxy install
        ])
        monkeypatch.setattr(_subprocess, "run", runner)

        # VERSION file changes between current and new — the helper
        # re-reads it after the pull.
        version_reads = [iter(["4.0.0", "4.1.0"])]
        original_open = open

        def fake_open(path, *args, **kwargs):
            if str(path).endswith("VERSION") and not args:
                # Only intercept reads of VERSION (no mode arg = read).
                content = next(version_reads[0])
                from io import StringIO
                return StringIO(content)
            return original_open(path, *args, **kwargs)

        monkeypatch.setattr("builtins.open", fake_open)
        execv_calls = []
        monkeypatch.setattr(
            canasta_cli.os, "execv",
            lambda *a: execv_calls.append(a),
        )
        self_update.self_update_cli()

        # After a successful pull the CLI re-execs itself on the fresh
        # code, guarded by CANASTA_SELF_UPDATED so it won't loop.
        assert len(execv_calls) == 1
        assert execv_calls[0][0] == sys.executable
        assert str(execv_calls[0][1][1]).endswith("canasta.py")
        assert os.environ.get("CANASTA_SELF_UPDATED") == "1"

        # Restore real open before reading the BUILD files.
        monkeypatch.undo()
        out = capsys.readouterr().out
        assert "Updated Canasta CLI" in out
        assert "4.0.0" in out
        assert "old1234" in out
        assert "4.1.0" in out
        assert "new1234" in out

        assert (tmp_path / "BUILD_COMMIT").read_text().strip() == "new1234"
        assert (tmp_path / "BUILD_DATE").read_text().strip() == (
            "2026-05-05 10:00:00"
        )

        # pip + ansible-galaxy ran with the right arguments.
        pip_call = calls[8]
        assert pip_call[1:] == [
            "-m", "pip", "install", "--quiet",
            "-r", str(tmp_path / "requirements.txt"),
        ]
        galaxy_call = calls[9]
        assert galaxy_call[-5:] == [
            "collection", "install", "--upgrade",
            "-r", str(tmp_path / "requirements.yml"),
        ]

    def test_dep_refresh_failure_stops_the_upgrade(
        self, monkeypatch, tmp_path, capsys,
    ):
        """If pip install or ansible-galaxy fails after a successful pull,
        the upgrade stops before any instance is upgraded against stale
        deps. Later runs find the CLI current and would not retry."""
        self._patch_repo(monkeypatch, tmp_path, version="4.0.0")
        runner, calls = self._make_runner([
            {"stdout": "old1234\n"},                # rev-parse HEAD
            {"stdout": ""},                          # fetch --tags
            {"stdout": "v4.0.0\nv4.1.0\n"},          # tag -l → latest v4.1.0
            {"stdout": "new1234\n"},                 # rev-parse v4.1.0
            {"returncode": 1},                       # merge-base: not contained → move
            {"stdout": ""},                          # checkout v4.1.0
            {"stdout": "new1234\n"},                 # rev-parse new HEAD
            {"stdout": "2026-05-05 10:00:00\n"},     # log -1 date
            {"stdout": "", "returncode": 1},        # pip fails
            {"stdout": "", "returncode": 1},        # galaxy fails
        ])

        def runner_with_check(argv, **kwargs):
            res = runner(argv, **kwargs)
            if kwargs.get("check") and res.returncode != 0:
                raise _subprocess.CalledProcessError(
                    res.returncode, argv,
                    output=res.stdout, stderr=res.stderr,
                )
            return res

        monkeypatch.setattr(_subprocess, "run", runner_with_check)
        execs = []
        monkeypatch.setattr(canasta_cli.os, "execv", lambda *a: execs.append(a))
        with pytest.raises(SystemExit) as exc:
            self_update.self_update_cli()
        assert exc.value.code == 1
        assert execs == []

        captured = capsys.readouterr()
        # The "Updated Canasta CLI ..." line still prints: the code update
        # itself succeeded.
        assert "Updated Canasta CLI" in captured.out
        assert "pip install -r requirements.txt failed" in captured.err
        assert "ansible-galaxy collection install failed" in captured.err
        assert "No instance was upgraded" in captured.err

    def test_move_failure_warns_and_continues(
        self, monkeypatch, tmp_path, capsys,
    ):
        # A failed checkout of the release tag (dirty/divergent tree) warns
        # but does not abort the rest of the upgrade.
        self._patch_repo(monkeypatch, tmp_path)
        runner, calls = self._make_runner([
            {"stdout": "abc1234\n"},                # rev-parse HEAD
            {"stdout": ""},                          # fetch --tags
            {"stdout": "v4.0.0\nv4.1.0\n"},          # tag -l → latest v4.1.0
            {"stdout": "def5678\n"},                 # rev-parse v4.1.0 != HEAD
            {"returncode": 1},                       # merge-base: not contained → move
            {"stdout": "", "returncode": 1, "stderr": "diverged\n"},  # checkout
        ])
        monkeypatch.setattr(_subprocess, "run", runner)
        self_update.self_update_cli()
        err = capsys.readouterr().err
        assert "Could not move to v4.1.0" in err

    def test_no_release_tags_warns_and_returns(
        self, monkeypatch, tmp_path, capsys,
    ):
        # Released channel with no vX.Y.Z tags: skip, pointing at --dev.
        self._patch_repo(monkeypatch, tmp_path)
        runner, calls = self._make_runner([
            {"stdout": "abc1234\n"},   # rev-parse HEAD
            {"stdout": ""},             # fetch --tags
            {"stdout": "\n"},           # tag -l → none
        ])
        monkeypatch.setattr(_subprocess, "run", runner)
        self_update.self_update_cli()
        err = capsys.readouterr().err
        assert "no release tags found" in err
        assert "--dev" in err

    def test_default_stays_within_current_major(
        self, monkeypatch, tmp_path, capsys,
    ):
        # Installed 4.2.1 with a newer major (v5.0.0) tagged: default
        # 'canasta upgrade' moves to the latest 4.x (v4.3.1), not v5.0.0,
        # and surfaces the --allow-major hint.
        self._patch_repo(monkeypatch, tmp_path, version="4.2.1")
        monkeypatch.setattr(canasta_cli.os, "execv", lambda *a: None)
        runner, calls = self._make_runner([
            {"stdout": "old1234\n"},                      # rev-parse HEAD
            {"stdout": ""},                                # fetch --tags
            {"stdout": "v4.2.1\nv4.3.1\nv5.0.0\n"},        # tag -l v*
            {"stdout": "new4031\n"},                       # rev-parse v4.3.1
            {"returncode": 1},                             # merge-base → move
            {"stdout": ""},                                # checkout v4.3.1
            {"stdout": "new4031\n"},                       # rev-parse new HEAD
            {"stdout": "2026-05-05 10:00:00\n"},           # log -1 date
            {"stdout": ""},                                # pip install
            {"stdout": ""},                                # ansible-galaxy
        ])
        monkeypatch.setattr(_subprocess, "run", runner)
        self_update.self_update_cli()
        out = capsys.readouterr().out
        assert "Updated Canasta CLI" in out
        assert any("v4.3.1" in c for c in calls)        # checked out 4.3.1
        assert not any("v5.0.0" in c for c in calls)    # never touched v5
        assert "newer major release (v5.0.0)" in out
        assert "--allow-major" in out

    @pytest.fixture
    def _isolate_major_step_flag(self, monkeypatch):
        monkeypatch.delenv("CANASTA_MAJOR_STEP", raising=False)
        yield
        os.environ.pop("CANASTA_MAJOR_STEP", None)

    def test_allow_major_first_moves_to_the_latest_release_of_its_major(
        self, monkeypatch, tmp_path, capsys, _isolate_major_step_flag,
    ):
        # From 4.2.1 with v4.3.1 out, the move to v5.0.0 goes through v4.3.1,
        # and runs again from there instead of crossing at once.
        self._patch_repo(monkeypatch, tmp_path, version="4.2.1")
        monkeypatch.setattr(canasta_cli.os, "execv", lambda *a: None)
        runner, calls = self._make_runner([
            {"stdout": "old1234\n"},                      # rev-parse HEAD
            {"stdout": ""},                                # fetch --tags
            {"stdout": "v4.2.1\nv4.3.1\nv5.0.0\n"},        # tag -l v*
            {"stdout": "v4.2.1\nv4.3.1\nv5.0.0\n"},        # tag -l (step)
            {"returncode": 1},                             # merge-base v4.3.1
            {"stdout": "new4310\n"},                       # rev-parse v4.3.1
            {"returncode": 1},                             # merge-base → move
            {"stdout": ""},                                # checkout v4.3.1
            {"stdout": "new4310\n"},                       # rev-parse new HEAD
            {"stdout": "2026-05-05 10:00:00\n"},           # log -1 date
            {"stdout": ""},                                # pip install
            {"stdout": ""},                                # ansible-galaxy
        ])
        monkeypatch.setattr(_subprocess, "run", runner)
        checked = []
        self_update.self_update_cli(allow_major=True,
                                    before_major=lambda m: checked.append(m))
        out = capsys.readouterr().out
        assert "Moving to v4.3.1, the latest 4.x release, before v5.0.0." in out
        assert ["checkout", "v4.3.1"] == calls[7][1:]
        assert not any("v5.0.0" in c for c in calls if c[1] == "checkout")
        assert checked == []
        assert os.environ.get("CANASTA_MAJOR_STEP") == "1"
        assert os.environ.get("CANASTA_SELF_UPDATED") is None

    @pytest.mark.parametrize("passes", [True, False])
    def test_allow_major_checks_before_crossing(
        self, monkeypatch, tmp_path, capsys, _isolate_major_step_flag, passes,
    ):
        # On the latest 4.x, the instances are upgraded and checked first,
        # and the CLI crosses to v5.0.0 only if that succeeds.
        self._patch_repo(monkeypatch, tmp_path, version="4.3.1")
        monkeypatch.setattr(canasta_cli.os, "execv", lambda *a: None)
        effects = [
            {"stdout": "cur4310\n"},                      # rev-parse HEAD
            {"stdout": ""},                                # fetch --tags
            {"stdout": "v4.3.1\nv5.0.0\n"},                # tag -l v*
            {"stdout": "v4.3.1\nv5.0.0\n"},                # tag -l (step)
            {"returncode": 0},                             # merge-base v4.3.1
        ]
        if passes:
            effects += [
                {"stdout": "new5000\n"},                   # rev-parse v5.0.0
                {"returncode": 1},                         # merge-base → move
                {"stdout": ""},                            # checkout v5.0.0
                {"stdout": "new5000\n"},                   # rev-parse new HEAD
                {"stdout": "2026-05-05 10:00:00\n"},       # log -1 date
                {"stdout": ""},                            # pip install
                {"stdout": ""},                            # ansible-galaxy
            ]
        runner, calls = self._make_runner(effects)
        monkeypatch.setattr(_subprocess, "run", runner)
        checked = []

        def before(major):
            checked.append(major)
            return passes

        if passes:
            self_update.self_update_cli(allow_major=True, before_major=before)
            assert ["checkout", "v5.0.0"] == calls[7][1:]
            assert os.environ.get("CANASTA_SELF_UPDATED") == "1"
        else:
            with pytest.raises(SystemExit):
                self_update.self_update_cli(allow_major=True, before_major=before)
            assert "stays on 4.3.1, and no instance moved to 5.x" in capsys.readouterr().err
            assert not any(c[1] == "checkout" for c in calls)
        assert checked == [5]

    def test_allow_major_dry_run_only_reports_the_checks(
        self, monkeypatch, tmp_path, capsys, _isolate_major_step_flag,
    ):
        # A dry run moves nothing, not even to the latest 4.x, and a
        # failing check does not end it.
        self._patch_repo(monkeypatch, tmp_path, version="4.2.1")
        runner, calls = self._make_runner([
            {"stdout": "old1234\n"},                      # rev-parse HEAD
            {"stdout": ""},                                # fetch --tags
            {"stdout": "v4.2.1\nv4.3.1\nv5.0.0\n"},        # tag -l v*
            {"stdout": "v4.2.1\nv4.3.1\nv5.0.0\n"},        # tag -l (step)
            {"returncode": 1},                             # merge-base v4.3.1
            {"stdout": "new5000\n"},                       # rev-parse v5.0.0
            {"returncode": 1},                             # merge-base
        ])
        monkeypatch.setattr(_subprocess, "run", runner)
        checked = []
        self_update.self_update_cli(allow_major=True, dry_run=True,
                                    before_major=lambda m: checked.append(m))
        out = capsys.readouterr().out
        assert checked == [5]
        assert "runs those of v4.3.1, the latest 4.x release" in out
        assert not any(c[1] == "checkout" for c in calls)

    def test_allow_major_crosses_to_latest_overall(
        self, monkeypatch, tmp_path, capsys, _isolate_major_step_flag,
    ):
        # With --allow-major the cap is lifted: from the latest 4.x it moves
        # to the latest overall (v5.0.0), and prints no major hint.
        self._patch_repo(monkeypatch, tmp_path, version="4.3.1")
        monkeypatch.setattr(canasta_cli.os, "execv", lambda *a: None)
        runner, calls = self._make_runner([
            {"stdout": "old1234\n"},                      # rev-parse HEAD
            {"stdout": ""},                                # fetch --tags
            {"stdout": "v4.2.1\nv4.3.1\nv5.0.0\n"},        # tag -l v*
            {"stdout": "v4.2.1\nv4.3.1\nv5.0.0\n"},        # tag -l (step)
            {"returncode": 0},                             # merge-base v4.3.1
            {"stdout": "new5000\n"},                       # rev-parse v5.0.0
            {"returncode": 1},                             # merge-base → move
            {"stdout": ""},                                # checkout v5.0.0
            {"stdout": "new5000\n"},                       # rev-parse new HEAD
            {"stdout": "2026-05-05 10:00:00\n"},           # log -1 date
            {"stdout": ""},                                # pip install
            {"stdout": ""},                                # ansible-galaxy
        ])
        monkeypatch.setattr(_subprocess, "run", runner)
        self_update.self_update_cli(allow_major=True)
        out = capsys.readouterr().out
        assert "Updated Canasta CLI" in out
        assert any("v5.0.0" in c for c in calls)         # checked out v5
        assert "newer major release" not in out          # no cap → no hint

    @pytest.mark.parametrize("allow_major", [False, True])
    def test_a_pre_release_never_moves_to_an_earlier_major(
        self, monkeypatch, tmp_path, capsys, allow_major,
    ):
        # A 5.0.0 release candidate before 5.0.0 exists: the only releases
        # are 4.x, which would be a move back, whatever the history.
        self._patch_repo(monkeypatch, tmp_path, version="5.0.0-rc.1")
        runner, calls = self._make_runner([
            {"stdout": "abc1234\n"},             # rev-parse HEAD
            {"stdout": ""},                       # fetch --tags
            {"stdout": "v4.34.1\nv5.0.0-rc.1\n"},  # tag -l
        ])
        monkeypatch.setattr(_subprocess, "run", runner)
        self_update.self_update_cli(allow_major=allow_major)
        assert "stays on 5.0.0-rc.1: there is no 5.x release yet" in \
            capsys.readouterr().out
        assert not any("checkout" in c for c in calls)

    def test_no_release_at_or_below_major_warns(
        self, monkeypatch, tmp_path, capsys,
    ):
        # Installed 4.2.1 but the only tags are a higher major: the default
        # cap leaves nothing eligible, so skip and point at --allow-major.
        self._patch_repo(monkeypatch, tmp_path, version="4.2.1")
        runner, calls = self._make_runner([
            {"stdout": "abc1234\n"},   # rev-parse HEAD
            {"stdout": ""},             # fetch --tags
            {"stdout": "v5.0.0\n"},     # tag -l → only a higher major
        ])
        monkeypatch.setattr(_subprocess, "run", runner)
        self_update.self_update_cli()
        err = capsys.readouterr().err
        assert "no release found in the current major" in err
        assert "v4.x" in err
        assert "v5.0.0" in err
        assert "--allow-major" in err
        # Capped out → no checkout.
        assert not any("checkout" in c for c in calls)

    def test_fetch_failure_warns_and_returns(
        self, monkeypatch, tmp_path, capsys,
    ):
        self._patch_repo(monkeypatch, tmp_path)
        # Sequence: rev-parse current succeeds, fetch raises CalledProcessError.
        attempts = [
            type("R", (), {
                "returncode": 0, "stdout": "abc1234\n", "stderr": "",
            })(),
        ]
        fail_after_first = [False]

        def runner(argv, **kwargs):
            if fail_after_first[0]:
                raise AssertionError("should not run more after fetch fail")
            if "fetch" in argv:
                fail_after_first[0] = True
                check = kwargs.get("check", False)
                if check:
                    raise _subprocess.CalledProcessError(
                        128, argv, output="", stderr="network",
                    )
            return attempts.pop(0)

        monkeypatch.setattr(_subprocess, "run", runner)
        self_update.self_update_cli()
        err = capsys.readouterr().err
        assert "could not fetch from origin" in err

    def test_fetch_permission_denied_gives_remediation(
        self, monkeypatch, tmp_path, capsys,
    ):
        """A permission-denied fetch (operator not in the canasta group)
        surfaces loudly with the usermod remediation, not a quiet skip."""
        self._patch_repo(monkeypatch, tmp_path)
        first = [type("R", (), {
            "returncode": 0, "stdout": "abc1234\n", "stderr": "",
        })()]

        def runner(argv, **kwargs):
            if "fetch" in argv and kwargs.get("check"):
                raise _subprocess.CalledProcessError(
                    128, argv, output="",
                    stderr="error: cannot open '.git/FETCH_HEAD': "
                           "Permission denied",
                )
            return first.pop(0)

        monkeypatch.setattr(_subprocess, "run", runner)
        self_update.self_update_cli()
        err = capsys.readouterr().err
        assert "self-update skipped" in err
        assert "NOT updated" in err
        assert "usermod -aG canasta" in err


class TestCaBundleOverride:
    """_ca_bundle_override falls back to certifi only when the interpreter
    has no usable system CA store and the user hasn't set SSL_CERT_FILE."""

    @staticmethod
    def _paths(cafile=None, capath=None):
        return types.SimpleNamespace(cafile=cafile, capath=capath)

    def test_respects_user_set_ssl_cert_file(self):
        # An explicit user value is never overridden, even with no system store.
        result = canasta_cli._ca_bundle_override(
            {"SSL_CERT_FILE": "/my/ca.pem"},
            self._paths(cafile="/missing", capath="/missing"),
            lambda p: False,
            lambda: "/certifi/cacert.pem",
        )
        assert result is None

    def test_skips_when_system_cafile_exists(self):
        result = canasta_cli._ca_bundle_override(
            {},
            self._paths(cafile="/etc/ssl/cert.pem"),
            lambda p: p == "/etc/ssl/cert.pem",
            lambda: "/certifi/cacert.pem",
        )
        assert result is None

    def test_skips_when_system_capath_exists(self):
        result = canasta_cli._ca_bundle_override(
            {},
            self._paths(capath="/etc/ssl/certs"),
            lambda p: p == "/etc/ssl/certs",
            lambda: "/certifi/cacert.pem",
        )
        assert result is None

    def test_falls_back_to_certifi_when_no_system_store(self):
        # python.org macOS: verify paths point at files that don't exist.
        result = canasta_cli._ca_bundle_override(
            {},
            self._paths(cafile="/missing/cert.pem", capath="/missing/certs"),
            lambda p: False,
            lambda: "/certifi/cacert.pem",
        )
        assert result == "/certifi/cacert.pem"


class TestNestedGroupHelp:
    """A bare nested group (e.g. 'canasta backup schedule') lists its
    subcommands instead of erroring with 'Unknown command'."""

    def test_nested_group_for_backup_schedule(self):
        assert canasta_cli.nested_group_for("backup_schedule") == (
            "backup", "schedule"
        )

    def test_nested_group_for_backup_databases(self):
        assert canasta_cli.nested_group_for("backup_databases") == (
            "backup", "databases"
        )

    def test_nested_group_for_leaf_command_is_none(self):
        # A real leaf command, not a nested group.
        assert canasta_cli.nested_group_for("backup_list") is None

    def test_nested_group_for_unknown_is_none(self):
        assert canasta_cli.nested_group_for("not_a_group") is None

    def test_print_nested_help_lists_subcommands(self, data, capsys):
        canasta_cli.print_nested_subcommand_help("backup", "schedule", data)
        out = capsys.readouterr().out
        assert "backup schedule" in out
        for sub in ("set", "list", "remove"):
            assert sub in out


class TestHandleInteractiveExecStdin:
    """maintenance exec --stdin-file must make the direct exec non-interactive
    (so a piped payload survives) and redirect the file onto stdin. This path
    bypasses Ansible, so the wiring lives in handle_interactive_exec."""

    def _run(self, monkeypatch, stdin_file, env=None, **inst_fields):
        from argparse import Namespace
        from direct_commands import _helpers
        calls = {}
        monkeypatch.setattr(
            _helpers, "_read_env_for",
            lambda _inst, key: (env or {}).get(key))
        inst = {
            "id": "rsdev", "orchestrator": "compose",
            "host": "localhost", "path": "/tmp/inst",
        }
        inst.update(inst_fields)
        monkeypatch.setattr(canasta_cli, "resolve_instance", lambda _id: inst)
        monkeypatch.setattr(canasta_cli.os, "chdir", lambda p: None)
        monkeypatch.setattr(
            canasta_cli, "_redirect_stdin_from_file",
            lambda p: calls.__setitem__("redirect", p))
        monkeypatch.setattr(
            canasta_cli.os, "execvp",
            lambda f, argv: calls.__setitem__("execvp", (f, list(argv))))
        args = Namespace(id="rsdev", service=None,
                         exec_args=["php", "edit"], stdin_file=stdin_file)
        canasta_cli.handle_interactive_exec(args)
        return calls

    def test_compose_stdin_file_adds_T_and_redirects(self, monkeypatch):
        calls = self._run(monkeypatch, "/tmp/page.txt")
        binary, argv = calls["execvp"]
        assert binary == argv[0] == "docker"
        assert argv[:4] == ["docker", "compose", "exec", "-T"]
        assert calls["redirect"] == "/tmp/page.txt"

    def test_podman_instance_runs_podman_compose(self, monkeypatch):
        calls = self._run(monkeypatch, None, composeCommand="podman-compose")
        binary, argv = calls["execvp"]
        assert binary == "podman-compose"
        assert argv[:2] == ["podman-compose", "exec"]

    def test_local_docker_host_is_exported(self, monkeypatch):
        monkeypatch.delenv("DOCKER_HOST", raising=False)
        sock = "unix:///run/user/1000/docker.sock"
        self._run(monkeypatch, None, dockerHost=sock)
        assert canasta_cli.os.environ["DOCKER_HOST"] == sock

    def test_remote_docker_host_is_exported_for_the_whole_command(
            self, monkeypatch):
        sock = "unix:///run/user/1000/podman/podman.sock"
        calls = self._run(monkeypatch, None, host="prod1.example.com",
                          path="/srv/my inst", dockerHost=sock,
                          composeCommand="podman-compose")
        binary, argv = calls["execvp"]
        assert binary == "ssh"
        remote_cmd = argv[-1]
        assert remote_cmd.startswith(
            "export DOCKER_HOST=%s; cd " % shlex.quote(sock))
        assert "&& podman-compose exec web php edit" in remote_cmd

    def test_local_podman_passes_active_profiles_before_exec(
            self, monkeypatch):
        calls = self._run(
            monkeypatch, None, composeCommand="podman-compose",
            env={"COMPOSE_PROFILES": "internal-db,varnish"})
        _binary, argv = calls["execvp"]
        assert argv[:6] == [
            "podman-compose", "--profile", "internal-db",
            "--profile", "varnish", "exec",
        ]

    def test_remote_podman_passes_active_profiles_before_exec(
            self, monkeypatch):
        calls = self._run(
            monkeypatch, None, host="prod1.example.com",
            composeCommand="podman-compose",
            env={"COMPOSE_PROFILES": "internal-db"})
        _binary, argv = calls["execvp"]
        assert ("&& podman-compose --profile internal-db exec web php edit"
                in argv[-1])

    def test_docker_compose_gets_no_profile_flags(self, monkeypatch):
        calls = self._run(monkeypatch, None,
                          env={"COMPOSE_PROFILES": "internal-db"})
        _binary, argv = calls["execvp"]
        assert "--profile" not in argv

    def test_relative_stdin_file_resolves_against_the_callers_directory(
            self, monkeypatch):
        """The Compose branch chdirs into the instance before opening the
        file, so a relative path must already be absolute by then."""
        calls = self._run(monkeypatch, "rotate.sql")
        assert calls["redirect"] == os.path.abspath("rotate.sql")

    def test_compose_without_stdin_file_stays_interactive(self, monkeypatch):
        calls = self._run(monkeypatch, None)
        _binary, argv = calls["execvp"]
        assert "-T" not in argv
        assert calls["redirect"] is None

    def test_string_exec_args_preserves_quoting(self, monkeypatch):
        """A `--` passthrough arrives as one string; quoted args (a spaced
        --summary, a page title with spaces) must survive as single argv
        elements. Regression: a naive .split() shredded them on whitespace,
        so edit.php wrote to a page titled "'--summary=Initial"."""
        from argparse import Namespace
        calls = {}
        monkeypatch.setattr(canasta_cli, "resolve_instance", lambda _id: {
            "id": "x", "orchestrator": "compose",
            "host": "localhost", "path": "/tmp/i"})
        monkeypatch.setattr(canasta_cli.os, "chdir", lambda p: None)
        monkeypatch.setattr(
            canasta_cli, "_redirect_stdin_from_file", lambda p: None)
        monkeypatch.setattr(
            canasta_cli.os, "execvp",
            lambda f, argv: calls.__setitem__("argv", list(argv)))
        args = Namespace(
            id="x", service=None, stdin_file=None,
            exec_args="php edit '--summary=a b' 'Template:Page Name'")
        canasta_cli.handle_interactive_exec(args)
        argv = calls["argv"]
        assert "--summary=a b" in argv
        assert "Template:Page Name" in argv
