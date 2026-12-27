"""The HAProxy edge renderer: instance settings in, edge files out."""

import os
import re

import pytest

import canasta_edge_render as edge

REPO_ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "edge")
VCL = os.path.join(REPO_ROOT, "instance_template", "config", "default.vcl")


def _inst(instance_id="wiki1", urls=("example.com",), env=None, media=(), snippet="",
          page=""):
    wikis = [{"id": "w%d" % n, "url": u} for n, u in enumerate(urls)]
    return edge.instance_from_config(
        instance_id, env or {}, wikis,
        [{"hostname": h, "bucket": "b", "endpoint": "e"} for h in media], snippet,
        maintenance_page=page)


def _two():
    return [
        _inst("main", ("example.com", "example.com/docs", "www.example.com"),
              media=("images.example.com",)),
        _inst("other", ("other.example.org",),
              {"TLS_MODE": "custom", "PM_MAX_CHILDREN": "10",
               "CANASTA_ENABLE_VARNISH": "false"},
              snippet="# tighter\nhttp-request deny if { path_beg /private }\n"),
    ]


# --- instance_from_config -------------------------------------------------- #

def test_hostnames_come_from_wiki_urls_once_each():
    inst = _inst(urls=("Example.com", "example.com/docs", "docs.example.com/x"))
    assert inst["hostnames"] == ["example.com", "docs.example.com"]


def test_defaults_when_env_is_silent():
    inst = _inst()
    assert inst["tls_mode"] == "acme"
    assert inst["pm_max_children"] == 25
    assert inst["varnish"] is True
    assert inst["staging_certs"] is False
    assert (inst["tls_cert"], inst["tls_key"]) == ("origin.crt", "origin.key")


@pytest.mark.parametrize("url,fragment", [
    ("*.example.com", "is a wildcard"),
    ("exa_mple.com", "is not a valid hostname"),
])
def test_unroutable_wiki_hosts_are_refused(url, fragment):
    with pytest.raises(edge.EdgeError, match=re.escape(fragment)):
        _inst(urls=(url,))


def test_media_host_that_is_also_a_wiki_host_is_refused():
    with pytest.raises(edge.EdgeError, match="more than once"):
        _inst(media=("example.com",))


def test_unknown_tls_mode_is_refused():
    with pytest.raises(edge.EdgeError, match="TLS_MODE is 'acmee'"):
        _inst(env={"TLS_MODE": "acmee"})


@pytest.mark.parametrize("value", ["0", "-3", "many"])
def test_bad_pm_max_children_is_refused(value):
    with pytest.raises(edge.EdgeError, match="PM_MAX_CHILDREN"):
        _inst(env={"PM_MAX_CHILDREN": value})


def test_instance_without_wikis_is_refused():
    with pytest.raises(edge.EdgeError, match="has no wikis"):
        edge.instance_from_config("wiki1", {}, [])


@pytest.mark.parametrize("line", [
    "backend evil", "frontend x", "  Global", "listen stats", "defaults",
])
def test_snippet_cannot_open_a_section(line):
    with pytest.raises(edge.EdgeError, match="opens a new section"):
        _inst(snippet="http-request deny\n%s\n" % line)


def test_snippet_comments_and_blanks_are_dropped():
    inst = _inst(snippet="\n# note\n  timeout server 30s  \n")
    assert inst["snippet"] == ["timeout server 30s"]


# --- limits ---------------------------------------------------------------- #

def test_limits_follow_pm_max_children():
    assert edge.backend_limits(_inst()) == (15, 200)
    assert edge.backend_limits(_inst(env={"PM_MAX_CHILDREN": "10"})) == (6, 80)


def test_without_varnish_the_default_cap_is_lower():
    inst = _inst(env={"PM_MAX_CHILDREN": "10", "CANASTA_ENABLE_VARNISH": "false"})
    assert edge.backend_limits(inst) == (6, 20)


def test_a_single_worker_still_gets_a_dynamic_slot():
    assert edge.backend_limits(_inst(env={"PM_MAX_CHILDREN": "1"}))[0] == 1


# --- render ---------------------------------------------------------------- #

def test_render_matches_golden_files():
    files = edge.render(_two(), acme_thumbprint="THUMB")["files"]
    for name, content in files.items():
        with open(os.path.join(FIXTURES, name)) as f:
            assert content == f.read(), name


def test_render_is_independent_of_instance_order():
    assert edge.render(_two()) == edge.render(list(reversed(_two())))


def test_no_challenge_rule_without_a_thumbprint():
    assert "acme-challenge" not in edge.render(_two())["files"]["haproxy.cfg"]


def test_challenge_is_answered_on_both_frontends():
    cfg = edge.render(_two(), acme_thumbprint="THUMB")["files"]["haproxy.cfg"]
    sections = re.split(r"\n(?=\S)", cfg)
    for name in ("frontend http", "frontend https"):
        section = next(s for s in sections if s.startswith(name))
        assert "acme-challenge" in section and "THUMB" in section, name


def _frontends(cfg):
    return [s for s in re.split(r"\n(?=\S)", cfg) if s.startswith("frontend ")]


def _first_rule(section):
    return next(l for l in section.splitlines() if l.strip().startswith("http-request"))


