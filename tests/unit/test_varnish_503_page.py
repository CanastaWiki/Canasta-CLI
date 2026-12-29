"""Varnish-generated 503s serve the operator-editable maintenance page."""

import os

import jinja2
import yaml

REPO_ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
VCL = os.path.join(REPO_ROOT, "instance_template", "config", "default.vcl")
PAGE = os.path.join(
    REPO_ROOT, "instance_template", "config", "maintenance", "50x.html")
HOLD_PAGE = os.path.join(
    REPO_ROOT, "instance_template", "config", "maintenance", "hold.html.example")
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


def test_a_stopped_web_container_is_given_up_on_quickly():
    with open(VCL) as f:
        vcl = f.read()
    backend = vcl[vcl.index("backend default {"):]
    backend = backend[:backend.index("}")]
    assert ".connect_timeout = 5s;" in backend
    assert ".first_byte_timeout = 120s;" in backend


def test_vcl_imports_std():
    with open(VCL) as f:
        vcl = f.read()
    assert "\nimport std;\n" in vcl


def test_hold_page_serves_every_request_after_purge():
    recv = _vcl_sub("vcl_recv")
    assert 'std.file_exists("/etc/varnish/maintenance/hold.html")' in recv
    assert 'return (synth(503, "Maintenance in progress"));' in recv
    assert recv.index("req.method == \"PURGE\"") < recv.index(
        "hold.html")
    synth = _vcl_sub("vcl_synth")
    hold = (
        'if (resp.status == 503 && '
        'std.file_exists("/etc/varnish/maintenance/hold.html")) {'
    )
    assert hold in synth
    assert 'set resp.http.X-Canasta-Maintenance = "hold";' in synth
    assert 'std.fileread("/etc/varnish/maintenance/hold.html")' in synth
    assert synth.index(hold) < synth.index('std.file_exists("%s")' % PAGE_PATH)


def test_ships_a_generic_hold_page_example():
    with open(HOLD_PAGE) as f:
        page = f.read()
    assert "This wiki's maintenance is in progress" in page
    assert "staging" not in page.lower()
    assert 'http-equiv="refresh"' in page
    assert 'data:image/x-icon;base64,' in page


def test_backend_errors_serve_the_maintenance_page():
    sub = _vcl_sub("vcl_backend_error")
    assert "if (%s)" % EXISTS in sub
    assert "set beresp.status = 503;" in sub
    assert 'set beresp.http.Content-Type = "text/html; charset=utf-8";' in sub
    assert 'set beresp.http.Retry-After = "120";' in sub
    assert 'set beresp.http.Cache-Control = "no-store";' in sub
    assert 'set beresp.http.X-Canasta-Error = "The web container did not answer";' in sub
    assert "set beresp.ttl = 0s;" in sub
    assert "set beresp.body = %s;" % FREAD in sub
    assert "return (deliver);" in sub


def test_synthetic_503s_serve_the_maintenance_page():
    sub = _vcl_sub("vcl_synth")
    assert "if (resp.status == 503 && %s)" % EXISTS in sub
    assert 'set resp.http.Content-Type = "text/html; charset=utf-8";' in sub
    assert 'set resp.http.Retry-After = "120";' in sub
    assert 'set resp.http.Cache-Control = "no-store";' in sub
    assert 'set resp.http.X-Canasta-Error = "The web container did not answer";' in sub
    assert "set resp.body = %s;" % FREAD in sub
    assert "return (deliver);" in sub


def test_caddy_leaves_favicon_to_the_wiki():
    with open(CADDYFILE_J2) as f:
        source = f.read()
    env = jinja2.Environment(undefined=jinja2.ChainableUndefined)
    rendered = env.from_string(source).render(
        _site_address="wiki.example.com",
        _backend="varnish:80",
        _observable=False,
        _media_hosts=[],
    )
    assert "handle /favicon.ico" not in rendered
    assert "/etc/caddy/maintenance" not in rendered


def test_varnish_mounts_the_maintenance_directory():
    with open(COMPOSE) as f:
        compose = yaml.safe_load(f)
    volumes = compose["services"]["varnish"]["volumes"]
    assert "./config/maintenance:/etc/varnish/maintenance:ro" in volumes


def test_caddy_does_not_mount_the_maintenance_directory():
    with open(COMPOSE) as f:
        compose = yaml.safe_load(f)
    volumes = compose["services"]["caddy"]["volumes"]
    assert "./config/maintenance:/etc/caddy/maintenance:ro" not in volumes


def test_comments_explain_that_pages_need_a_vcl_reload():
    with open(VCL) as f:
        vcl = f.read()
    assert "std.fileread" in vcl and "reload Varnish" in vcl
    assert "canasta config refresh-template" in vcl
    for path in (PAGE, HOLD_PAGE):
        with open(path) as f:
            assert "Varnish caches this file until the VCL is reloaded" in f.read()


def test_ships_a_default_maintenance_page_with_embedded_favicon():
    with open(PAGE) as f:
        page = f.read()
    assert "Service temporarily unavailable" in page
    assert "noindex" in page
    assert 'data:image/x-icon;base64,' in page
    assert not os.path.exists(os.path.join(
        REPO_ROOT, "instance_template", "config", "maintenance", "favicon.ico"))


def test_existing_instances_get_the_default_files_without_clobbering():
    with open(INIT_CONFIG) as f:
        tasks = yaml.safe_load(f)
    copies = [
        t.get("ansible.builtin.copy")
        for t in tasks
        if isinstance(t, dict) and "ansible.builtin.copy" in t
    ]
    for name in ("50x.html", "hold.html.example"):
        copy = next(
            c for c in copies
            if c.get("dest")
            == "{{ instance_path }}/config/maintenance/%s" % name
        )
        assert copy["src"] == (
            "{{ canasta_root }}/instance_template/config/maintenance/%s" % name
        )
        assert copy.get("force") is False
