vcl 4.0;

import std;

# Borrowed from mediawiki.org/wiki/Manual:Varnish_caching
# and modified for Canasta

# Custom page served when Varnish cannot reach the web backend. The page
# is mounted into the Varnish container from config/maintenance/50x.html
# so it can be edited like any other operator-owned config file.
# Keep this path in sync with the varnish volume in docker-compose.yml.
#
# Varnish keeps the content returned by std.fileread until the VCL is
# reloaded. After editing 50x.html or hold.html, reload Varnish (for
# example with `canasta restart -i <id>`).
#
# Existing instances do not automatically adopt this file on upgrade; apply
# the current template with `canasta config refresh-template
# config/default.vcl --apply` and restart the instance.
#
# An operator can create config/maintenance/hold.html (there is a generic
# example at config/maintenance/hold.html.example) to put the wiki into
# maintenance mode: while that file exists, Varnish serves it for all
# requests with status 503.

backend default {
    .host = "web";
    .port = "80";
    .first_byte_timeout = 120s;
    .connect_timeout = 30s;
    .between_bytes_timeout = 120s;
}

# Hosts allowed to send PURGE requests. Must cover the source IP of
# MediaWiki's `$wgCdnServers` purge requests as Varnish sees them.
#
# RFC 1918 covers the Compose bridge networks (172.17.0.0/16 and
# similar), whatever address the web container gets on them. Caddy's
# address is in these ranges too, so the generated Caddyfile refuses
# PURGE from clients.
acl purge {
    "10.0.0.0"/8;
    "172.16.0.0"/12;
    "192.168.0.0"/16;
}

# vcl_recv is called whenever a request is received
sub vcl_recv {
    # Serve objects up to 2 minutes past their expiry if the backend
    # is slow to respond.
    # set req.grace = 120s;

    set req.http.X-Forwarded-For = req.http.X-Forwarded-For + ", " + client.ip;

    set req.backend_hint= default;

    # This uses the ACL action called "purge". Basically if a request to
    # PURGE the cache comes from anywhere other than localhost, ignore it.
    if (req.method == "PURGE") {
        if (!client.ip ~ purge) {
            return (synth(405, "Not allowed."));
        } else {
            return (purge);
        }
    }

    # A hold page serves every request while the operator is updating or
    # repairing the wiki, even if the backend would return an error page.
    if (std.file_exists("/etc/varnish/maintenance/hold.html")) {
        return (synth(503, "Maintenance in progress"));
    }

    # Pass sitemaps
    if (req.url ~ "\.xml(\.gz)?$") {
        return (pass);
    }

    # Pass images
    if (req.url ~ "/w/images/") {
        return(pass);
    }

    # Pass parsoid
    if (req.url ~ "/w/rest.php/") {
        return(pass);
    }

    # Pass API
    if (req.url ~ "/w/api.php") {
        return(pass);
    }

    # Bypass cache for Special:Random
    if (req.url ~ "^/(w/index\.php\?title=|wiki/)Special:Random") {
        return (pass);
    }

    call mobile_detect;

    # Pass requests from logged-in users directly.
    # Only detect cookies with "session" and "Token" in file name, otherwise nothing get cached.
    if (req.http.Authorization || req.http.Cookie ~ "([sS]ession|Token)=") {
        return (pass);
    } /* Not cacheable by default */

    # Pass anything other than GET and HEAD directly.
    if (req.method != "GET" && req.method != "HEAD") {
        return (pass);
    } /* We only deal with GET and HEAD by default */

    # normalize Accept-Encoding to reduce vary
    if (req.http.Accept-Encoding) {
        if (req.http.User-Agent ~ "MSIE 6") {
        unset req.http.Accept-Encoding;
        } elsif (req.http.Accept-Encoding ~ "gzip") {
        set req.http.Accept-Encoding = "gzip";
        } elsif (req.http.Accept-Encoding ~ "deflate") {
        set req.http.Accept-Encoding = "deflate";
        } else {
        unset req.http.Accept-Encoding;
        }
    }

    return (hash);
}

