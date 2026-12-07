"""`canasta add` and `canasta remove` apply the change to the running
instance instead of restarting it, so the farm's other wikis keep serving;
clear Varnish only for the wiki's host; and stage the wiki in a gitops
instance's repo."""

from _add_remove_play import _add, _remove


def test_add_applies_the_wiki_without_a_restart(tmp_path):
    out, lines, _ = _add(tmp_path)
    assert "RESTART" not in lines
    assert lines.index("UPDATE_CONFIG") < lines.index("APPLY")
    assert "BAN example.com" in lines
    assert "STAGE" in lines
    assert "Wiki 'docs' added to instance 'inst'." in out
    assert "gitops push -i" not in out


def test_add_bans_the_host_with_its_port(tmp_path):
    _, lines, _ = _add(tmp_path, _add_domain="example.com:8443")
    assert "BAN example.com:8443" in lines


def test_remove_applies_the_removal_without_a_restart(tmp_path):
    out, lines, _ = _remove(tmp_path, _remove_wikis={"wikis": [
        {"id": "main", "url": "example.com"},
        {"id": "docs", "url": "docs.example.com:8443/wiki"}]})
    assert "RESTART" not in lines
    assert lines.index("UPDATE_CONFIG") < lines.index("APPLY")
    assert "BAN docs.example.com:8443" in lines
    assert "UNSTAGE" in lines
    assert "Wiki 'docs' removed from instance 'inst'." in out
    assert "staged in its gitops repo" not in out
