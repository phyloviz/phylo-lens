import os
from itertools import combinations
from random import Random

import pytest
from fastapi.testclient import TestClient

from phylo_lens_server.data.distance_connections import patristic_pairs
from phylo_lens_server.data.phylolib import ENV_PHYLOLIB_JAR, phylolib_connections
from phylo_lens_server.data.typing_profiles import prepare_typing_profiles
from phylo_lens_server.domain.connections import ConnectionContext
from phylo_lens_server.domain.dataset import GraphEdge
from phylo_lens_server.http.graph.dependencies import get_prepared_layout_store
from phylo_lens_server.http.graph.schemas import NormalizeRequest
from phylo_lens_server.main import create_app
from phylo_lens_server.pipeline import layout
from phylo_lens_server.pipeline.ingestion import ingest_dataset
from phylo_lens_server.repository.layout.sqlite_layout_repository import (
    SQLiteLayoutRepository,
)
from phylo_lens_server.services.preparation import PreparationService


def path_oracle(nodes, edges, threshold):
    neighbors = {node: [] for node in nodes}
    for edge in edges:
        neighbors[edge.source].append((edge.target, edge.distance))
        neighbors[edge.target].append((edge.source, edge.distance))
    result = set()
    for source in nodes:
        stack = [(source, None, 0)]
        while stack:
            node, parent, distance = stack.pop()
            if source < node and distance <= threshold:
                result.add((source, node, distance))
            stack.extend(
                (other, node, distance + weight)
                for other, weight in neighbors[node]
                if other != parent
            )
    return result


@pytest.mark.parametrize("threshold", [0, 0.5, 2.5, 100])
def test_centroid_pairs_match_independent_tree_path_traversal(threshold):
    rng = Random(714)
    for count in [1, 2, 7, 31, 65]:
        ids = [f"n{i:03}" for i in range(count)]
        edges = tuple(
            GraphEdge(
                id=str(i),
                source=ids[rng.randrange(i)],
                target=ids[i],
                distance=rng.choice([0, 0.5, 1, 2.5]),
            )
            for i in range(1, count)
        )
        context = ConnectionContext(dict.fromkeys(ids, ids[0]), edges)
        pairs = list(patristic_pairs(context, frozenset(ids), threshold))
        assert len(pairs) == len(set(pairs))
        assert set(pairs) == path_oracle(ids, edges, threshold)


def test_radius_index_handles_deep_forests_and_named_nodes_without_recursion():
    ids = [f"n{i}" for i in range(6000)]
    edges = tuple(
        GraphEdge(id=str(i), source=ids[i - 1], target=ids[i], distance=1)
        for i in range(1, len(ids))
    )
    context = ConnectionContext(
        {**dict.fromkeys(ids, ids[0]), "isolated": "isolated"}, edges
    )
    assert list(
        patristic_pairs(context, frozenset([ids[0], ids[-1], "isolated"]), 5999)
    ) == [("n0", "n5999", 5999)]


@pytest.mark.skipif(not os.environ.get(ENV_PHYLOLIB_JAR), reason="Requires PhyloLib")
@pytest.mark.parametrize("threshold", [0, 1, 5, 20, 21, 999])
def test_allelic_block_candidates_match_full_hamming_with_component_scope(threshold):
    rng = Random(93)
    profiles = {
        str(i): tuple(rng.choice([None, 0, 1, 2]) for _ in range(20)) for i in range(35)
    }
    profiles["0"] = (1,) * 20
    profiles["near"] = (*profiles["0"][:-1], 2)
    owners = {node: str(i % 2) for i, node in enumerate(profiles)}
    owners["near"] = owners["0"]
    expected = {
        (
            a,
            b,
            float(
                sum(
                    x is None or y is None or x != y
                    for x, y in zip(profiles[a], profiles[b], strict=True)
                )
            ),
        )
        for a, b in combinations(sorted(profiles), 2)
        if owners[a] == owners[b]
        and sum(
            x is None or y is None or x != y
            for x, y in zip(profiles[a], profiles[b], strict=True)
        )
        <= threshold
    }
    header = "\t".join(["ID", *(f"L{i}" for i in range(20))])
    rows = [
        "\t".join([node, *("N" if value is None else str(value) for value in values)])
        for node, values in profiles.items()
    ]
    content = "\n".join([header, *rows])
    actual = phylolib_connections(
        prepare_typing_profiles(content), ConnectionContext(owners, ()), threshold, 1000
    )
    assert sorted(actual) == sorted(expected)