def test_purge_is_refused_first_on_every_frontend():
    plain = _inst("plain", ("plain.example.net",), {"TLS_MODE": "off", "HTTP_PORT": "8080"})
    cfg = edge.render(_two() + [plain], acme_thumbprint="THUMB")["files"]["haproxy.cfg"]
    frontends = _frontends(cfg)
    assert {s.splitlines()[0] for s in frontends} >= {
        "frontend http", "frontend https", "frontend http_8080"}
    for section in frontends:
        assert _first_rule(section) == edge.PURGE_RULE, section.splitlines()[0]


def test_purge_is_refused_on_a_redirect_only_frontend():
    cfg = edge.render([_inst()])["files"]["haproxy.cfg"]
    section = next(s for s in _frontends(cfg) if s.startswith("frontend http\n"))
    assert "redirect scheme https" in section
    assert _first_rule(section) == edge.PURGE_RULE


def test_a_hostname_served_by_two_instances_is_refused():
    with pytest.raises(edge.EdgeError, match="'a' and 'b' both serve example.com"):
        edge.render([_inst("a"), _inst("b")])


def test_a_duplicate_instance_id_is_refused():
    with pytest.raises(edge.EdgeError, match="appears twice"):
        edge.render([_inst("a"), _inst("a", ("other.example.org",))])


def test_certificates_per_hostname_and_per_custom_instance():
    certs = edge.render(_two())["certificates"]
    assert [c["file"] for c in certs] == [
        "example.com.pem", "www.example.com.pem", "images.example.com.pem",
        "custom-other.pem",
    ]
    assert certs[-1]["hostnames"] == ["other.example.org"]
    assert certs[-1]["cert"] == "origin.crt"


def test_global_maxconn_has_a_floor():
    cfg = edge.render([_inst()])["files"]["haproxy.cfg"]
    assert "    maxconn %d\n" % edge.GLOBAL_MAXCONN_FLOOR in cfg


# --- Varnish parity -------------------------------------------------------- #

# Paths Varnish passes that Apache serves without PHP.
STATIC_PASSES = {r"\.xml(\.gz)?$", "/w/images/"}


def test_every_url_varnish_passes_is_dynamic_at_the_edge_or_static():
    """A URL Varnish never caches costs a PHP worker on every request, so the
    edge must put it in the dynamic class. When default.vcl gains a pass
    rule, the edge needs a matching acl (or the path is static)."""
    with open(VCL) as f:
        vcl = f.read()
    recv = vcl.split("sub vcl_recv", 1)[1].split("\nsub ", 1)[0]
    patterns = re.findall(
        r'if \(req\.url ~ "([^"]+)"\) \{\s*return ?\(pass\);', recv)
    assert patterns, "no pass rules found; has default.vcl changed shape?"
    cfg = edge.render([_inst()])["files"]["haproxy.cfg"]
    for pattern in patterns:
        if pattern in STATIC_PASSES:
            continue
        needle = {
            "/w/api.php": "path_sub /api.php",
            "/w/rest.php/": "path_sub /rest.php/",
        }.get(pattern)
        if needle is None and "Special:" in pattern:
            needle = "url_sub -i Special:"
        assert needle and needle in cfg, "no edge rule for %s" % pattern
    assert "req.http.Cookie ~" in recv and "([sS]ession|Token)=" in cfg
    assert "req.http.Authorization" in recv and "req.hdr(authorization)" in cfg
    assert 'req.method != "GET"' in recv and "!METH_GET" in cfg


def test_a_backend_with_no_running_server_answers_503_at_once():
    cfg = edge.render([_inst()])["files"]["haproxy.cfg"]
    for kind in ("dynamic", "default"):
        section = cfg.split("backend be_wiki1_%s\n" % kind, 1)[1].split("\n\n", 1)[0]
        lines = section.splitlines()
        nbsrv = next(i for i, l in enumerate(lines) if "if { nbsrv eq 0 }" in l)
        server = next(i for i, l in enumerate(lines) if l.strip().startswith("server "))
        assert lines[nbsrv].startswith("    http-request return status 503"), kind
        assert nbsrv < server


def test_a_stopped_instance_serves_its_maintenance_page():
    page = "<!doctype html>\n<title>Maintenance</title>\n"
    inst = _inst(media=("images.example.com",), page=page)
    rendered = edge.render([inst])
    files = rendered["files"]
    assert files["maintenance-wiki1.html"] == page
    cfg = files["haproxy.cfg"]
    rule = ('    http-request return status 503 content-type '
            '"text/html; charset=utf-8" file '
            '/usr/local/etc/haproxy/maintenance-wiki1.html '
            'hdr "Retry-After" "120" hdr "Cache-Control" "no-store" '
            'hdr "X-Canasta-Error" "This site is not running" '
            'if { nbsrv eq 0 }')
    for kind in ("dynamic", "default", "media"):
        section = cfg.split("backend be_wiki1_%s\n" % kind, 1)[1].split("\n\n", 1)[0]
        lines = section.splitlines()
        nbsrv = next(i for i, l in enumerate(lines) if "if { nbsrv eq 0 }" in l)
        server = next(i for i, l in enumerate(lines) if l.strip().startswith("server "))
        assert lines[nbsrv] == rule, kind
        assert nbsrv < server


def test_each_instance_gets_its_own_maintenance_page():
    main = _inst("main", page="<html>main</html>\n")
    other = _inst("other", ("other.example.org",), page="<html>other</html>\n")
    files = edge.render([main, other])["files"]
    assert files["maintenance-main.html"] == "<html>main</html>\n"
    assert files["maintenance-other.html"] == "<html>other</html>\n"
    assert "maintenance-other.html" in files["haproxy.cfg"]
    assert "maintenance-main.html" not in edge.render([_inst()])["files"]


