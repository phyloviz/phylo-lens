"""Real PostgreSQL checks, isolated in a disposable schema on a test DSN."""

import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier
from uuid import uuid4

import pytest

from phylo_lens_server.database import postgres
from phylo_lens_server.domain.identity import layout_version_for_dataset
from phylo_lens_server.domain.lod import LodOptions
from phylo_lens_server.domain.preparation import PreparationSummary
from phylo_lens_server.domain.views import NodeAnnotationKey
from phylo_lens_server.http.graph.schemas import NormalizeRequest
from phylo_lens_server.jobs.durable import DurablePrepareJobRegistry
from phylo_lens_server.jobs.models import PrepareQueueFullError
from phylo_lens_server.pipeline import layout
from phylo_lens_server.pipeline.ingestion import ingest_dataset
from phylo_lens_server.repository.jobs.postgres import PostgresPrepareJobStore
from phylo_lens_server.repository.layout import postgres_layout_repository
from phylo_lens_server.repository.layout.postgres_layout_repository import (
    PostgresLayoutRepository,
)
from phylo_lens_server.services.preparation import PreparationService


@pytest.fixture
def uninitialized_jobs(monkeypatch):
    dsn = os.environ.get("PHYLO_LENS_TEST_POSTGRES_DSN")
    if not dsn:
        if os.environ.get("PHYLO_LENS_REQUIRE_POSTGRES") == "1":
            pytest.fail("CI requires a dedicated PostgreSQL test DSN.")
        pytest.skip(
            "A dedicated PHYLO_LENS_TEST_POSTGRES_DSN is required for real-engine checks."
        )
    # A configured integration run must fail, not silently skip, if its driver is missing.
    psycopg = postgres.import_psycopg()
    schema = "phylolens_refactor_test_" + uuid4().hex
    with psycopg.connect(dsn) as connection:
        connection.execute(f'create schema "{schema}"')

    def connect(_dsn):
        return psycopg.connect(
            dsn,
            options=f"-c search_path={schema} -c statement_timeout=5000",
            row_factory=psycopg.rows.dict_row,
        )

    monkeypatch.setattr(postgres, "connect", connect)
    monkeypatch.setattr(postgres_layout_repository, "connect", connect)
    jobs = PostgresPrepareJobStore(dsn)
    try:
        yield jobs
    finally:
        with psycopg.connect(dsn) as connection:
            connection.execute(f'drop schema "{schema}" cascade')


@pytest.fixture
def stores(uninitialized_jobs):
    jobs = uninitialized_jobs
    jobs.create_schema()
    jobs.assert_schema_current()
    return PostgresLayoutRepository(jobs._dsn), jobs


def test_claim_skips_a_job_locked_by_another_transaction(stores):
    _, store = stores
    first = ingest_dataset(
        NormalizeRequest(
            format="newick", content="(a,b)r;", dataset_name="first"
        ).to_domain()
    ).dataset
    second = first.model_copy(update={"dataset_id": "second"})
    locked_id = store.submit(first)
    available_id = store.submit(second)
    with store._connect() as holder, holder.transaction():
        holder.execute(
            "select job_id from prepare_jobs where job_id = %s for update", (locked_id,)
        )
        # claim_next opens an independent connection with a bounded statement timeout.
        claimed = store.claim_next(worker_id="other", lease_seconds=30)
        assert claimed.job_id == available_id
        assert store.claim_next(worker_id="other", lease_seconds=30) is None
    assert store.claim_next(worker_id="next", lease_seconds=30).job_id == locked_id


@pytest.mark.parametrize("same_layout", [True, False], ids=["reuse", "capacity"])
def test_concurrent_submissions_reuse_layouts_and_respect_capacity(stores, same_layout):
    _, store = stores
    base = ingest_dataset(
        NormalizeRequest(format="newick", content="(a,b)r;").to_domain()
    ).dataset
    participants = 8
    start = Barrier(participants)

    def submit(index):
        dataset = (
            base
            if same_layout
            else base.model_copy(update={"dataset_id": f"tree-{index}"})
        )
        start.wait(timeout=10)
        try:
            return store.submit(dataset, max_active_jobs=1)
        except PrepareQueueFullError:
            return None

    with ThreadPoolExecutor(max_workers=participants) as workers:
        outcomes = list(workers.map(submit, range(participants)))
    accepted = [job_id for job_id in outcomes if job_id is not None]
    assert len(set(accepted)) == 1
    assert len(accepted) == (participants if same_layout else 1)
    with store._connect() as connection:
        assert (
            connection.execute("select count(*) as count from prepare_jobs").fetchone()[
                "count"
            ]
            == 1
        )


