"""Validate typing matrices without removing loci before PhyloLib inference."""

from __future__ import annotations

import csv
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from functools import cached_property
from io import StringIO
from math import isfinite
from pathlib import Path
from types import MappingProxyType
from typing import NamedTuple

from phylo_lens_server.data.parsers import (
    ParsedEdge,
    ParsedGraph,
    ParseError,
    slugify_label,
)

_MISSING_ALLELES = {"", "-", "N"}


class TypingRow(NamedTuple):
    identifier: str
    node_id: str
    alleles: tuple[str | None, ...]


class ProfileMember(NamedTuple):
    original_id: str
    normalized_id: str


ProfileMembership = Mapping[str, tuple[ProfileMember, ...]]


@dataclass(frozen=True)
class PreparedTypingProfiles:
    header: tuple[str, ...]
    rows: tuple[TypingRow, ...] = field(repr=False)

    @property
    def content(self) -> str:
        return _typing_tsv(
            self.header,
            ((row.identifier, *row.alleles) for row in self.rows),
        )

    @property
    def loci(self) -> tuple[str, ...]:
        return self.header[1:]

    @cached_property
    def algorithm_content(self) -> str:
        """Serialize alleles with the canonical labels expected by Newick."""
        return _typing_tsv(
            self.header,
            ((row.node_id, *row.alleles) for row in self.rows),
        )

    def membership(self, representatives: Mapping[str, str]) -> ProfileMembership:
        """Attach original isolate labels to the groups returned by PhyloLib."""
        ids = {row.node_id for row in self.rows}
        if representatives.keys() != ids:
            raise ParseError(
                "PhyloLib membership does not cover the typing identifiers."
            )
        groups: dict[str, list[ProfileMember]] = {}
        for row in self.rows:
            representative = representatives[row.node_id]
            if representatives.get(representative) != representative:
                raise ParseError("PhyloLib returned an invalid profile representative.")
            groups.setdefault(representative, []).append(
                ProfileMember(row.identifier, row.node_id)
            )
        return MappingProxyType(
            {key: tuple(sorted(members)) for key, members in groups.items()}
        )


def _typing_tsv(header: tuple[str, ...], rows: Iterable[tuple[str | None, ...]]) -> str:
    output = StringIO()
    output.write("\t".join(header) + "\n")
    for row in rows:
        output.write("\t".join("" if value is None else value for value in row) + "\n")
    return output.getvalue()


def prepare_typing_profiles(content: str) -> PreparedTypingProfiles:
    """Parse PhyloLens TSV without removing profiles or loci."""
    try:
        rows = [
            row
            for row in csv.reader(
                StringIO(content.removeprefix("\ufeff")), delimiter="\t", strict=True
            )
            if row
        ]
    except csv.Error as error:
        raise ParseError(f"Invalid typing-data TSV: {error}") from error
    if len(rows) < 2 or len(rows[0]) < 2:
        raise ParseError(
            "Typing data requires a TSV header, an identifier column, "
            "at least one locus and at least one profile."
        )

    header, *profiles = rows
    header = [name.strip() for name in header]
    if any(not name for name in header) or len(set(header)) != len(header):
        raise ParseError("Typing-data column names must be non-empty and unique.")

    seen_ids: set[str] = set()
    normalized_ids: set[str] = set()
    typed_rows: list[TypingRow] = []
    for row_number, row in enumerate(profiles, start=2):
        if len(row) != len(header):
            raise ParseError(
                f"Typing-data row {row_number} has {len(row)} columns; "
                f"expected {len(header)}."
            )
        identifier = row[0].strip()
        if not identifier:
            raise ParseError(
                f"Typing-data row {row_number} contains an empty identifier."
            )
        if identifier in seen_ids:
            raise ParseError(f"Duplicate typing-data identifier '{identifier}'.")
        seen_ids.add(identifier)
        node_id = slugify_label(identifier)
        if not node_id or node_id.startswith("union_"):
            raise ParseError(
                "Typing identifiers must normalize to non-empty, non-structural node IDs."
            )
        if node_id in normalized_ids:
            raise ParseError(
                "Typing identifiers collide after canonical normalization."
            )
        normalized_ids.add(node_id)
        if any(separator in identifier for separator in "\t\r\n"):
            raise ParseError(
                f"Typing-data row {row_number} contains an embedded tab or line break."
            )
        alleles: list[str | None] = []
        for column, cell in enumerate(row[1:], start=1):
            if "\t" in cell or "\r" in cell or "\n" in cell:
                raise ParseError(
                    f"Typing-data row {row_number} contains an embedded tab or line break."
                )
            value = cell.strip()
            if value in _MISSING_ALLELES:
                alleles.append(None)
            elif value.isascii() and value.isdecimal():
                alleles.append(value)
            else:
                raise ParseError(
                    f"Typing-data row {row_number}, locus {header[column]!r} "
                    "requires a nonnegative decimal allele ID or a missing value (blank, '-' or 'N')."
                )
        typed_rows.append(TypingRow(identifier, node_id, tuple(alleles)))

    if any(any(separator in cell for separator in "\t\r\n") for cell in header):
        raise ParseError(
            "Typing-data column names contain an embedded tab or line break."
        )
    return PreparedTypingProfiles(tuple(header), tuple(typed_rows))