def test_acme_dns_needs_a_supported_provider():
    with pytest.raises(edge.EdgeError, match="ACME_DNS_PROVIDER is 'route53'"):
        _inst(env={"TLS_MODE": "acme-dns", "ACME_DNS_PROVIDER": "route53",
                   "CLOUDFLARE_API_TOKEN": "t"})


def test_acme_dns_certificates_are_per_hostname_and_carry_no_token():
    inst = _inst(urls=("example.com", "www.example.com"),
                 env={"TLS_MODE": "acme-dns", "CLOUDFLARE_API_TOKEN": "t0k"})
    rendered = edge.render([inst])
    assert [c["file"] for c in rendered["certificates"]] == [
        "example.com.pem", "www.example.com.pem"]
    assert not any("t0k" in content for content in rendered["files"].values())


def test_the_dns_credentials_are_per_host_under_gitops():
    import yaml
    with open(os.path.join(REPO_ROOT, "vars", "secret_classification.yml")) as f:
        cls = yaml.safe_load(f)
    for key in ("ACME_DNS_PROVIDER", "CLOUDFLARE_ZONE_ID"):
        assert key in cls["canasta_host_specific_nonsecret"]
    assert re.search(cls["canasta_secret_key_pattern"], "CLOUDFLARE_API_TOKEN")


# --- mitigation ----------------------------------------------------------------- #

def test_rate_limits_follow_the_instance_settings():
    inst = _inst(env={"CANASTA_EDGE_RATE_DYNAMIC": "10", "CANASTA_EDGE_RATE_DEFAULT": "0"})
    cfg = edge.render([inst])["files"]["haproxy.cfg"]
    dynamic = cfg.split("backend be_wiki1_dynamic\n", 1)[1].split("\n\n", 1)[0]
    default = cfg.split("backend be_wiki1_default\n", 1)[1].split("\n\n", 1)[0]
    assert "sc_gpc_rate(0,0) gt 10" in dynamic
    assert "sc_gpc_rate(0,0)" not in default
    assert "sc_gpc_rate(1,0) gt %d" % edge.DEFAULT_ERROR_RATE in default


def test_the_error_limit_leaves_static_files_and_resourceloader_alone():
    cfg = edge.render([_inst()])["files"]["haproxy.cfg"]
    for kind in ("dynamic", "default"):
        backend = cfg.split("backend be_wiki1_%s\n" % kind, 1)[1].split("\n\n", 1)[0]
        deny = next(l for l in backend.splitlines() if "sc_gpc_rate(1,0)" in l)
        count = next(l for l in backend.splitlines() if "sc-inc-gpc(1,0)" in l)
        assert "!{ var(txn.static) -m bool }" in deny
        assert "!{ var(txn.static) -m bool }" in count


def test_maxconn_can_be_overridden():
    inst = _inst(env={"CANASTA_EDGE_DYNAMIC_MAXCONN": "4", "CANASTA_EDGE_DEFAULT_MAXCONN": "40"})
    assert edge.backend_limits(inst) == (4, 40)


@pytest.mark.parametrize("key,value", [
    ("CANASTA_EDGE_RATE_DYNAMIC", "-1"), ("CANASTA_EDGE_RATE_DEFAULT", "lots"),
    ("CANASTA_EDGE_DYNAMIC_MAXCONN", "0"),
])
def test_bad_limits_are_refused(key, value):
    with pytest.raises(edge.EdgeError, match=key):
        _inst(env={key: value})


def test_a_bad_deny_range_names_its_line():
    with pytest.raises(edge.EdgeError, match="edge-deny-cidrs.list line 3, '10.0.0.300'"):
        edge.instance_from_config("one", {}, [{"id": "w", "url": "example.com"}],
                                  deny_cidrs="# ok\n192.0.2.0/24\n10.0.0.300\n")


def test_a_trusted_cidr_list_trusts_the_last_forwarded_address():
    inst = _inst(env={"TRUSTED_PROXIES": "10.1.0.0/16, 192.0.2.4"})
    rendered = edge.render([inst])
    assert rendered["files"]["trusted-wiki1.lst"] == "10.1.0.0/16\n192.0.2.4/32\n"
    assert "req.hdr_ip(X-Forwarded-For,-1)" in rendered["files"]["haproxy.cfg"]


def test_a_cdn_needs_its_ranges():
    inst = _inst(env={"TRUSTED_PROXIES": "imperva"})
    with pytest.raises(edge.EdgeError, match="No address ranges for imperva"):
        edge.render([inst])
    cfg = edge.render([inst], cdn_ranges={"imperva": ["192.0.2.0/24"]})["files"]
    assert "req.hdr_ip(Incap-Client-IP) if { var(txn.inst) -m str wiki1 }" in cfg["haproxy.cfg"]
    assert cfg["cdn-imperva.lst"] == "192.0.2.0/24\n"


