# Input formats

PhyloLens accepts tree/forest topology and sample metadata as separate inputs. The
service normalizes every supported source into one canonical forest before layout
preparation. Downstream clustering, persistence, viewport queries, and rendering
do not depend on the original source format.

## Supported sources

| Source | `format` / `sourceFormat` | Purpose |
| --- | --- | --- |
| Newick | `newick` | Import one phylogenetic tree or a disconnected forest |
| Typing profiles | `typing_data` | Derive a goeBURST MST or forest from MLST/cgMLST allelic profiles |
| Ancillary table | `ancillary_data` | Join epidemiological, clinical, geographic, or other sample attributes to graph nodes |
| Direct metadata | `metadata_schema` and `metadata_by_node_id` | Supply typed metadata programmatically |

The public browser API exposes the same input concepts as
`POST /api/graph/prepare`. See the [client API](../code/client/README.md) and
[HTTP API reference](./API_REFERENCE.md).

## Newick

### Accepted structure

PhyloLens accepts standard parenthesized Newick topology with:

- leaf labels;
- labeled or unlabeled internal nodes;
- branch lengths;
- quoted labels, including escaped single quotes;
- Newick comments enclosed in `[...]`;
- one tree with or without a trailing semicolon;
- multiple semicolon-terminated trees in one document.

Example:

```newick
('isolate 1':1.0,('isolate 2':2.0,'isolate 3':4.0)'internal clade':3.0)root;
```

A multi-tree document is interpreted as a **forest**. Components remain
disconnected; PhyloLens does not add a synthetic root or connecting edges.
Generated identifiers are namespaced per component to avoid collisions.

### Node identifiers

Explicit labels are normalized to stable, lowercase slug identifiers. For
example:

```text
"Isolate 42 / Lisbon" → isolate_42_lisbon
```

Unlabeled leaves and internal nodes receive deterministic generated identifiers
based on traversal order. Explicit labels are preferred whenever metadata must
be joined to a node.

Because normalization can transform punctuation and whitespace, applications
that provide `metadata_by_node_id` should use the canonical identifiers expected
by the graph, not presentation labels with arbitrary formatting.

### Branch lengths and edge distances

Newick branch lengths become canonical edge distances.

- finite, non-negative values are preserved;
- negative values are clamped to `0` and produce a warning;
- non-finite values are rejected;
- omitted branch lengths remain absent (`None`), including in partially weighted trees.

LoD uses topology and hop depth, not branch length. Evaluations that rely on
phylogenetic distance should use weighted input.

### Empty children and parser warnings

The parser tolerates selected dialect variations, including benign trailing
separators emitted by some tools. Recoverable conditions are returned in the
prepare result `warnings`. Structurally invalid Newick is rejected before job
submission.

### Metadata joins for Newick

Ancillary tables are joined only to **explicitly labeled** Newick nodes.
Generated identifiers for unlabeled leaves or internal nodes are not considered
stable external join targets.

## Typing profiles

### Purpose

`typing_data` accepts an allelic-profile matrix and derives an MST or forest
through the bundled PhyloLib command-line application:

```text
profile matrix
  → Hamming distance matrix
  → goeBURST Full MST or goeBURST up to nLV
  → Newick tree / forest
  → canonical PhyloLens forest
```

PhyloLens validates and normalizes the typing table. Its adapter passes every
profile and locus to PhyloLib's `Hamming` API, and PhyloLib's goeBURST CLI infers
the tree or forest from the resulting matrix. The adapter verifies the pinned
JAR because grouping and the connection index rely on its Hamming semantics.
The 1.0.1 CLI's `ml` reader requires multiple profiles and multiple loci and
can interpret a numeric locus header as a profile. Constructing the library's
`Profile` objects directly supports the PhyloLens table contract.

This path is appropriate for MLST and cgMLST-style profiles represented as
categorical allele identifiers. The resulting tree or forest is typing-derived
relationship structure; it should not be described as an inferred evolutionary
phylogeny without an analysis that supports that interpretation.

