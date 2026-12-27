# PhyloLens user guide

## Load and explore a tree

In **Data**, choose a Newick tree or a typing-profile table and select **Load
dataset**. You can add an ancillary table to color and inspect the observations.
Use **Explore** for tree operations and **Appearance** for labels and colors.

The underlying data remains a fully labelled tree/MST, or a forest after a
cut-off. Additional distance connections are a visual overlay: they do not
replace the tree, its branch structure, or its layout springs.

Zoom changes how much detail is visible. Amber triangles are automatic groups;
violet triangles are branches you deliberately collapsed. Triangle sizes give a
compressed indication of the number of tree nodes. Hover or select a symbol for
exact available counts. A tree node and a biological isolate are different units.

A compact key beside the graph explains the group or connection symbols present
in the current view. Open **About symbols** for the size explanation. The key
updates as you expand, collapse or change views; it disappears when none of those
symbols are present. Exact counts remain available when hovering or selecting.

## Choose a technical root

Select an ordinary node and choose **Use as technical root** in its inspector.
This reorients that component's branches and rebuilds detail groups while
preserving nodes, tree edges, distances, metadata and global coordinates.
**Restore default roots** returns all components to their original preparation
roots. Current roots are listed in the inspector.

Changing orientation clears folds, expansion choices and additional distance
connections. The **branch-drag anchor** controls dragging separately. Technical
roots do not identify evolutionary ancestors. See [technical roots](REROOTING.md)
for details and the browser API.

## Choose a distance operation

| Operation | Where | Effect |
| --- | --- | --- |
| **Tree cut-off** | **Explore → Distance operations → Configure tree cut-off** opens the setting in **Data**, before loading. | Removes tree edges above the cutoff and splits the tree into a forest. |
| **n Locus Variant (nLV)** (typing profiles) / **Cluster Nodes** (Newick) | **Explore → Distance operations**, after loading. For typing data, optionally request initial nLV links in **Data**. | Adds links between nodes at or below the threshold within each tree; keeps the original tree edges. |

Both use an inclusive maximum: a cutoff of 3 keeps tree edges of distance 3;
an nLV level of 3 connects profiles differing at up to 3 loci. Neither
setting controls zoom or automatic level-of-detail grouping.

## Choose initial nLV connections

For typing data, **Data → Add nLV connections on load** lets you choose the
**Initial nLV level** before loading. It is optional and off by default; its
level defaults to **1**. The app prepares the usual Full MST, applies any tree
cut-off, and then requests additional links within each remaining tree.

This is the same overlay available in Explore. A level of **2** adds missing
links between profiles differing at up to two loci. Longer backbone
edges stay in place unless removed by the separate tree cut-off. A level of
**0** does not remove the MST edges. Changing the overlay never joins separate
cut-off components or changes their CC labels.

The **Initial connection limit** defaults to **50,000** additional links. If it
is exceeded, the tree still loads, an explanation is shown, and no partial
overlay is applied. You can reduce the level or raise the limit and retry in
Explore. Change or remove the links there without reloading. Branch folding,
branch dragging, layout relaxation, and automatic detail remain available.

PNG captions record the applied overlay's distance metric and threshold.

## Tree cut-off: split a tree by distance

In **Data → Tree cut-off**, set **Cutoff distance**, then select **Load dataset**.
From **Explore → Distance operations**, **Configure tree cut-off** opens Data and
focuses that same field. This only navigates: it retains your input and settings
and does not apply the cutoff until you select **Load dataset**.
Every edge above that value is removed. Edges equal to the value are kept. All
nodes remain, including nodes that become isolated. The resulting trees appear
in **Forest overview** and their individual group tabs.

For typing-derived cutoff groups, tabs use **CC 1, CC 2, …**,
where CC means **Clonal Complex** at the chosen cutoff. These are local display numbers, not
reference database CC assignments, founder identifiers or stable biological
names. Changing the dataset or cutoff can change the numbering. Record the
cutoff and retained-locus policy when reporting these groups. An arbitrary
Newick forest does not establish clonal complexes, so its tabs use **Group 1,
Group 2, …**. Both naming schemes refer to the complete forest components,
not the automatic detail groups or manually collapsed branches.