@pytest.mark.parametrize("value,header", [
    ("imperva@203.0.113.10/32, 203.0.113.11", "Incap-Client-IP"),
    ("Cloudflare@203.0.113.10/32,203.0.113.11/32", "CF-Connecting-IP"),
])
def test_a_cdn_behind_listed_proxies_is_trusted_from_those_proxies(value, header):
    inst = _inst(env={"TRUSTED_PROXIES": value})
    assert (inst["trusted_proxies"], inst["trusted_header"]) == ("cidrs", header)
    files = edge.render([inst])["files"]
    assert files["trusted-wiki1.lst"] == "203.0.113.10/32\n203.0.113.11/32\n"
    assert not [f for f in files if f.startswith("cdn-")]
    rules = [line for line in files["haproxy.cfg"].splitlines() if "set-src" in line]
    assert rules == ["    http-request set-src req.hdr_ip(%s) if { var(txn.inst) -m str wiki1 } "
                     "{ src -f /usr/local/etc/haproxy/trusted-wiki1.lst }" % header]


@pytest.mark.parametrize("value", [
    "akamai@203.0.113.10/32", "imperva@", "imperva@ , ", "@203.0.113.10/32",
])
def test_a_bad_cdn_behind_proxies_form_is_refused(value):
    with pytest.raises(edge.EdgeError, match="<cdn>@<CIDRs>"):
        _inst(env={"TRUSTED_PROXIES": value})


def test_a_bad_proxy_address_in_the_cdn_form_names_it():
    with pytest.raises(edge.EdgeError, match="'203.0.113.300'"):
        _inst(env={"TRUSTED_PROXIES": "imperva@203.0.113.300"})


@pytest.mark.parametrize("value,rule,lists", [
    ("cloudflare", "req.hdr_ip(CF-Connecting-IP) if { var(txn.inst) -m str wiki1 } "
     "{ src -f /usr/local/etc/haproxy/cdn-cloudflare.lst }", {"cdn-cloudflare.lst"}),
    ("imperva", "req.hdr_ip(Incap-Client-IP) if { var(txn.inst) -m str wiki1 } "
     "{ src -f /usr/local/etc/haproxy/cdn-imperva.lst }", {"cdn-imperva.lst"}),
    ("203.0.113.0/24", "req.hdr_ip(X-Forwarded-For,-1) if { var(txn.inst) -m str wiki1 } "
     "{ src -f /usr/local/etc/haproxy/trusted-wiki1.lst }", {"trusted-wiki1.lst"}),
])
def test_the_existing_trusted_proxy_forms_render_as_before(value, rule, lists):
    inst = _inst(env={"TRUSTED_PROXIES": value})
    assert inst["trusted_header"] is None
    files = edge.render([inst], cdn_ranges={"cloudflare": ["192.0.2.0/24"],
                                            "imperva": ["192.0.2.0/24"]})["files"]
    rules = [line for line in files["haproxy.cfg"].splitlines() if "set-src" in line]
    assert rules == ["    http-request set-src " + rule]
    assert {f for f in files if f.endswith(".lst")} == lists


def _siteinfo(name, aliases=(), canonical="Special"):
    return {"batchcomplete": "", "query": {
        "namespaces": {"-1": {"id": -1, "case": "first-letter", "canonical": canonical, "*": name},
                       "0": {"id": 0, "case": "first-letter", "content": "", "*": ""},
                       "2": {"id": 2, "case": "first-letter", "canonical": "User", "*": "Benutzer"}},
        "namespacealiases": [{"id": -1, "*": a} for a in aliases]
        + [{"id": 2, "*": "Benutzerin"}]}}


def test_special_names_come_from_the_namespace_and_its_aliases():
    assert edge.special_names(_siteinfo("Spezial", ["Spécial", "Spezial"])) == ["Spezial", "Spécial"]


def test_special_names_read_formatversion_2_too():
    data = {"query": {"namespaces": {"-1": {"id": -1, "name": "Служебная"}},
                      "namespacealiases": [{"id": -1, "alias": "x"}]}}
    assert edge.special_names(data) == ["Служебная"]


def test_the_canonical_special_is_left_to_the_built_in_rule():
    assert edge.special_names(_siteinfo("Special")) == []
    assert edge.special_names(_siteinfo("Spezial", ["special", "SPECIAL"])) == ["Spezial"]


def test_spaces_become_underscores():
    assert edge.special_names(_siteinfo(" Página especial ")) == ["Página_especial"]


@pytest.mark.parametrize("name", [
    "Spe:zial", "Spezial\nbackend x", 'Spezial"', "Spe\\zial", "Spezial#", "Spe%zial",
    "Spezial{", "Spezial|x", "Spe/zial", "a" * 65, "Spezial\u200b", "Spezial\x00", "_-", "",
    "Spezial?x=1", "Spe\tzial", "١٢\u2066", 42, None, ["Spezial"],
])
def test_hostile_special_names_are_dropped(name):
    assert edge.special_names(_siteinfo(name, ["Spezial"])) == ["Spezial"]


@pytest.mark.parametrize("reply", [
    {}, [], "x", {"query": {}}, {"query": {"namespaces": []}},
    {"error": {"code": "readapidenied"}},
])
def test_a_reply_without_namespaces_gives_no_answer(reply):
    assert edge.special_names(reply) is None


def test_a_wiki_gives_a_bounded_number_of_names():
    names = edge.special_names(_siteinfo("S0", ["S%d" % n for n in range(1, 50)]))
    assert len(names) == edge.SPECIAL_NAMES_PER_WIKI


