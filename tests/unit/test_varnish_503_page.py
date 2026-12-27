"""Varnish-generated 5xx responses serve the operator-editable maintenance page."""

import os

import jinja2
import yaml

REPO_ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
VCL = os.path.join(REPO_ROOT, "instance_template", "config", "default.vcl")
PAGE = os.path.join(
    REPO_ROOT, "instance_template", "config", "maintenance", "50x.html")
FAVICON = os.path.join(
    REPO_ROOT, "instance_template", "config", "maintenance", "favicon.ico")
COMPOSE = os.path.join(
    REPO_ROOT, "roles", "compose", "files", "compose", "docker-compose.yml")
CADDYFILE_J2 = os.path.join(
    REPO_ROOT, "roles", "compose", "templates", "Caddyfile.j2")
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


def test_debug_requests_are_identified_and_preserved():
    recv = _vcl_sub("vcl_recv")
    assert 'req.url ~ "[?&]debug=1(&|$)"' in recv
    assert 'req.http.X-Canasta-Debug == "1"' in recv
    assert 'req.http.Cookie ~ "(^|;\\s*)canasta_debug=1(;|$)"' in recv
    assert 'set req.http.X-Canasta-Debug = "1";' in recv


def test_backend_5xx_serve_the_maintenance_page():
    sub = _vcl_sub("vcl_backend_response")
    assert "if (beresp.status >= 500 && beresp.status <= 599)" in sub
    assert 'bereq.http.X-Canasta-Debug != "1"' in sub
    assert 'beresp.http.X-MediaWiki-Debug != "1"' in sub
    assert "std.file_exists(\"/etc/varnish/maintenance/50x.html\")" in sub
    assert "return (error);" in sub
    # In debug mode the backend response is passed through.
    assert "set beresp.uncacheable = true;" in sub
    assert "return (deliver);" in sub


def test_backend_errors_serve_the_maintenance_page():
    sub = _vcl_sub("vcl_backend_error")
    assert 'bereq.http.X-Canasta-Debug != "1"' in sub
    assert EXISTS in sub
    assert "set beresp.status = 503;" in sub
    assert 'set beresp.http.Content-Type = "text/html; charset=utf-8";' in sub
    assert 'set beresp.http.Retry-After = "120";' in sub
    assert 'set beresp.http.Cache-Control = "no-store";' in sub
    assert "set beresp.ttl = 0s;" in sub
    assert "set beresp.body = %s;" % FREAD in sub
    assert "return (deliver);" in sub


def test_synthetic_503s_serve_the_maintenance_page():
    sub = _vcl_sub("vcl_synth")
    assert "resp.status == 503" in sub
    assert 'req.http.X-Canasta-Debug != "1"' in sub
    assert EXISTS in sub
    assert 'set resp.http.Content-Type = "text/html; charset=utf-8";' in sub
    assert 'set resp.http.Retry-After = "120";' in sub
    assert 'set resp.http.Cache-Control = "no-store";' in sub
    assert "set resp.body = %s;" % FREAD in sub
    assert "return (deliver);" in sub


def test_caddy_serves_the_maintenance_favicon():
    with open(CADDYFILE_J2) as f:
        source = f.read()
    env = jinja2.Environment(undefined=jinja2.ChainableUndefined)
    rendered = env.from_string(source).render(
        _site_address="wiki.example.com",
        _backend="varnish:80",
        _observable=False,
        _media_hosts=[],
    )
    favicon = (
        "    handle /favicon.ico {\n"
        "        root * /etc/caddy/maintenance\n"
        "        file_server\n"
        "    }\n"
    )
    assert favicon in rendered
    assert rendered.index("handle /favicon.ico") < rendered.index(
        "reverse_proxy varnish:80"
    )


def test_varnish_mounts_the_maintenance_directory():
    with open(COMPOSE) as f:
        compose = yaml.safe_load(f)
    volumes = compose["services"]["varnish"]["volumes"]
    assert "./config/maintenance:/etc/varnish/maintenance:ro" in volumes


def test_caddy_mounts_the_maintenance_directory():
    with open(COMPOSE) as f:
        compose = yaml.safe_load(f)
    volumes = compose["services"]["caddy"]["volumes"]
    assert "./config/maintenance:/etc/caddy/maintenance:ro" in volumes


def test_ships_a_default_maintenance_page():
    with open(PAGE) as f:
        page = f.read()
    assert "Service temporarily unavailable" in page
    assert "noindex" in page


def test_ships_a_default_maintenance_favicon():
    with open(FAVICON, "rb") as f:
        favicon = f.read()
    assert favicon[:4] == b"\x00\x00\x01\x00"
    assert len(favicon) > 22


def test_existing_instances_get_the_default_files_without_clobbering():
    with open(INIT_CONFIG) as f:
        tasks = yaml.safe_load(f)
    copies = [
        t.get("ansible.builtin.copy")
        for t in tasks
        if isinstance(t, dict) and "ansible.builtin.copy" in t
    ]
    for name in ("50x.html", "favicon.ico"):
        copy = next(
            c for c in copies
            if c.get("dest")
            == "{{ instance_path }}/config/maintenance/%s" % name
        )
        assert copy["src"] == (
            "{{ canasta_root }}/instance_template/config/maintenance/%s" % name
        )
        assert copy.get("force") is False
