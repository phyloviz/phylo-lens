"""Validate saved preparation and first-visual measurements against their run."""

import argparse
import csv
import json
import math
import tempfile
from collections import Counter
from pathlib import Path
from statistics import quantiles

from eval.scripts.artifacts.evidence import (
    EvidenceError,
    file_hash,
    write_json,
    checked_product,
    read_json,
    require,
    retained_inputs,
    verify_file,
)
from eval.scripts.experiments.analysis import summarize_preparation as summaries


def records(path):
    return [json.loads(line) for line in path.read_text().splitlines() if line]


def validate_matrix(directory, manifest, rows, partial):
    require(rows, "Campaign contains no observations")
    tools = (
        set(manifest["tool_dependencies"])
        if manifest["campaign"] == "external"
        else {"phylolens"}
    )
    sizes = manifest["conditions"]
    cells = {}
    for row in rows:
        key = (row["tool"], row["nodes"])
        cells.setdefault(key, []).append((row["warmup"], row["repetition"]))
    expected = Counter(
        [
            (True, 0),
            *((False, rep) for rep in range(1, manifest["measured_repetitions"] + 1)),
        ]
    )
    for key, actual in cells.items():
        tool, size = key
        require(
            tool in tools and size in sizes and Counter(actual) == expected,
            f"Invalid observation cell: {tool} at {size:,} nodes",
        )
    if partial:
        return
    for tool in tools:
        ran = [size for size in sizes if (tool, size) in cells]
        require(
            ran and ran == sizes[: len(ran)], f"Missing or nonconsecutive sizes: {tool}"
        )
        if len(ran) != len(sizes):
            stop = read_json(directory / "scaling-stops.json")
            require(
                tool in stop["stopped_tools"] and len(ran) >= 2,
                f"Missing final sizes without a scaling stop: {tool}",
            )
            for size in ran[-2:]:
                require(
                    not any(
                        row["status"] == "success" and not row["warmup"]
                        for row in rows
                        if row["tool"] == tool and row["nodes"] == size
                    ),
                    f"Scaling stop did not follow two failed sizes: {tool}",
                )


def validate_external(row, observation, evidence, browsers):
    control = read_json(observation / "control.json")
    require(
        control["tool"] == row["tool"]
        and Path(control["dataset"]).name == f"tree_fullmst_{row['nodes']}.nwk",
        "Browser control refers to a different tool or input",
    )
    raw = read_json(observation / "result.json")
    adapter = raw["adapter"]
    require(
        raw["status"] == "success" and not raw["errors"] and not raw["blocked"],
        "Browser result contains errors or blocked requests",
    )
    require(raw["gpu"]["hardware_accelerated"], "Browser used software rendering")
    require(
        raw["browser"]["viewport"] == {"width": 1440, "height": 900},
        "Unexpected viewport",
    )
    browsers.add(raw["browser"]["version"])
    require(
        abs(adapter["t_visual"] - adapter["t0"] - row["elapsed_ms"]) < 0.01,
        "Latency differs from the browser timestamps",
    )
    require(
        (observation / "after.png").stat().st_size > 0, "Missing post-load screenshot"
    )
    evidence["representation"] = adapter.get("representation")
    if row["tool"] == "phylotree":
        require(
            adapter["observed_counts"]["nodes"] == row["nodes"],
            "phylotree.js node count differs",
        )
    if row["tool"] != "phylolens":
        return

    start, ready, visual = (
        adapter[key] for key in ("t0", "t_preparation_ready", "t_visual")
    )
    require(start <= ready <= visual, "PhyloLens timing boundaries are out of order")
    evidence["public_load_to_ready_ms"] = ready - start
    evidence["ready_to_visual_ms"] = visual - ready
    preparation = [
        r for r in raw["requests"] if "/prepare/" in r["url"] and r.get("node_count")
    ]
    require(
        preparation
        and (preparation[-1]["node_count"], preparation[-1]["edge_count"])
        == (row["nodes"], row["nodes"] - 1),
        "PhyloLens prepared counts differ",
    )
    evidence["count_fidelity"] = (
        "verified preparation counts; not full edge/identity equivalence"
    )
    viewports = [
        r
        for r in raw["requests"]
        if "/viewport" in r["url"] and r.get("node_count") is not None
    ]
    require(
        viewports and all(not r.get("truncated") for r in viewports),
        "Missing or truncated initial viewport",
    )
    evidence["initial_viewport_reply"] = viewports[0]
    require(
        any(layer["pixels"]["valid"] for layer in adapter["visual"]["canvas_evidence"]),
        "PhyloLens viewport has no valid canvas geometry",
    )


