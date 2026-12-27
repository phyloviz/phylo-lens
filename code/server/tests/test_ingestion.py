from hashlib import sha256
from pathlib import Path

import pytest

from phylo_lens_server.data import phylolib
from phylo_lens_server.data.parsers import ParseError
from phylo_lens_server.domain.legacy_metadata import encode_dataset_annotations
from phylo_lens_server.http.graph.schemas import NormalizeRequest
from phylo_lens_server.pipeline.ingestion import ingest_dataset

FORMAT_NEWICK = "newick"
FORMAT_TYPING_DATA = "typing_data"

DATASET_DETERMINISTIC = "tree-deterministic"

NEWICK_DETERMINISTIC_CONTENT = "((A,B)X,(C,D)Y)Root;"


def test_ingest_newick_is_deterministic() -> None:
    """Confirm normalization results are stable across repeated identical inputs."""
    request = NormalizeRequest(
        format=FORMAT_NEWICK,
        dataset_name=DATASET_DETERMINISTIC,
        content=NEWICK_DETERMINISTIC_CONTENT,
    )

    first = ingest_dataset(request.to_domain())
    second = ingest_dataset(request.to_domain())

    assert [n.id for n in first.dataset.nodes] == [n.id for n in second.dataset.nodes]
    assert [(e.id, e.source, e.target) for e in first.dataset.edges] == [
        (e.id, e.source, e.target) for e in second.dataset.edges
    ]


def test_ingest_newick_preserves_edge_distances() -> None:
    """Confirm Newick branch lengths are emitted as canonical edge distances."""
    result = ingest_dataset(
        NormalizeRequest(
            format=FORMAT_NEWICK,
            dataset_name=DATASET_DETERMINISTIC,
            content="(A:0.10,(B:0.20,C:0.30)N:0.40)R:0.50;",
        ).to_domain()
    )

    assert [
        (edge.source, edge.target, edge.distance) for edge in result.dataset.edges
    ] == [
        ("n", "b", 0.2),
        ("n", "c", 0.3),
        ("r", "a", 0.1),
        ("r", "n", 0.4),
    ]


def test_ingest_clamps_negative_newick_branch_lengths() -> None:
    """Confirm RapidNJ-style negative branch lengths stay prepare-compatible."""
    result = ingest_dataset(
        NormalizeRequest(
            format=FORMAT_NEWICK,
            dataset_name=DATASET_DETERMINISTIC,
            content="(A:-0.001,B:0.20)R:0;",
        ).to_domain()
    )

    assert [
        (edge.source, edge.target, edge.distance) for edge in result.dataset.edges
    ] == [
        ("r", "a", 0.0),
        ("r", "b", 0.2),
    ]
    assert "clamped" in result.warnings[0]


def test_ingest_newick_joins_tsv_ancillary_data_by_leaf_label() -> None:
    """Confirm user-supplied tabular metadata is compiled onto canonical node ids."""
    result = ingest_dataset(
        NormalizeRequest(
            format=FORMAT_NEWICK,
            dataset_name=DATASET_DETERMINISTIC,
            content="(P09:0.1,P12:0.2);",
            ancillary_data={
                "format": "tsv",
                "join_column": "isolate",
                "content": (
                    "isolate\tcountry\tsource\tpenner\n"
                    "P09\tUnknown\tgoat\t9\n"
                    "P12\tCanada\thuman stool\t12\n"
                ),
            },
        ).to_domain()
    )

    assert {
        key: encode_dataset_annotations(result.dataset)["p09"][key]
        for key in ("country", "source", "penner", "profile_count")
    } == {
        "country": "Unknown",
        "source": "goat",
        "penner": 9,
        "profile_count": 1,
    }
    assert encode_dataset_annotations(result.dataset)["p12"]["source"] == "human stool"
    schema = {field.key: field.type for field in result.dataset.ancillary_schema}
    assert {key: schema[key] for key in ("country", "source", "penner")} == {
        "country": "string",
        "source": "string",
        "penner": "number",
    }
    assert "profile_count" not in schema
    assert result.warnings == ()