@pytest.fixture
def prepared_connections(tmp_path, monkeypatch):
    monkeypatch.setattr(
        layout,
        "compute_global_node_positions",
        lambda dataset, options: {
            node.id: (float(i), float(i % 3)) for i, node in enumerate(dataset.nodes)
        },
    )
    store = SQLiteLayoutRepository(tmp_path)
    app = create_app()
    app.dependency_overrides[get_prepared_layout_store] = lambda: store
    with TestClient(app) as client:

        def prepare(content, cutoff=None):
            dataset = ingest_dataset(
                NormalizeRequest(
                    format="newick", content=content, distance_cutoff=cutoff
                ).to_domain()
            ).dataset
            result = PreparationService(store).prepare_dataset(dataset)
            return {
                "dataset_id": dataset.dataset_id,
                "layout_version": result.artifacts.layout_version,
                "format": "newick",
                "content": content,
            }

        yield client, prepare


def test_api_adds_exact_named_path_links_and_never_rejoins_cut_components(
    prepared_connections,
):
    client, prepare = prepared_connections
    base = prepare("((a:1,b:1):1,c:3)root;")
    result = client.post("/api/graph/connections", json={**base, "threshold": 2})
    assert result.status_code == 200, result.text
    data = result.json()
    assert data["metric"] == "patristic"
    assert {(e["source"], e["target"], e["distance"]) for e in data["edges"]} == {
        ("a", "b", 2),
        ("a", "root", 2),
        ("b", "root", 2),
    }
    cut = prepare("((a:1,b:1):1,c:3)root;", 1)
    cut_result = client.post(
        "/api/graph/connections", json={**cut, "threshold": 100}
    ).json()
    assert all("c" not in (e["source"], e["target"]) for e in cut_result["edges"])
    assert all(
        "union" not in e["source"] and "union" not in e["target"]
        for e in cut_result["edges"]
    )


def test_api_reports_complete_failure_for_budget_missing_lengths_and_wrong_source(
    prepared_connections,
):
    client, prepare = prepared_connections
    base = prepare("((a:1,b:1):1,c:3)root;")
    limited = client.post(
        "/api/graph/connections", json={**base, "threshold": 100, "max_connections": 1}
    )
    assert limited.status_code == 422
    assert "No partial overlay" in limited.json()["detail"]
    assert "edges" not in limited.json()
    wrong = client.post(
        "/api/graph/connections",
        json={**base, "content": "(x:1,y:1)r;", "threshold": 2},
    )
    assert wrong.status_code == 422
    unknown = prepare("(a,b)root;")
    missing = client.post("/api/graph/connections", json={**unknown, "threshold": 2})
    assert missing.status_code == 422
    assert "known" in missing.json()["detail"]


def test_zero_length_paths_are_valid_connections(prepared_connections):
    client, prepare = prepared_connections
    base = prepare("(a:0,b:0);")
    result = client.post("/api/graph/connections", json={**base, "threshold": 0})
    assert result.status_code == 200
    assert [
        (e["source"], e["target"], e["distance"]) for e in result.json()["edges"]
    ] == [("a", "b", 0)]


