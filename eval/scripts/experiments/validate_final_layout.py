"""Reopen a saved layout in a separate interpreter using its frozen product."""

import importlib.util
import json
import sqlite3
import sys
from pathlib import Path

from eval.scripts.artifacts.evidence import read_json, require


def load_validator(path):
    spec = importlib.util.spec_from_file_location("retained_rq3_validator", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_dataset(source, path):
    if (source / "phylo_lens_server/pipeline/ingestion.py").is_file():
        from phylo_lens_server.domain.dataset import SourceFormat
        from phylo_lens_server.domain.preparation import PrepareInput
        from phylo_lens_server.pipeline.ingestion import ingest_dataset
        from phylo_lens_server.pipeline.lod import (
            rooted_depths,
            selected_depths,
            tree_adjacency,
        )
        from phylo_lens_server.repository.layout.sqlite_layout_repository import (
            SQLiteLayoutRepository,
        )

        dataset = ingest_dataset(
            PrepareInput(
                format=SourceFormat("newick"),
                dataset_name=path.stem,
                content=path.read_text(),
            )
        ).dataset
        store_class = SQLiteLayoutRepository
    else:
        from phylo_lens_server.data.normalizer import (
            NormalizeRequest,
            normalize_dataset,
        )
        from phylo_lens_server.pipeline.clustering import (
            rooted_depths,
            selected_depths,
            tree_adjacency,
        )
        from phylo_lens_server.repository.layout.sqlite_layout_repository import (
            PreparedLayoutStore,
        )

        dataset = normalize_dataset(
            NormalizeRequest(
                format="newick", dataset_name=path.stem, content=path.read_text()
            )
        ).dataset
        store_class = PreparedLayoutStore
    cuts = selected_depths(
        rooted_depths(tree_adjacency(dataset), dataset.technical_roots)
    )
    return dataset, cuts, store_class


def validate(product, dataset_path, database, validator_path, targets_path, version):
    # The retained oracle predates explicit evidence errors. It always runs
    # here in a fresh, unoptimized interpreter against the verified snapshot.
    require(__debug__, "The retained LoD oracle requires Python without -O")
    source = product / "code/server/src"
    sys.path.insert(0, str(source))
    validator = load_validator(validator_path)
    dataset, cuts, store_class = load_dataset(source, dataset_path)
    store = store_class(database.parent)
    hierarchy = validator.validate_rq3(dataset, store, version, cuts)
    with sqlite3.connect(database) as connection:
        for target in read_json(targets_path)["targets"]:
            cluster = target["cluster_id"]
            members = {
                row[0]
                for row in connection.execute(
                    "select node_id from cluster_members "
                    "where dataset_id=? and layout_version=? and cluster_id=?",
                    (dataset.dataset_id, version, cluster),
                )
            }
            require(
                len(members) == target["member_count"],
                f"Cluster count differs: {cluster}",
            )
            crossing = [
                edge
                for edge in dataset.edges
                if (edge.source in members) != (edge.target in members)
            ]
            require(len(crossing) == 1, f"Expected one boundary edge: {cluster}")
            outside = ({crossing[0].source, crossing[0].target} - members).pop()
            result = store.read_viewport(
                dataset_id=dataset.dataset_id,
                layout_version=version,
                xmin=None,
                xmax=None,
                ymin=None,
                ymax=None,
                cluster_id=cluster,
            )
            require(
                {node.node_id for node in result.nodes} == members | {outside},
                f"Expansion node IDs differ: {cluster}",
            )
            require(
                len(result.edges) == len(members),
                f"Expansion edge count differs: {cluster}",
            )
    return hierarchy


if __name__ == "__main__":
    *paths, version = sys.argv[1:]
    print(json.dumps(validate(*map(Path, paths), version)))