def test_dynamic_patterns_are_encoded_with_both_colons():
    assert edge.dynamic_patterns(["Spezial", "Spécial", "特別", "Spezial", "विशेष"]) == [
        "Spezial:", "Spezial%3A", "Sp%C3%A9cial:", "Sp%C3%A9cial%3A",
        "%E0%A4%B5%E0%A4%BF%E0%A4%B6%E0%A5%87%E0%A4%B7:",
        "%E0%A4%B5%E0%A4%BF%E0%A4%B6%E0%A5%87%E0%A4%B7%3A",
        "%E7%89%B9%E5%88%A5:", "%E7%89%B9%E5%88%A5%3A"]


def test_dynamic_patterns_drop_what_is_not_a_name():
    assert edge.dynamic_patterns(["Spe:zial", "Special", "Spezial", 3]) == ["Spezial:", "Spezial%3A"]


def test_dynamic_patterns_are_bounded():
    names = ["S%d" % n for n in range(edge.SPECIAL_NAMES_MAX + 10)]
    assert len(edge.dynamic_patterns(names)) == 2 * edge.SPECIAL_NAMES_MAX


def _named(instance_id, urls, names, env=None):
    return edge.instance_from_config(
        instance_id, env or {}, [{"id": "w0", "url": u} for u in urls],
        special_namespace_names=names)


def test_special_names_go_to_a_list_scoped_to_the_instance():
    main = _two()[0]
    other = _named("other", ("other.example.org",), ["Spezial"])
    files = edge.render([main, other])["files"]
    assert files["dynamic-other.lst"] == "Spezial:\nSpezial%3A\n"
    assert "dynamic-main.lst" not in files
    rule = ("    use_backend be_other_dynamic if { var(txn.inst) -m str other } !media_host "
            "{ url_sub -i -f /usr/local/etc/haproxy/dynamic-other.lst }")
    lines = files["haproxy.cfg"].splitlines()
    assert lines.count(rule) == 1
    assert lines.index(rule) < lines.index("    use_backend be_%[var(txn.inst)]_default if known_site")
    assert "dynamic-main.lst" not in files["haproxy.cfg"]


def test_no_special_names_leave_the_edge_unchanged():
    main, other = _two()
    named = edge.instance_from_config(
        "other", {"TLS_MODE": "custom", "PM_MAX_CHILDREN": "10", "CANASTA_ENABLE_VARNISH": "false"},
        [{"id": "w0", "url": "other.example.org"}],
        snippet="# tighter\nhttp-request deny if { path_beg /private }\n",
        special_namespace_names=["Special", "special", ""])
    assert edge.render([main, named])["files"] == edge.render([main, other])["files"]


def test_a_plain_http_instance_gets_its_special_names():
    inst = _named("wiki1", ("example.com",), ["Spezial"], {"TLS_MODE": "off"})
    http = edge.render([inst])["files"]["haproxy.cfg"].split("frontend http\n", 1)[1]
    assert "use_backend be_wiki1_dynamic if { var(txn.inst) -m str wiki1 }" in http


def test_uploads_skip_the_body_wait():
    cfg = edge.render([_inst()])["files"]["haproxy.cfg"]
    assert "http-request wait-for-body time 5s at-least 2m if !upload" in cfg


def test_extra_hostnames_are_routed_once():
    inst = edge.instance_from_config(
        "one", {}, [{"id": "w", "url": "example.com"}],
        extra_hostnames=["www.example.com", "example.com"])
    assert inst["hostnames"] == ["example.com", "www.example.com"]


def test_media_hosts_get_their_own_unthrottled_backend():
    inst = _inst(media=("images.example.com",), env={"CANASTA_EDGE_MEDIA_MAXCONN": "50"})
    cfg = edge.render([inst])["files"]["haproxy.cfg"]
    media = cfg.split("backend be_wiki1_media\n", 1)[1].split("\n\n", 1)[0]
    assert "track-sc0" not in media and "maxconn 50" in media
    assert "use_backend be_%[var(txn.inst)]_media if known_site media_host" in cfg


def test_no_media_backend_without_media_hosts():
    assert "be_wiki1_media" not in edge.render([_inst()])["files"]["haproxy.cfg"]


def test_ipv6_adds_ipv6_listeners():
    plain = edge.render(_two(), acme_thumbprint="THUMB")["files"]["haproxy.cfg"]
    assert ":::" not in plain
    cfg = edge.render(_two(), acme_thumbprint="THUMB", ipv6=True)["files"]["haproxy.cfg"]
    assert "    bind :::80 v6only\n" in cfg
    assert "    bind :::443 v6only ssl crt-list" in cfg


def test_the_shipped_snippet_template_adds_nothing():
    root = os.path.join(os.path.dirname(__file__), "..", "..")
    with open(os.path.join(root, "instance_template", "config", "haproxy-backend.cfg")) as f:
        template = f.read()
    assert _inst(snippet=template)["snippet"] == []


def test_the_spoe_message_is_one_the_bouncer_answers():
    # crowdsecurity/spoa-bouncer ignores any other message name.
    inst = _inst(env={"CANASTA_ENABLE_CROWDSEC": "true", "CROWDSEC_SPOA_API_KEY": "k"})
    spoe = edge.render([inst])["files"]["spoe-wiki1.cfg"]
    assert "spoe-message crowdsec-http-no-body\n" in spoe
    assert "messages crowdsec-http-no-body\n" in spoe
    assert "src-ip=src " in spoe


# --- ports and plain HTTP ------------------------------------------------------ #

def _cfg(instances):
    return edge.render(instances, acme_thumbprint="T")


