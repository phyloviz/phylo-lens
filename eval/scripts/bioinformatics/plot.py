"""Plot the paper figures from validated first-visual or memory observations."""

import argparse
import csv
import json
import math
import os
import platform
import shutil
from statistics import median, quantiles
from pathlib import Path

from eval.scripts.artifacts.evidence import (
    file_hash,
    read_json,
    require,
    verify_file,
    write_json,
)
from eval.scripts.artifacts.chapter5 import COLORS, MARKERS, Renderer, ROOT, sha256
from eval.scripts.bioinformatics.protocol import SIZES, TOOLS

NAMES = {
    "phylolens": "PhyloLens",
    "phylotree": "Phylotree.js",
    "taxonium": "Taxonium",
    "grapetree": "GrapeTree",
}
STEM = "F5-external-first-visualization-with-grapetree"
CAPTION = (
    "Comparison of time to first visualization using each tool's native visualization path. "
    "Three measured runs and one excluded warm-up are used per tool and tree size; "
    "points show medians and whiskers P25--P75, with both axes logarithmic. "
    "GrapeTree was measured in a separate campaign using the same input hashes, "
    "Chromium 140.0.7339.16, Playwright 1.55.0 and viewport settings. "
    "Its endpoint follows native loading-overlay removal and validates tree geometry "
    "captured in that animation-frame callback; its native initial collapsing remains enabled. "
    "The systems use different first-valid-output criteria and initial representations, "
    "so these measurements do not imply equivalent full-tree rendering or identical displayed detail."
)


def validation_path(directory):
    path = directory / "validation.json"
    return path if path.is_file() else directory / "audit.json"


def generate_first_visual(source, original, output, dpi):
    receipt = validation_path(source)
    audit = read_json(receipt)
    require(
        audit["passed"] and audit["classification"] == "final",
        "A validated final GrapeTree campaign is required",
    )
    require(
        (audit["measured"], audit["successes_measured"], audit["warmups"])
        == (30, 30, 10),
        "The validated GrapeTree campaign does not contain the expected runs",
    )
    for name, identity in audit["reports_sha256"].items():
        require(sha256(source / name) == identity, f"Audited report changed: {name}")
    combined = json.loads((source / "four-tool-comparison.json").read_text())
    require(
        combined["same_campaign"] is False,
        "GrapeTree must be identified as a separate campaign",
    )
    cells = combined["cells"]
    require(len(cells) == 40, "Expected 40 four-tool data points")
    sizes = sorted({row["nodes"] for row in cells})
    require(
        len(sizes) == 10 and sizes[0] == 12500 and (sizes[-1] == 200000),
        "Unexpected tree-size matrix",
    )
    require(
        {(row["tool"], row["nodes"]) for row in cells}
        == {(tool, size) for tool in NAMES for size in sizes},
        "Missing or repeated tree-size cells",
    )
    rows = []
    for tool, name in NAMES.items():
        for cell in sorted(
            (row for row in cells if row["tool"] == tool), key=lambda row: row["nodes"]
        ):
            require(
                cell["success"] == cell["measured"] == 3,
                f"Expected three valid measurements for {tool} at {cell['nodes']} nodes",
            )
            require(
                all(
                    (
                        math.isfinite(cell[key])
                        for key in ("median_ms", "p25_ms", "p75_ms")
                    )
                ),
                f"Non-finite timing summary for {tool} at {cell['nodes']} nodes",
            )
            require(
                0 < cell["p25_ms"] <= cell["median_ms"] <= cell["p75_ms"],
                f"Invalid quartiles for {tool} at {cell['nodes']} nodes",
            )
            rows.append(
                {
                    "condition": f"{tool}-{cell['nodes']}",
                    "x": cell["nodes"] / 1000,
                    "series": name,
                    "n": 3,
                    "median": cell["median_ms"] / 1000,
                    "p25": cell["p25_ms"] / 1000,
                    "p75": cell["p75_ms"] / 1000,
                    "campaign": cell["campaign"],
                    "source": cell["source"],
                }
            )
    # Prove the existing three plotted series are numerically unchanged.
    with original.open() as stream:
        previous = {row["condition"]: row for row in csv.DictReader(stream)}
    for row in rows:
        if row["series"] != "GrapeTree":
            old = previous[row["condition"]]
            for key in ("x", "median", "p25", "p75"):
                require(
                    row[key] == float(old[key]),
                    f"Original plotted value changed: {row['condition']} {key}",
                )
    source_files = [
        source / name
        for name in (
            "four-tool-comparison.json",
            "four-tool-comparison.csv",
            "summary.json",
        )
    ] + [
        receipt,
        original,
        Path(__file__).resolve(),
        ROOT / "eval/scripts/artifacts/chapter5.py",
    ]
    identities = {str(path.resolve()): sha256(path) for path in source_files}
    output.mkdir(parents=True, exist_ok=False)
    os.environ.setdefault("MPLCONFIGDIR", str(output / "matplotlib-cache"))
    renderer = Renderer(output, identities, dpi)
    renderer.curves(
        STEM,
        rows,
        "Tree size (×10³ nodes; log scale)",
        "Time to first visualization (s; log scale)",
        CAPTION,
        logx=True,
        logy=True,
        size_ticks=True,
    )
    (output / "CAPTION.txt").write_text(CAPTION.replace("P25--P75", "P25–P75") + "\n")
    latex = (
        "\\begin{figure}[htbp]\n\\centering\n"
        f"\\includegraphics[width=\\linewidth]{{Images/{STEM}.pdf}}\n"
        f"\\caption{{{CAPTION}}}\n"
        "\\label{fig:external-first-visualization-four-tools}\n\\end{figure}\n"
    )
    (output / "CAPTION.tex").write_text(latex)
    manifest = {
        "python": platform.python_version(),
        "matplotlib": renderer.plt.matplotlib.__version__,
        "figures": renderer.records,
        "source_sha256": identities,
        "validation": {
            "series": 4,
            "plotted_points": len(rows),
            "measurements_per_point": 3,
            "original_three_series_unchanged": True,
            "same_campaign": False,
        },
    }
    (output / "FIGURE_MANIFEST.json").write_text(json.dumps(manifest, indent=2) + "\n")
    shutil.copyfile(__file__, output / "generator-source.py")
    print(
        json.dumps(
            {
                "output": str(output),
                "figure": STEM,
                "validation": manifest["validation"],
            },
            indent=2,
        )
    )