def test_ingest_newick_joins_ancillary_data_by_labeled_internal_node() -> None:
    """Confirm PHYLOViZ-style Newick joins include all explicit node labels."""
    result = ingest_dataset(
        NormalizeRequest(
            format=FORMAT_NEWICK,
            dataset_name=DATASET_DETERMINISTIC,
            content="(ST1:0.1,(ST2:0.2,ST3:0.3)ST4:0.4)ST5;",
            ancillary_data={
                "format": "tsv",
                "join_column": "ST",
                "content": (
                    "ST\tcountry\tcount\n"
                    "ST1\tPortugal\t2\n"
                    "ST4\tPortugal\t5\n"
                    "ST5\tSpain\t1\n"
                ),
            },
        ).to_domain()
    )

    assert encode_dataset_annotations(result.dataset)["st1"]["count"] == 2
    assert encode_dataset_annotations(result.dataset)["st4"]["country"] == "Portugal"
    assert encode_dataset_annotations(result.dataset)["st5"]["country"] == "Spain"
    assert (
        "Ancillary data did not include rows for 2 joinable nodes." in result.warnings
    )


def test_ingest_ancillary_data_aggregates_multiple_rows_per_node() -> None:
    """Confirm isolate rows sharing one ST produce profile counts and distributions."""
    result = ingest_dataset(
        NormalizeRequest(
            format=FORMAT_NEWICK,
            dataset_name=DATASET_DETERMINISTIC,
            content="(ST1:0.1,ST2:0.2);",
            ancillary_data={
                "format": "tsv",
                "join_column": "ST",
                "content": (
                    "ST\tcountry\tsource\n"
                    "ST1\tPortugal\tblood\n"
                    "ST1\tPortugal\tblood\n"
                    "ST1\tSpain\tcsf\n"
                    "ST2\tCanada\tblood\n"
                ),
            },
        ).to_domain()
    )

    st1_metadata = encode_dataset_annotations(result.dataset)["st1"]
    assert st1_metadata["profile_count"] == 3
    assert st1_metadata["country"] == "Portugal;Spain"
    assert st1_metadata["source"] == "blood;csf"
    assert st1_metadata["__category_count__country__value__Portugal"] == 2
    assert st1_metadata["__category_count__country__value__Spain"] == 1
    assert st1_metadata["__category_count__source__value__blood"] == 2
    assert st1_metadata["__category_count__source__value__csf"] == 1
    assert result.dataset.ancillary_rows_by_node_id["st1"] == (
        {"country": "Portugal", "source": "blood"},
        {"country": "Portugal", "source": "blood"},
        {"country": "Spain", "source": "csf"},
    )
    assert result.warnings == ()


def test_ingest_ancillary_data_merges_per_field_and_preserves_explicit_metadata() -> (
    None
):
    result = ingest_dataset(
        NormalizeRequest(
            format=FORMAT_NEWICK,
            dataset_name=DATASET_DETERMINISTIC,
            content="(ST1:0.1,ST2:0.2);",
            metadata_schema=[
                {"key": "country", "type": "string"},
                {"key": "host", "type": "string"},
            ],
            metadata_by_node_id={
                "st1": {"country": "Explicit Portugal", "host": "human"},
            },
            ancillary_data={
                "format": "tsv",
                "join_column": "ST",
                "content": "ST\tcountry\tsource\nST1\tAncillary Spain\tblood\n",
            },
        ).to_domain()
    )

    assert encode_dataset_annotations(result.dataset)["st1"] == {
        "country": "Explicit Portugal",
        "host": "human",
        "source": "blood",
        "profile_count": 1,
        "__category_count__country__value__Ancillary%20Spain": 1,
        "__category_count__source__value__blood": 1,
    }


