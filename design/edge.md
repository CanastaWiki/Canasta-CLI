# HAProxy edge

What Canasta guarantees, and why where that is not obvious. A change that breaks one of these is a bug, or needs this file changed with it. It covers only the per-client request limits so far.

## Request limits

- The files a page pulls in do not count toward the request limits: static files, ResourceLoader (`load.php`) and the images of a private wiki (`img_auth.php`). A page can need more than a hundred of them, so counting them would refuse people who are only reading.
- Those files do not count toward the error limit either, and neither limit refuses them. A page with broken image links would otherwise lose its own styles and scripts.
- `load.php` and `img_auth.php` run PHP, so for a logged-in user they stay under the connection cap for requests that always reach PHP. Requests over the cap wait up to 30 seconds for their turn, and are answered 503 after that.
