"""Saved evidence remains verifiable independently of the current checkout."""

import hashlib
import io
import os
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from eval.scripts.artifacts import evidence
from eval.scripts.artifacts.evidence import EvidenceError


def test_product_recovery_requires_the_recorded_bytes(tmp_path, monkeypatch):
    campaign = tmp_path / "campaign"
    name = "code/server/src/model.py"
    source = campaign / "product-source" / name
    source.parent.mkdir(parents=True)
    source.write_bytes(b"edited")
    original = b"saved measurement source"
    manifest = {"product_source_sha256": {name: hashlib.sha256(original).hexdigest()}}

    archive = tmp_path / "evidence.tar.gz"
    monkeypatch.setattr(evidence, "archive_for", lambda _: archive)
    with pytest.raises(EvidenceError, match="Missing frozen product archive"):
        evidence.checked_product(campaign, manifest)

    with tarfile.open(archive, "w:gz") as stream:
        member = tarfile.TarInfo(
            f"eval/results/local/{campaign.name}/product-source/{name}"
        )
        member.size = len(original)
        stream.addfile(member, io.BytesIO(original))
    recovered = evidence.checked_product(campaign, manifest, tmp_path / "restored")
    assert (recovered / name).read_bytes() == original
    assert source.read_bytes() == b"edited"
    manifest["product_source_sha256"][name] = hashlib.sha256(b"wrong").hexdigest()
    with pytest.raises(EvidenceError, match="Frozen source hash differs"):
        evidence.checked_product(campaign, manifest)


def test_missing_grapetree_repetitions_still_fail_with_python_optimized():
    root = Path(__file__).resolve().parents[3]
    command = """
from eval.scripts.bioinformatics.validate import validate_matrix

manifest = {
    "conditions": [12500],
    "warmups": 1,
    "measured_repetitions": 3,
    "policy": {"stop_after_consecutive_failed_sizes": 2},
}
validate_matrix([], manifest)
"""
    result = subprocess.run(
        [sys.executable, "-O", "-c", command],
        env={**os.environ, "PYTHONPATH": str(root)},
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert "EvidenceError: Missing/duplicate matrix cells" in result.stderr
