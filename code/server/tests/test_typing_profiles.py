import csv
import json
import os
from hashlib import sha256
from io import StringIO
from pathlib import Path

import pytest

from phylo_lens_server.data.parsers import ParseError, parse_newick_forest
from phylo_lens_server.data.phylolib import RootedTypingForest
from phylo_lens_server.data.typing_profiles import (
    collapse_profile_graph,
    prepare_typing_profiles,
    select_goeburst_root,
    select_goeburst_roots,
    validate_goeburst_tree,
)
from phylo_lens_server.domain.identity import layout_version_for_dataset
from phylo_lens_server.http.graph.schemas import NormalizeRequest
from phylo_lens_server.pipeline.ingestion import ingest_dataset
from tests.support.phylolib import fixture_representatives

FIXTURES = Path(__file__).resolve().parents[3] / "examples" / "typing"


@pytest.mark.skipif(
    not os.environ.get("PHYLO_LENS_PHYLOLIB_JAR"),
    reason="Requires the pinned PhyloLib JAR",
)
@pytest.mark.parametrize(
    "content",
    [
        "ID\t1\nA\t 0 \nB\tN\nC\t - \n",
        "ID\t1\t2\nA\t0\t5\nB\tN\t5\nC\t-\t5\n",
    ],
    ids=["one-locus", "numeric-header"],
)
def test_phylolib_infers_and_queries_profiles_without_cli_header_heuristics(content):
    from phylo_lens_server.data import phylolib
    from phylo_lens_server.domain.connections import ConnectionContext

    profiles = prepare_typing_profiles(content)
    tree = phylolib.typing_profiles_to_rooted_forest(profiles)
    assert set(tree.forest.nodes) == {"a", "b", "c"}
    assert [edge.distance for edge in tree.forest.edges] == [1, 1]
    context = ConnectionContext(dict.fromkeys(tree.forest.nodes, "component"), ())
    assert sorted(phylolib.phylolib_connections(profiles, context, 1, 3)) == [
        ("a", "b", 1),
        ("a", "c", 1),
        ("b", "c", 1),
    ]


@pytest.mark.skipif(
    not os.environ.get("PHYLO_LENS_PHYLOLIB_JAR"),
    reason="Requires the pinned PhyloLib JAR",
)
def test_ingestion_rejects_an_allele_outside_the_backend_range():
    with pytest.raises(ParseError, match=r"profile row 3, locus L1"):
        ingest_dataset(
            NormalizeRequest(
                format="typing_data", content=f"ID\tL1\nA\tN\nB\t{2**31}\n"
            ).to_domain()
        )


def _typing_tree(profiles, newick: str, root: str) -> RootedTypingForest:
    parsed = parse_newick_forest(newick)
    membership = profiles.membership(fixture_representatives(profiles))
    distinct = collapse_profile_graph(parsed, membership)
    validate_goeburst_tree(distinct, membership)
    return RootedTypingForest(distinct, (root,), membership)


def _root_from_matrix(tmp_path, content: str, matrix: str) -> str:
    profiles = prepare_typing_profiles(content)
    path = tmp_path / "matrix.txt"
    path.write_text(matrix, encoding="utf-8")
    return select_goeburst_root(
        path, profiles, profiles.membership(fixture_representatives(profiles))
    )


def test_zero_allele_fixture_preserves_all_loci_and_expected_distances() -> None:
    expected = json.loads((FIXTURES / "missing-loci.expected.json").read_text())
    prepared = prepare_typing_profiles((FIXTURES / "missing-loci.tsv").read_text())
    assert list(prepared.loci) == expected["loci"]
    rows = list(csv.reader(StringIO(prepared.content), delimiter="\t"))[1:]
    assert [row[0] for row in rows] == expected["ids"]
    # Independent, hand-checkable Hamming oracle, not the production algorithm.
    distances = [
        [
            sum(a != b for a, b in zip(left[1:], right[1:], strict=True))
            for right in rows
        ]
        for left in rows
    ]
    assert distances == expected["distance_matrix"]
    assert [
        [member.original_id for member in members]
        for members in prepared.membership(fixture_representatives(prepared)).values()
    ] == expected["profile_groups"]
    assert len(rows) == 4  # Preserve IDs and frequency before goeBURST.


