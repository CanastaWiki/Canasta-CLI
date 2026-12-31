# Jinja filters for backup snapshots: how a tag is stored, which snapshots
# are complete, which instance a snapshot belongs to, and which wikis a
# restore removes.
#
# `backup create -t <tag>` stores <tag>__on__<hostname>, so a tag the
# operator gives to a later command has to go through the same mapping to
# match the snapshots it names.
#
# Loaded via the `filter_plugins` path in ansible.cfg (see canasta_crowdsec.py).

import re
from collections import Counter

import yaml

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


def backup_own(snapshots, instance_id, former_ids=""):
    """The snapshots that are <instance_id>'s own.

    <former_ids> is a comma-separated list of IDs the instance had before.
    """
    former = {i.strip() for i in former_ids.split(",")}
    return [s for s in snapshots if _is_own(s, instance_id, former)]


def backup_host_counts(snapshots):
    """Each host of <snapshots> with how many it has, for a message."""
    counts = Counter(_host(s) for s in snapshots)
    return ["%s (%d snapshot%s)" % (host, n, "" if n == 1 else "s")
            for host, n in sorted(counts.items())]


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


def backup_wikis(text):
    """The wikis a wikis.yaml lists, or None when canasta_wikis_yaml could
    not read it either."""
    try:
        data = yaml.safe_load(text) or {}
    except (yaml.YAMLError, ValueError):
        return None
    wikis = data.get("wikis", []) if isinstance(data, dict) else None
    if not isinstance(wikis, list) or not all(
            isinstance(w, dict) and w.get("id")
            and isinstance(w.get("extra_databases") or [], list)
            for w in wikis):
        return None
    return wikis


def backup_wiki_ids(wikis):
    return [str(w["id"]) for w in wikis]


def _databases(wiki):
    names = [e.get("name") if isinstance(e, dict) else e
             for e in wiki.get("extra_databases") or []]
    return [str(n) for n in [wiki["id"], *names] if n]


def backup_databases(wikis, wiki=""):
    """The databases of <wikis>, or of <wiki> alone."""
    return list(dict.fromkeys(
        d for w in wikis or [] if wiki in ("", str(w["id"]))
        for d in _databases(w)))


def backup_databases_left(wikis, restored):
    """The databases of <wikis> that no wiki in <restored> uses."""
    used = {d for w in restored for d in _databases(w)}
    kept = set(backup_wiki_ids(restored))
    left = [d for w in wikis if str(w["id"]) not in kept
            for d in _databases(w) if d not in used]
    return list(dict.fromkeys(left))


class FilterModule:
    def filters(self):
        return {
            "backup_complete": backup_complete,
            "backup_databases": backup_databases,
            "backup_databases_left": backup_databases_left,
            "backup_find": backup_find,
            "backup_host_counts": backup_host_counts,
            "backup_only_complete_of": backup_only_complete_of,
            "backup_own": backup_own,
            "backup_stored_tag": backup_stored_tag,
            "backup_tag_match": backup_tag_match,
            "backup_wiki_ids": backup_wiki_ids,
            "backup_wikis": backup_wikis,
        }