def schema_objects(store):
    with store._connect() as connection:
        return connection.execute(
            """select 'relation' as kind, relname as name from pg_class
               where relnamespace = current_schema()::regnamespace
               union all
               select 'function', proname from pg_proc
               where pronamespace = current_schema()::regnamespace
               order by kind, name"""
        ).fetchall()


def test_runtime_schema_checks_do_not_initialize_or_repair_the_database(
    uninitialized_jobs,
    monkeypatch,
):
    store = uninitialized_jobs
    connect = postgres.connect

    def read_only_connection(dsn):
        connection = connect(dsn)
        connection.execute("set transaction read only")
        return connection

    def validate_without_writes():
        # The engine rejects any attempted DDL/DML, even if object names stay the same.
        with monkeypatch.context() as validation:
            validation.setattr(postgres, "connect", read_only_connection)
            store.assert_schema_current()

    before = schema_objects(store)
    with pytest.raises(RuntimeError, match="schema is not current"):
        validate_without_writes()
    assert schema_objects(store) == before == []

    store.create_schema()
    validate_without_writes()
    initialized = schema_objects(store)
    assert initialized
    store.create_schema()
    assert schema_objects(store) == initialized
    with store._connect() as connection:
        connection.execute("update phylo_lens_schema_version set checksum = 'outdated'")
    with pytest.raises(RuntimeError, match="schema is not current"):
        validate_without_writes()
    assert schema_objects(store) == initialized
    with store._connect() as connection:
        assert (
            connection.execute(
                "select checksum from phylo_lens_schema_version"
            ).fetchone()["checksum"]
            == "outdated"
        )


def test_postgres_preparation_reads_and_transactional_replacement(stores, monkeypatch):
    from phylo_lens_server.domain.revisions import AncillaryTable, AncillaryUpdate
    from phylo_lens_server.services.ancillary import apply_ancillary_data

    store, _ = stores
    monkeypatch.setattr(
        layout,
        "compute_global_node_positions",
        lambda dataset, options: {
            node.id: (float(i), 0.0) for i, node in enumerate(dataset.nodes)
        },
    )
    dataset = ingest_dataset(
        NormalizeRequest(
            format="newick",
            dataset_name="postgres-contract",
            content="(((A:1,B:2)X:3,C:4)Y:5,D:6)R;",
        ).to_domain(),
        include_summary_schema=True,
    ).dataset
    result = PreparationService(store).prepare_dataset(
        dataset, lod_options=LodOptions(small_component_threshold=0)
    )
    base = {
        "dataset_id": dataset.dataset_id,
        "layout_version": result.artifacts.layout_version,
    }
    assert store.latest_layout_version(dataset.dataset_id) == base["layout_version"]
    for level in {cluster.lod_level for cluster in result.artifacts.clusters}:
        view = store.read_viewport(
            **base, xmin=None, xmax=None, ymin=None, ymax=None, lod_level=level
        )
        ids = {node.node_id for node in view.nodes}
        with_references = store.read_viewport(
            **base,
            xmin=None,
            xmax=None,
            ymin=None,
            ymax=None,
            lod_level=level,
            known_observations=frozenset(),
        )
        references = {
            row.reference_id
            for node in with_references.nodes
            for row in node.ancillary_distribution
        }
        if references:
            reused = store.read_viewport(
                **base,
                xmin=None,
                xmax=None,
                ymin=None,
                ymax=None,
                lod_level=level,
                known_observations=frozenset(references),
            )
            assert all(
                row.values_cached
                for node in reused.nodes
                for row in node.ancillary_distribution
            )
            assert sum(
                row.count
                for node in reused.nodes
                for row in node.ancillary_distribution
            ) == sum(
                row.count
                for node in with_references.nodes
                for row in node.ancillary_distribution
            )
        cached = store.read_viewport(
            **base,
            xmin=None,
            xmax=None,
            ymin=None,
            ymax=None,
            lod_level=level,
            known_annotations=frozenset(
                NodeAnnotationKey(node.node_id, node.cluster_id, node.is_representative)
                for node in view.nodes
            ),
        )
        assert cached.edges == view.edges
        assert [node.node_id for node in cached.nodes] == [
            node.node_id for node in view.nodes
        ]
        assert all(
            node.annotations_cached and not node.ancillary_distribution
            for node in cached.nodes
        )
        assert all(edge.source in ids and edge.target in ids for edge in view.edges)
        assert (
            len(view.nodes)
            == store.viewport_representation_counts(
                **base, xmin=None, xmax=None, ymin=None, ymax=None
            )[level]
        )
    assert store.search_nodes(**base, query="A", limit=1).matches[0].node_id == "a"
    region = store.read_region(**base, xmin=0, xmax=2, ymin=0, ymax=0)
    ids = {node.node_id for node in region.nodes}
    assert all(edge.source in ids and edge.target in ids for edge in region.edges)
    replacement = AncillaryUpdate(
        dataset.dataset_id,
        base["layout_version"],
        AncillaryTable("id,country\nA,PT\nB,ES\n", "id"),
    )
    updated = apply_ancillary_data(replacement, store)
    connection_context = store.read_connection_context(
        dataset.dataset_id, updated.layout_version
    )
    assert connection_context.source == dataset.source
    assert (
        apply_ancillary_data(replacement, store).layout_version
        == updated.layout_version
    )
    assert store.load_node_positions(dataset.dataset_id, updated.layout_version) == [
        replace(node, layout_version=updated.layout_version)
        for node in result.node_positions
    ]