def test_normalizer_sends_every_locus_and_records_delegated_policy(monkeypatch) -> None:
    received = []

    def convert(profiles, options=None):
        received.append(profiles.algorithm_content)
        return _typing_tree(profiles, "((iso-A:1,iso-C:2)iso-B:3)iso-D;", "iso_b")

    monkeypatch.setattr(
        "phylo_lens_server.pipeline.ingestion.typing_profiles_to_rooted_forest", convert
    )
    result = ingest_dataset(
        NormalizeRequest(
            format="typing_data",
            content=(FIXTURES / "missing-loci.tsv").read_text(),
            ancillary_data={
                "format": "tsv",
                "join_column": "ID",
                "content": (FIXTURES / "missing-loci-ancillary.tsv").read_text(),
            },
        ).to_domain()
    )
    assert received == [
        (
            "ID\tL1\tL2\tL3\tL4\niso_a\t1\t2\t0\t5\niso_b\t1\t2\t7\t5\n"
            "iso_c\t1\t3\t7\t0\niso_d\t2\t3\t8\t5\n"
        )
    ]
    assert json.loads(result.dataset.source.provenance) == {
        "typing_missing_loci_policy": "phylolib_hamming_v1",
        "loci": ["L1", "L2", "L3", "L4"],
        "typing_profiles_sha256": sha256(received[0].encode("utf-8")).hexdigest(),
    }
    assert len(result.dataset.ancillary_rows_by_node_id) == 4
    assert result.warnings == ()


def test_complete_profiles_preserve_submitted_values_and_ids() -> None:
    content = "ID\tL1\tL2\n001\t01\t2\n002\t1\t2\n"
    prepared = prepare_typing_profiles(content)
    assert prepared.content == content


def test_tsv_normalizes_surrounding_whitespace_and_preserves_every_locus() -> None:
    prepared = prepare_typing_profiles(
        "\ufeff ID \t L1 \tL2\r\n A \t1\t 0 \r\nB\t2\t \r\n"
    )
    assert prepared.algorithm_content == "ID\tL1\tL2\na\t1\t0\nb\t2\t\n"


def test_zero_identifier_is_not_a_missing_allele() -> None:
    assert prepare_typing_profiles("ID\tL1\n0\t1\n").content == "ID\tL1\n0\t1\n"


@pytest.mark.parametrize("missing", ["", "-", "N", "  ", " N "])
def test_missing_tokens_have_one_representation(missing) -> None:
    content = f"ID\tL1\tL2\nA\t1\t{missing}\nB\t1\t{missing}\n"
    prepared = prepare_typing_profiles(content)
    assert [row.alleles for row in prepared.rows] == [("1", None), ("1", None)]
    assert prepared.algorithm_content == "ID\tL1\tL2\na\t1\t\nb\t1\t\n"
    assert prepared.loci == ("L1", "L2")


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("", "requires a TSV header"),
        ("ID\tL1\n", "requires a TSV header"),
        ("ID,L1\nA,1\n", "requires a TSV header"),
        ("ID\tL1\tL1\nA\t1\t2\n", "unique"),
        ("ID\t\nA\t1\n", "non-empty"),
        ("ID\tL1\nA\t1\t2\n", "expected 2"),
        ("ID\tL1\nA\n", "expected 2"),
        ("ID\tL1\n\t1\n", "empty identifier"),
        ("ID\tL1\nA\t1\nA\t2\n", "Duplicate"),
        ('ID\tL1\nA\t"1\t2"\n', "embedded tab"),
        ("ID\tL1\nA\t1_2\n", "nonnegative decimal allele ID"),
        ("ID\tL1\nA\t-1\n", "nonnegative decimal allele ID"),
    ],
)
def test_invalid_profiles_fail_before_phylolib(monkeypatch, content, message) -> None:
    def unexpected_call(*args, **kwargs):
        pytest.fail("Invalid profiles must not reach PhyloLib")

    monkeypatch.setattr(
        "phylo_lens_server.pipeline.ingestion.typing_profiles_to_rooted_forest",
        unexpected_call,
    )
    if not content:
        with pytest.raises(ParseError, match=message):
            prepare_typing_profiles(content)
        return
    with pytest.raises(ParseError, match=message):
        ingest_dataset(
            NormalizeRequest(format="typing_data", content=content).to_domain()
        )


