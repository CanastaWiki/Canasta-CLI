"""Tests for the canasta_web_boot module: one poll of a starting web."""

import json

import pytest

import canasta_web_boot as boot

T0 = 1765674000.0  # 2025-12-14T01:00:00Z


def stamp(seconds):
    """A Docker log timestamp `seconds` after T0."""
    from datetime import datetime, timezone
    when = datetime.fromtimestamp(T0 + seconds, tz=timezone.utc)
    return when.strftime("%Y-%m-%dT%H:%M:%S.%f000Z")


def log(*lines):
    return "".join("%s %s\n" % (stamp(t), text) for t, text in lines)


BOOT = [
    (1, "Checking for MediaWiki configuration..."),
    (2, "Check for the need to run maintenance scripts"),
    (3, "Wiki farm detected, running maintenance for all wikis..."),
    (4, "Running maintenance/update.php for wiki: main"),
    (5, "Run maintenance script: maintenance/update.php --quick --wiki=main"),
    (6, "MediaWiki 1.47.0 Updater"),
    (7, "Done in 1.2 s."),
    (8, "Auto-update completed"),
    (9, "Configuring Apache rewrites"),
]


class Runtime:
    """A fake runtime: inspect, logs (honoring --since) and exec."""

    def __init__(self, logs="", health="starting", answers=False,
                 started=stamp(0)):
        self.logs = logs
        self.health = health
        self.answers = answers
        self.started = started
        self.calls = []

    def __call__(self, argv):
        self.calls.append(argv)
        verb = argv[1]
        if verb == "inspect":
            if "{{.State.StartedAt}}" in argv:
                return 0, self.started + "\n", ""
            return 0, self.health + "\n", ""
        if verb == "logs":
            text = self.logs
            if "--since" in argv:
                since = boot.parse_time(argv[argv.index("--since") + 1])
                text = "".join(
                    line + "\n" for line in text.splitlines()
                    if boot.parse_time(line.split(" ", 1)[0]) >= since)
            # The runtime prints its own warnings without a timestamp.
            return 0, text, 'time="x" level=warning msg="noise"\n'
        if verb == "exec":
            return (0 if self.answers else 1), "", ""
        raise AssertionError(argv)


def poll(runtime, path, now, check="health", started_after=T0, limit=600,
         heartbeat=60):
    return boot.poll(runtime, "docker", "abc123", check, started_after, limit,
                     heartbeat, now, str(path))


class TestParseTime:
    @pytest.mark.parametrize("text, utc", [
        ("2026-12-14T01:05:56.410059639Z", "2026-12-14 01:05:56.410059"),
        ("2026-12-13T19:06:01.408177000-06:00", "2026-12-14 01:06:01.408177"),
        ("2026-12-13 19:06:01.40749187 -0600 CST", "2026-12-14 01:06:01.407491"),
        ("2026-12-14T01:05:56Z", "2026-12-14 01:05:56"),
    ])
    def test_reads_each_runtimes_format(self, text, utc):
        from datetime import timezone
        when = boot.parse_time(text).astimezone(timezone.utc)
        assert when.strftime("%Y-%m-%d %H:%M:%S.%f").rstrip("0").rstrip(".") \
            == utc.rstrip("0").rstrip(".")

    def test_anything_else_is_none(self):
        assert boot.parse_time('time="x" level=warning') is None


class TestRelay:
    def test_relays_the_maintenance_scripts_output_only(self, tmp_path):
        result = poll(Runtime(log(*BOOT)), tmp_path / "s", T0 + 10)
        assert result["output"].splitlines() == [
            boot.RELAY_HEADER,
            "Running maintenance/update.php for wiki: main",
            "Run maintenance script: maintenance/update.php --quick --wiki=main",
            "MediaWiki 1.47.0 Updater",
            "Done in 1.2 s.",
            "Auto-update completed",
        ]

    def test_a_skipped_update_is_not_shown(self, tmp_path):
        quiet = [BOOT[1], (3, "Running maintenance/update.php for wiki: main"),
                 (4, "Auto-update completed")]
        result = poll(Runtime(log(*quiet)), tmp_path / "s", T0 + 10)
        assert result["output"] == ""

    def test_each_line_is_shown_once_across_polls(self, tmp_path):
        runtime = Runtime(log(*BOOT[:6]))
        first = poll(runtime, tmp_path / "s", T0 + 6)
        assert first["output"].splitlines()[-1] == "MediaWiki 1.47.0 Updater"
        assert first["maintenance"] is True
        runtime.logs = log(*BOOT)
        second = poll(runtime, tmp_path / "s", T0 + 9)
        assert second["output"].splitlines() == ["Done in 1.2 s.",
                                                 "Auto-update completed"]
        assert second["maintenance"] is False
        assert "--since" in runtime.calls[-2]

    def test_lines_sharing_a_timestamp_are_all_shown(self, tmp_path):
        runtime = Runtime(log(*BOOT[:5]) + log((5, "first at five")))
        poll(runtime, tmp_path / "s", T0 + 5)
        runtime.logs += log((5, "second at five"), (6, "six"))
        result = poll(runtime, tmp_path / "s", T0 + 6)
        assert result["output"].splitlines() == ["second at five", "six"]

    def test_an_earlier_start_is_not_repeated(self, tmp_path):
        result = poll(Runtime(log(*BOOT)), tmp_path / "s", T0 + 100,
                      started_after=T0 + 50)
        assert result["output"] == ""

    def test_lines_from_before_the_container_started_are_ignored(self, tmp_path):
        # A stopped and started container keeps its earlier runs' logs.
        earlier = [(t - 1000, text) for t, text in BOOT[1:6]]
        runtime = Runtime(log(*earlier), started=stamp(0))
        result = poll(runtime, tmp_path / "s", T0 + 10, started_after=0)
        assert result["output"] == ""
        assert result["maintenance"] is False

    def test_a_long_silence_says_the_scripts_are_still_running(self, tmp_path):
        runtime = Runtime(log(*BOOT[:6]))
        poll(runtime, tmp_path / "s", T0 + 10)
        assert poll(runtime, tmp_path / "s", T0 + 40)["output"] == ""
        result = poll(runtime, tmp_path / "s", T0 + 130)
        assert result["output"] == \
            "(maintenance scripts still running, 2 minutes so far)"


