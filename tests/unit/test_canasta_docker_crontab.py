"""canasta-docker hands the host crontab to the container and installs what it
changed. Something else can change the crontab during that run: another
canasta-docker, or the user."""

import os
import subprocess

import pytest

from test_canasta_docker import WRAPPER

OTHERS = "MAILTO=me\n0 3 * * * other-job\n"


def block(instance, when="0 5 * * *"):
    return ("# BEGIN canasta-backup-%s\n%s canasta backup create -i %s \n"
            "# END canasta-backup-%s\n" % (instance, when, instance, instance))


@pytest.fixture
def host(tmp_path):
    """run(playbook, crontab) runs `upgrade` in Docker mode. `playbook` is a
    shell script that stands in for the container: $F is the file it was handed,
    and $LIVE the host crontab. Returns the crontab afterwards."""
    bin_dir, config = tmp_path / "bin", tmp_path / "config"
    bin_dir.mkdir()
    config.mkdir()
    live = tmp_path / "live"

    def write(name, body):
        (bin_dir / name).write_text("#!/bin/bash\n" + body)
        (bin_dir / name).chmod(0o755)

    write("crontab", """
if [ -e "$LIVE.broken" ]; then echo "crontab: not now" >&2; exit 1; fi
if [ "$1" != -l ]; then cat "$1" > "$LIVE.new" && mv "$LIVE.new" "$LIVE"
elif [ -e "$LIVE" ]; then cat "$LIVE"
else echo "no crontab for me" >&2; exit 1; fi
""")
    env = dict(os.environ, CANASTA_CONFIG_DIR=str(config), LIVE=str(live),
               WRAPPER=WRAPPER,
               PATH=str(bin_dir) + os.pathsep + os.environ["PATH"])
    env.pop("CANASTA_DOCKER_DRY_RUN", None)

    def run(playbook, crontab):
        if crontab is not None:
            live.write_text(crontab, encoding="latin-1")
        write("docker", '[ "$1" = run ] || exit 0\n'
                        'for a in "$@"; do case "$a" in\n'
                        '  CANASTA_HOST_CRONTAB=*) F="${a#*=}" ;; esac; done\n'
                        '[ -n "$F" ] || exit 0\n'
                        + playbook)
        result = subprocess.run([WRAPPER, "start", "-i", "mine"], env=env,
                                cwd=str(tmp_path), capture_output=True,
                                text=True, timeout=60)
        run.result = result
        assert [f for f in os.listdir(config) if "crontab" in f] == []
        return live.read_text(encoding="latin-1") if live.exists() else None

    run.write = write
    run.live = live
    run.env = env
    return run


def add(instance, when="0 5 * * *"):
    return "printf '%%s' '%s' >> \"$F\"\n" % block(instance, when)


def test_a_change_is_installed(host):
    assert host(add("mine"), OTHERS) == OTHERS + block("mine")


def test_the_first_entry_of_a_user_without_a_crontab(host):
    assert host(add("mine"), None) == block("mine")


def test_a_failed_run_installs_nothing(host):
    assert host(add("mine") + "exit 3\n", OTHERS) == OTHERS
    assert host.result.returncode == 3


@pytest.mark.parametrize("code", [0, 4])
def test_another_run_that_ends_meanwhile_costs_no_entries(host, code):
    """It used to delete the file both runs shared."""
    other = ('if [ -n "$NESTED" ]; then exit %d; fi\n'
             'NESTED=1 "$WRAPPER" start -i other >/dev/null 2>&1\n' % code)
    assert host(other + add("mine"), OTHERS) == OTHERS + block("mine")


def test_two_runs_that_both_change_it(host):
    other = ('if [ -n "$NESTED" ]; then\n' + add("other") + "exit 0; fi\n"
             'NESTED=1 "$WRAPPER" start -i other >/dev/null 2>&1\n')
    assert (host(other + add("mine"), OTHERS)
            == OTHERS + block("other") + block("mine"))


def test_an_edit_the_user_made_meanwhile_is_kept(host):
    edit = "printf 'MAILTO=me\\n30 4 * * * new-job\\n' > \"$LIVE\"\n"
    assert (host(edit + add("mine"), OTHERS)
            == "MAILTO=me\n30 4 * * * new-job\n" + block("mine"))


def test_an_entry_the_run_replaced_is_not_doubled(host):
    replace = "printf '%%s' '%s' > \"$F\"\n" % (OTHERS + block("mine", "0 6 * * *"))
    edit = "echo '30 4 * * * new-job' >> \"$LIVE\"\n"
    assert (host(edit + replace, OTHERS + block("mine"))
            == OTHERS + "30 4 * * * new-job\n" + block("mine", "0 6 * * *"))


def test_an_entry_the_run_removed_stays_removed(host):
    remove = "printf '%%s' '%s' > \"$F\"\n" % OTHERS
    edit = "echo '30 4 * * * new-job' >> \"$LIVE\"\n"
    assert (host(edit + remove, OTHERS + block("mine"))
            == OTHERS + "30 4 * * * new-job\n")


def test_an_entry_of_the_native_cli_is_removed_with_its_marker(host):
    native = "#Ansible: canasta-backup-mine\n0 5 * * * canasta backup create -i mine \n"
    remove = "printf '%%s' '%s' > \"$F\"\n" % OTHERS
    edit = "echo '30 4 * * * new-job' >> \"$LIVE\"\n"
    assert (host(edit + remove, OTHERS + native)
            == OTHERS + "30 4 * * * new-job\n")