def test_ingest_hides_derived_fields_from_public_schema() -> None:
    """Confirm generated metadata values do not leak into public schema fields."""
    result = ingest_dataset(
        NormalizeRequest(
            format=FORMAT_NEWICK,
            dataset_name=DATASET_DETERMINISTIC,
            content="(ST1:0.1,ST2:0.2);",
            metadata_schema=[{"key": "country", "type": "string"}],
            ancillary_data={
                "format": "tsv",
                "join_column": "ST",
                "content": ("ST\tcountry\nST1\tPortugal\nST1\tSpain\nST2\tCanada\n"),
            },
        ).to_domain()
    )

    schema = {field.key: field.type for field in result.dataset.ancillary_schema}
    assert schema["country"] == "string"
    assert "profile_count" not in schema
    assert "__category_count__country__value__Portugal" not in schema
    assert encode_dataset_annotations(result.dataset)["st1"]["profile_count"] == 2


def test_ingest_can_include_summary_schema_for_prepare_pipeline() -> None:
    """Confirm internal callers can still validate generated metadata keys."""
    result = ingest_dataset(
        NormalizeRequest(
            format=FORMAT_NEWICK,
            dataset_name=DATASET_DETERMINISTIC,
            content="(ST1:0.1,ST2:0.2);",
            metadata_schema=[{"key": "country", "type": "string"}],
            ancillary_data={
                "format": "tsv",
                "join_column": "ST",
                "content": "ST\tcountry\nST1\tPortugal\nST2\tCanada\n",
            },
        ).to_domain(),
        include_summary_schema=True,
    )

    schema = {
        field.key: field.type
        for field in (*result.dataset.ancillary_schema, *result.dataset.summary_schema)
    }
    assert schema["profile_count"] == "number"
    assert schema["__category_count__country__value__Portugal"] == "number"


def test_ingest_rejects_reserved_ancillary_column_names() -> None:
    """Confirm uploaded tables cannot overwrite generated implementation fields."""
    with pytest.raises(ParseError, match="profile_count"):
        ingest_dataset(
            NormalizeRequest(
                format=FORMAT_NEWICK,
                dataset_name=DATASET_DETERMINISTIC,
                content="(ST1:0.1,ST2:0.2);",
                ancillary_data={
                    "format": "tsv",
                    "join_column": "ST",
                    "content": "ST\tprofile_count\nST1\t999\n",
                },
            ).to_domain()
        )


def test_ingest_rejects_reserved_category_count_columns() -> None:
    """Confirm encoded category-count backing fields are not user-addressable."""
    with pytest.raises(ParseError, match="__category_count__country__value__PT"):
        ingest_dataset(
            NormalizeRequest(
                format=FORMAT_NEWICK,
                dataset_name=DATASET_DETERMINISTIC,
                content="(ST1:0.1,ST2:0.2);",
                ancillary_data={
                    "format": "tsv",
                    "join_column": "ST",
                    "content": "ST\t__category_count__country__value__PT\nST1\t999\n",
                },
            ).to_domain()
        )


def test_ingest_rejects_reserved_direct_metadata_keys() -> None:
    """Confirm JSON metadata cannot address generated implementation fields."""
    with pytest.raises(ParseError, match="profile_count"):
        ingest_dataset(
            NormalizeRequest(
                format=FORMAT_NEWICK,
                dataset_name=DATASET_DETERMINISTIC,
                content="(ST1:0.1,ST2:0.2);",
                metadata_schema=[{"key": "profile_count", "type": "number"}],
                metadata_by_node_id={"st1": {"profile_count": 999}},
            ).to_domain()
        )


def test_ingest_ancillary_data_respects_declared_string_field_types() -> None:
    """Confirm numeric-looking ancillary fields stay strings when declared as strings."""
    result = ingest_dataset(
        NormalizeRequest(
            format=FORMAT_NEWICK,
            dataset_name=DATASET_DETERMINISTIC,
            content="(3157:0.1,2475:0.2);",
            metadata_schema=[
                {"key": "year", "type": "string"},
                {"key": "sender", "type": "string"},
                {"key": "id", "type": "string"},
                {"key": "curator", "type": "string"},
            ],
            ancillary_data={
                "format": "tsv",
                "join_column": "id",
                "content": (
                    "id\tyear\tsender\tcurator\n3157\t1991\t42\t7\n2475\t2004\t42\t8\n"
                ),
            },
        ).to_domain()
    )

    node_metadata = encode_dataset_annotations(result.dataset)["3157"]
    assert node_metadata["year"] == "1991"
    assert node_metadata["sender"] == "42"
    assert node_metadata["curator"] == "7"
    assert node_metadata["profile_count"] == 1
    schema = {field.key: field.type for field in result.dataset.ancillary_schema}
    assert schema["year"] == "string"
    assert schema["sender"] == "string"
    assert schema["id"] == "string"
    assert schema["curator"] == "string"