def test_newick_zero_length_branches_are_not_filtered() -> None:
    result = ingest_dataset(
        NormalizeRequest(format="newick", content="(A:0,B:1)R;").to_domain()
    )
    assert len(result.dataset.nodes) == 3
    assert sorted(edge.distance for edge in result.dataset.edges) == [0, 1]
    assert result.dataset.source.provenance is None


def test_direct_newick_preserves_serialized_roots_and_anonymous_nodes() -> None:
    result = ingest_dataset(
        NormalizeRequest(format="newick", content="(A:1,B:1);(C:1,D:1)R;").to_domain()
    )
    assert len(result.dataset.technical_roots) == 2
    assert result.dataset.technical_roots[0].endswith("union_1")
    assert result.dataset.technical_roots[1] == "r"
    assert result.dataset.source.rooting_strategy == "newick-component-root-v1"


def test_goeburst_root_uses_all_profile_distances_not_mst_degree(tmp_path) -> None:
    # Every profile has two SLVs and one DLV. A is first in the input, even
    # though it is a leaf of the MST and the serialized Newick root is B.
    assert (
        _root_from_matrix(
            tmp_path,
            "ID\tL1\tL2\nA\t1\t1\nB\t1\t2\nC\t2\t2\nD\t2\t1\n",
            "4\nd\nc\t1\nb\t2\t1\na\t1\t2\t1\n",
        )
        == "a"
    )


def test_goeburst_root_prioritizes_slv_count_over_input_order(tmp_path) -> None:
    # D has three SLVs (B, C, E); it is neither first in the input nor
    # the Newick root.
    assert (
        _root_from_matrix(
            tmp_path,
            "ID\tL1\tL2\tL3\nA\t1\t1\t1\nB\t1\t1\t2\nC\t1\t2\t1\nD\t1\t2\t2\nE\t2\t2\t2\n",
            "5\na\nb\t1\nc\t1\t2\nd\t2\t1\t1\ne\t3\t2\t2\t1\n",
        )
        == "d"
    )


def test_typing_layout_ignores_newick_serialization_root(monkeypatch) -> None:
    content = "ID\tL1\tL2\nA\t1\t1\nB\t1\t2\nC\t2\t2\nD\t2\t1\n"

    def convert_first(profiles, options=None):
        return _typing_tree(profiles, "(A:1,(D:1)C:1)B;", "a")

    monkeypatch.setattr(
        "phylo_lens_server.pipeline.ingestion.typing_profiles_to_rooted_forest",
        convert_first,
    )
    first = ingest_dataset(
        NormalizeRequest(format="typing_data", content=content).to_domain()
    ).dataset
    monkeypatch.setattr(
        "phylo_lens_server.pipeline.ingestion.typing_profiles_to_rooted_forest",
        lambda profiles, options=None: _typing_tree(profiles, "((A:1)B:1,D:1)C;", "a"),
    )
    second = ingest_dataset(
        NormalizeRequest(format="typing_data", content=content).to_domain()
    ).dataset
    assert first.technical_roots == second.technical_roots == ("a",)
    assert first.edges == second.edges
    assert layout_version_for_dataset(first) == layout_version_for_dataset(second)


def test_duplicate_profile_first_occurrence_breaks_final_lv_tie(monkeypatch) -> None:
    # Z appears first but shares A's profile; A is the canonical node ID.
    content = "ID\tL1\tL2\nZ\t1\t1\nB\t1\t2\nC\t2\t2\nD\t2\t1\nA\t1\t1\n"
    monkeypatch.setattr(
        "phylo_lens_server.pipeline.ingestion.typing_profiles_to_rooted_forest",
        lambda profiles, options=None: _typing_tree(
            profiles, "((Z:0)A:1,(D:1)C:1)B;", "a"
        ),
    )
    dataset = ingest_dataset(
        NormalizeRequest(format="typing_data", content=content).to_domain()
    ).dataset
    assert dataset.technical_roots == ("a",)
    assert {node.id for node in dataset.nodes} == {"a", "b", "c", "d"}


def test_goeburst_root_breaks_slv_ties_using_dlv_counts(tmp_path) -> None:
    # A, B and D each have two SLVs; A alone has two DLVs.
    assert (
        _root_from_matrix(
            tmp_path,
            "ID\tL1\tL2\tL3\nB\t1\t2\t1\nC\t1\t2\t2\nD\t2\t1\t1\nE\t2\t1\t2\nA\t1\t1\t1\n",
            "5\nb\nc\t1\nd\t2\t3\ne\t3\t2\t1\na\t1\t2\t1\t2\n",
        )
        == "a"
    )


