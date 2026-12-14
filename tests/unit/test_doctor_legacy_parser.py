"""doctor warns for a wiki that loads an extension needing the legacy
parser while it parses pages with Parsoid."""

import inspect
import os
import shutil
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.abspath(__file__)))))

from direct_commands import _helpers, doctor

OUT = """@@wiki main
parsoid 1

loaded SemanticMediaWiki

@@wiki docs
parsoid 0
loaded SemanticMediaWiki
@@wiki plain
parsoid 1
@@wiki broken
"""


def test_parses_each_wikis_parser_and_extensions():
    found = doctor._parse_parser_probe(OUT)
    assert found == {
        "main": (True, ["SemanticMediaWiki"]),
        "docs": (False, ["SemanticMediaWiki"]),
        "plain": (True, []),
    }


def test_warns_only_where_the_extension_runs_under_parsoid():
    lines = doctor._legacy_parser_warnings(doctor._parse_parser_probe(OUT))
    assert lines == [
        "  WARN — main: SemanticMediaWiki is loaded but pages are parsed with "
        "Parsoid, so it stores no semantic data from them. Set "
        "$wgUseParsoidParser to false for this wiki to keep the legacy parser."]


def test_each_extension_gets_its_own_reason():
    lines = doctor._legacy_parser_warnings({"main": (True, ["ApprovedRevs", "SemanticMediaWiki"])})
    assert ["newest version of files" in lines[0],
            "stores no semantic data" in lines[1]] == [True, True]


def _inst(monkeypatch, rc=0, out=OUT):
    calls = []

    def exec_in_container(inst_id, inst, command, service="web", user=None,
                          timeout=30):
        calls.append((command, user, timeout))
        return rc, out
    monkeypatch.setattr(_helpers, "_exec_in_container", exec_in_container)
    monkeypatch.setattr(_helpers, "_read_wikis", lambda path, host: [
        {"id": "main"}, {"id": "docs"}])
    return {"id": "farm", "path": "/srv/farm"}, calls


def test_each_wiki_is_probed_in_one_exec_as_www_data(monkeypatch):
    inst, calls = _inst(monkeypatch)
    lines = doctor._legacy_parser_lines(inst)
    command, user, timeout = calls[0]
    assert len(calls) == 1
    assert "for w in main docs;" in command
    assert 'eval --wiki="$w"' in command
    assert "UseParsoidParser" in command
    assert user == "www-data" and timeout > 30
    assert lines[1] == "Parser (farm):"
    assert lines[2].startswith("  WARN — main: SemanticMediaWiki is loaded")


def test_an_unreadable_container_reports_nothing(monkeypatch):
    inst, _ = _inst(monkeypatch, rc=1, out="")
    assert doctor._legacy_parser_lines(inst) == []


def test_the_probe_covers_each_extension_doctor_warns_about():
    with open(doctor.LEGACY_PARSER_PROBE, encoding="utf-8") as f:
        probe = f.read()
    needs = doctor._needs_legacy_parser()
    assert "SemanticMediaWiki" in needs
    assert "SemanticDrilldown" not in needs
    assert "TitleIcon" not in needs
    assert "Lingo" not in needs
    assert "PageForms" not in needs
    assert "FlexDiagrams" not in needs
    assert "NumerAlpha" not in needs
    for name in needs:
        assert "'%s' =>" % name in probe


STUBS = """<?php
namespace MediaWiki {
    class MediaWikiServices {
        public static function getInstance() { return new self; }
        public function getMainConfig() { return $this; }
        public function get( $name ) { return true; }
    }
}
namespace MediaWiki\\Registration {
    class ExtensionRegistry {
        public static $loaded = [];
        public static function getInstance() { return new self; }
        public function isLoaded( $name ) { return in_array( $name, self::$loaded, true ); }
    }
}
namespace {
MediaWiki\\Registration\\ExtensionRegistry::$loaded = %s;
%s
}
"""


@pytest.mark.skipif(shutil.which("php") is None, reason="needs php")
def test_the_probe_reports_extensions_by_directory_name(tmp_path):
    with open(doctor.LEGACY_PARSER_PROBE, encoding="utf-8") as f:
        probe = f.read()
    script = tmp_path / "probe.php"
    script.write_text(STUBS % ("[ 'Approved Revs', 'Flex Diagrams', 'PageImages', 'Cite' ]", probe))
    out = subprocess.run(["php", str(script)], capture_output=True, text=True,
                         check=True).stdout
    found = doctor._parse_parser_probe("@@wiki main\n" + out)
    assert found == {"main": (True, ["ApprovedRevs", "PageImages"])}
    assert len(doctor._legacy_parser_warnings(found)) == 2


def test_a_paused_instance_is_not_probed():
    source = inspect.getsource(doctor.cmd_doctor)
    backlog = source.index("_job_backlog_lines(inst)")
    call = source.index("_legacy_parser_lines(inst)")
    guard = source.rfind("if not paused:", 0, backlog)
    assert guard < backlog < call
    between = source[backlog:call]
    assert "\n        if " not in between and "\n    if " not in between
