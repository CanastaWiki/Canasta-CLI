"""Varnish-generated 503s serve the operator-editable maintenance page."""

import os

import yaml

REPO_ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
VCL = os.path.join(REPO_ROOT, "instance_template", "config", "default.vcl")
PAGE = os.path.join(
    REPO_ROOT, "instance_template", "config", "maintenance", "50x.html")
COMPOSE = os.path.join(
    REPO_ROOT, "roles", "compose", "files", "compose", "docker-compose.yml")
INIT_CONFIG = os.path.join(
    REPO_ROOT, "roles", "compose", "tasks", "init_config.yml")
PAGE_PATH = "/etc/varnish/maintenance/50x.html"
FREAD = 'std.fileread("%s")' % PAGE_PATH
EXISTS = 'std.file_exists("%s")' % PAGE_PATH


def _vcl_sub(name):
    with open(VCL) as f:
        vcl = f.read()
    start = vcl.index("sub %s {" % name)
    end = vcl.index("\n}\n", start) + 3
    return vcl[start:end]


def test_vcl_imports_std():
    with open(VCL) as f:
        vcl = f.read()
    assert "\nimport std;\n" in vcl


def test_backend_errors_serve_the_maintenance_page():
    sub = _vcl_sub("vcl_backend_error")
    assert "if (%s)" % EXISTS in sub
    assert "set beresp.status = 503;" in sub
    assert 'set beresp.http.Content-Type = "text/html; charset=utf-8";' in sub
    assert 'set beresp.http.Retry-After = "120";' in sub
    assert 'set beresp.http.Cache-Control = "no-store";' in sub
    assert "set beresp.ttl = 0s;" in sub
    assert "set beresp.body = %s;" % FREAD in sub
    assert "return (deliver);" in sub


def test_synthetic_503s_serve_the_maintenance_page():
    sub = _vcl_sub("vcl_synth")
    assert "if (resp.status == 503 && %s)" % EXISTS in sub
    assert 'set resp.http.Content-Type = "text/html; charset=utf-8";' in sub
    assert 'set resp.http.Retry-After = "120";' in sub
    assert 'set resp.http.Cache-Control = "no-store";' in sub
    assert "set resp.body = %s;" % FREAD in sub
    assert "return (deliver);" in sub


def test_varnish_mounts_the_maintenance_directory():
    with open(COMPOSE) as f:
        compose = yaml.safe_load(f)
    volumes = compose["services"]["varnish"]["volumes"]
    assert "./config/maintenance:/etc/varnish/maintenance:ro" in volumes


def test_ships_a_default_maintenance_page():
    with open(PAGE) as f:
        page = f.read()
    assert "Service temporarily unavailable" in page
    assert "noindex" in page


def test_existing_instances_get_the_default_page_without_clobbering():
    with open(INIT_CONFIG) as f:
        tasks = yaml.safe_load(f)
    copies = [
        t.get("ansible.builtin.copy")
        for t in tasks
        if isinstance(t, dict) and "ansible.builtin.copy" in t
    ]
    page_copy = next(
        c for c in copies
        if c.get("dest") == "{{ instance_path }}/config/maintenance/50x.html"
    )
    assert page_copy["src"] == (
        "{{ canasta_root }}/instance_template/config/maintenance/50x.html"
    )
    assert page_copy.get("force") is False