def test_an_instance_on_its_own_ports_gets_its_own_frontends():
    r = _cfg([_inst("one", ("other.example.org:8443",), {"HTTP_PORT": "8080", "HTTPS_PORT": "8443"})])
    cfg = r["files"]["haproxy.cfg"]
    assert r["ports"] == [8080, 8443]
    assert "frontend http_8080\n" in cfg and "frontend https_8443\n" in cfg
    assert "frontend http\n" not in cfg
    assert ("http-request redirect location https://%[req.hdr(host),field(1,:)]:8443%[pathq] "
            "code 301 if { var(txn.inst) -m str one }") in cfg
    assert "other.example.org@8443 one/wiki" in r["files"]["hosts.map"]


def test_a_url_port_must_match_the_instance_port():
    with pytest.raises(edge.EdgeError, match="has port 9443, but HTTPS_PORT is 8443"):
        _inst("one", ("example.com:9443",), {"HTTPS_PORT": "8443"})


def test_a_plain_http_instance_is_routed_without_https():
    plain = _inst("plain", ("plain.example.net",),
                  {"TLS_MODE": "off", "TRUSTED_PROXIES": "10.0.0.0/8"})
    secure = _inst("secure", ("example.com",))
    r = _cfg([plain, secure])
    cfg = r["files"]["haproxy.cfg"]
    http = cfg[cfg.index("frontend http\n"):cfg.index("frontend https\n")]
    assert "use_backend be_%[var(txn.inst)]_default if known_site" in http
    assert "redirect scheme https code 301 if { var(txn.inst) -m str secure }" in http
    assert ("del-header X-Forwarded-Proto if { var(txn.inst) -m str plain } "
            "!{ src -f /usr/local/etc/haproxy/trusted-plain.lst }") in http
    assert not [c for c in r["certificates"] if c["instance"] == "plain"]
    assert "plain.example.net@443" not in r["files"]["hosts.map"]


def test_plain_http_without_a_trusted_proxy_has_no_per_client_limits():
    plain = _inst("plain", ("plain.example.net",), {"TLS_MODE": "off"})
    cfg = _cfg([plain])["files"]["haproxy.cfg"]
    assert "track-sc0" not in cfg
    assert "del-header X-Forwarded-Proto if { var(txn.inst) -m str plain }\n" in cfg


def test_a_localhost_instance_gets_its_ports_unmatched_traffic():
    r = _cfg([_inst("local", ("localhost:8444",), {"HTTP_PORT": "8081", "HTTPS_PORT": "8444"})])
    assert "@8444 local/wiki" in r["files"]["hosts.map"]
    assert "@8081 local/wiki" in r["files"]["hosts.map"]
    assert not r["certificates"]


def test_two_unnamed_instances_cannot_share_a_port():
    with pytest.raises(edge.EdgeError, match="cannot tell apart"):
        _cfg([_inst("a", ("localhost",)), _inst("b", ("192.0.2.4",))])


def test_a_port_cannot_be_both_http_and_https():
    with pytest.raises(edge.EdgeError, match="both an HTTP port and an HTTPS port"):
        _cfg([_inst("a", ("a.example.com:8443",), {"HTTPS_PORT": "8443"}),
              _inst("b", ("b.example.com:8443",), {"TLS_MODE": "off", "HTTP_PORT": "8443"})])


def test_the_same_hostname_may_be_served_on_different_ports():
    r = _cfg([_inst("a", ("example.com",)),
              _inst("b", ("example.com:8443",), {"HTTP_PORT": "8080", "HTTPS_PORT": "8443"})])
    hosts = r["files"]["hosts.map"]
    assert "example.com@443 a/wiki" in hosts and "example.com@8443 b/wiki" in hosts


def test_listeners_follow_the_ports():
    assert edge.listeners_for([443, 80, 8443], ipv6=True, sockets=True) == {
        80: ["fd@3", "fd@6"], 443: ["fd@4", "fd@7"], 8443: ["fd@5", "fd@8"]}
    assert edge.listeners_for([80], ipv6=False) == {80: [":80"]}


def test_rootless_docker_has_no_per_client_limits_unless_set():
    cfg = edge.render([_inst("one")], rootless=True)["files"]["haproxy.cfg"]
    assert "track-sc0" not in cfg
    rated = _inst("one", env={"CANASTA_EDGE_RATE_DYNAMIC": "120"})
    assert "track-sc0" in edge.render([rated], rootless=True)["files"]["haproxy.cfg"]
    assert "track-sc0" in edge.render([_inst("one")])["files"]["haproxy.cfg"]


def test_private_addresses_are_exempt_from_per_client_limits():
    cfg = edge.render([_inst("one", ["one.example.com"])])["files"]["haproxy.cfg"]
    assert ("http-request track-sc0 src if !{ src 10.0.0.0/8 172.16.0.0/12 "
            "192.168.0.0/16 127.0.0.0/8 ::1 fc00::/7 }") in cfg


def test_rootless_docker_limits_apply_to_every_address():
    inst = _inst("one", ["one.example.com"], env={"CANASTA_EDGE_RATE_DYNAMIC": "60"})
    cfg = edge.render([inst], rootless=True)["files"]["haproxy.cfg"]
    assert "    http-request track-sc0 src\n" in cfg


def _allowed(**lists):
    return edge.instance_from_config(
        "one", {}, [{"id": "w", "url": "one.example.com"}], **lists)


