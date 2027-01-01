"""The prune at the end of an upgrade keeps the image that was downloaded for
an instance that was then held back. Its .env still names the old one."""

import os

import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.template import Templar, trust_as_template

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
OLD, NEW = ("ghcr.io/canastawiki/canasta:5.0.%d" % n for n in (4, 5))


def _pinned(**variables):
    with open(os.path.join(REPO_ROOT, "roles", "compose", "tasks",
                           "image_reclaim.yml")) as f:
        task = next(t for t in yaml.safe_load(f)
                    if t["name"] == "Collect the pinned image references")
    return Templar(loader=DataLoader(), variables={
        "_reclaim_pin_reads": {"results": [{"variables": {"CANASTA_IMAGE": OLD}}]},
        "_reclaim_image_keys": ["CANASTA_IMAGE"], **variables}).template(
            trust_as_template(task["ansible.builtin.set_fact"]["_reclaim_pinned"]))


def test_the_images_to_keep_join_the_pinned_ones():
    assert _pinned() == [OLD]
    assert sorted(_pinned(_reclaim_keep=[NEW, OLD])) == [OLD, NEW]


def test_the_upgrade_names_the_images_it_downloaded():
    with open(os.path.join(REPO_ROOT, "playbooks", "_prune_host.yml")) as f:
        block = next(t for t in yaml.safe_load(f)
                     if t["name"] == "Reclaim image storage on the host")
    assert "_upgrade_target_images" in block["block"][0]["vars"]["_reclaim_keep"]