sub vcl_pipe {
        # Note that only the first request to the backend will have
        # X-Forwarded-For set.  If you use X-Forwarded-For and want to
        # have it set for all requests, make sure to have:
        # set req.http.connection = "close";

        # This is otherwise not necessary if you do not do any request rewriting.

        set req.http.connection = "close";
}

# Called if the cache has a copy of the page.
sub vcl_hit {
        if (!obj.ttl > 0s) {
            return (pass);
        }
}

# Called after a document has been successfully retrieved from the backend.
sub vcl_backend_response {
        # Don't cache 50x responses
        if (beresp.status == 500 || beresp.status == 502 || beresp.status == 503 || beresp.status == 504) {
            set beresp.uncacheable = true;
            return (deliver);
        }

        # Respect the TTL MediaWiki sends via s-maxage rather than overriding it
        if (!beresp.ttl > 0s) {
          set beresp.uncacheable = true;
          return (deliver);
        }

        if (beresp.http.Set-Cookie) {
          set beresp.uncacheable = true;
          return (deliver);
        }

        if (beresp.http.Authorization && !beresp.http.Cache-Control ~ "public") {
          set beresp.uncacheable = true;
          return (deliver);
        }

        return (deliver);
}

# Use the operator-editable maintenance page for Varnish-generated 503s.
# If the file is missing, fall through to Varnish's built-in error page.
sub vcl_backend_error {
    if (std.file_exists("/etc/varnish/maintenance/50x.html")) {
        set beresp.status = 503;
        set beresp.reason = "Service Unavailable";
        set beresp.http.Content-Type = "text/html; charset=utf-8";
        set beresp.http.Retry-After = "120";
        set beresp.http.Cache-Control = "no-store";
        set beresp.ttl = 0s;
        set beresp.http.X-Canasta-Error = "The web container did not answer";
        set beresp.body = std.fileread("/etc/varnish/maintenance/50x.html");
        return (deliver);
    }
}

sub vcl_synth {
    if (resp.status == 503 && std.file_exists("/etc/varnish/maintenance/hold.html")) {
        set resp.http.Content-Type = "text/html; charset=utf-8";
        set resp.http.Retry-After = "120";
        set resp.http.Cache-Control = "no-store";
        set resp.http.X-Canasta-Maintenance = "hold";
        set resp.body = std.fileread("/etc/varnish/maintenance/hold.html");
        return (deliver);
    }

    if (resp.status == 503 && std.file_exists("/etc/varnish/maintenance/50x.html")) {
        set resp.http.Content-Type = "text/html; charset=utf-8";
        set resp.http.Retry-After = "120";
        set resp.http.Cache-Control = "no-store";
        set resp.http.X-Canasta-Error = "The web container did not answer";
        set resp.body = std.fileread("/etc/varnish/maintenance/50x.html");
        return (deliver);
    }
}

# Rewrite Cache-Control before sending to browser
# Varnish has already used s-maxage internally; tell browsers not to cache at all
sub vcl_deliver {
    if (resp.http.Cache-Control ~ "s-maxage") {
        set resp.http.Cache-Control = "no-store";
    }
}

sub mobile_detect {
    set req.http.X-Device = "pc";

    if ( (req.http.User-Agent ~ "(?i)(mobi|240x240|240x320|320x320|alcatel|android|audiovox|bada|benq|blackberry|cdm-|compal-|docomo|ericsson|hiptop|htc[-_]|huawei|ipod|kddi-|kindle|meego|midp|mitsu|mmp\/|mot-|motor|ngm_|nintendo|opera.m|palm|panasonic|philips|phone|playstation|portalmmm|sagem-|samsung|sanyo|sec-|semc-browser|sendo|sharp|silk|softbank|symbian|teleca|up.browser|vodafone|webos)"
            || req.http.User-Agent ~ "^(?i)(lge?|sie|nec|sgh|pg)-" || req.http.Accept ~ "vnd.wap.wml")
        && req.http.User-Agent !~ "(SMART-TV.*SamsungBrowser)" )
    {
        set req.http.X-Device = "mobile";
    }
}
