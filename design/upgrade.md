# Upgrade

What Canasta guarantees, and why where that is not obvious. A change that breaks one of these is a bug, or needs this file changed with it.

This file covers failures during `canasta upgrade`. How upgrade locks instances, and the backup before a major upgrade, are in `backup.md`.

## One instance that fails

- `upgrade` covers every instance, so an instance that fails must not hold back the others. A step that fails is recorded, the rest of that instance's steps are skipped, and the upgrade goes on with the next one.
- An error while a host is prepared for the HAProxy edge skips that host's instances, because they move behind the edge together. Instances on other hosts are upgraded. If a move fails and cannot be undone either, the summary says that the sites may be down.
- A fault that affects every instance is therefore reported once for each.
- The run ends with a summary: how many instances were upgraded, and each one that failed or was skipped, with the reason. An instance with more than one failure counts once. The exit code is then 2, which also keeps a major upgrade from moving the CLI.
- An error while images are pruned, or a host that no longer answers then, is added to the summary and gives exit code 2, but no instance counts as failed for it. An image the runtime refuses to remove, because a container uses it, is left alone without a message.
- The full error is printed where it happens. The summary gives the step and one line. For a step whose output is hidden because it can hold passwords, it gives only the step: Ansible hands the hidden output to the code that handles the error.
- An instance that failed may have new files and old containers, or none if its restart failed. The next upgrade goes through its steps again. It restarts the instance only if it is running, and either something changed in that run or its last restart failed.

## What still ends the run

- Each host is checked just before its move behind the edge, before each of its instances, and before its images are pruned. A host that does not answer is skipped, and the summary names it.
- A connection lost in the middle of an instance ends the run, without a summary. Ansible stops at a host it cannot reach, and nothing in a playbook can catch that. The next upgrade skips the host if it is still away.
- Ansible treats a host where it cannot create its temporary directory the same way. A disk that fills up, or `~/.ansible/tmp` that is not writable, can therefore end the run as well, on the local host too.
