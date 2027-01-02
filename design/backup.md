# Backup, restore and purge

What Canasta guarantees, and why where that is not obvious. A change that breaks one of these is a bug, or needs this file changed with it. It covers the backup commands, restore, and which commands can run at the same time.

## One command at a time

- `backup create`, `backup purge`, `backup delete`, `backup restore`, `delete`, `start`, `stop`, `restart`, `rebuild`, the commands that change image build arguments, `config set`, `config unset`, `reconcile`, `add`, `remove`, `import`, `extension add` and `remove`, `skin add` and `remove`, `devmode enable` and `disable`, `gitops pull`, `gitops resolve` and `upgrade` never overlap on one instance. The second one is refused with exit code 4 and names the command in progress. It is refused rather than queued because a backup waiting on a stuck command could hang without anyone noticing, while a refused scheduled run is logged and followed by the next.
- This holds across controllers. The lock is on the instance's own host (`.canasta-lock` in the instance directory), because a scheduled backup runs there while a restore may be run from somewhere else.
- A lock never outlives its command. It is an flock, which the kernel releases when its holder ends, and its holder ends with the command, however that ends. For a remote instance the holder is a process on the instance's host, which also lets go when it has not heard from the controller for eleven minutes: the command's own connections survive a silence of ten.
- When the lock's connection is lost, for example because a laptop slept, the lock is taken again as soon as the host answers. If another command had it in the meantime, even if that one is done, the first one stops. An `upgrade` skips that instance instead, unless it is already working on it, because stopping would leave another instance half upgraded.
- `backup list`, `files`, `diff`, `check`, `unlock`, `init` and the schedule commands take no lock.
- A command that asks for confirmation takes the lock only once it is answered, so a question left open does not block a scheduled backup.
- `config set --no-restart` and `config unset --no-restart` are refused only during a restore, which replaces the file they write. While any other command holds the lock they go ahead without it, because a backup can take hours.
- `upgrade` locks every instance it covers when it starts, because the instances of a host may move behind the HAProxy edge together, and lets go of each one when it is done with it. It skips an instance it cannot lock, upgrades the others, and fails at the end naming the ones it skipped. A host whose instances are about to move behind the edge waits as a whole when one of them is busy.
- The backup a major upgrade takes locks every instance first, and the CLI does not move if one is busy.
- `backup create` and `backup restore` also refuse while a database dump, a database import, or a container that a killed run uses for restic or to copy files is still going. Dumps and imports run detached, so that they survive a dropped connection, and so they survive their command too. `start`, `stop` and `restart` are not refused then, so that a canceled backup does not keep an instance from being restarted. Detecting a dump or import needs `flock`, which macOS lacks.

## Backup

- When `backup create` succeeds, the repository holds a snapshot of every wiki: its database, the extra databases declared for it, and the instance's `config/`, `extensions/`, `skins/`, `images/`, `public_assets/` and `.env`. Where they exist, `my.cnf`, `docker-compose.override.yml`, `sidecars/` and the build files inside the instance directory that the compose files name are in it too.
- Not covered: everything else in the instance directory, such as a gitops instance's `.git` and `hosts/`, and data that is only in a container or in a volume other than the bundled database's, such as a sidecar's. Media files that a wiki keeps in object storage are not saved either. When an image is built with the instance directory as its context, only its Dockerfile is saved.
- The wikis stay up and can be edited meanwhile. The databases of one wiki are dumped in one transaction, so their InnoDB tables match each other. If that dump fails, each is dumped on its own. Different wikis, and the files, are saved at slightly different moments.
- The instance has to be running. A backup of a stopped one lacks its databases, and is `INCOMPLETE`.
- restic encrypts the repository with `RESTIC_PASSWORD`. The copy of `.env` in a snapshot cannot be read without that password, so the operator has to keep it somewhere else too. On a gitops instance, its git repository has the password too, encrypted with git-crypt.
- One database that cannot be dumped does not cost the others. The snapshot is saved, tagged `INCOMPLETE` and `missing-db:<name>`, and the command exits non-zero.
- A dump that is no longer there when restic is about to start counts as one that failed.
- A snapshot restic could not read every file for is kept, because the rest of it may be needed, and tagged `INCOMPLETE` and `missing-files`. The command names the files and exits non-zero.
- That tag is added after restic has saved the snapshot, because restic reports unreadable files only at the end. Tagging replaces the snapshot, so its ID changes, and the command shows the new one. It needs permission to delete from the repository. When the tag cannot be added, the command says that a partial snapshot which looks complete is in the repository, and how to remove it. A run killed between the two steps leaves such a snapshot without a message.
- An instance whose restore did not finish is not backed up. Its snapshot would look complete, and `-s latest` would pick it.
- Database dumps are removed from the instance directory after the snapshot, whether or not it succeeded. If they cannot be removed, the command says so, because they are full copies of the databases.