def test_ingest_direct_metadata_respects_declared_string_field_types() -> None:
    """Confirm direct metadata payloads honor declared string scalar fields."""
    result = ingest_dataset(
        NormalizeRequest(
            format=FORMAT_NEWICK,
            dataset_name=DATASET_DETERMINISTIC,
            content="(3157:0.1,2475:0.2);",
            metadata_schema=[
                {"key": "year", "type": "string"},
                {"key": "sender", "type": "string"},
                {"key": "id", "type": "string"},
                {"key": "curator", "type": "string"},
            ],
            metadata_by_node_id={
                "3157": {"year": 1991, "sender": 42, "id": 3157, "curator": 7},
                "2475": {"year": 2004, "sender": 43, "id": 2475, "curator": 8},
            },
        ).to_domain()
    )

    node_metadata = encode_dataset_annotations(result.dataset)["3157"]
    assert node_metadata == {
        "year": "1991",
        "sender": "42",
        "id": "3157",
        "curator": "7",
    }


def test_ingest_final_metadata_respects_merged_schema_types() -> None:
    """Confirm final schema coercion catches values from every metadata source."""
    result = ingest_dataset(
        NormalizeRequest(
            format=FORMAT_NEWICK,
            dataset_name=DATASET_DETERMINISTIC,
            content="(3157:0.1,2475:0.2);",
            metadata_schema=[
                {"key": "year", "type": "string"},
                {"key": "sender", "type": "string"},
                {"key": "curator", "type": "string"},
            ],
            metadata_by_node_id={
                "3157": {"year": 1991, "sender": 42, "curator": 7},
            },
            ancillary_data={
                "format": "tsv",
                "join_column": "id",
                "content": ("id\tyear\tsender\tcurator\n2475\t2004\t43\t8\n"),
            },
        ).to_domain()
    )

    assert encode_dataset_annotations(result.dataset)["3157"]["year"] == "1991"
    assert encode_dataset_annotations(result.dataset)["3157"]["sender"] == "42"
    assert encode_dataset_annotations(result.dataset)["2475"]["year"] == "2004"
    assert encode_dataset_annotations(result.dataset)["2475"]["sender"] == "43"


def test_ingest_newick_does_not_join_generated_union_node_ids() -> None:
    """Confirm generated union-node ids are not treated as user identifiers."""
    result = ingest_dataset(
        NormalizeRequest(
            format=FORMAT_NEWICK,
            dataset_name=DATASET_DETERMINISTIC,
            content="((A:0.1,B:0.2):0.3,C:0.4)Root;",
            ancillary_data={
                "format": "tsv",
                "join_column": "id",
                "content": ("id\tcountry\nA\tPortugal\nunion_2\tSpain\nRoot\tFrance\n"),
            },
        ).to_domain()
    )

    assert set(encode_dataset_annotations(result.dataset)) == {"a", "root"}
    assert "Ancillary row 3 with id='union_2' did not match a node." in result.warnings
    assert (
        "Ancillary data did not include rows for 2 joinable nodes." in result.warnings
    )


def test_ingest_single_unlabeled_newick_does_not_join_generated_id() -> None:
    """Confirm no-edge Newick joins still require explicit source labels."""
    result = ingest_dataset(
        NormalizeRequest(
            format=FORMAT_NEWICK,
            dataset_name=DATASET_DETERMINISTIC,
            content=";",
            ancillary_data={
                "format": "tsv",
                "join_column": "id",
                "content": "id\tcountry\nunion_1\tPortugal\n",
            },
        ).to_domain()
    )

    assert encode_dataset_annotations(result.dataset) == {}
    assert "did not match a node" in result.warnings[0]


