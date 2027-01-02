# HAProxy edge

What Canasta guarantees, and why where that is not obvious. A change that breaks one of these is a bug, or needs this file changed with it. It covers how the edge serves the instances of a host, its certificates, changes to its configuration, deleting an instance, and the per-client request limits. How an upgrade moves instances behind the edge is in `upgrade.md`.

## Serving the wikis

- Every instance is behind the one edge of its host. The edge starts with the first instance, and goes when `delete` removes the containers of the last one. It cannot be turned off.
- While an instance runs, the edge serves each of its wikis at its address, and its media hosts and the sites in `Caddyfile.global` that have a plain hostname, on the instance's `HTTP_PORT` and `HTTPS_PORT`. An alias redirects to the hostname of its wiki and keeps the path of the request.
- The edge serves HTTPS and redirects HTTP to it. With `TLS_MODE=off` it serves only HTTP.
- Instances can share ports. A hostname on a port belongs to one instance, and a second one that claims it is refused. For a hostname that no instance has, the edge answers 404. The exception is a port with an instance at `localhost` or an IP address, which gets every request that no hostname matches.
- A stopped instance keeps its place. The edge answers 503 for it, with the instance's maintenance page if it has one, and goes on serving the others. Just after the stop, a request can wait about 20 seconds for that answer.
- An instance is reached only through the edge. Its Caddy listens on the host's loopback address only.
- The wikis see the visitor's own address. An address that a visitor from the internet claims in a header is not believed. Not covered: rootless Docker, which hides the addresses, IPv6 visitors when the host got IPv6 after the edge's network was created, and a CDN or proxy in front of the edge that `TRUSTED_PROXIES` does not name, whose own address the wikis then see. A visitor on a private network can claim another address.

## Changing the configuration

- The edge has no settings of its own. Its configuration is generated from the instances', each time one of them starts, restarts or is reconciled. If its directory is lost, the next start makes it again for that instance and the running ones, and a stopped one is back once it starts. The CA and the Let's Encrypt account are then new.
- HAProxy checks a changed configuration before the edge uses it. When it is refused, a running edge keeps the previous one, so the sites it served stay up.
- A new configuration is loaded without dropping connections. The edge is recreated, which interrupts every site on the host for a moment, when its ports or its image change.
- If a command is interrupted after it wrote the edge's settings, and before the edge runs with them, the next `start` or `restart` of any instance on the host applies them, and so does an `upgrade` that restarts one. The edge's directory records what it last started or reloaded with, because the files alone cannot show that.
- Not covered: certificates that Canasta or Let's Encrypt issued. While an instance on the host has a configuration error, nothing is applied.
- A command that changes nothing for the edge does not restart it, also on a host that has no such record yet. Without one, rootless Podman's units count as applied.
- Under rootless Podman, a changed port restarts the edge's socket unit, because systemd does not open a port that is added to an active one. Every site on the host is unreachable meanwhile.

## Certificates

- Every hostname served over HTTPS has a certificate. By default it comes from Let's Encrypt. `TLS_MODE=internal` takes it from the edge's own CA, and `custom` from the instance's `config/certs/`.
- Let's Encrypt certificates are renewed without a command, as long as the edge runs.
- When Let's Encrypt does not issue a certificate, `start` still succeeds and warns with the reason. The edge serves the site with a certificate from its own CA, which browsers do not trust, and the next start tries again. Not covered: an edge that cannot register its Let's Encrypt account, which makes `start` fail, and a renewal that fails, which `start` does not report.
- A missing custom certificate is refused, and the error names the instance. A replaced one is served from the next start. Not covered: a replaced one that HAProxy cannot read. `start` and `restart` succeed without a warning and the running edge keeps the previous one, but once HAProxy itself restarts, no site on the host is served until the file is corrected and that instance started again. The first try can fail while HAProxy keeps restarting.
- The edge's CA stays when the last instance is deleted, so that clients which trust it need no change.
- Not covered: certificates from the edge's own CA are valid for 825 days and are not renewed.

## Deleting an instance

- `delete` finishes when the edge's new configuration cannot be made or is refused, and warns with the reason. The cause is not the instance being deleted: usually it is another instance's configuration, which the reason names. Stopping would leave an instance without its containers and volumes.
- Until the cause is corrected, a running edge keeps serving the other instances with its previous configuration.
- An instance leaves the edge before `delete` removes its files. Without them it would be an error for every other instance behind the edge.

## Request limits

- A client that sends an instance too many requests, or draws too many errors from it, gets 429 until it slows down. Other clients are still served, and the same client's requests to other instances are counted separately.
- Private addresses, and the clients in the instance's allow lists, are not limited. Two cases have no limits, because all visitors can then have the same address: `TLS_MODE=off` without `TRUSTED_PROXIES`, and rootless Docker until the operator sets a rate. That rate then applies to private addresses too.
- The files a page pulls in do not count toward the request limits: static files, ResourceLoader (`load.php`) and the images of a private wiki (`img_auth.php`). A page can need more than a hundred of them, so counting them would refuse people who are only reading.
- Those files do not count toward the error limit either, and neither limit refuses them. A page with broken image links would otherwise lose its own styles and scripts.
- `load.php` and `img_auth.php` run PHP, so for a logged-in user they stay under the connection cap for requests that always reach PHP. Requests over the cap wait up to 30 seconds for their turn, and are answered 503 after that.