def generate_memory(directory, output):
    evidence = validation_path(directory)
    receipt = read_json(evidence)
    require(receipt["passed"], "A validated memory campaign is required")
    observations = read_json(
        verify_file(directory / "observations.json", receipt["observations_sha256"])
    )
    require(
        len(observations) == receipt["valid_measured"],
        "Audited observation count differs",
    )
    output.mkdir(parents=True, exist_ok=False)
    os.environ.setdefault("MPLCONFIGDIR", str(output / "matplotlib-cache"))
    fields = ("browser_mib", "combined_mib")
    cells = []
    for metric in fields:
        for tool, name in TOOLS.items():
            for count in SIZES:
                values = [
                    o[metric]
                    for o in observations
                    if o["tool"] == tool and o["nodes"] == count
                ]
                quartiles = (
                    quantiles(values, n=4, method="inclusive")
                    if len(values) > 1
                    else [values[0] if values else None] * 3
                )
                cells.append(
                    {
                        "metric": metric,
                        "tool": name,
                        "nodes": count,
                        "n": len(values),
                        "median": median(values) if values else None,
                        "p25": quartiles[0],
                        "p75": quartiles[2],
                    }
                )
    with (output / "observations.csv").open("w") as stream:
        fields_in_rows = list(dict.fromkeys(key for row in observations for key in row))
        writer = csv.DictWriter(stream, fieldnames=fields_in_rows)
        writer.writeheader()
        writer.writerows(observations)
    caption = (
        "Resident memory after opening the initial view of three Salmonella minimum spanning trees. "
        "(A) Sum of the resident set sizes (RSS) of the Chromium process and its descendants. "
        "(B) The same browser measurement plus the RSS of the local PhyloLens application server "
        "and its descendants at each sample. The server prepares the tree layout and supplies "
        "viewport data. For these Newick inputs the other three viewers process the trees in Chromium, "
        "so their values are identical in both panels. Each run contributes the median of samples taken "
        "at 100 ms intervals over 3 s, starting 2 s after the initial view. Points show medians across "
        "runs and bars show the 25th to 75th percentiles. Three measured runs and one excluded warm-up "
        "were scheduled per tool and tree size. The native initial views display different amounts of detail. "
        "The window covers the open view and excludes preparation peaks and navigation. "
        "Summing RSS can count shared memory pages more than once."
    )
    counts = [cell for cell in cells if cell["metric"] == fields[0] and cell["n"] != 3]
    if counts:
        caption += (
            " Valid run counts for incomplete conditions: "
            + ", ".join(
                f"{cell['tool']} at {cell['nodes']:,} nodes, n = {cell['n']}"
                for cell in counts
            )
            + "."
        )
    recovered = [
        o
        for o in observations
        if o["memory_evidence"] == "complete_before_cleanup_timeout"
    ]
    if recovered:
        caption += " The audit includes measurements with complete evidence before a cleanup timeout."
    alt_text = (
        "Two line plots compare resident memory at input sizes of 12,500, 100,000 and 200,000 nodes. "
        "Chromium memory changes little for PhyloLens. At 200,000 nodes, PhyloLens plus its server "
        "uses less memory than GrapeTree and phylotree.js, and more than Taxonium."
    )
    hashes = {
        str(p): file_hash(p)
        for p in (
            evidence,
            directory / "observations.json",
            Path(__file__),
            ROOT / "eval/scripts/artifacts/chapter5.py",
        )
    }
    renderer = Renderer(output, hashes, 300)
    renderer.plt.rcParams.update(
        {
            "font.size": 8,
            "legend.fontsize": 8,
            "xtick.labelsize": 8,
            "ytick.labelsize": 8,
            "axes.labelsize": 8.5,
        }
    )
    fig, axes = renderer.plt.subplots(
        1, 2, sharey=True, figsize=(178 / 25.4, 91 / 25.4), layout="constrained"
    )
    for ax, metric, label in zip(
        axes, fields, ("A  Chromium processes", "B  Chromium and application server")
    ):
        ax.spines[["top", "right"]].set_visible(False)
        ax.grid(axis="y", linewidth=0.45, alpha=0.35)
        ax.set_axisbelow(True)
        ax.text(
            0.03,
            0.96,
            label,
            transform=ax.transAxes,
            va="top",
            fontsize=8.5,
            weight="bold",
        )
        for index, tool in enumerate(TOOLS.values()):
            series = [r for r in cells if r["metric"] == metric and r["tool"] == tool]
            ys = [
                r["median"] / 1024 if r["median"] is not None else float("nan")
                for r in series
            ]
            errors = [
                [
                    abs(r["median"] - r[key]) / 1024
                    if r["median"] is not None
                    else float("nan")
                    for r in series
                ]
                for key in ("p25", "p75")
            ]
            ax.errorbar(
                SIZES,
                ys,
                yerr=errors,
                color=COLORS[index],
                linestyle=("-", "--", "-.", ":")[index],
                marker=MARKERS[index],
                capsize=3,
                markersize=4,
                label=tool,
            )
        ax.set_xticks(SIZES, [f"{size:,}" for size in SIZES])
    fig.supxlabel("Input tree size (nodes)", fontsize=8.5)
    highest = max((cell["p75"] or 0) / 1024 for cell in cells)
    axes[0].set_ylim(0, max(5.5, highest + 0.35))
    axes[0].set_ylabel("Summed resident set size (GiB)")
    handles, labels = axes[0].get_legend_handles_labels()
    fig.legend(handles, labels, frameon=False, loc="outside upper center", ncols=4)
    stem = "external-resident-memory"
    fig.savefig(
        output / f"{stem}.tif", dpi=1200, pil_kwargs={"compression": "tiff_lzw"}
    )
    # Keep the exported points in the units shown on the axes.
    plotted = [
        {
            "metric": r["metric"].replace("_mib", "_gib"),
            "tool": r["tool"],
            "nodes": r["nodes"],
            "n": r["n"],
            **{
                key: r[key] / 1024 if r[key] is not None else None
                for key in ("median", "p25", "p75")
            },
        }
        for r in cells
    ]
    renderer.save(fig, stem, plotted, caption)
    (output / "CAPTION.txt").write_text(caption + "\n\nAlt text: " + alt_text + "\n")
    write_json(
        output / "figure-evidence.json",
        {
            "scheduled": receipt["scheduled"],
            "valid_measured": len(observations),
            "complete_before_cleanup_timeout": [o["directory"] for o in recovered],
            "failed": receipt["failed"],
            "source_sha256": hashes,
            "production_tiff_sha256": file_hash(output / f"{stem}.tif"),
        },
    )
    print(output, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="figure", required=True)
    timing = commands.add_parser("first-visual")
    timing.add_argument(
        "--original",
        type=Path,
        default=ROOT
        / "eval/results/derived/chapter5-figures-current/F5-external-first-visualization.csv",
    )
    timing.add_argument("--dpi", type=int, default=300)
    memory = commands.add_parser("memory")
    for command in (timing, memory):
        command.add_argument("validation_directory", type=Path)
        command.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    source, output = args.validation_directory.resolve(), args.output.resolve()
    if args.figure == "first-visual":
        generate_first_visual(source, args.original.resolve(), output, args.dpi)
    else:
        generate_memory(source, output)


if __name__ == "__main__":
    main()
