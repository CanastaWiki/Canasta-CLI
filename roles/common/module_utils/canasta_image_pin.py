# -*- coding: utf-8 -*-
"""Recognize the web image a CLI pins as its own default.

Only a version-shaped tag under the official repository is a pin a CLI
wrote: it follows the version of whichever CLI manages the host. A custom
repository, a local build, or a tag the operator chose (`latest`, a named
or dated tag) is a setting of its own.

A release pin names either the canasta image, the CLI's default, or the
canasta-base image an operator chose instead. Both follow the CLI's
version and keep their repository. canasta-base tags older than 3.6.0
come from the separate CanastaBase release line and are not pins.

A release version is X.Y.Z or a pre-release of it, X.Y.Z-<id>[.<id>...]
such as 5.0.0-rc.1, and versions order as semver orders them: a
pre-release comes before its release.
"""

from __future__ import absolute_import, division, print_function

import re

__metaclass__ = type

from canasta_env_quote import unquote_value

CLI_IMAGE_KEY = "CANASTA_IMAGE"
VERSION_PATTERN = r"[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z]+(?:\.[0-9A-Za-z]+)*)?"
CLI_IMAGE_PIN_PATTERN = r"^ghcr\.io/canastawiki/canasta:" + VERSION_PATTERN + "$"
_CLI_IMAGE_PIN = re.compile(CLI_IMAGE_PIN_PATTERN)
_VERSION = re.compile(r"^" + VERSION_PATTERN + "$")

CANASTA_REPOSITORY = "ghcr.io/canastawiki/canasta"
BASE_REPOSITORY = "ghcr.io/canastawiki/canasta-base"
_RELEASE = re.compile(
    r"^(ghcr\.io/canastawiki/canasta(?:-base)?):(" + VERSION_PATTERN + ")$")


def _unquote(value):
    return unquote_value(str(value or ""))


def version_key(version):
    """A sortable key for a release version, or None for anything else.

    The key is (major, minor, patch, pre). pre is (1,) for a release, and
    for a pre-release (0, ...) followed by one entry per identifier, with
    numeric identifiers before alphanumeric ones, so that 5.0.0-rc.1 <
    5.0.0-rc.2 < 5.0.0 < 5.0.1.
    """
    text = str(version or "").strip()
    if not _VERSION.match(text):
        return None
    core, _, pre = text.partition("-")
    major, minor, patch = (int(part) for part in core.split("."))
    if not pre:
        return (major, minor, patch, (1,))
    ids = tuple((0, int(i), "") if i.isdigit() else (1, 0, i)
                for i in pre.split("."))
    return (major, minor, patch, (0,) + ids)


_FIRST_SHARED_BASE_RELEASE = version_key("3.6.0")


def is_cli_image_pin(value):
    """Whether an image reference, quoted or not, is a CLI's own pin."""
    return bool(_CLI_IMAGE_PIN.match(_unquote(value)))


def release_image(value):
    """(repository, (major, minor, patch)) of a release pin, quoted or
    not, or None for anything else."""
    match = _RELEASE.match(_unquote(value))
    if not match:
        return None
    repository = match.group(1)
    version = version_key(match.group(2))
    if repository == BASE_REPOSITORY and version < _FIRST_SHARED_BASE_RELEASE:
        return None
    return repository, version


def retarget_release_image(value, target_image):
    """The release pin value moved to target_image's version, in its own
    repository; '' when value is not a release pin or target_image has
    no version tag."""
    pin = release_image(value)
    target = _RELEASE.match(_unquote(target_image))
    if pin is None or target is None:
        return ""
    return "%s:%s" % (pin[0], _unquote(target_image).rsplit(":", 1)[1])


def predates_release_major(value, target_image):
    """Whether value is a release pin of an older major release than
    target_image's."""
    pin = release_image(value)
    target = release_image(target_image)
    return bool(pin and target and pin[1][0] < target[1][0])


def is_release_up_to(value, version):
    """Whether value is a release pin of version or an earlier release."""
    pin = release_image(value)
    return bool(pin and pin[1] <= version_key(version))


def base_image_for(canasta_image):
    """The canasta-base image of the same release as a canasta image."""
    text = _unquote(canasta_image)
    if not text.startswith(CANASTA_REPOSITORY + ":"):
        return ""
    return BASE_REPOSITORY + text[len(CANASTA_REPOSITORY):]
