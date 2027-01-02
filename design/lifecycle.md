# Instance lifecycle

What Canasta guarantees, and why where that is not obvious. A change that breaks one of these is a bug, or needs this file changed with it. It covers the commands that create, start, stop, restart, reconcile, rebuild and delete an instance. Which commands can run at the same time is in `backup.md`, what an upgrade does with a stopped or interrupted instance in `upgrade.md`, and how the HAProxy edge follows a deleted instance in `edge.md`.

## Create

- When `create` succeeds, the instance is registered and running, and its wikis are installed. With `--database`, only the wiki named by `--wiki` is imported, and no other is installed. `--skip-install` does neither.
- `create` refuses an ID that is registered, a directory that is not empty, and an ID whose volumes already exist, before it writes anything. The one exception is a directory that an earlier `create` marked as unfinished, which it replaces.
- `create` also refuses an ID that differs only in case from another instance registered on the host, because both would be the same Compose project.
- When `create` refuses existing volumes, it names the directory of the instance they belong to if it can find it, and gives no command to delete them. They can hold the only copy of the databases of an instance that is stopped, was removed with `--keep-data` or belongs to another user.
- A `create` that fails removes the containers, volumes and registry entry it made, and the directory if it made that. In a directory that was there before, the files stay. `--keep-config` keeps everything except the registry entry. What the cleanup cannot remove does not stop it.
- Databases on an external server stay when `create` fails.
- Not covered: a `create` that is killed or loses its connection to the host, which cleans up nothing, and the entry in a remote host's own registry.

## Start

- When `start` succeeds, every service that the instance's settings ask for has a container, and the web container is healthy.
- Some problems are only a warning, because the instance is up: a failed `update.php` or startup `composer update`, and a wiki that does not answer through the edge.
- Docker does not report the health of an image without a health check, so `start` does not wait for it. Podman does not report the health of the Canasta image either. There, web is asked directly, and it is only a warning when it does not answer within five minutes.
- When all its services are running, `start` does not recreate containers to apply a changed configuration. `restart` and `reconcile` do. An interrupted restore is the exception, see `backup.md`.

## Stop

- `stop` keeps the databases, the uploaded files and the configuration, which are in volumes and in the instance directory. It removes the containers, so anything written only inside one is lost.
- A stopped instance stays stopped when the host boots.
- Stopping an instance that is already stopped succeeds.

## Restart

- `restart` keeps the same data as `stop`. When it succeeds, the instance is up as after `start`.
- It applies changes to `.env`, `config/` and the compose files, because it makes all containers anew. Not covered: a `MYSQL_PASSWORD` edited by hand, because the bundled database keeps the old one. `canasta config set` changes both.
- `restart` refuses, and leaves a running instance running, when it can tell beforehand that the start would fail: for an error in `config/sidecars.yaml`, compose files that are not valid, a configuration the edge cannot serve, a missing `MYSQL_PASSWORD` that cannot be generated, or an image that is not on the host and cannot be downloaded.
- Missing images are downloaded while the instance is still running. The images are those the start will use, so edited sidecars and feature flags count, and also those of the host's edge, and of its OpenSearch if the instance searches with it.
- An image that is on the host is not downloaded again, unless its service has `pull_policy: always`, which Compose does not start without a download.
- To go on without a registry, load the image onto the host another way.
- Not covered: an image that Compose builds, and one that is missing for a service with `pull_policy: never`. podman-compose accepts some mistakes that Docker Compose refuses, such as `depends_on` naming a service that does not exist.
- The password, the compose files and the images are not checked when the running containers must not go on: after a restore, where they would serve the restored databases with the old configuration, and after `config set` changed the database password and then failed. Such a restart can leave the instance stopped. Errors in `config/sidecars.yaml` and a configuration the edge cannot serve are refused even then.

## Reconcile

- `reconcile` applies changes to the configuration without stopping the whole instance. It recreates only the containers whose configuration or image changed, and the database when `my.cnf` did. Not covered: podman-compose 1.3.0, which takes all containers down when the configuration of one changed.
- It starts an instance that is stopped.
- On a gitops instance, a setting that was edited both in `.env` or `config/wikis.yaml` and in its source, with different values, stops it, and both edits stay. The other generated files are written from their sources, so an edit to them is lost.

## Rebuild

- A build that fails leaves the instance running on its old images.
- After the build, `rebuild` restarts the instance, and the guarantees of `restart` apply. `--no-restart` leaves that to the operator.
- An instance with nothing to build is left as it is, and the command succeeds. Not being able to tell is a failure.

## Delete

- `delete` removes nothing until it is confirmed.
- When it succeeds, the instance's containers, volumes and registry entry are gone. Files that it cannot remove are a warning that names the directory. The exceptions are `--force`, `--keep-data`, which removes only the registry entry, and a directory that is already gone.
- When the containers or volumes cannot be removed, the files, the schedules and the registry entry stay, so that `delete` can be run again. `--force` goes on, and says what may remain.
- Databases on an external server stay, and `delete` names them.
- Another instance on the host keeps running and keeps its data. Not covered: one whose directory is inside the deleted instance's directory, which loses its files.
- When the instance directory is already gone, `delete` only removes the registry entry. Containers, volumes and schedules that are left stay, without a message.