def test_allow_lists_exempt_clients_from_per_client_limits():
    rendered = edge.render([_allowed(allow_cidrs="# office\n198.51.100.7\n2001:db8::/32\n",
                                     allow_user_agents="Example-fetcher/2.0\n")])
    cfg = rendered["files"]["haproxy.cfg"]
    assert ("!{ src -f /usr/local/etc/haproxy/allow-cidr-one.lst } "
            "!{ req.hdr(user-agent) -m sub -i -f /usr/local/etc/haproxy/allow-ua-one.lst }\n"
            ) in cfg
    assert rendered["files"]["allow-cidr-one.lst"] == "198.51.100.7/32\n2001:db8::/32\n"
    assert rendered["files"]["allow-ua-one.lst"] == "Example-fetcher/2.0\n"


def test_allow_lists_apply_under_rootless_docker():
    inst = edge.instance_from_config(
        "one", {"CANASTA_EDGE_RATE_DYNAMIC": "60"}, [{"id": "w", "url": "one.example.com"}],
        allow_user_agents="Example-fetcher\n")
    cfg = edge.render([inst], rootless=True)["files"]["haproxy.cfg"]
    assert ("    http-request track-sc0 src if "
            "!{ req.hdr(user-agent) -m sub -i -f /usr/local/etc/haproxy/allow-ua-one.lst }\n"
            ) in cfg


def test_no_allow_lists_render_no_allow_files():
    files = edge.render([_allowed()])["files"]
    assert not [n for n in files if n.startswith("allow-")]
    assert "allow-" not in files["haproxy.cfg"]


def test_a_bad_allow_entry_names_its_file_and_line():
    with pytest.raises(edge.EdgeError, match="edge-allow-cidrs.list line 2, 'nope'"):
        _allowed(allow_cidrs="192.0.2.1\nnope\n")
    with pytest.raises(edge.EdgeError, match="edge-allow-user-agents.list line 1"):
        _allowed(allow_user_agents="bad\x01agent\n")


# --- TLS_MODE_HOSTS ---------------------------------------------------------- #

def test_tls_mode_hosts_parses_host_mode_pairs():
    assert edge.parse_tls_mode_hosts(
        " Origin.Example.net=ACME , www.example.com=internal,", "wiki1") == {
            "origin.example.net": "acme", "www.example.com": "internal"}
    assert edge.parse_tls_mode_hosts("", "wiki1") == {}


@pytest.mark.parametrize("value,message", [
    ("example.com", "is not host=mode"),
    ("example.com=custom", "is not host=mode"),
    ("example.com=off", "is not host=mode"),
    ("=acme", "TLS_MODE_HOSTS host"),
    ("example.com=acme,example.com=internal", "more than once"),
])
def test_tls_mode_hosts_refuses_bad_entries(value, message):
    with pytest.raises(edge.EdgeError, match=message):
        edge.parse_tls_mode_hosts(value, "wiki1")


def test_tls_mode_hosts_must_name_the_instances_own_hostnames():
    with pytest.raises(edge.EdgeError, match="'other.example.org', which is not"):
        _inst(env={"TLS_MODE_HOSTS": "other.example.org=acme"})


def test_tls_mode_hosts_is_refused_with_plain_http():
    with pytest.raises(edge.EdgeError, match="TLS_MODE is 'off'"):
        _inst(env={"TLS_MODE": "off", "TLS_MODE_HOSTS": "example.com=acme"})


def test_a_caddyfile_global_site_can_take_its_own_mode():
    inst = edge.instance_from_config(
        "wiki1", {"TLS_MODE": "internal", "TLS_MODE_HOSTS": "origin.example.net=acme"},
        [{"id": "w0", "url": "www.example.com/en"}],
        extra_hostnames=["origin.example.net"])
    certs = edge.certificates([inst])
    assert [(c["file"], c["mode"]) for c in certs] == [
        ("www.example.com.pem", "internal"), ("origin.example.net.pem", "acme")]
    assert edge.acme_hostnames(inst) == ["origin.example.net"]


def test_hosts_listed_leave_the_custom_certificate():
    inst = _inst(urls=("example.com", "www.example.com"), media=("images.example.com",),
                 env={"TLS_MODE": "custom", "TLS_MODE_HOSTS": "images.example.com=acme"})
    certs = edge.certificates([inst])
    assert certs[0]["mode"] == "custom"
    assert certs[0]["hostnames"] == ["example.com", "www.example.com"]
    assert [(c["file"], c["mode"]) for c in certs[1:]] == [
        ("images.example.com.pem", "acme")]


def test_a_custom_instance_with_every_host_listed_has_no_custom_certificate():
    inst = _inst(env={"TLS_MODE": "custom", "TLS_MODE_HOSTS": "example.com=internal"})
    assert [(c["file"], c["mode"]) for c in edge.certificates([inst])] == [
        ("example.com.pem", "internal")]


def test_an_acme_dns_host_needs_the_dns_token():
    with pytest.raises(edge.EdgeError, match="TLS_MODE_HOSTS uses 'acme-dns'"):
        _inst(env={"TLS_MODE": "internal", "TLS_MODE_HOSTS": "example.com=acme-dns"})
    inst = _inst(env={"TLS_MODE": "internal", "TLS_MODE_HOSTS": "example.com=acme-dns",
                      "CLOUDFLARE_API_TOKEN": "t"})
    assert inst["dns"]["hook"] == "dns_cf"