def collapse_profile_graph(
    graph: ParsedGraph, membership: ProfileMembership
) -> ParsedGraph:
    """Contract known equivalent typing profiles, never arbitrary zero edges."""
    representative = {
        isolate_id: node_id
        for node_id, members in membership.items()
        for _, isolate_id in members
    }
    if set(representative) - set(graph.nodes):
        raise ParseError(
            "PhyloLib output omitted typing identifiers; refusing to lose isolate membership."
        )
    if (
        set(graph.nodes) - set(representative)
        or set(graph.nodes) - graph.explicit_node_ids
    ):
        raise ParseError(
            "PhyloLib output contains nodes that are not typing profiles; "
            "a Newick serialization junction cannot be used as an ST."
        )
    edges: dict[tuple[str, str], ParsedEdge] = {}
    for edge in graph.edges:
        source = representative.get(edge.source, edge.source)
        target = representative.get(edge.target, edge.target)
        if source == target:
            if edge.distance != 0:
                raise ParseError(
                    "Equivalent typing profiles have a non-zero PhyloLib edge."
                )
            continue
        key = tuple(sorted((source, target)))
        if key in edges and edges[key].distance != edge.distance:
            raise ParseError("Contracted typing edges have conflicting distances.")
        edges.setdefault(key, ParsedEdge(*key, edge.distance))
    return ParsedGraph(
        nodes=sorted({representative.get(node_id, node_id) for node_id in graph.nodes}),
        edges=[edges[key] for key in sorted(edges)],
        component_roots=tuple(
            dict.fromkeys(representative[root] for root in graph.component_roots)
        ),
        explicit_node_ids={
            representative.get(node_id, node_id) for node_id in graph.explicit_node_ids
        },
        warnings=list(graph.warnings),
    )


def validate_goeburst_tree(
    graph: ParsedGraph,
    membership: ProfileMembership,
    *,
    max_level: int | None = None,
) -> None:
    """Require a spanning tree, or a spanning forest for bounded goeBURST."""
    if set(graph.nodes) != set(membership):
        raise ParseError("goeBURST must retain every distinct profile.")
    if max_level is None and len(graph.edges) != len(graph.nodes) - 1:
        raise ParseError("A goeBURST Full MST must span one connected profile tree.")
    neighbors: dict[str, list[str]] = {node_id: [] for node_id in graph.nodes}
    for edge in graph.edges:
        if edge.distance is not None and not isfinite(edge.distance):
            raise ParseError("goeBURST output contains a non-finite edge distance.")
        if max_level is not None and (
            edge.distance is None or not 0 < edge.distance <= max_level
        ):
            raise ParseError("goeBURST edge exceeds the selected nLV level.")
        neighbors[edge.source].append(edge.target)
        neighbors[edge.target].append(edge.source)
    reached: set[str] = set()
    components = 0
    for start in graph.nodes:
        if start in reached:
            continue
        components += 1
        stack = [start]
        while stack:
            node = stack.pop()
            if node in reached:
                continue
            reached.add(node)
            stack.extend(
                neighbor for neighbor in neighbors[node] if neighbor not in reached
            )
    if len(graph.edges) != len(graph.nodes) - components:
        raise ParseError("goeBURST output must be an acyclic profile forest.")
    if max_level is None and components != 1:
        raise ParseError("A goeBURST Full MST must span one connected profile tree.")


