# Upgrade

What Canasta guarantees, and why where that is not obvious. A change that breaks one of these is a bug, or needs this file changed with it.

This file covers what `canasta upgrade` does when it succeeds, and failures during it. How upgrade locks instances, and the backup before a major upgrade, are in `backup.md`.

## A successful upgrade

- `upgrade` updates the CLI first, then upgrades every registered instance to the Canasta release of that CLI, one after the other. A native CLI that cannot reach GitHub stays as it is, with a warning, and the instances are upgraded to its release.
- When it succeeds, every instance that was running is up on the new release, its wikis' databases are updated, and its wikis answer through the edge. A stopped instance is left stopped, and the summary names it.
- It stays within the installed major release. Only `--allow-major` moves to a new one, after checks and a backup of every instance. Within a major release, `upgrade` takes no backup.
- It never moves an instance to an older release. Going back is `canasta backup restore`.
- An instance keeps its databases, its uploaded files, its hostnames, ports and certificates, and the files in `config/` that belong to the operator. Settings that a new release renames or moves are carried over.
- `docker-compose.yml` and the `Caddyfile` are written anew, so an edit to them is lost. `docker-compose.override.yml`, `config/Caddyfile.site` and `config/Caddyfile.global` are for the operator's changes, and stay.
- An image that the operator chose, such as one from another repository or the tag `latest`, stays in `.env`, so such an instance runs what that image holds. One built from source is built again, on the new release unless its build arguments name another base image. Extensions and skins that the operator installed stay too, and one that overrides a bundled one of another version is a warning.
- The sites of an instance are down while it restarts, but not while its images are downloaded or built. An instance for which nothing changed is not restarted. A move that an instance makes only once takes its sites down too: behind the edge, from MySQL 8 to MariaDB, and of MediaWiki to its own database account.
- At the end, the Canasta images that no instance on the host uses are removed, unless `--keep-images` is given.
- `--dry-run` changes no instance. Not covered: with the CLI installed through Docker, it still updates the CLI.
- Not covered: search indexes that Elasticsearch wrote, which OpenSearch cannot read. The wikis search the database until they are indexed again. An instance whose directory is missing is skipped with a message, but counted as upgraded.

## One instance that fails

- `upgrade` covers every instance, so an instance that fails must not hold back the others. A step that fails is recorded, the rest of that instance's steps are skipped, and the upgrade goes on with the next one.
- An error while a host is prepared for the HAProxy edge skips that host's instances, because they move behind the edge together. Instances on other hosts are upgraded. If a move fails and cannot be undone either, the summary says that the sites may be down.
- A fault that affects every instance is therefore reported once for each.
- The run ends with a summary: how many instances were upgraded, which were left stopped, and each one that failed or was skipped, with the reason. An instance with more than one failure counts once. The exit code is then 2, which also keeps a major upgrade from moving the CLI.
- An error while images are pruned, or a host that no longer answers then, is added to the summary and gives exit code 2, but no instance counts as failed for it. An image the runtime refuses to remove, because a container uses it, is left alone without a message.
- The full error is printed where it happens. The summary gives the step and one line. For a step whose output is hidden because it can hold passwords, it gives only the step: Ansible hands the hidden output to the code that handles the error.
- An instance that failed may have new files and old containers, or none if its restart failed. The next upgrade goes through its steps again. It restarts the instance only if something changed in that run, or if an upgrade stopped the instance and did not get it up again.

## An instance that an upgrade left down

- An upgrade that stops a running instance is responsible for starting it again. If that fails or is interrupted, the next upgrade starts the instance and finishes the steps that need it running, except once the move from MySQL 8 has emptied the data volume (see the last point). This covers each restart during an upgrade: the one onto the new images, the move from MySQL 8, and the move of MediaWiki to its own database account. It does not cover the move behind the HAProxy edge, which stops only Caddy.
- `.upgrade-incomplete` in the instance directory is how the next upgrade knows. It is written before the upgrade stops a running instance and removed once it is up again, so it also survives a killed run.
- An instance that is down without the marker is taken to have been stopped by its operator. It is left stopped. The move from MySQL 8 starts it to import the databases, then stops it again; if the move fails or is interrupted, it can be left running.
- An instance left stopped gets its new files, `.env` and downloaded images, but not the steps that need it running, and an image built from a `build:` service may still be on the old release. The summary therefore names it instead of counting it as upgraded, and says to upgrade again once it is started. That is no failure, so the exit code stays 0. One that also fails is named with the failures only.
- `canasta stop` removes the marker, also when the instance is already down. Stopping an instance another way, such as with `docker compose down`, does not, so the next upgrade starts it.
- `canasta start` and `canasta restart` keep the marker. The next upgrade restarts the instance once more, and finishes the steps.
- An instance whose custom image does not build stays down, and keeps the marker.
- The move from MySQL 8 to MariaDB empties the data volume before it imports the dump. If it ends in between, `mysql8_dump.sql` in the instance directory holds the only complete copy of the databases. `.mysql-migration-incomplete` beside it marks that state, and `canasta stop` keeps it. Until someone removes it, each upgrade neither starts nor stops the instance, does not dump again, and names the dump in the summary. To go on, start the instance, import the dump and delete both files.

## An image that cannot be downloaded

- The images are downloaded before anything of an instance changes, while it keeps running. If one can be neither downloaded nor found on the host, the instance is skipped with its `.env` and `docker-compose.yml` untouched, so it can still be restarted. It counts as failed.
- Every image counts that the instance's active services use, because any missing one can keep it from starting, and the images of the host's edge, and of its OpenSearch if the instance searches with it. A registry that fails for a small service therefore holds back the whole instance. To go on without that registry, load the image onto the host another way.
- An image that is on the host is enough, also when its download fails, unless its service has `pull_policy: always`, which Compose does not start without a download.
- The instances of a host that move behind the HAProxy edge download their images before that move, because it already replaces `docker-compose.yml`. They move together, so one missing image, or one that does not fit on the disk, holds back all of them. After the move, each instance is still refused when less than the minimum is free. It can be restarted then, since its images are there.
- The Canasta image is downloaded last, so that a tag that moves, such as `latest`, still names the image the instance runs if another image is missing. When several instances move together, this holds only for each one: an image that one of them downloaded stays when another lacks one.
- The prune at the end keeps the Canasta images that the run downloaded or found for an instance that was then held back, so that running the upgrade again does not download them again.
- Not covered: an instance built from source, whose build downloads its base image, and the images that the move from MySQL 8 uses. If Compose cannot list the images, only the Canasta image and those of the edge, its CrowdSec bouncer and OpenSearch are checked. A migration can also bring in a service that the early list does not have.

## What still ends the run

- Each host is checked just before its move behind the edge, before each of its instances, and before its images are pruned. A host that does not answer is skipped, and the summary names it.
- A connection lost in the middle of an instance ends the run, without a summary. Ansible stops at a host it cannot reach, and nothing in a playbook can catch that. The next upgrade skips the host if it is still away.
- Ansible treats a host where it cannot create its temporary directory the same way. A disk that fills up, or `~/.ansible/tmp` that is not writable, can therefore end the run as well, on the local host too.