For example, a cutoff of **3** keeps edges with distances 0, 1, 2 and 3 and
removes edges with distance 4 or greater. Decimal values are also supported.
Leave the field empty to keep every edge. To restore the original tree, clear
the field and load the same input again. A cutoff of **0** keeps zero-distance
edges; it does not mean “off”.

The distance is the value supplied on each tree edge. For a typing-derived MST,
it is the number of differing loci. For Newick, its meaning and units
come from the program that produced the tree. An edge length is not automatically
an allelic distance, a time or an evolutionary distance.
Thresholds use these numeric values, not the length of a line on screen.

Every edge needs a known distance for this operation. Missing values are not
treated as zero. If any are missing, supply a weighted input before applying a
cutoff. Removing labels or changing edge colors does not cut a tree.

Applying a cutoff rebuilds the layout and clears manual arrangements and folds.
It runs on the complete tree before automatic grouping, so a group cannot hide
an edge that should have been removed. Loading is explicit: scrolling and
changing the camera never rebuild the forest.

## n Locus Variant (nLV) and Cluster Nodes: add links

Load a dataset, then use **Explore → Distance operations → n Locus Variant (nLV)** for
typing data, or **Cluster Nodes** for Newick. Set the **nLV
level (maximum differing loci)** or **Maximum tree-path distance**, then select
**Apply connections**. Blue links
show qualifying relationships that are absent from the tree. Original tree
edges remain, including edges longer than this threshold. Use the separate tree
cutoff if you want to remove long tree edges.

Despite its name, **Cluster Nodes** adds links; it does not merge nodes or
replace them with triangles.

**Advanced options** contains the connection limit and the detailed distance
explanation. The threshold and apply/remove actions remain visible:

- **Typing profiles:** the number of differing loci, often called an
  n-locus variant or nLV threshold. Use a whole number. Missing loci follow the
  same PhyloLib policy as tree preparation: `0` is an ordinary allele; blank,
  `-` and `N` are missing. A locus counts as a difference if either value is
  missing, including when both are missing. Equivalent complete profiles share
  one node.
- **Newick:** the sum of branch lengths along the path between two named nodes,
  also called patristic distance. For example, branches of 0.1 and 0.2 along a
  path give distance 0.3. Decimal thresholds are supported. This measures the
  supplied tree; it does not recover the original allelic differences.

Distances equal to the threshold are included. Distinct named Newick nodes can
have a zero-distance connection. Automatically generated structural junctions
are excluded as endpoints. Missing branch lengths produce an explanation.

Connections stay inside the current forest components: they never join trees
separated by a cutoff. They appear only when both endpoints are visible ordinary
nodes. Expanding a group or manual fold can reveal its nodes' connections;
collapsing it hides those links. The status reports visible and total additional
connections. It does not assign an invented distance to a triangle.

**Remove connections** restores the tree-only display. Applying or removing
connections keeps the current camera and manual arrangement. The extra links
are not springs and do not redefine a branch when dragging or collapsing it.
Automatic layout, if enabled, may continue moving the original tree as usual.

The default limit is **50,000 additional connections** across the loaded forest.
You can change it before applying. If more qualify, the operation reports this
and retains your previous overlay. It never silently shows an incomplete
selection. Larger thresholds can make computation and rendering expensive.
An error remains visible while the view updates; apply again, remove connections
or load a dataset to clear it.
Connections are computed only when requested, not on every zoom. A new dataset
load clears them. No persistence across browser reloads is promised.

PNG exports with the legend enabled record the distance metric, threshold,
visible/total link count and any tree cutoff. For a publication, also record your
input, its provenance and any preprocessing choices.

## Evidence and limitations

Regression checks cover equality at the threshold, decimal and zero distances,
isolated nodes, retained node identities, missing values, forest components at
every prepared detail tier, and restoring the original layout version. These
are software correctness checks, not evidence of researcher task performance.
The [researcher walkthrough](validation/researcher-walkthrough.md) describes how
to collect that separate feedback.

Additional-connection checks compare the indexed algorithms with independent
tree-path and full Hamming calculations. They cover missing loci, equivalent
profiles, forest boundaries, zero and decimal paths, connection limits, obsolete
requests, folds and branch dragging. They do not establish an optimal threshold
or a biological grouping criterion for a particular study.