## Restore

- When `backup restore` succeeds, the databases and files in the snapshot are in place and the instance has been restarted with them. What the host keeps of its own is below.
- `config/`, `extensions/`, `skins/`, `images/` and `public_assets/` are replaced as a whole, so files added since the snapshot are gone. Of the rest, what the snapshot has is replaced, and what it lacks stays.
- Before it changes anything, a restore takes a safety snapshot, which can be restored like any other. `--skip-safety-backup` leaves that out.
- The instance has to be running. A restore of a stopped one fails before it changes anything. Not covered: with `--skip-safety-backup` it fails only after it has replaced the files. Starting the instance and running the restore again completes it.
- A snapshot can be restored on another host. After a full restore, the instance has the hostnames and the backup repository of the one that the snapshot was taken of. On a gitops instance they are rendered for this host instead, unless git-crypt is locked. The restore warns when `MW_SITE_FQDN` differs or is not known. Not covered: a repository that differs when `MW_SITE_FQDN` is the same, which is replaced without a warning.
- A restore that is refused, or that fails before it starts copying files, leaves the instance as it was.
- A restore does not stop edits, because MediaWiki's read-only mode also prevents login and breaks some extensions, and a wiki's settings can override it. An edit saved meanwhile can be lost, or make a database import fail. The operator closes the site first, at the HAProxy edge. A full restore replaces `config/` before it imports the databases, so a hold page or setting there does not last.
- `canasta list` and `canasta status` show a restore as running or as interrupted. It is running while it holds the instance's lock. That is looked up each time, because a killed restore could not correct a recorded state.
- Running an interrupted restore again completes it. Once the files and databases are in place, `canasta start` does, and restarts the instance first if its containers are still the ones from before the restore. If no restore can complete it, for example because its repository is lost, `canasta start --force` accepts the instance as it is, puts back this host's database password and backup schedule, and allows backups again, because no refusal may be permanent. It refuses while the interrupted restore's work still runs.
- An interrupted restore stays on record until another one completes it. One that fails or is killed before it changes anything leaves the earlier record, and the backup schedule and database password that were set aside, as they are. A `-w` restore is refused when the interrupted one covered other wikis and had begun to replace files or databases, because it would leave those half restored and clear the record. So is a restore of a snapshot that lacks a database the interrupted one had begun to replace. The record names those databases, and keeps them when a later restore is interrupted too.
- The host keeps its own database passwords and accounts, because they belong to its database server, which a restore does not replace. It keeps its own backup schedule, also one that is set or removed while a restore is unfinished. It keeps its `my.cnf` when the snapshot comes from another host, because that file is sized for the host's memory.
- `-w` changes only that wiki's databases, settings, images and public assets.
- A full restore refuses to remove wikis without `--allow-wiki-removal`. It compares the wiki IDs in the instance's `config/wikis.yaml` with the snapshot's, before the safety snapshot is taken, and names the wikis the snapshot lacks. With the flag it names their databases, which it leaves on the server.
- A snapshot without `config/wikis.yaml` counts as having no wikis. One whose `config/wikis.yaml` is not valid is refused even with the flag, because the restore would stop after replacing the files. An instance's own invalid file needs the flag, since nothing can be compared, and `--skip-safety-backup`, since the safety backup reads it too. An instance without the file has no wikis to lose, which is also the state an interrupted restore can leave, so running it again completes it. On a gitops-managed instance the repository can list a wiki that the snapshot lacks. It is then in `config/wikis.yaml` again after the restore, and restoring again needs the flag again.
- A full restore replaces the tables a snapshot has. Tables created since it was taken stay.
- The safety snapshot is marked like any other backup. It is tagged `missing-db:<name>` for every declared database it lacks, whether the database could not be dumped or does not exist, and the restore goes on, because it may be what repairs that database. One taken of a half-restored instance is tagged `INCOMPLETE` and `half-restored`. When restic could not read some files, the restore stops before it changes anything.
- An `INCOMPLETE` snapshot is refused without `--allow-incomplete`, and `-s latest` passes over it. The refusal says what the snapshot lacks. Databases it lacks are left as they are. Files it lacks are lost from the instance too, because the restore empties their directories first.

