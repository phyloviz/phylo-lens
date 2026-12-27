from math import isfinite

from phylo_lens_server.data.distance_connections import patristic_pairs
from phylo_lens_server.data.parsers import parse_newick_forest
from phylo_lens_server.data.phylolib import (
    phylolib_connections,
    phylolib_typing_provenance,
)
from phylo_lens_server.data.typing_profiles import prepare_typing_profiles
from phylo_lens_server.domain.connections import (
    ConnectionContext,
    ConnectionLimitError,
    ConnectionQuery,
    ConnectionResult,
)
from phylo_lens_server.domain.dataset import GraphEdge, SourceFormat
from phylo_lens_server.repository.layout_repository import LayoutRepository

_SOURCE_MISMATCH = (
    "The source does not match this prepared layout. Load the dataset again."
)


def read_distance_connections(
    query: ConnectionQuery, store: LayoutRepository
) -> ConnectionResult:
    if not isfinite(query.threshold) or query.threshold < 0:
        raise ValueError("Connection threshold must be a finite nonnegative number.")
    if query.max_connections < 1:
        raise ValueError("Maximum connections must be a positive integer.")
    context = store.read_connection_context(query.dataset_id, query.layout_version)
    if context.source is not None and context.source.format != query.format:
        raise ValueError(_SOURCE_MISMATCH)
    if query.format == SourceFormat.NEWICK:
        parsed = parse_newick_forest(query.content)
        if set(parsed.nodes) != set(context.node_components):
            raise ValueError(_SOURCE_MISMATCH)
        pairs = _newick_connections(query, context, parsed.explicit_node_ids)
        metric = "patristic"
    else:
        if not float(query.threshold).is_integer():
            raise ValueError(
                "Allelic connection thresholds must be whole numbers of differing loci."
            )
        prepared = prepare_typing_profiles(query.content)
        if (
            context.source is None
            or context.source.provenance != phylolib_typing_provenance(prepared)
        ):
            raise ValueError(_SOURCE_MISMATCH)
        pairs = phylolib_connections(
            prepared, context, int(query.threshold), query.max_connections
        )
        metric = "allelic"
    edges = [
        GraphEdge(
            id=f"distance:{source}:{target}",
            source=source,
            target=target,
            distance=distance,
        )
        for source, target, distance in pairs
    ]
    return ConnectionResult(
        query.dataset_id,
        query.layout_version,
        metric,
        query.threshold,
        tuple(sorted(edges, key=lambda edge: edge.id)),
    )


def _newick_connections(
    query: ConnectionQuery, context: ConnectionContext, named: frozenset[str]
) -> list[tuple[str, str, float]]:
    tree_pairs = {
        tuple(sorted((edge.source, edge.target))) for edge in context.tree_edges
    }
    pairs = []
    for source, target, distance in patristic_pairs(context, named, query.threshold):
        if (source, target) in tree_pairs:
            continue
        if context.node_components[source] != context.node_components[target]:
            continue
        if len(pairs) == query.max_connections:
            raise ConnectionLimitError.for_limit(query.max_connections)
        pairs.append((source, target, distance))
    return pairs
