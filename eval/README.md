# Evaluation

Run commands from the repository root. See the [measurement protocol](docs/protocol.md)
and [browser setup](browser/README.md).

| Area | Purpose |
| --- | --- |
| [`scripts/experiments/`](scripts/experiments/) | Collect and audit preparation, viewport and interaction measurements, and run LoD experiments |
| [`scripts/bioinformatics/`](scripts/bioinformatics/) | Run, validate and plot the first-visual and memory comparisons |
| [`scripts/artifacts/`](scripts/artifacts/) | Verify saved files, render Chapter 5 and package the evidence |
| [`src/phylo_lens_eval/`](src/phylo_lens_eval/) | Original release and pilot protocols retained for historical reproduction |

Collectors save raw observations, inputs and the measured source. Audits verify
the saved campaign and write derived data to a new directory. Figures read the
audited data. Use new run IDs for collection and run timed campaigns separately.

## LoD and saved campaign audits

```sh
rtk proxy .venv/bin/python -m eval.scripts.experiments.lod_growth
rtk proxy .venv/bin/python -m eval.scripts.experiments.audit_preparation \
  eval/results/local/current-rq1-final-USER --output eval/results/derived/RQ1-REVIEW
rtk proxy .venv/bin/python -m eval.scripts.experiments.audit_interactions \
  eval/results/local/current-evidence-final-20261002 \
  --output eval/results/derived/RQ24-REVIEW
```

The [LoD growth report](../scripts/lod_growth_report.md) contains the expected
counts. The RQ2/RQ4 audit verifies a temporary copy of the archived SQLite layout
with the saved LoD validator. The October publication archive contains the
PhyloLens 0.2.2 source, Full-MST inputs and RQ1–RQ4 evidence. For an extracted
archive, pass the campaign's path inside the extraction.

## Bioinformatics figures

Both figures use PhyloLens 0.2.2. The three commands are `run`, `validate` and
`plot`, each with `first-visual` and `memory` subcommands. To redraw a paper
figure, start at `validate` with the saved observations. Install
`requirements-figures.txt` for the pinned Matplotlib and Pillow versions.

```sh
rtk proxy .venv/bin/python -m eval.scripts.bioinformatics.validate first-visual \
  eval/results/local/grapetree-external-final-20261208-001 \
  --output eval/results/derived/FIRST-VISUAL-VALIDATED
rtk proxy .venv/bin/python -m eval.scripts.bioinformatics.plot first-visual \
  eval/results/derived/FIRST-VISUAL-VALIDATED --output eval/results/derived/FIRST-VISUAL-REPRO

rtk proxy .venv/bin/python -m eval.scripts.bioinformatics.validate memory \
  eval/results/local/external-memory-comparison-001 \
  --output eval/results/derived/MEMORY-VALIDATED
rtk proxy .venv/bin/python -m eval.scripts.bioinformatics.plot memory \
  eval/results/derived/MEMORY-VALIDATED --output eval/results/derived/MEMORY-REPRO
```

The GrapeTree supplement uses native import and collapse behavior. Validation
checks the timed SVG and raster and verifies weighted structure under
GrapeTree's ID mapping. The RSS figure compares open native views at 12,500,
100,000 and 200,000 nodes. Its two panels show Chromium RSS and the total with
the local PhyloLens application server.

To collect new observations, run either command below. Add `--pilot` to
`run memory` for a 12,500-node check across the four viewers.

```sh
rtk proxy .venv/bin/python -m eval.scripts.bioinformatics.run first-visual \
  eval/results/local/FIRST-VISUAL-RUN --upstream-repo /path/to/GrapeTree
rtk proxy .venv/bin/python -m eval.scripts.bioinformatics.run memory \
  eval/results/local/MEMORY-RUN
```

## Chapter 5, export and tests

```sh
rtk proxy .venv/bin/python -m eval.scripts.artifacts.chapter5
rtk proxy .venv/bin/python -m eval.scripts.artifacts.export
rtk proxy .venv/bin/python -m pytest -c eval/pyproject.toml eval/tests
```

The Chapter 5 generator writes figures and source-data CSVs. The export command
previews the archive selected by [`publication.json`](publication.json).
Pass `--output /path/to/evidence.tar.gz` to create and verify it locally.
