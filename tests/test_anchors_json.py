import json
from pathlib import Path

import yaml

from scripts.build_anchors import project_anchors

ROOT = Path(__file__).resolve().parent.parent


def test_manifest_detector_stamps_are_detector_ids_with_positive_integer_versions():
    manifest = yaml.safe_load((ROOT / "content" / "manifest.yaml").read_text(encoding="utf-8"))
    for group in manifest["groups"]:
        for entry in group["entries"]:
            for detector, version in entry.get("detectors", {}).items():
                assert isinstance(detector, str) and detector, entry["anchor"]
                assert type(version) is int and version >= 1, (entry["anchor"], detector)


def test_anchors_json_is_faithful_projection_of_manifest():
    manifest = yaml.safe_load((ROOT / "content" / "manifest.yaml").read_text(encoding="utf-8"))
    expected = {}
    for group in manifest["groups"]:
        for entry in group["entries"]:
            expected[entry["anchor"]] = (group["title"], entry["title"])

    anchors_path = ROOT / "anchors.json"
    anchors = json.loads(anchors_path.read_text(encoding="utf-8"))
    by_anchor = {obj["anchor"]: obj for obj in anchors}
    assert set(by_anchor) == set(expected)  # identical anchor set

    for anchor, (section, title) in expected.items():
        obj = by_anchor[anchor]
        assert obj["section"] == section
        assert obj["title"] == title
        assert isinstance(obj["keywords"], list)

    # a manifest entry's detectors map is mirrored verbatim, and only where it exists
    for group in manifest["groups"]:
        for entry in group["entries"]:
            assert by_anchor[entry["anchor"]].get("detectors") == entry.get("detectors")

    # the committed file must be exactly what build_anchors.py emits today —
    # catches drift without shelling out or rewriting the file at test time.
    assert project_anchors(manifest) == anchors
