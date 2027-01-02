# Jinja filters for Canasta image references.
#
# Loaded via the `filter_plugins` path in ansible.cfg (see canasta_crowdsec.py).

import os
import sys

import yaml

sys.path.insert(0, os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "..", "roles", "common", "module_utils"))

from canasta_edge_render import ACME_IMAGE, HAPROXY_IMAGE, SPOA_IMAGE
from canasta_image_pin import (
    CANASTA_REPOSITORY,
    base_image_for,
    is_release_up_to,
    predates_release_major,
    release_image,
    retarget_release_image,
)
from canasta_opensearch_render import IMAGE as OPENSEARCH_IMAGE


def canasta_release_version(image):
    """The version key (see canasta_image_pin.version_key) of a released
    Canasta image reference, or None for anything else: a custom
    repository, canasta-base, a named tag such as latest, or a digest."""
    pin = release_image(image)
    if pin is None or pin[0] != CANASTA_REPOSITORY:
        return None
    return pin[1]


def canasta_retarget_base_image(build_args, target_image):
    """Build args with every BASE_IMAGE that names a canasta or
    canasta-base release older than target_image moved to target_image's
    version in its own repository. Every other entry, and every other
    BASE_IMAGE value, is returned unchanged."""
    args = list(build_args or [])
    target = canasta_release_version(target_image)
    if target is None:
        return args
    result = []
    for arg in args:
        key, sep, value = str(arg).partition("=")
        if key == "BASE_IMAGE" and sep:
            pin = release_image(value)
            if pin is not None and pin[1] < target:
                arg = "BASE_IMAGE=" + retarget_release_image(
                    value, target_image)
        result.append(arg)
    return result


def _build_arg_key(arg):
    return str(arg).partition("=")[0]


def canasta_set_build_args(build_args, settings):
    """Build args with each KEY=VALUE in settings recorded for its KEY.

    A KEY already present keeps its position and takes the new value, and
    any later entry for it is dropped. A new KEY is appended. Within
    settings, the last value given for a KEY wins.
    """
    new = {}
    for setting in settings or []:
        new[_build_arg_key(setting)] = str(setting)
    result = []
    placed = set()
    for arg in build_args or []:
        key = _build_arg_key(arg)
        if key not in new:
            result.append(arg)
        elif key not in placed:
            result.append(new[key])
            placed.add(key)
    result.extend(value for key, value in new.items() if key not in placed)
    return result


def canasta_unset_build_args(build_args, keys):
    """Build args without any entry whose KEY is in keys."""
    drop = {str(key) for key in keys or []}
    return [arg for arg in build_args or [] if _build_arg_key(arg) not in drop]


def canasta_build_arg_keys(build_args):
    """The KEY of each build arg, in order."""
    return [_build_arg_key(arg) for arg in build_args or []]


# The services whose image the CLI sets through a .env key.
MANAGED_IMAGES = (("web", "CANASTA_IMAGE"), ("caddy", "CANASTA_CADDY_IMAGE"))


def canasta_override_upgrade_problems(text):
    """What in the text of an instance's docker-compose.override.yml would
    keep an upgrade from taking effect or the instance from starting after
    it, as sentences. Text that is empty or not a Compose mapping has none.

    An image the override gives a managed service wins over the .env key
    the upgrade moves, unless the override builds that image or names the
    key itself. The stack no longer defines an elasticsearch service, so
    one in the override either has no image, which Compose refuses, or
    runs an Elasticsearch nothing uses.
    """
    try:
        data = yaml.safe_load(text or "")
    except yaml.YAMLError:
        return []
    services = data.get("services") if isinstance(data, dict) else None
    if not isinstance(services, dict):
        return []
    problems = []
    for service, key in MANAGED_IMAGES:
        spec = services.get(service)
        if not isinstance(spec, dict) or "build" in spec:
            continue
        image = spec.get("image")
        if image and "${" + key not in str(image):
            problems.append(
                "docker-compose.override.yml sets the image of the %s service "
                "to %s, which overrides %s, so the upgrade would leave %s on "
                "that image. Remove the image line from the %s service."
                % (service, image, key, service, service))
    if "elasticsearch" in services:
        problems.append(
            "docker-compose.override.yml defines an elasticsearch service. "
            "Search runs on the host's OpenSearch, and the stack no longer "
            "defines that service, so it would keep the instance from "
            "starting or run an Elasticsearch nothing uses. Remove the "
            "elasticsearch service from the file.")
    return problems


def canasta_upgrade_images(config, canasta_image, search=False, crowdsec=False):
    """The images an instance needs to start on this release, as a list of
    {image, platform, always}. `config` is the text of the merged Compose
    configuration, or empty when it could not be read.

    An image a service builds, or never pulls, is left out. With `always`,
    Compose does not start the service unless the download succeeds. The
    bouncer's own image is replaced because its layer is rewritten only when the
    instance starts; an instance with `crowdsec` may not have that layer yet.
    That start also brings the host's edge in line, and its OpenSearch for an
    instance with `search`, and fails without their images.

    The Canasta image comes last, so that a tag that moves, such as latest,
    still names the image the instance runs if another one is missing. It is
    added for a web service that builds on it, since no service names it. It
    is None for an instance that keeps the images of its configuration."""
    services = (yaml.safe_load(config or "") or {}).get("services") or {}
    web = services.get("web") or {}
    built = {spec.get("image") for spec in services.values() if "build" in spec}
    spoa = SPOA_IMAGE.rpartition(":")[0] + ":"
    if crowdsec:
        services = {**services, "crowdsec-spoa": services.get(
            "crowdsec-spoa") or {"image": SPOA_IMAGE}}
    images = [(SPOA_IMAGE if spec["image"].startswith(spoa) else spec["image"], spec)
              for name, spec in services.items()
              if spec.get("image") and "build" not in spec
              and spec.get("pull_policy") != "never" and spec["image"] not in built]
    images += [(image, {}) for image in (HAPROXY_IMAGE, ACME_IMAGE)
               + ((OPENSEARCH_IMAGE,) if search else ())]
    own = [entry for entry in images if entry[0] == canasta_image]
    if canasta_image and not own and (
            "build" not in web or release_image(canasta_image) is not None):
        own = [(canasta_image, {})]
    result = []
    for image, spec in [e for e in images if e[0] != canasta_image] + own:
        entry = {"image": image, "platform": spec.get("platform") or "",
                 "always": spec.get("pull_policy") == "always"}
        if entry not in result:
            result.append(entry)
    return result


class FilterModule:
    def filters(self):
        return {
            "canasta_upgrade_images": canasta_upgrade_images,
            "canasta_override_upgrade_problems": canasta_override_upgrade_problems,
            "canasta_retarget_base_image": canasta_retarget_base_image,
            "canasta_retarget_release_image": retarget_release_image,
            "canasta_base_image_for": base_image_for,
            "canasta_predates_release_major": predates_release_major,
            "canasta_release_up_to": is_release_up_to,
            "canasta_is_release": lambda image: release_image(image) is not None,
            "canasta_set_build_args": canasta_set_build_args,
            "canasta_unset_build_args": canasta_unset_build_args,
            "canasta_build_arg_keys": canasta_build_arg_keys,
        }
