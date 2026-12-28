"""Audit local typing inputs without copying isolate data into the repository.

Run with the server environment, for example:
  PHYLO_LENS_PHYLOLIB_JAR=/path/to/phylolib.jar \
    .venv/bin/python scripts/audit-typing-dataset.py profiles.tsv metadata.tsv

JSON output contains aggregate counts and file hashes, never isolate IDs or
metadata values. Expected groups are computed from profiles, not a rendered tree.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import sys
from collections import Counter
from io import StringIO
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "code/server/src"))

from phylo_lens_server.data.phylolib import phylolib_profile_membership
from phylo_lens_server.data.typing_profiles import prepare_typing_profiles


def audit(profiles_path: Path, metadata_path: Path, join_column: str | None) -> dict:
    raw = profiles_path.read_bytes()
    prepared = prepare_typing_profiles(raw.decode("utf-8-sig"))
    groups = phylolib_profile_membership(prepared)
    ids = {row.identifier for row in prepared.rows}

    ancillary_raw = metadata_path.read_bytes()
    ancillary = csv.DictReader(
        StringIO(ancillary_raw.decode("utf-8-sig")), delimiter="\t"
    )
    key = join_column or prepared.header[0]
    if not ancillary.fieldnames or key not in ancillary.fieldnames:
        raise ValueError("Metadata does not contain the requested join column.")
    metadata = list(ancillary)
    if any(None in row or any(v is None for v in row.values()) for row in metadata):
        raise ValueError("Metadata rows must have the header's column count.")
    metadata_ids = [row[key].strip() for row in metadata]
    metadata_id_set = set(metadata_ids)
    sizes = Counter(len(members) for members in groups.values())
    return {
        "profiles_sha256": hashlib.sha256(raw).hexdigest(),
        "metadata_sha256": hashlib.sha256(ancillary_raw).hexdigest(),
        "policy": "phylolib_hamming_v1",
        "isolate_count": len(prepared.rows),
        "input_locus_count": len(prepared.loci),
        "expected_profile_node_count": len(groups),
        "expected_group_size_distribution": dict(sorted(sizes.items())),
        "expected_zero_distance_pair_count": sum(
            len(members) * (len(members) - 1) // 2 for members in groups.values()
        ),
        "metadata_row_count": len(metadata),
        "metadata_duplicate_ids": len(metadata_ids) - len(metadata_id_set),
        "metadata_blank_ids": sum(not value for value in metadata_ids),
        "isolates_without_metadata": len(ids - metadata_id_set),
        "metadata_ids_without_profiles": len(metadata_id_set - ids),
        "validation_scope": "PhyloLib profile equivalence and ancillary coverage; no tree or renderer validation",
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profiles", type=Path)
    parser.add_argument("metadata", type=Path)
    parser.add_argument("--join-column")
    args = parser.parse_args()
    print(json.dumps(audit(args.profiles, args.metadata, args.join_column), indent=2))


if __name__ == "__main__":
    main()
