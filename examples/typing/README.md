# Typing correctness fixture

`missing-loci.tsv` and `missing-loci-ancillary.tsv` are synthetic, non-sensitive
inputs. Expected results are in `missing-loci.expected.json`.

All four loci reach PhyloLib unchanged. Its pinned Hamming implementation treats
`0` as an ordinary allele. In particular, iso-A / iso-B has distance 1 and
iso-B / iso-D has distance 3. No row becomes equivalent through locus removal:
the prepared Full MST has four profile nodes, three edges, and four isolates.
The matrix is hand-checkable and is not a PHYLOViZ Online export.

Real-PhyloLib integration requires the pinned service runtime. Tests also cover
blank, `-` and `N` missing values (including missing/missing comparisons), numeric
allele equivalence, profile membership, both goeBURST modes and overlay distances.

## Reproduce the historical PHYLOViZ Online comparison

`scripts/audit-typing-reference.py` explicitly projects the global zero-locus
policy used by the September 2026 Online reference. That projection belongs to
the historical comparison script and is no longer application preprocessing.
See the [reference audit](../../docs/validation/typing-distance-reference.md)
for its original evidence and the resolved 90/91 display discrepancy.
