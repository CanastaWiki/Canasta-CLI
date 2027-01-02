# HAProxy edge

What Canasta guarantees, and why where that is not obvious. A change that breaks one of these is a bug, or needs this file changed with it. It covers only how settings reach the running edge, deleting an instance and the per-client request limits so far.

## Applying settings

- If a command is interrupted after it wrote the edge's settings, and before the edge runs with them, the next `start` or `restart` of any instance on the host applies them, and so does an `upgrade` that restarts one. The edge's directory records what it last started or reloaded with, because the files alone cannot show that.
- Not covered: certificates that Canasta or Let's Encrypt issued. While an instance on the host has a configuration error, nothing is applied.
- A command that changes nothing for the edge does not restart it, also on a host that has no such record yet. Without one, rootless Podman's units count as applied.
- Under rootless Podman, a changed port restarts the edge's socket unit, because systemd does not open a port that is added to an active one. Every site on the host is unreachable meanwhile.

## Deleting an instance

- `delete` finishes when the edge's new configuration cannot be made or is refused, and warns with the reason. The cause is not the instance being deleted: usually it is another instance's configuration, which the reason names. Stopping would leave an instance without its containers and volumes.
- Until the cause is corrected, a running edge keeps serving the other instances with its previous configuration.
- An instance leaves the edge before `delete` removes its files. Without them it would be an error for every other instance behind the edge.

## Request limits

- The files a page pulls in do not count toward the request limits: static files, ResourceLoader (`load.php`) and the images of a private wiki (`img_auth.php`). A page can need more than a hundred of them, so counting them would refuse people who are only reading.
- Those files do not count toward the error limit either, and neither limit refuses them. A page with broken image links would otherwise lose its own styles and scripts.
- `load.php` and `img_auth.php` run PHP, so for a logged-in user they stay under the connection cap for requests that always reach PHP. Requests over the cap wait up to 30 seconds for their turn, and are answered 503 after that.