def test_ingest_newick_warns_for_unmatched_ancillary_rows() -> None:
    """Confirm table rows that cannot join are reported without breaking ingest."""
    result = ingest_dataset(
        NormalizeRequest(
            format=FORMAT_NEWICK,
            dataset_name=DATASET_DETERMINISTIC,
            content="(P09:0.1,P12:0.2)Root;",
            ancillary_data={
                "join_column": "isolate",
                "content": "isolate,country\nP09,Unknown\nPX,Unknown\n",
            },
        ).to_domain()
    )

    assert list(encode_dataset_annotations(result.dataset)) == ["p09"]
    assert "did not match a node" in result.warnings[0]
    assert "did not include rows for 2 joinable nodes" in result.warnings[1]


def test_ingest_ancillary_data_allows_blank_cells_in_typed_columns() -> None:
    """Confirm sparse real-world metadata tables can keep null cells."""
    result = ingest_dataset(
        NormalizeRequest(
            format=FORMAT_NEWICK,
            dataset_name=DATASET_DETERMINISTIC,
            content="(3157:0.1,2475:0.2)Root;",
            ancillary_data={
                "format": "tsv",
                "join_column": "isolate",
                "content": (
                    "isolate\tregion\tyear\taliases\n"
                    "3157\t\t1991\t\n"
                    "2475\tManchester\t\tATCC\n"
                ),
            },
        ).to_domain()
    )

    assert {
        key: encode_dataset_annotations(result.dataset)["3157"][key]
        for key in ("region", "year", "aliases", "profile_count")
    } == {
        "region": None,
        "year": 1991,
        "aliases": None,
        "profile_count": 1,
    }
    assert {
        key: encode_dataset_annotations(result.dataset)["2475"][key]
        for key in ("region", "year", "aliases", "profile_count")
    } == {
        "region": "Manchester",
        "year": None,
        "aliases": "ATCC",
        "profile_count": 1,
    }
    schema = {field.key: field.type for field in result.dataset.ancillary_schema}
    assert {key: schema[key] for key in ("aliases", "region", "year")} == {
        "aliases": "string",
        "region": "string",
        "year": "number",
    }
    assert "profile_count" not in schema


TYPING_PROFILES = "ST\tadk\tfumC\nA\t1\t2\nB\t1\t3\nC\t4\t5\n"
TYPING_NEWICK = "((C:2)B:1)A;"
TYPING_MATRIX = "3\na\nb\t1\nc\t2\t2\n"


def _write_phylolib_output(command, *, newick=TYPING_NEWICK, matrix=TYPING_MATRIX):
    if phylolib.BRIDGE_CLASS in command:
        _, _source, membership, matrix_path = command[4:]
        ids = [row.split("\t")[0] for row in matrix.splitlines()[1:]]
        Path(membership).write_text(
            "".join(f"{id}\t{id}\n" for id in ids), encoding="utf-8"
        )
        Path(matrix_path).write_text(matrix, encoding="utf-8")
    else:
        output = next(arg for arg in command if arg.startswith("--out=newick:"))
        Path(output.removeprefix("--out=newick:")).write_text(newick, encoding="utf-8")


def test_typing_data_maps_phylolib_graph_into_pipeline(monkeypatch) -> None:
    """A typing_data request converts profiles to a graph then normalizes as usual."""
    from phylo_lens_server.data.parsers import parse_newick
    from phylo_lens_server.data.phylolib import RootedTypingForest
    from phylo_lens_server.data.typing_profiles import collapse_profile_graph

    calls: list[str] = []

    def fake_convert(profiles, options=None):
        calls.append(profiles.algorithm_content)
        parsed = parse_newick(TYPING_NEWICK)
        membership = profiles.membership({"a": "a", "b": "b", "c": "c"})
        return RootedTypingForest(
            collapse_profile_graph(parsed, membership), ("a",), membership
        )

    monkeypatch.setattr(
        "phylo_lens_server.pipeline.ingestion.typing_profiles_to_rooted_forest",
        fake_convert,
    )

    result = ingest_dataset(
        NormalizeRequest(
            format=FORMAT_TYPING_DATA,
            dataset_name="typing-dataset",
            content=TYPING_PROFILES,
        ).to_domain()
    )

    assert calls == [
        TYPING_PROFILES.replace("\nA", "\na")
        .replace("\nB", "\nb")
        .replace("\nC", "\nc")
    ]
    assert result.dataset.source.format == "typing_data"
    assert result.dataset.technical_roots == ("a",)
    assert result.dataset.source.rooting_strategy == "goeburst-lv-v1"
    assert len(result.dataset.nodes) == len(
        ingest_dataset(
            NormalizeRequest(
                format=FORMAT_NEWICK,
                dataset_name="ref",
                content=TYPING_NEWICK,
            ).to_domain()
        ).dataset.nodes
    )