def test_a_run_that_changes_nothing_installs_nothing(host):
    edit = "echo '30 4 * * * new-job' >> \"$LIVE\"\n"
    assert host(edit, OTHERS) == OTHERS + "30 4 * * * new-job\n"


EDIT = "echo '30 4 * * * new-job' >> \"$LIVE\"\n"


def test_a_maintenance_schedule_is_one_entry_too(host):
    old = "# BEGIN canasta-schedule-mine-x\n0 1 * * * run\n# END canasta-schedule-mine-x\n"
    replace = "printf '%%s' '%s' > \"$F\"\n" % (OTHERS + old.replace("0 1", "0 2"))
    assert (host(EDIT + replace, OTHERS + old)
            == OTHERS + "30 4 * * * new-job\n" + old.replace("0 1", "0 2"))


def test_an_instance_never_gets_two_entries(host):
    """Both runs set the schedule of the same instance."""
    other = "printf '%%s' '%s' >> \"$LIVE\"\n" % block("mine", "0 6 * * *")
    assert host(other + add("mine"), OTHERS) == OTHERS + block("mine")


def test_an_entry_deleted_meanwhile_does_not_come_back(host):
    """An upgrade rewrites the entry of an instance that `delete` removes."""
    replace = "printf '%%s' '%s' > \"$F\"\n" % (OTHERS + block("mine", "0 6 * * *"))
    delete = "printf '%%s' '%s' > \"$LIVE\"\n" % OTHERS
    assert host(delete + replace, OTHERS + block("mine")) == OTHERS


def test_an_entry_without_its_end_marker_swallows_nothing(host):
    damaged = "# BEGIN canasta-backup-z\n0 1 * * * z-job\n5 5 * * * user-job\n"
    remove = "printf '%%s' '%s' > \"$F\"\n" % (OTHERS + damaged)
    assert (host(EDIT + remove, OTHERS + block("mine") + damaged)
            == OTHERS + damaged + "30 4 * * * new-job\n")


def test_a_whole_entry_after_a_damaged_one_is_still_one_entry(host):
    damaged = "# BEGIN canasta-backup-z\n0 1 * * * z-job\n"
    remove = "printf '%%s' '%s' > \"$F\"\n" % damaged
    assert (host(EDIT + remove, damaged + block("mine"))
            == damaged + "30 4 * * * new-job\n")


def test_a_native_entry_deleted_meanwhile_does_not_come_back(host):
    """Docker mode replaces the native CLI's entry with one of its own form."""
    native = "#Ansible: canasta-backup-mine\n0 5 * * * canasta backup create -i mine \n"
    replace = "printf '%%s' '%s' > \"$F\"\n" % (OTHERS + block("mine"))
    delete = "printf '%%s' '%s' > \"$LIVE\"\n" % OTHERS
    assert host(delete + replace, OTHERS + native) == OTHERS


def test_a_native_marker_and_its_job_are_one_entry(host):
    """Two entries can have the same job line."""
    job = "0 5 * * * true\n"
    remove = "printf '%%s' '%s' > \"$F\"\n" % (job + OTHERS)
    assert (host(EDIT + remove, job + OTHERS + "#Ansible: mine\n" + job)
            == job + OTHERS + "30 4 * * * new-job\n")


def test_a_marker_on_the_last_line_is_kept(host):
    last = "#Ansible: something\n"
    edit = "printf '%%s' '%s' > \"$LIVE\"\n" % ("30 4 * * * new-job\n" + last)
    assert (host(edit + add("mine"), last)
            == "30 4 * * * new-job\n" + last + block("mine"))


def test_bytes_that_are_not_utf_8_survive(host):
    host.env["LANG"] = host.env["LC_ALL"] = "en_US.UTF-8"
    old = "# caf\u00e9\n" + OTHERS
    assert (host(EDIT + add("mine"), old)
            == old + "30 4 * * * new-job\n" + block("mine"))


@pytest.mark.parametrize("failure", [
    ": > \"$LIVE.broken\"\n", "FAIL_AWK"])
def test_a_step_that_fails_leaves_the_crontab_alone(host, failure):
    if failure == "FAIL_AWK":
        host.write("awk", "exit 2\n")
        failure = ""
    assert (host(EDIT + failure + add("mine"), OTHERS)
            == OTHERS + "30 4 * * * new-job\n")
    assert host.result.returncode == 1
    assert "schedule changes" in host.result.stderr


def test_an_unreadable_crontab_fails_only_a_run_that_changes_it(host):
    (host.live.parent / "live.broken").touch()
    assert host("", OTHERS) == OTHERS
    assert host.result.returncode == 0
    assert host('rm "$LIVE.broken"\n' + add("mine"), None) == OTHERS
    assert host.result.returncode == 1


def test_a_failed_install_is_reported(host):
    host.write("crontab", '[ "$1" = -l ] && cat "$LIVE"\n')
    assert host(add("mine"), OTHERS) == OTHERS
    assert host.result.returncode == 1


def test_only_the_user_can_read_the_copies(host):
    look = "stat -c %a \"$F\"* 2>/dev/null || stat -f %Lp \"$F\"*\n"
    host(look, OTHERS)
    assert set(host.result.stdout.split()) == {"600"}