class TestReadiness:
    def test_healthy_is_ready_and_clears_the_state(self, tmp_path):
        path = tmp_path / "s"
        result = poll(Runtime(log(*BOOT), health="healthy"), path, T0 + 10)
        assert result["ready"] is True
        assert result["status"] == "healthy"
        assert not path.exists()

    def test_waiting_keeps_the_state(self, tmp_path):
        path = tmp_path / "s"
        result = poll(Runtime(log(*BOOT[:3])), path, T0 + 10)
        assert result["ready"] is False and result["timed_out"] is False
        assert json.loads(path.read_text())["container"] == "abc123"

    def test_times_out_after_the_limit(self, tmp_path):
        runtime = Runtime(log(BOOT[0]))
        poll(runtime, tmp_path / "s", T0 + 10)
        assert poll(runtime, tmp_path / "s", T0 + 600)["timed_out"] is False
        result = poll(runtime, tmp_path / "s", T0 + 611)
        assert result["timed_out"] is True
        assert not (tmp_path / "s").exists()

    def test_running_maintenance_scripts_do_not_count(self, tmp_path):
        runtime = Runtime(log(*BOOT[:6]))
        poll(runtime, tmp_path / "s", T0 + 10)
        assert poll(runtime, tmp_path / "s", T0 + 7200)["timed_out"] is False

    def test_the_limit_starts_again_when_the_scripts_finish(self, tmp_path):
        runtime = Runtime(log(*BOOT[:6]))
        poll(runtime, tmp_path / "s", T0 + 10)
        runtime.logs = log(*BOOT)
        poll(runtime, tmp_path / "s", T0 + 7200)
        assert poll(runtime, tmp_path / "s", T0 + 7700)["timed_out"] is False
        assert poll(runtime, tmp_path / "s", T0 + 7801)["timed_out"] is True

    def test_answer_check_asks_web_for_server_status(self, tmp_path):
        runtime = Runtime(log(*BOOT), answers=True)
        result = poll(runtime, tmp_path / "s", T0 + 10, check="answer")
        assert result["ready"] is True
        assert runtime.calls[-1][1:3] == ["exec", "abc123"]
        assert "127.0.0.1/server-status" in runtime.calls[-1]

    def test_another_containers_state_is_not_reused(self, tmp_path):
        path = tmp_path / "s"
        path.write_text(json.dumps({"container": "other", "section": "in"}))
        result = poll(Runtime(log(BOOT[0])), path, T0 + 10)
        assert result["maintenance"] is False


class TestXtrace:
    def test_trace_lines_are_dropped_and_do_not_end_the_section(self, tmp_path):
        traced = [BOOT[1], BOOT[4],
                  (6, "+ i=4"),
                  (7, "++ dirname /mediawiki/config/persistent/x.info"),
                  (7.5, "+ echo 'Auto-update completed'"),
                  (8, "Auto-update completed")]
        result = poll(Runtime(log(*traced)), tmp_path / "s", T0 + 10)
        assert result["output"].splitlines() == [
            boot.RELAY_HEADER,
            "Run maintenance script: maintenance/update.php --quick --wiki=main",
            "Auto-update completed",
        ]
        assert result["maintenance"] is False

    def test_a_traced_multi_line_command_before_the_run_is_not_shown(
            self, tmp_path):
        # The continuation lines of a traced `php -r '...'` have no prefix.
        traced = [BOOT[1], (2.5, "+ php -r '"),
                  (2.6, "    $config = yaml_parse_file('x');"), (2.7, "  '"),
                  BOOT[2], BOOT[3], (4.5, "Waiting for database to start"),
                  BOOT[4], BOOT[5]]
        result = poll(Runtime(log(*traced)), tmp_path / "s", T0 + 10)
        assert result["output"].splitlines() == [
            boot.RELAY_HEADER,
            "Running maintenance/update.php for wiki: main",
            "Waiting for database to start",
            "Run maintenance script: maintenance/update.php --quick --wiki=main",
            "MediaWiki 1.47.0 Updater",
        ]


class TestPodmanPartialLines:
    def test_a_mid_line_timestamp_is_removed(self):
        text = ("2026-12-13T20:13:51.669000000-06:00 Purging caches..."
                "2026-12-13T20:13:51.669551833-06:00 done\n")
        assert [line for _, _, line in boot.parse_log(text)] == \
            ["Purging caches...done"]