def test_duplicate_profiles_count_once_and_use_first_input_occurrence(tmp_path) -> None:
    # Matrix rows need not follow typing order; Z and A are one distinct profile.
    matrix = "5\nd\nc\t1\nb\t2\t1\na\t1\t2\t1\nz\t1\t2\t1\t0\n"
    content = "ID\tL1\tL2\nZ\t1\t1\nB\t1\t2\nC\t2\t2\nD\t2\t1\nA\t1\t1\n"
    assert _root_from_matrix(tmp_path, content, matrix) == "a"
    reordered = "ID\tL1\tL2\nB\t1\t2\nZ\t1\t1\nC\t2\t2\nD\t2\t1\nA\t1\t1\n"
    assert _root_from_matrix(tmp_path, reordered, matrix) == "b"


@pytest.mark.parametrize(("first", "root"), [("Z", "a"), ("B", "b")])
def test_representative_matrix_retains_original_isolate_tie_order(
    tmp_path, first, root
):
    # A is the representative, but its first isolate Z appears earlier than A.
    rows = {"Z": "1\t1", "B": "1\t2", "C": "2\t2", "D": "2\t1", "A": "1\t1"}
    order = [first, *(node for node in rows if node != first)]
    profiles = prepare_typing_profiles(
        "ID\tL1\tL2\n" + "".join(f"{node}\t{rows[node]}\n" for node in order)
    )
    path = tmp_path / "matrix.txt"
    path.write_text("4\nd\nc\t1\nb\t2\t1\na\t1\t2\t1\n")
    membership = profiles.membership(fixture_representatives(profiles))
    assert select_goeburst_roots(
        path, profiles, membership, max_level=1, matrix_ids=membership.keys()
    ) == (root,)


def test_profile_membership_is_immutable_and_belongs_to_its_input():
    profiles = prepare_typing_profiles("ID\tL1\nZ/01\t1\nA.02\t1\nB\t2\n")
    membership = profiles.membership(fixture_representatives(profiles))
    assert membership == {
        "a_02": (("A.02", "a_02"), ("Z/01", "z_01")),
        "b": (("B", "b"),),
    }
    with pytest.raises(TypeError):
        membership["b"] = ()
    assert prepare_typing_profiles("ID\tL1\nB\t3\n").membership({"b": "b"}) == {
        "b": (("B", "b"),)
    }
    assert profiles.membership(fixture_representatives(profiles)) == membership


def test_goeburst_root_rejects_incomplete_matrix(tmp_path) -> None:
    with pytest.raises(ParseError, match="matrix omitted typing profiles"):
        _root_from_matrix(tmp_path, "ID\tL1\nA\t1\nB\t2\n", "2\na\n")


def test_typing_rejects_newick_serialization_junction(monkeypatch) -> None:
    monkeypatch.setattr(
        "phylo_lens_server.pipeline.ingestion.typing_profiles_to_rooted_forest",
        lambda profiles, options=None: _typing_tree(profiles, "(A:1,B:1);", "a"),
    )
    with pytest.raises(ParseError, match="not typing profiles"):
        ingest_dataset(
            NormalizeRequest(
                format="typing_data", content="ID\tL1\nA\t1\nB\t2\n"
            ).to_domain()
        )


def test_typing_rejects_anonymous_node_even_if_generated_id_matches_profile(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        "phylo_lens_server.pipeline.ingestion.typing_profiles_to_rooted_forest",
        lambda profiles, options=None: _typing_tree(profiles, "((:1,A:1)B:1)C;", "a"),
    )
    with pytest.raises(ParseError, match="not typing profiles"):
        ingest_dataset(
            NormalizeRequest(
                format="typing_data",
                content="ID\tL1\nleaf_1\t1\nA\t2\nB\t3\nC\t4\n",
            ).to_domain()
        )


def test_typing_rejects_a_disconnected_full_mst(monkeypatch) -> None:
    monkeypatch.setattr(
        "phylo_lens_server.pipeline.ingestion.typing_profiles_to_rooted_forest",
        lambda profiles, options=None: _typing_tree(profiles, "A;B;", "a"),
    )
    with pytest.raises(ParseError, match="one connected profile tree"):
        ingest_dataset(
            NormalizeRequest(
                format="typing_data", content="ID\tL1\nA\t1\nB\t2\n"
            ).to_domain()
        )