### Table contract

The table must contain:

- a header row;
- one identifier column followed by locus columns;
- one profile per row;
- tab-separated values.

Example:

```tsv
ST	adk	fumC	gdh
ST1	1	2	4
ST2	1	3	4
ST3	8	9	10
```

The first-column identifiers supply the graph node labels. Locus names are
recorded in source provenance, and PhyloLib compares the allele values by column.

### Missing loci and validation

Headers and profile identifiers must be non-empty and unique, and every row must
have the header's column count. PhyloLens trims surrounding whitespace in each
cell. Allele IDs are nonnegative decimal integers written with ASCII digits.
Empty cells, `-` and uppercase `N` represent a missing value. The allele `0` is
an observed value. All rows and loci are preserved. Apply any analysis-specific
locus filtering to the source before loading it.

The PhyloLib adapter rejects observed allele IDs outside the engine's signed
32-bit integer range. Integer spellings such as `01` and `1` represent the
same allele in PhyloLib. With the pinned PhyloLib 1.0.1 Hamming implementation,
a locus contributes one difference whenever either profile is missing a value,
including when both are missing. The same distance is used for grouping,
inference and additional connections.

For N rows and L loci of bounded field length, table validation takes O(NL) time
and space. Preparing and grouping profiles uses O(NL + N log N) work under
ordinary hash-map assumptions. The full inference matrix takes O(N²L) work and
O(N²) disk space in the worst case.

Source provenance records `typing_missing_loci_policy: phylolib_hamming_v1` and
the complete locus list, together with the SHA-256 of the normalized TSV passed
to the engine. The provenance participates in the layout version and also binds
additional allelic connections to that input. Reload typing datasets prepared
before the source fingerprint was recorded to add allelic connections. Stored
layouts remain readable without a database migration.

The synthetic [typing fixture](../examples/typing/README.md) provides a
hand-checkable reference matrix. Compatibility with a specific PHYLOViZ Online
run still requires validation against that run's input and settings.

### Equivalent profiles and isolate identity

Profiles with the same parsed integer alleles and no missing values represent
one profile. Rows containing missing values remain separate, even when their
submitted tokens are identical, because their Hamming distance is positive.
Full MST sends all input rows to PhyloLib, preserving their multiplicity during
tree construction. Standard goeBURST runs on distinct profiles because its
algorithm skips zero-distance links; original isolate membership is retained
separately for ancillary joining. Identifiers are normalized to safe Newick labels before conversion;
original IDs are retained separately. Empty, structural (`union_...`) or colliding
normalized identifiers are rejected rather than silently merged.

The result is contracted using known profile membership, with the smallest
canonical member ID naming each profile. Only edges internal to that known group
are removed, and those edges must have distance zero. Zero-length Newick input
branches are never contracted by this rule. A single unique profile yields one node with no edges and needs no goeBURST invocation.

Every typing row contributes one isolate, even without ancillary data. Each
original ID and its metadata are retained in `isolates_by_node_id`; `profile_count`
is the isolate count, not the number of matching ancillary rows. Typing ancillary
input permits at most one row per original isolate ID. Direct metadata can use
original IDs or canonical isolate IDs and overrides fields only for that isolate.
Grouped category counts combine those per-isolate records. Declared numeric
summaries use their mean and mixed declared booleans use null; original values
remain available in the isolate records.

### Algorithm and maximum nLV level

goeBURST Full MST uses every observed locus-variant level, so valid typing
profiles produce one connected spanning tree. Standard goeBURST may produce a
forest. A disconnected Full MST result is rejected.

The typing-data input offers **goeBURST Full MST (all levels)** and
**goeBURST (up to nLV)**. Full MST remains the default. Standard goeBURST exposes
a maximum nLV level, initially 3, which may be any positive integer. For example,
level 3 includes links with Hamming distance 1, 2, or 3. Profiles without a path
through those links remain in separate trees, including isolated nodes.