@pytest.mark.skipif(not os.environ.get(ENV_PHYLOLIB_JAR), reason="Requires PhyloLib")
def test_allelic_query_uses_all_loci_from_the_prepared_profiles(tmp_path, monkeypatch):
    from pathlib import Path

    content = (
        Path(__file__).resolve().parents[3] / "examples/typing/missing-loci.tsv"
    ).read_text()
    monkeypatch.setattr(
        layout,
        "compute_global_node_positions",
        lambda dataset, options: {
            node.id: (float(i), 0.0) for i, node in enumerate(dataset.nodes)
        },
    )
    source = NormalizeRequest(
        dataset_name="typing", format="typing_data", content=content
    )
    dataset = ingest_dataset(source.to_domain()).dataset
    store = SQLiteLayoutRepository(tmp_path)
    preparation = PreparationService(store)
    result = preparation.prepare_dataset(dataset)
    app = create_app()
    app.dependency_overrides[get_prepared_layout_store] = lambda: store
    query = {
        "dataset_id": dataset.dataset_id,
        "layout_version": result.artifacts.layout_version,
        "format": "typing_data",
        "content": content,
        "threshold": 3,
    }
    with TestClient(app) as client:
        response = client.post("/api/graph/connections", json=query)
        assert response.status_code == 200, response.text
        assert response.json()["metric"] == "allelic"
        assert [
            (edge["source"], edge["target"], edge["distance"])
            for edge in response.json()["edges"]
        ] == [("iso_a", "iso_c", 3), ("iso_a", "iso_d", 3), ("iso_c", "iso_d", 3)]
        changed_allele = content.replace("iso-A\t1\t2\t0", "iso-A\t1\t2\t6")
        changed_dataset = ingest_dataset(
            source.model_copy(update={"content": changed_allele}).to_domain()
        ).dataset
        assert changed_dataset.nodes == dataset.nodes
        assert changed_dataset.edges == dataset.edges
        changed_version = preparation.prepare_dataset(
            changed_dataset
        ).artifacts.layout_version
        assert changed_version != query["layout_version"]
        mismatch = client.post(
            "/api/graph/connections", json={**query, "content": changed_allele}
        )
        assert mismatch.status_code == 422
        assert "does not match this prepared layout" in mismatch.json()["detail"]
        matched = client.post(
            "/api/graph/connections",
            json={
                **query,
                "layout_version": changed_version,
                "content": changed_allele,
            },
        )
        assert matched.status_code == 200, matched.text
        normalized = client.post(
            "/api/graph/connections",
            json={**query, "content": content.replace("\t0", "\t 0 ")},
        )
        assert normalized.status_code == 200, normalized.text
        assert normalized.json()["edges"] == response.json()["edges"]
        wrong_format = client.post(
            "/api/graph/connections",
            json={
                **query,
                "format": "newick",
                "content": "(iso_a:1,iso_c:2,iso_d:3)iso_b;",
            },
        )
        assert wrong_format.status_code == 422
        limited = client.post(
            "/api/graph/connections", json={**query, "max_connections": 1}
        )
        assert limited.status_code == 422
        assert "No partial overlay" in limited.json()["detail"]
        assert (
            client.post(
                "/api/graph/connections", json={**query, "threshold": 2}
            ).json()["edges"]
            == []
        )
        assert (
            client.post(
                "/api/graph/connections", json={**query, "threshold": 1.5}
            ).status_code
            == 422
        )


def test_decimal_path_equality_is_not_lost_to_binary_roundoff(prepared_connections):
    client, prepare = prepared_connections
    base = prepare("(a:0.1,b:0.2);")
    result = client.post("/api/graph/connections", json={**base, "threshold": 0.3})
    assert result.status_code == 200
    assert [
        (e["source"], e["target"], e["distance"]) for e in result.json()["edges"]
    ] == [("a", "b", 0.3)]
    mixed = prepare("(a:0.05,(b:0.05)middle:1e-30);")
    result = client.post("/api/graph/connections", json={**mixed, "threshold": 0.1})
    assert result.status_code == 200
    pairs = {(edge["source"], edge["target"]) for edge in result.json()["edges"]}
    assert ("a", "middle") in pairs
    assert ("a", "b") not in pairs