# --- aliases --------------------------------------------------------------- #

def _farm(urls_aliases, instance_id="wiki1", env=None, extra=()):
    wikis = [{"id": "w%d" % n, "url": u, "aliases": a}
             for n, (u, a) in enumerate(urls_aliases)]
    return edge.instance_from_config(instance_id, env or {}, wikis,
                                     extra_hostnames=extra)


def _frontend(cfg, name):
    return next(s for s in _frontends(cfg) if s.splitlines()[0] == name)


def test_aliases_map_to_their_wiki_hostname():
    inst = _farm([("example.com", ["www.example.com", "Example.ORG"]),
                  ("example.com/docs", ["www.example.com"])])
    assert inst["aliases"] == {"www.example.com": "example.com",
                               "example.org": "example.com"}
    assert inst["hostnames"] == ["example.com"]


def test_empty_and_missing_alias_entries_are_skipped():
    inst = _farm([("example.com", ["", None, "  "]), ("other.example.com", None)])
    assert inst["aliases"] == {}


def test_aliases_redirect_straight_to_the_wiki_from_both_frontends():
    cfg = edge.render([_farm([("example.com", ["www.example.com", "example.org"])])],
                      acme_thumbprint="THUMB")["files"]["haproxy.cfg"]
    rule = ("    http-request redirect prefix https://example.com code 301 if "
            "{ req.hdr(host),lower,field(1,:) -m str example.org www.example.com }")
    http, https = _frontend(cfg, "frontend http"), _frontend(cfg, "frontend https")
    assert rule in https.splitlines()
    lines = http.splitlines()
    # After the ACME challenge, so an alias still gets its certificate, and
    # before the plain-HTTP redirect, so there is no second hop.
    assert lines.index(rule) > next(i for i, l in enumerate(lines) if "acme-challenge" in l)
    assert lines.index(rule) < lines.index("    http-request redirect scheme https code 301")


def test_alias_redirects_carry_the_wikis_own_port():
    secure = _farm([("example.com", ["www.example.com"])], "a",
                   {"HTTP_PORT": "8080", "HTTPS_PORT": "8443"})
    plain = _farm([("plain.example.net", ["www.plain.example.net"])], "b",
                  {"TLS_MODE": "off", "HTTP_PORT": "8081"})
    cfg = edge.render([secure, plain])["files"]["haproxy.cfg"]
    assert "redirect prefix https://example.com:8443 code 301" in _frontend(cfg, "frontend http_8080")
    assert "redirect prefix https://example.com:8443 code 301" in _frontend(cfg, "frontend https_8443")
    assert "redirect prefix http://plain.example.net:8081 code 301" in _frontend(cfg, "frontend http_8081")
    assert "redirect prefix http://plain" not in _frontend(cfg, "frontend https_8443")


def test_aliases_get_certificates_and_tls_mode_hosts_may_name_them():
    inst = _farm([("example.com", ["www.example.com"])],
                 env={"TLS_MODE_HOSTS": "www.example.com=internal"})
    certs = {c["file"]: c["mode"] for c in edge.certificates([inst])}
    assert certs == {"example.com.pem": "acme", "www.example.com.pem": "internal"}
    assert edge.acme_hostnames(inst) == ["example.com"]


def test_an_alias_on_wikis_with_different_hostnames_is_refused():
    with pytest.raises(edge.EdgeError, match="listed for wikis on"):
        _farm([("example.com", ["www.example.com"]),
               ("other.example.com", ["www.example.com"])])


@pytest.mark.parametrize("urls_aliases, fragment", [
    ([("example.com", ["example.com"])], "also a wiki URL host"),
    ([("example.com", []), ("other.example.com", ["example.com"])], "also a wiki URL host"),
    ([("localhost", ["www.example.com"])], "localhost or an IP address"),
    ([("example.com", "www.example.com")], "must be a list"),
    ([("example.com", [{"wiki_alias_x": None}])], "Quote placeholders"),
    ([("example.com", ["*.example.com"])], "wildcard"),
])
def test_bad_aliases_are_refused(urls_aliases, fragment):
    with pytest.raises(edge.EdgeError, match=fragment):
        _farm(urls_aliases)


def test_an_alias_that_is_a_media_host_is_refused():
    wikis = [{"id": "w", "url": "example.com", "aliases": ["images.example.com"]}]
    with pytest.raises(edge.EdgeError, match="also a media host"):
        edge.instance_from_config(
            "wiki1", {}, wikis, [{"hostname": "images.example.com", "bucket": "b",
                                  "endpoint": "e"}])


def test_an_alias_of_another_instance_is_refused():
    one = _farm([("example.com", ["www.example.com"])], "one")
    two = _inst("two", ("www.example.com",))
    with pytest.raises(edge.EdgeError, match="both serve www.example.com"):
        edge.render([one, two])


def test_a_caddyfile_global_site_that_is_an_alias_is_reported_not_served():
    inst = _farm([("example.com", ["www.example.com"])],
                 extra=("www.example.com", "get.example.com"))
    assert inst["alias_sites"] == ["www.example.com"]
    assert inst["hostnames"] == ["example.com", "get.example.com"]
    hosts = edge.render([inst])["files"]["hosts.map"].splitlines()
    assert "www.example.com@443 wiki1/alias" in hosts
    assert "www.example.com@443 wiki1/wiki" not in hosts