## Purge and delete

- `backup purge` removes the instance's snapshots that the retention policy does not keep, and `backup delete` removes one. Data that another snapshot uses stays. Neither changes the instance, and neither can be undone.
- `backup purge --dry-run` removes nothing.
- A snapshot is complete when it is neither `INCOMPLETE` nor a safety snapshot. Purge and delete share this rule (`backup_complete` in `filter_plugins/canasta_backup.py`).
- The instance's newest complete snapshot is never purged, whatever the retention policy says. Without it, nothing in the repository could bring everything back. Another instance's newer one does not take its place.
- `backup delete` refuses the only complete snapshot of an instance without `--force`, because the command also prunes, and an ID is easy to mistype. Another instance's complete snapshot in the same repository is no substitute, and another instance's only one is refused too. The command deletes by the full ID of the snapshot it checked, so a short ID or `latest` cannot come to mean another one.
- Each instance is meant to have a repository of its own, but purge also works in a shared one. It applies the retention policy only to the instance's own snapshots: those whose restic host is the instance's ID, a container ID, or an ID given with `--former-id`. It leaves all others alone, warns with their IDs and how many snapshots each has, and exits with 0. It does not refuse, because one old snapshot under an earlier ID would then stop every scheduled purge, and the repository would grow without anyone noticing. A dry run shows the same warning and result.
- When the repository holds no snapshot of the instance, purge removes nothing.
- A container ID (exactly 12 lowercase hexadecimal characters) is what older releases recorded as the host with Docker or Podman. Such snapshots count as the instance's own, so another instance's cannot be told apart, nor can those of an instance whose ID has that form. In a shared repository purge therefore includes them without a warning. A retention policy keeps them all the same: restic applies it to each host separately and keeps the newest snapshot of each, and every container ID is a host with one snapshot. They stay until `backup delete` removes them.
- A schedule can carry `--former-id`, because its purge leaves the snapshots of an earlier ID alone like any other.
- A scheduled purge runs only after a backup that exited with 0. A schedule without a retention policy never purges.
- The safety snapshot a restore takes counts toward retention and expires like any other.

## Schedule

- After `backup schedule set`, cron on the instance's own host runs `backup create` at the given times, also when the controller is off. With a retention policy, a purge follows.
- An instance has at most one backup schedule. Setting one replaces the one before it. `delete` removes it together with the containers, so it stays when `delete` only removes the registry entry (see `lifecycle.md`).
- `backup schedule remove` stops future runs. It keeps the snapshots, and a backup that is already running finishes. Not covered: a schedule that `canasta-docker` set and `canasta-native` removes, or the other way around, which stays in the crontab without a message.
- A scheduled run writes its output to `backup.log` in the instance directory. When it saves no snapshot, nothing else reports that. An `INCOMPLETE` one is also shown by `backup list`.

## Repository location

- `backup init` creates the repository that `.env` names. It refuses one that already exists, and leaves it as it is.
- A local repository must be an absolute path, with or without restic's `local:` prefix. Every command that runs restic refuses a relative one. restic runs in a container that is removed afterward, so `backup init` would report success for a repository that is already gone.

## Repository locks

- A stale lock that a killed restic left in the repository does not stop later runs. A command that finds the repository locked runs `restic unlock`, which removes only locks restic considers stale, and tries once more. A lock that is in use still refuses it.
- When a stale lock cannot be removed, the error says that the repository's credentials need permission to delete. Backups can go on working without that permission while every purge fails.
- A restic command that succeeds but writes to standard error, for example because it could not remove its own lock, is shown with a warning and still exits with 0. A lock left behind gets the same note about permission to delete, so the operator learns of it from the backup that left it, not from a later failed purge.

## Check

- `backup check` does not read the stored data unless `--read-data` is given, because that downloads the whole repository, which can take hours and cost money. It says that the data was not read, so that a passing check is not taken for proof that a backup can be restored.
- Either form exits non-zero and shows restic's explanation when restic finds an error.
- It takes no instance lock, but restic locks the repository exclusively for as long as it runs. A backup, purge, restore or listing that starts meanwhile fails, naming that lock. Nothing in the CLI limits how long a check may run.
