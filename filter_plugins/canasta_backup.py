# Jinja filters for backup snapshots: how a tag is stored, which snapshots
# are complete, and which instance a snapshot belongs to.
#
# `backup create -t <tag>` stores <tag>__on__<hostname>, so a tag the
# operator gives to a later command has to go through the same mapping to
# match the snapshots it names.
#
# Loaded via the `filter_plugins` path in ansible.cfg (see canasta_crowdsec.py).

import re

HOST_SEPARATOR = "__on__"

# What `restic snapshots --json` lists as the host of a snapshot that an
# older release took with Docker or Podman: the random ID of the restic
# container.
CONTAINER_ID = re.compile(r"[0-9a-f]{12}")

NOT_COMPLETE_TAGS = {"INCOMPLETE", "safety-before-restore"}


def backup_stored_tag(tag, hostname):
    """The tag `backup create` stores for <tag> taken on <hostname>."""
    return "%s%s%s" % (tag, HOST_SEPARATOR, hostname)


def backup_tag_match(tag, hostname):
    """The stored tag an operator-given <tag> refers to on <hostname>.

    A tag already in stored form names its host itself and is used as is.
    """
    if HOST_SEPARATOR in tag:
        return tag
    return backup_stored_tag(tag, hostname)


def backup_complete(snapshots):
    """The snapshots that lack nothing, apart from safety snapshots."""
    return [s for s in snapshots
            if not NOT_COMPLETE_TAGS.intersection(s.get("tags") or [])]


def _host(snapshot):
    return snapshot.get("hostname") or "(no host recorded)"


def _is_own(snapshot, instance_id, former_ids=()):
    host = _host(snapshot)
    return (host == instance_id or host in former_ids
            or CONTAINER_ID.fullmatch(host) is not None)


def backup_foreign_hosts(snapshots, instance_id, former_ids=""):
    """The hosts of the snapshots that are not <instance_id>'s own.

    <former_ids> is a comma-separated list of IDs the instance had before.
    """
    former = {i.strip() for i in former_ids.split(",")}
    return sorted({_host(s) for s in snapshots
                   if not _is_own(s, instance_id, former)})


def backup_find(snapshots, spec):
    """The snapshots <spec> names to restic: an ID, the start of one, or
    `latest`, which is the newest whatever its host or tags."""
    if spec == "latest":
        return sorted(snapshots, key=lambda s: s["time"])[-1:]
    return [s for s in snapshots if spec and s["id"].startswith(spec)]


def backup_only_complete_of(snapshots, target, instance_id):
    """The instance that would have no complete snapshot left without
    <target>, or "".

    A snapshot of another instance is no substitute, so only those of the
    instance <target> belongs to count.
    """
    if _is_own(target, instance_id):
        owner = instance_id
        same = [s for s in snapshots if _is_own(s, instance_id)]
    else:
        owner = _host(target)
        same = [s for s in snapshots if _host(s) == owner]
    left = [s["id"] for s in backup_complete(same)]
    return owner if left == [target["id"]] else ""


class FilterModule:
    def filters(self):
        return {
            "backup_complete": backup_complete,
            "backup_find": backup_find,
            "backup_foreign_hosts": backup_foreign_hosts,
            "backup_only_complete_of": backup_only_complete_of,
            "backup_stored_tag": backup_stored_tag,
            "backup_tag_match": backup_tag_match,
        }