The library setting is `typingOptions: { algorithm: "goeburst", nlv: 3 }`;
the HTTP equivalent is `typing_options`. Omitting `nlv` uses 3. To request all
levels explicitly, use `{ algorithm: "goeburstfullmst" }` without `nlv`.
These options require a typing-data source. Identical profiles share one node
and retain all original isolates and ancillary observations in either mode.

The maximum inference level determines the prepared forest. **Add nLV connections
on load** and the Explore nLV control add distance links within those existing
trees; they do not change their component membership.

### Timeout and failures

Each PhyloLib subprocess has a configurable timeout. A timeout, unreadable JAR,
Java failure, malformed profile matrix, or invalid PhyloLib output fails the
prepare request with a structured job error. Like Graphviz layout failures,
typing-data conversion has no circular-layout fallback because it is required to
construct the topology itself.

## Ancillary metadata

Ancillary metadata is supplied independently from topology:

```ts
ancillaryData: {
  format: "tsv",
  join_column: "id",
  content: ancillaryTsv,
}
```

The HTTP field names are:

```json
{
  "ancillary_data": {
    "format": "tsv",
    "join_column": "id",
    "content": "..."
  }
}
```

### Supported table formats

| Value | Delimiter behavior |
| --- | --- |
| `csv` | comma |
| `tsv` | tab |
| `auto` | tab when the first line contains a tab; otherwise comma |

The first row must contain headers. `join_column` is required and must name one
of those headers. Blank join values are ignored.

### Join resolution

For each row, the service attempts:

1. an exact match against a canonical node identifier;
2. a match after applying the same slug normalization used for Newick labels.

For Newick, the eligible targets are explicitly labeled nodes. For typing data,
all canonical profile nodes are eligible.

Unmatched rows and graph nodes without ancillary rows do not fail preparation;
they produce warnings.

### Multiple rows per graph node

Multiple ancillary rows may map to the same node, which is common when several
isolates share one sequence type or allelic profile. PhyloLens stores the original
joined rows and derives one node-level summary:

- one distinct value is preserved as that scalar value;
- multiple distinct values are joined into a semicolon-separated string in
  first-seen order;
- an internal profile count records the number of joined rows;
- internal per-category counts support distribution visualizations.

Internal aggregation keys are excluded from the published metadata schema and
from search and region summaries. They remain in renderer metadata attached to
viewport nodes and representatives so the browser can construct profile counts
and categorical distribution wheels.

### Conflicts with direct metadata

Metadata is merged per node and per field. Values supplied directly through
`metadata_by_node_id` take precedence over values derived from ancillary rows for
the same node and key.

### Reserved keys

Callers must not define keys reserved for internal aggregation, including
`profile_count` and keys beginning with the internal category-count prefix.
Reserved keys are rejected during normalization.

## Direct typed metadata

Applications may provide metadata without a tabular file:

```ts
metadataSchema: [
  { key: "country", type: "string" },
  { key: "year", type: "number" },
  { key: "resistant", type: "boolean" },
],
metadataByNodeId: {
  isolate_a: { country: "Portugal", year: 2024, resistant: true },
},
```

Supported canonical types are:

| Type | Values |
| --- | --- |
| `string` | text |
| `number` | finite numeric values |
| `boolean` | `true` or `false` |
| `null` | null-only field |

Declared types control coercion. When no schema is supplied, the service infers
field types from observed values and publishes the resulting public schema with
the prepared layout.

## Reproducibility and identity

The content-derived `layout_version` includes:

- canonical topology and distances;
- node fields;
- metadata schema and metadata values;
- original ancillary rows after normalization;
- source format and stable source semantics;
- the explicit layout-pipeline version.

Equivalent dictionaries are serialized canonically, so insertion order does not
change the fingerprint. Changing persisted metadata invalidates reuse even when
topology is unchanged.

## Example files

The [`examples`](../examples/README.md) directory contains weighted and unweighted
Newick fixtures, a PHYLOViZ-derived *Streptococcus pneumoniae* tree, and matching
TSV ancillary metadata.