def test_postgres_reuse_and_lease_ownership(stores):
    _, store = stores
    dataset = ingest_dataset(
        NormalizeRequest(format="newick", content="(a,b)r;").to_domain()
    ).dataset
    registry = DurablePrepareJobRegistry(store, max_active_jobs=1)
    job_id = registry.submit(dataset)
    assert registry.submit(dataset) == job_id
    claimed = store.claim_next(worker_id="first", lease_seconds=30)
    assert claimed.job_id == job_id
    assert store.heartbeat(job_id=job_id, worker_id="first", lease_seconds=30)
    assert not store.mark_failed(job_id=job_id, worker_id="other", error="wrong owner")
    with store._connect() as connection:
        connection.execute(
            "update prepare_jobs set lease_expires_at = now() - interval '1 second' where job_id = %s",
            (job_id,),
        )
    assert store.claim_next(worker_id="second", lease_seconds=30).job_id == job_id
    assert not store.heartbeat(job_id=job_id, worker_id="first", lease_seconds=30)
    summary = PreparationSummary(
        dataset_id=dataset.dataset_id,
        layout_version=layout_version_for_dataset(claimed.dataset),
        node_count=3,
        edge_count=2,
        cluster_count=1,
        layout_status="ready",
    )
    assert not store.mark_ready(job_id=job_id, worker_id="first", result=summary)
    assert store.mark_ready(job_id=job_id, worker_id="second", result=summary)
    assert registry.snapshot(job_id).result == summary


def test_postgres_root_revisions_converge_and_protect_the_source(stores, monkeypatch):
    from phylo_lens_server.database.sql import LayoutSQL
    from phylo_lens_server.domain.rooting import RootingUpdate
    from phylo_lens_server.repository.layout import writer
    from phylo_lens_server.services.rooting import set_technical_root

    store, _ = stores
    monkeypatch.setattr(
        layout,
        "compute_global_node_positions",
        lambda dataset, options: {
            node.id: (float(i), 0.0) for i, node in enumerate(dataset.nodes)
        },
    )
    dataset = ingest_dataset(
        NormalizeRequest(format="newick", content="((C:1,D:1)B:1,E:1)A;").to_domain()
    ).dataset
    original = PreparationService(store).prepare_dataset(
        dataset, lod_options=LodOptions(small_component_threshold=0)
    )
    source_version = original.artifacts.layout_version
    barrier = Barrier(2)

    def reroot():
        barrier.wait(timeout=5)
        return set_technical_root(
            RootingUpdate(dataset.dataset_id, source_version, "b"), store
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = list(pool.map(lambda _: reroot(), range(2)))
    assert first == second
    assert first.summary.technical_roots == ("b",)
    assert {
        p.node_id: (p.x, p.y)
        for p in store.load_node_positions(
            dataset.dataset_id, first.summary.layout_version
        )
    } == {p.node_id: (p.x, p.y) for p in original.node_positions}
    psycopg = postgres.import_psycopg()

    def delete_locked_source():
        with store._connect() as connection, connection.transaction():
            connection.execute("set local lock_timeout = '100ms'")
            writer.clear_dataset(
                LayoutSQL(connection, "postgres"), dataset.dataset_id, source_version
            )

    with (
        store.rooting_revision(dataset.dataset_id, source_version),
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        deletion = pool.submit(delete_locked_source)
        with pytest.raises(psycopg.errors.LockNotAvailable):
            deletion.result(timeout=5)
    with store.rooting_revision(dataset.dataset_id, source_version) as revision:
        assert revision.source.dataset.technical_roots == ("a",)
    restored = set_technical_root(
        RootingUpdate(dataset.dataset_id, first.summary.layout_version, None), store
    )
    assert restored.summary.layout_version == source_version
