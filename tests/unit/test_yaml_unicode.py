"""YAML rewrites keep user text readable in its original script."""

import pytest
import yaml

import canasta_wikis_yaml
import canasta_settings_yaml
import canasta_sidecars_yaml


@pytest.mark.parametrize("name", ["مثال", "百科全書"])
def test_wikis_roundtrip_unicode(tmp_path, name):
    wikis = [{"id": "main", "url": "example.com", "name": name}]
    canasta_wikis_yaml.write_wikis(str(tmp_path), wikis)
    path = tmp_path / "config" / "wikis.yaml"
    assert name in path.read_text(encoding="utf-8")
    assert canasta_wikis_yaml.read_wikis(str(tmp_path)) == wikis


def test_settings_roundtrip_unicode(tmp_path):
    path = tmp_path / "settings.yaml"
    config = {"extensions": [{"name": "Example", "config": {"label": "مثال 中文"}}], "skins": []}
    canasta_settings_yaml.write_config(str(path), config)
    assert "مثال 中文" in path.read_text(encoding="utf-8")
    assert canasta_settings_yaml.read_config(str(path)) == config


def test_sidecars_roundtrip_unicode(tmp_path):
    sidecars = [{"name": "example", "image": "example:1", "env": {"LABEL": "مثال 中文"}}]
    canasta_sidecars_yaml.write_sidecars(str(tmp_path), sidecars)
    path = tmp_path / "config" / "sidecars.yaml"
    assert "مثال 中文" in path.read_text(encoding="utf-8")
    assert yaml.safe_load(path.read_text(encoding="utf-8")) == {"sidecars": sidecars}


@pytest.mark.parametrize("name", ["مثال", "百科全書"])
def test_config_set_domain_preserves_wiki_name(tmp_path, monkeypatch, name):
    import _config_play

    original = _config_play._instance

    def instance(path, gitops):
        inst = original(path, gitops)
        (inst / ".env").write_text(
            "MW_SITE_FQDN=example.com\nMW_SITE_SERVER=https://example.com\n",
            encoding="utf-8")
        (inst / "config" / "wikis.yaml").write_text(
            yaml.safe_dump({"wikis": [{"id": "main", "url": "example.com", "name": name}]},
                           allow_unicode=True), encoding="utf-8")
        return inst

    monkeypatch.setattr(_config_play, "_instance", instance)
    _, _, inst = _config_play._set(tmp_path, "MW_SITE_FQDN=example.org",
                                  k8s=False, gitops=False, running=False)
    content = (inst / "config" / "wikis.yaml").read_text(encoding="utf-8")
    assert name in content
    assert yaml.safe_load(content)["wikis"] == [
        {"id": "main", "url": "example.org", "name": name}]


def test_sidecar_migration_preserves_unicode(tmp_path):
    import canasta_sidecar_migrate
    from mock_ansible import run_module_with_params

    override = tmp_path / "docker-compose.override.yml"
    override.write_text(yaml.safe_dump({"services": {
        "helper": {"image": "example:1", "environment": {"LABEL": "مثال 中文"}},
        "web": {"environment": {"LABEL": "مثال 中文"}},
    }}, allow_unicode=True), encoding="utf-8")
    result, failed, msg = run_module_with_params(canasta_sidecar_migrate, {
        "instance_path": str(tmp_path), "orchestrator": "compose", "dry_run": False})
    assert not failed, msg
    assert result["migrated"] == ["helper"]
    assert "مثال 中文" in (tmp_path / "config" / "sidecars.yaml").read_text(encoding="utf-8")
    assert "مثال 中文" in override.read_text(encoding="utf-8")


@pytest.mark.parametrize("orchestrator,filename", [
    ("compose", "docker-compose.sidecars.yml"), ("k8s", "values-sidecars.yaml")])
def test_sidecar_render_preserves_unicode(tmp_path, orchestrator, filename):
    import canasta_render_sidecars
    from _classifier import secret_key_regex
    from mock_ansible import run_module_with_params

    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "sidecars.yaml").write_text(yaml.safe_dump({"sidecars": [
        {"name": "helper", "image": "example:1", "env": {"LABEL": "مثال 中文"}},
    ]}, allow_unicode=True), encoding="utf-8")
    result, failed, msg = run_module_with_params(canasta_render_sidecars, {
        "instance_path": str(tmp_path), "orchestrator": orchestrator,
        "secret_key_regex": secret_key_regex()})
    assert not failed, msg
    content = (tmp_path / filename).read_text(encoding="utf-8")
    assert "مثال 中文" in content
    result, failed, msg = run_module_with_params(canasta_render_sidecars, {
        "instance_path": str(tmp_path), "orchestrator": orchestrator,
        "secret_key_regex": secret_key_regex()})
    assert not failed, msg
    assert not result["changed"]