def test_typing_data_runtime_missing_raises_parse_error(monkeypatch) -> None:
    """When PhyloLib is unavailable, typing ingest fails as a client-facing error."""
    monkeypatch.delenv(phylolib.ENV_PHYLOLIB_JAR, raising=False)

    with pytest.raises(ParseError) as excinfo:
        ingest_dataset(
            NormalizeRequest(
                format=FORMAT_TYPING_DATA,
                dataset_name="typing-dataset",
                content=TYPING_PROFILES,
            ).to_domain()
        )

    assert "PhyloLib" in str(excinfo.value)


@pytest.fixture
def configured_phylolib_jar(monkeypatch, tmp_path):
    jar_path = tmp_path / "phylolib.jar"
    jar_path.write_bytes(b"fixture jar")
    checksum = tmp_path / "phylolib.jar.sha256"
    checksum.write_text(sha256(jar_path.read_bytes()).hexdigest(), encoding="ascii")
    monkeypatch.setattr(phylolib, "PINNED_JAR_CHECKSUM", checksum)
    monkeypatch.setenv(phylolib.ENV_PHYLOLIB_JAR, str(jar_path))
    monkeypatch.setenv(phylolib.ENV_PHYLOLIB_BRIDGE, str(tmp_path))
    return jar_path


def test_typing_profiles_to_rooted_forest_prefers_local_phylolib_jar(
    monkeypatch, configured_phylolib_jar
) -> None:
    """Production runs the configured PhyloLib JAR directly."""
    jar_path = configured_phylolib_jar
    monkeypatch.setenv(phylolib.ENV_PHYLOLIB_JAVA, "/opt/java/openjdk/bin/java")

    commands: list[list[str]] = []

    def fake_run(command, **kwargs):
        commands.append(command)
        _write_phylolib_output(command)

        class _Completed:
            stdout = ""
            stderr = ""

        return _Completed()

    monkeypatch.setattr(phylolib.subprocess, "run", fake_run)

    from phylo_lens_server.data.typing_profiles import prepare_typing_profiles

    tree = phylolib.typing_profiles_to_rooted_forest(
        prepare_typing_profiles(TYPING_PROFILES)
    )

    assert tree.roots == ("a",)
    assert sorted(tree.forest.nodes) == ["a", "b", "c"]
    assert commands
    expected_prefix = ["/opt/java/openjdk/bin/java", "-jar", str(jar_path)]
    assert len(commands) == 2
    assert commands[0][0:2] == [expected_prefix[0], "-cp"]
    assert str(jar_path.resolve()) in commands[0][2]
    assert commands[0][3:5] == [phylolib.BRIDGE_CLASS, "full"]
    assert commands[1][:3] == [*expected_prefix[:2], str(jar_path.resolve())]
    assert commands[1][3:5] == ["algorithm", phylolib.GOEBURST_FULL_MST_ALGORITHM]
    assert commands[1][5].startswith("--matrix=symmetric:")
    assert commands[1][6].startswith("--out=newick:")
    assert len(commands[1]) == 7