def validate_observations(directory, manifest, rows):
    details, browsers = [], set()
    for row in rows:
        name = "warmup" if row["warmup"] else f"measured-{row['repetition']:03}"
        observation = directory / row["tool"] / str(row["nodes"]) / name
        try:
            require(
                read_json(observation / "observation.json") == row,
                "Observation receipt differs from the campaign record",
            )
            if row["status"] != "success":
                require(row.get("error"), "Failed observation has no diagnostic")
                continue
            elapsed = row["elapsed_ms"]
            require(
                isinstance(elapsed, (int, float))
                and math.isfinite(elapsed)
                and elapsed > 0,
                "Invalid elapsed time",
            )
            evidence = dict(row)
            if manifest["campaign"] == "external":
                validate_external(row, observation, evidence, browsers)
            else:
                counts = row["prepared"]["node_count"], row["prepared"]["edge_count"]
                require(
                    counts == (row["nodes"], row["nodes"] - 1),
                    "Prepared tree counts differ",
                )
                polls = read_json(observation / "polls.json")
                require(
                    polls and polls[-1]["body"]["status"] == "ready",
                    "Missing ready response",
                )
            if row["tool"] == "phylolens":
                profile = records(observation / "preparation-profile.jsonl")
                require(
                    profile and all(p["wall_s"] > 0 for p in profile),
                    "Invalid preparation profile",
                )
                phases = {p["phase"]: p for p in profile}
                require(
                    "graphviz_process_only" in phases, "Missing Graphviz process timing"
                )
                evidence["phases"] = phases
                samples = records(observation / "resources.jsonl")
                require(samples, "Missing process-tree memory samples")
                evidence["peak_process_tree_rss_bytes"] = max(
                    s["rss_bytes"] for s in samples
                )
                require(
                    (observation / "persistence-inventory.json").is_file(),
                    "Missing persistence inventory",
                )
            details.append(evidence)
        except EvidenceError as exc:
            raise EvidenceError(f"{row['tool']} {row['nodes']} {name}: {exc}") from exc
    require(len(browsers) <= 1, "Campaign used more than one Chromium version")
    return details, sorted(browsers)


def audit(directory, completed_cells_only=False, *, output=None):
    manifest = read_json(directory / "manifest.json")
    state = manifest["state"]
    require(
        state == "completed"
        or (completed_cells_only and state == "interrupted_infrastructure"),
        f"Cannot audit campaign in state {state}",
    )
    require(manifest["product_source_unchanged"], "Collector recorded source changes")
    require(
        manifest["campaign"] in {"external", "rq1"}, "Unknown preparation campaign type"
    )
    checked_product(directory, manifest)
    verify_file(directory / "client-bundle.js", manifest["client_bundle_sha256"])
    for name, checksum in manifest["harness_sha256"].items():
        verify_file(directory / "harness" / name, checksum)
    rows = records(directory / "observations.jsonl")
    validate_matrix(directory, manifest, rows, state != "completed")
    hashes = {}
    for row in rows:
        name = f"tree_fullmst_{row['nodes']}.nwk"
        checksum = row["source_sha256"]
        require(
            hashes.setdefault(name, checksum) == checksum,
            f"Input hash varies within campaign: {name}",
        )
    with tempfile.TemporaryDirectory(prefix="phylolens-audit-inputs-") as work:
        retained_inputs(directory, hashes, Path(work))
    details, browsers = validate_observations(directory, manifest, rows)
    summary = summaries(rows)
    require(
        summary == read_json(directory / "summary.json"),
        "Summary differs from the raw rows",
    )
    output = output if output is not None else directory / "audit-results"
    return write_reports(
        directory,
        output,
        manifest,
        rows,
        details,
        browsers,
        summary,
        completed_cells_only,
    )


def write_reports(
    directory, output, manifest, rows, details, browsers, summary, partial
):
    output.mkdir(parents=True, exist_ok=False)
    provenance = {
        key: manifest[key]
        for key in (
            "protocol",
            "product_commit",
            "product_fingerprint",
            "package_version",
            "published_release",
        )
    }
    for cell in summary:
        values = [
            row["elapsed_ms"]
            for row in details
            if not row["warmup"]
            and (row["tool"], row["nodes"]) == (cell["tool"], cell["nodes"])
        ]
        quartiles = (
            quantiles(values, n=4, method="inclusive")
            if len(values) > 1
            else [values[0] if values else None] * 3
        )
        cell.update(p25_ms=quartiles[0], p75_ms=quartiles[2])
    write_json(
        output / "summary-with-provenance.json",
        {"provenance": provenance, "cells": summary},
    )
    write_json(output / "audited-observations.json", details)
    with (output / "summary.csv").open("w") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(provenance) + list(summary[0]))
        writer.writeheader()
        writer.writerows(provenance | cell for cell in summary)

    result = {
        "passed": True,
        "manifest_sha256": file_hash(directory / "manifest.json"),
        "observations": len(rows),
        "successes": len(details),
        "measured": sum(not row["warmup"] for row in rows),
        "browser_versions": browsers,
        "product_fingerprint": manifest["product_fingerprint"],
        "raw_unchanged": True,
        "completed_cells_only": partial,
        "nodes_audited": sorted({row["nodes"] for row in rows}),
        "reports_sha256": {p.name: file_hash(p) for p in sorted(output.iterdir())},
    }
    write_json(output / "audit.json", result)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--completed-cells-only", action="store_true")
    args = parser.parse_args()
    result = audit(
        args.directory.resolve(),
        args.completed_cells_only,
        output=args.output.resolve() if args.output else None,
    )
    print(json.dumps(result, indent=2))
