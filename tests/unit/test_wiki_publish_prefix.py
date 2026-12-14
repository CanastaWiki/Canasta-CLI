"""wiki_publish.py --prefix and --banner on the generated pages."""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..",
                                "scripts"))
import wiki_publish as wp  # noqa: E402


def _generate(monkeypatch, tmp_path, *extra):
    monkeypatch.setattr(wp, "PAGE_PREFIX", wp.DEFAULT_PAGE_PREFIX)
    monkeypatch.setattr(sys, "argv", [
        "wiki_publish.py", "--dry-run", "--out", str(tmp_path), *extra,
    ])
    wp.main()
    return {p.name: p.read_text() for p in tmp_path.iterdir()}


class TestPrefixedPages:
    def test_titles_and_links_use_the_prefix(self, monkeypatch, tmp_path):
        pages = _generate(monkeypatch, tmp_path, "--prefix", "CLI:4.x/")
        assert "CLI_4.x_canasta.wiki" in pages
        assert "CLI_4.x_canasta create.wiki" in pages
        assert all(name.startswith("CLI_4.x_") for name in pages)
        for name, text in pages.items():
            assert "[[CLI:canasta" not in text, name
        assert "[[CLI:4.x/canasta|canasta]]" in pages[
            "CLI_4.x_canasta create.wiki"]

    def test_no_menu_page(self, monkeypatch, tmp_path):
        pages = _generate(monkeypatch, tmp_path, "--prefix", "CLI:4.x/")
        assert "MediaWiki_Menu-cli-reference.wiki" not in pages

    def test_default_run_keeps_menu_and_top_level_titles(
            self, monkeypatch, tmp_path):
        pages = _generate(monkeypatch, tmp_path)
        assert "MediaWiki_Menu-cli-reference.wiki" in pages
        assert "CLI_canasta create.wiki" in pages


class TestBanner:
    def test_every_page_starts_with_the_banner(self, monkeypatch, tmp_path):
        pages = _generate(monkeypatch, tmp_path, "--prefix", "CLI:4.x/",
                          "--banner", "{{4.x only}}")
        for name, text in pages.items():
            assert text.startswith("{{4.x only}}\n"), name

    def test_menu_page_gets_no_banner(self, monkeypatch, tmp_path):
        pages = _generate(monkeypatch, tmp_path, "--banner", "{{Note|x}}")
        menu = pages["MediaWiki_Menu-cli-reference.wiki"]
        assert not menu.startswith("{{Note|x}}")
        assert pages["CLI_canasta create.wiki"].startswith("{{Note|x}}\n")