def test_typing_profiles_to_rooted_forest_reads_jar_output(
    monkeypatch, configured_phylolib_jar
) -> None:
    """The two-stage PhyloLib path returns the Newick the JAR wrote."""
    temp_dirs: list[Path] = []

    def fake_run(command, **kwargs):
        # The algorithm stage is responsible for producing the tree file. We
        # locate the output path from the newick reference and write the tree.
        _write_phylolib_output(command)
        if "algorithm" in command:
            out_arg = next(arg for arg in command if arg.startswith("--out=newick:"))
            tree_path = Path(out_arg.removeprefix("--out=newick:"))
            temp_dirs.append(tree_path.parent)

        class _Completed:
            stdout = ""
            stderr = ""

        return _Completed()

    monkeypatch.setattr(phylolib.subprocess, "run", fake_run)

    from phylo_lens_server.data.typing_profiles import prepare_typing_profiles

    tree = phylolib.typing_profiles_to_rooted_forest(
        prepare_typing_profiles(TYPING_PROFILES)
    )

    assert tree.roots == ("a",)
    assert temp_dirs
    assert all(not temp_dir.exists() for temp_dir in temp_dirs)


def test_typing_profiles_to_rooted_forest_stage_failure_raises(
    monkeypatch, configured_phylolib_jar
) -> None:
    """A non-zero PhyloLib process exit surfaces a typed TypingNormalizeError."""

    def fake_run(command, **kwargs):
        raise phylolib.subprocess.CalledProcessError(
            returncode=1, cmd=command, stderr="boom"
        )

    monkeypatch.setattr(phylolib.subprocess, "run", fake_run)

    with pytest.raises(phylolib.TypingNormalizeError) as excinfo:
        from phylo_lens_server.data.typing_profiles import prepare_typing_profiles

        phylolib.typing_profiles_to_rooted_forest(
            prepare_typing_profiles(TYPING_PROFILES)
        )

    assert excinfo.value.reason == phylolib.TYPING_PHYLOLIB_DISTANCE_FAILED


def test_typing_profiles_to_rooted_forest_stage_timeout_raises_typed_error(
    monkeypatch, configured_phylolib_jar
) -> None:
    monkeypatch.setenv("PHYLO_LENS_PHYLOLIB_TIMEOUT_SECONDS", "7.5")
    timeouts: list[float] = []

    def fake_run(command, **kwargs):
        timeouts.append(kwargs["timeout"])
        raise phylolib.subprocess.TimeoutExpired(cmd=command, timeout=kwargs["timeout"])

    monkeypatch.setattr(phylolib.subprocess, "run", fake_run)

    with pytest.raises(phylolib.TypingNormalizeError) as excinfo:
        from phylo_lens_server.data.typing_profiles import prepare_typing_profiles

        phylolib.typing_profiles_to_rooted_forest(
            prepare_typing_profiles(TYPING_PROFILES)
        )

    assert excinfo.value.reason == phylolib.TYPING_PHYLOLIB_DISTANCE_TIMEOUT
    assert timeouts == [7.5]


def test_typing_full_mst_rejects_forest(monkeypatch, configured_phylolib_jar) -> None:
    from phylo_lens_server.data.typing_profiles import prepare_typing_profiles

    monkeypatch.setattr(
        phylolib.subprocess,
        "run",
        lambda command, **kwargs: _write_phylolib_output(
            command, newick="A;B;", matrix="2\na\nb\t1\n"
        ),
    )
    with pytest.raises(ParseError, match="one connected profile tree"):
        phylolib.typing_profiles_to_rooted_forest(
            prepare_typing_profiles("ST\tL1\nA\t1\nB\t2\n")
        )


def test_typing_rejects_a_replaced_jar_before_running_it(
    monkeypatch, configured_phylolib_jar
) -> None:
    request = NormalizeRequest(format=FORMAT_TYPING_DATA, content=TYPING_PROFILES)
    monkeypatch.setattr(
        phylolib.subprocess, "run", lambda command, **_: _write_phylolib_output(command)
    )
    assert ingest_dataset(request.to_domain()).dataset.technical_roots == ("a",)

    replacement = configured_phylolib_jar.with_name("replacement.jar")
    replacement.write_bytes(b"another jar")
    replacement.replace(configured_phylolib_jar)

    def unexpected_run(*args, **kwargs):
        pytest.fail("A JAR with unverified Hamming semantics was executed")

    monkeypatch.setattr(phylolib.subprocess, "run", unexpected_run)
    with pytest.raises(ParseError, match="pinned PhyloLib 1.0.1 JAR"):
        ingest_dataset(request.to_domain())
