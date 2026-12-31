"""Independent fixture and failure-policy checks for the GrapeTree supplement."""

from copy import deepcopy

import pytest

from eval.scripts.artifacts.evidence import EvidenceError

from eval.scripts.bioinformatics.validate import (
    summarize,
    validate_matrix,
    validate_raster,
)
from eval.scripts.bioinformatics.protocol import parse_fullmst


def test_fully_labelled_mst_preserves_weighted_structure_and_exposes_native_id_loss():
    parsed = parse_fullmst("((A:0,B:2)INTERNAL:3,C:4)ROOT;")
    assert parsed["labels"] == ["ROOT", "INTERNAL", "A", "B", "C"]
    assert parsed["leaf_labels"] == ["A", "B", "C"]
    assert parsed["native_ids"] == ["_hypo_0", "_hypo_1", "A", "B", "C"]
    assert parsed["edges"] == [(0, 1, 3.0), (1, 2, 0.0), (1, 3, 2.0), (0, 4, 4.0)]


@pytest.mark.parametrize(
    "text",
    [
        "(A:1,A:2)ROOT;",
        "(A:1,B:2);",
        "(A:nan,B:2)ROOT;",
        "(A:1,B)ROOT;",
        "(A:1,B:2)ROOT;C;",
        "(A:-1,B:2)ROOT;",
    ],
)
def test_controlled_fixture_reader_rejects_ambiguous_or_invalid_sources(text):
    with pytest.raises(ValueError):
        parse_fullmst(text)


def matrix():
    manifest = {
        "conditions": [12500, 25000, 37500],
        "warmups": 1,
        "measured_repetitions": 3,
        "policy": {
            "visual_timeout_ms": 120000,
            "stop_after_consecutive_failed_sizes": 2,
        },
    }
    rows = [
        {
            "tool": "grapetree",
            "nodes": nodes,
            "warmup": rep == 0,
            "repetition": rep,
            "status": "success",
            "elapsed_ms": 1000 + rep,
            "error": None,
        }
        for nodes in manifest["conditions"]
        for rep in range(4)
    ]
    return manifest, rows


def test_validation_rejects_missing_repetitions_and_excludes_warmups():
    manifest, rows = matrix()
    validate_matrix(rows, manifest)
    rows[0]["elapsed_ms"] = 100000
    assert summarize(rows)[0]["median_ms"] == 1002
    with pytest.raises(EvidenceError, match="Missing/duplicate"):
        validate_matrix(rows[:-1], manifest)


def test_scaling_stop_retains_triggering_failures_and_only_then_skips():
    manifest, rows = matrix()
    for row in rows:
        row.update(status="failure", elapsed_ms=None, error="Native import failed")
        if row["nodes"] == 37500:
            row.update(status="skipped_scaling_stop", error="Scaling stop")
    validate_matrix(rows, manifest)
    assert summarize(rows)[0]["failures"] == 3
    assert summarize(rows)[2]["skipped"] == 3
    invalid = deepcopy(rows)
    invalid[4]["status"] = "skipped_scaling_stop"
    with pytest.raises(EvidenceError, match="scaling-stop"):
        validate_matrix(invalid, manifest)


def test_warmup_failures_do_not_trigger_scaling_stop():
    manifest, rows = matrix()
    for row in rows:
        if row["warmup"]:
            row.update(status="failure", elapsed_ms=None, error="Warmup failed")
    validate_matrix(rows, manifest)
    assert all(group["success"] == 3 for group in summarize(rows))


def test_saved_raster_audit_rejects_background_and_localized_marks(tmp_path):
    image_module = pytest.importorskip("PIL.Image")
    image = image_module.new("RGBA", (32, 24), "white")
    path = tmp_path / "timed-tree.png"
    policy = {
        "width": 32,
        "height": 24,
        "minimum_ink_pixels": 12,
        "minimum_spatial_bins": 3,
    }
    image.save(path)
    with pytest.raises(EvidenceError, match="blank"):
        validate_raster(path, policy)
    image.putpixel((10, 10), (0, 0, 0, 255))
    image.save(path)
    assert not validate_raster(path, policy)["valid"]
    for i in range(24):
        image.putpixel((i, i), (0, 0, 0, 255))
    image.save(path)
    assert validate_raster(path, policy)["valid"]