@pytest.mark.skipif(
    not os.environ.get("PHYLO_LENS_PHYLOLIB_JAR"),
    reason="Requires the pinned PhyloLib JAR",
)
@pytest.mark.parametrize("bounded", [False, True])
@pytest.mark.parametrize(
    ("content", "expected_pairs", "expected_groups"),
    [
        (
            (FIXTURES / "missing-loci.tsv").read_text(),
            {
                ("iso_a", "iso_b"): 1,
                ("iso_a", "iso_c"): 3,
                ("iso_a", "iso_d"): 3,
                ("iso_b", "iso_c"): 2,
                ("iso_b", "iso_d"): 3,
                ("iso_c", "iso_d"): 3,
            },
            {
                "iso_a": ("iso-A",),
                "iso_b": ("iso-B",),
                "iso_c": ("iso-C",),
                "iso_d": ("iso-D",),
            },
        ),
        (
            "ID\tL1\tL2\nA\t01\tN\nB\t1\tN\nC\t1\t\nD\t1\t-\nF\t01\t00\nE\t1\t0\nG\t2\t0\n",
            {
                ("a", "b"): 1,
                ("a", "c"): 1,
                ("a", "d"): 1,
                ("a", "e"): 1,
                ("a", "f"): 1,
                ("a", "g"): 2,
                ("b", "c"): 1,
                ("b", "d"): 1,
                ("b", "e"): 1,
                ("b", "f"): 1,
                ("b", "g"): 2,
                ("c", "d"): 1,
                ("c", "e"): 1,
                ("c", "f"): 1,
                ("c", "g"): 2,
                ("d", "e"): 1,
                ("d", "f"): 1,
                ("d", "g"): 2,
                ("e", "f"): 0,
                ("e", "g"): 1,
                ("f", "g"): 1,
            },
            {
                "a": ("A",),
                "b": ("B",),
                "c": ("C",),
                "d": ("D",),
                "e": ("E", "F"),
                "g": ("G",),
            },
        ),
    ],
)
def test_real_phylolib_preserves_loci_membership_and_overlay_distances(
    tmp_path, content, expected_pairs, expected_groups, bounded
):
    from phylo_lens_server.data import phylolib
    from phylo_lens_server.domain.connections import ConnectionContext
    from phylo_lens_server.domain.typing import GoeBurstOptions

    prepared = prepare_typing_profiles(content)
    source = tmp_path / "profiles.tsv"
    matrix = tmp_path / "matrix.tsv"
    source.write_text(prepared.algorithm_content)
    phylolib._run_phylolib_cli(
        ["distance", "hamming", f"--dataset=ml:{source}", f"--out=symmetric:{matrix}"],
        failure_reason=phylolib.TYPING_PHYLOLIB_DISTANCE_FAILED,
        failure_message=phylolib.ERR_TYPING_DISTANCE_FAILED,
        timeout_reason=phylolib.TYPING_PHYLOLIB_DISTANCE_TIMEOUT,
        timeout_message=phylolib.ERR_TYPING_DISTANCE_TIMEOUT,
    )
    lines = list(csv.reader(matrix.read_text().splitlines(), delimiter="\t"))[1:]
    java_pairs = {
        tuple(sorted((row[0], lines[j][0]))): int(float(value))
        for row in lines
        for j, value in enumerate(row[1:])
    }
    assert java_pairs == expected_pairs
    result = phylolib.typing_profiles_to_rooted_forest(
        prepared, GoeBurstOptions(nlv=1) if bounded else None
    )
    membership = result.membership
    assert {
        node: tuple(member.original_id for member in members)
        for node, members in membership.items()
    } == expected_groups
    context = ConnectionContext(dict.fromkeys(membership, "component"), ())
    for threshold in range(len(prepared.loci) + 2):
        assert {
            (left, right): distance
            for left, right, distance in phylolib.phylolib_connections(
                prepared, context, threshold, 100
            )
        } == {
            pair: distance
            for pair, distance in java_pairs.items()
            if all(node in membership for node in pair) and distance <= threshold
        }
    assert set(result.forest.nodes) == set(expected_groups)
    for edge in result.forest.edges:
        assert edge.distance == java_pairs[tuple(sorted((edge.source, edge.target)))]
        if bounded:
            assert edge.distance <= 1
