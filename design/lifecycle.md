# Instance lifecycle

What Canasta guarantees, and why where that is not obvious. A change that breaks one of these is a bug, or needs this file changed with it. It covers only the checks of `canasta restart` so far.

## Restart

- `restart` refuses, and leaves a running instance running, when it can tell beforehand that the start would fail: for an error in `config/sidecars.yaml`, compose files that are not valid, a configuration the edge cannot serve, a missing `MYSQL_PASSWORD` that cannot be generated, or an image that is not on the host and cannot be downloaded.
- Missing images are downloaded while the instance is still running. The images are those the start will use, so edited sidecars and feature flags count, and also those of the host's edge, and of its OpenSearch if the instance searches with it.
- An image that is on the host is not downloaded again, unless its service has `pull_policy: always`, which Compose does not start without a download.
- To go on without a registry, load the image onto the host another way.
- Not covered: an image that Compose builds, and one that is missing for a service with `pull_policy: never`. podman-compose accepts some mistakes that Docker Compose refuses, such as `depends_on` naming a service that does not exist.
- The password, the compose files and the images are not checked when the running containers must not go on: after a restore, where they would serve the restored databases with the old configuration, and after `config set` changed the database password and then failed. Such a restart can leave the instance stopped. Errors in `config/sidecars.yaml` and a configuration the edge cannot serve are refused even then.