def select_goeburst_root(
    matrix_path: Path,
    profiles: PreparedTypingProfiles,
    membership: ProfileMembership,
) -> str:
    return select_goeburst_roots(matrix_path, profiles, membership)[0]


def select_goeburst_roots(
    matrix_path: Path,
    profiles: PreparedTypingProfiles,
    membership: ProfileMembership,
    *,
    graph: ParsedGraph | None = None,
    max_level: int | None = None,
    matrix_ids: Collection[str] | None = None,
) -> tuple[str, ...]:
    """Stream PhyloLib's triangular Hamming matrix; rank distinct profiles by LV counts."""
    locus_count = len(profiles.loci)
    input_order = {row.node_id: index for index, row in enumerate(profiles.rows)}
    representative = {
        isolate_id: node_id
        for node_id, members in membership.items()
        for _, isolate_id in members
    }
    expected_ids = set(representative if matrix_ids is None else matrix_ids)
    counts: dict[str, dict[int, int]] = {node_id: {} for node_id in membership}
    highest_distance = 0
    previous: list[str] = []
    seen: set[str] = set()
    try:
        with matrix_path.open(encoding="utf-8", newline="") as stream:
            matrix = csv.reader(stream, delimiter="\t")
            size_row = next(matrix)
            if len(size_row) != 1 or int(size_row[0]) != len(expected_ids):
                raise ValueError("unexpected matrix size")
            for fields in matrix:
                if (
                    len(previous) >= len(expected_ids)
                    or len(fields) != len(previous) + 1
                ):
                    raise ValueError("invalid triangular matrix row")
                node_id = fields[0]
                if node_id not in expected_ids or node_id in seen:
                    raise ValueError("unknown or repeated matrix profile")
                for other, cell in zip(previous, fields[1:], strict=True):
                    number = float(cell)
                    distance = int(number)
                    if number != distance or not 0 <= distance <= locus_count:
                        raise ValueError("invalid Hamming distance")
                    left, right = representative[node_id], representative[other]
                    if left == right:
                        if distance != 0:
                            raise ValueError(
                                "equivalent profiles have nonzero distance"
                            )
                    elif distance == 0:
                        raise ValueError("distinct profiles have zero distance")
                    elif node_id == left and other == right:
                        highest_distance = max(highest_distance, distance)
                        counts[left][distance] = counts[left].get(distance, 0) + 1
                        counts[right][distance] = counts[right].get(distance, 0) + 1
                previous.append(node_id)
                seen.add(node_id)
        if seen != expected_ids:
            raise ValueError("matrix omitted typing profiles")
    except (OSError, ValueError, OverflowError, StopIteration, csv.Error) as error:
        raise ParseError(f"Invalid PhyloLib Hamming matrix: {error}") from error

    ranking_level = (
        highest_distance if max_level is None else min(highest_distance, max_level)
    )

    def rank(node: str):
        return (
            tuple(
                -counts[node].get(distance, 0)
                for distance in range(1, ranking_level + 1)
            ),
            min(input_order[isolate_id] for _, isolate_id in membership[node]),
        )

    if graph is None:
        return (min(counts, key=rank),)
    neighbors: dict[str, list[str]] = {node: [] for node in graph.nodes}
    for edge in graph.edges:
        neighbors[edge.source].append(edge.target)
        neighbors[edge.target].append(edge.source)
    reached: set[str] = set()
    roots: list[str] = []
    for start in graph.nodes:
        if start in reached:
            continue
        component: list[str] = []
        stack = [start]
        reached.add(start)
        while stack:
            node = stack.pop()
            component.append(node)
            for neighbor in neighbors[node]:
                if neighbor not in reached:
                    reached.add(neighbor)
                    stack.append(neighbor)
        roots.append(min(component, key=rank))
    return tuple(roots)
