"""Validate the saved first-visual and memory campaigns for the paper."""

import argparse
import csv
import gzip
import json
import math
from collections import Counter
from pathlib import Path
from statistics import median, quantiles
import xml.etree.ElementTree as ET

from eval.scripts.artifacts.evidence import (
    EvidenceError,
    file_hash,
    read_json,
    recorded_path,
    require,
    verify_file,
    write_json,
)
from eval.scripts.bioinformatics.protocol import (
    MIB,
    SAMPLE_S,
    SIZES,
    TOOLS,
    parse_fullmst,
)


def validate_raster(path, policy):
    # Pillow is pinned in eval/requirements-figures.txt. Decode saved evidence
    # independently of the browser and recompute its pixel receipt.
    from PIL import Image

    with Image.open(path) as image:
        image = image.convert("RGBA")
        width, height = image.size
        require(
            (width, height) == (policy["width"], policy["height"]),
            "Timed raster has the wrong dimensions",
        )
        ink, bins = [], set()
        for offset, (red, green, blue, alpha) in enumerate(image.get_flattened_data()):
            if alpha >= 8 and min(red, green, blue) <= 247:
                x, y = offset % width, offset // width
                ink.append((x, y))
                bins.add((4 * x // width, 4 * y // height))
    require(ink, "Timed raster is blank")
    min_x, max_x = min(x for x, _ in ink), max(x for x, _ in ink)
    min_y, max_y = min(y for _, y in ink), max(y for _, y in ink)
    return {
        "valid": len(ink) >= policy["minimum_ink_pixels"]
        and len(bins) >= policy["minimum_spatial_bins"]
        and max_x - min_x >= width * 0.05
        and max_y - min_y >= height * 0.05,
        "ink_pixels": len(ink),
        "spatial_bins": len(bins),
        "width": width,
        "height": height,
        "ink_bounds": {"minX": min_x, "minY": min_y, "maxX": max_x, "maxY": max_y},
    }


def validate_matrix(rows, manifest):
    policy = manifest["policy"]
    expected = {
        (n, warmup, repetition)
        for n in manifest["conditions"]
        for warmup, repetitions in (
            (True, [0] if manifest["warmups"] else []),
            (False, range(1, manifest["measured_repetitions"] + 1)),
        )
        for repetition in repetitions
    }
    counts = Counter((r["nodes"], r["warmup"], r["repetition"]) for r in rows)
    require(
        set(counts) == expected and all(value == 1 for value in counts.values()),
        "Missing/duplicate matrix cells",
    )
    require(
        [(r["nodes"], r["warmup"], r["repetition"]) for r in rows]
        == sorted(expected, key=lambda x: (x[0], not x[1], x[2])),
        "Observation ordering differs from protocol",
    )
    failed_sizes, stopped = 0, False
    for nodes in manifest["conditions"]:
        cell = [r for r in rows if r["nodes"] == nodes]
        for row in cell:
            require(
                row["tool"] == "grapetree",
                "Observation belongs to another viewer",
            )
            require(
                row["status"]
                in {
                    "success",
                    "failure",
                    "timeout",
                    "invalid_visual_output",
                    "skipped_scaling_stop",
                },
                "Unknown observation status",
            )
            require(
                (row["status"] == "skipped_scaling_stop") == stopped,
                "Incorrect scaling-stop state",
            )
            if row["status"] == "success":
                require(
                    isinstance(row["elapsed_ms"], (int, float))
                    and math.isfinite(row["elapsed_ms"])
                    and (0 < row["elapsed_ms"] <= policy["visual_timeout_ms"]),
                    "Successful observation has an invalid elapsed time",
                )
                require(
                    row["error"] is None,
                    "Successful observation contains an error",
                )
            else:
                require(
                    row["elapsed_ms"] is None and row["error"],
                    "Failed observation needs an error and no elapsed time",
                )
        measured = [r for r in cell if not r["warmup"]]
        failed_sizes = (
            failed_sizes + 1 if all(r["status"] != "success" for r in measured) else 0
        )
        stopped = (
            stopped or failed_sizes >= policy["stop_after_consecutive_failed_sizes"]
        )


def summarize(rows):
    result = []
    for nodes in sorted({r["nodes"] for r in rows}):
        measured = [r for r in rows if r["nodes"] == nodes and not r["warmup"]]
        values = [r["elapsed_ms"] for r in measured if r["status"] == "success"]
        quartiles = (
            quantiles(values, n=4, method="inclusive")
            if len(values) > 1
            else [values[0] if values else None] * 3
        )
        result.append(
            {
                "tool": "grapetree",
                "nodes": nodes,
                "measured": len(measured),
                "success": len(values),
                "failures": sum(
                    r["status"] not in ("success", "skipped_scaling_stop")
                    for r in measured
                ),
                "skipped": sum(r["status"] == "skipped_scaling_stop" for r in measured),
                "median_ms": median(values) if values else None,
                "p25_ms": quartiles[0],
                "p75_ms": quartiles[2],
            }
        )
    return result


def verify_run(directory, manifest, allow_validation):
    require(manifest["state"] == "completed", "GrapeTree collection is incomplete")
    final = manifest["classification"] == "final"
    require(allow_validation or final, "Validation runs cannot enter final results")
    policy = read_json(directory / "harness/eval/config/grapetree-external-v1.json")
    require(
        manifest["policy"] == policy and manifest["protocol"] == policy["protocol"],
        "GrapeTree policy differs from the saved configuration",
    )
    if final:
        require(manifest["harness_unchanged"], "Harness changed during collection")
        require(
            manifest["conditions"] == policy["nodes"]
            and manifest["warmups"] == 1
            and manifest["measured_repetitions"] == 3,
            "Unexpected final GrapeTree matrix",
        )
    verify_file(directory / "upstream.tar.gz", manifest["upstream_archive_sha256"])
    for base, inventory in (
        (directory, "artifact_sha256"),
        (directory / "harness", "harness_sha256"),
        (directory / "upstream", "upstream_files"),
    ):
        for name, checksum in manifest[inventory].items():
            verify_file(base / name, checksum)
    comparison = recorded_path(directory, manifest["comparison"]["path"])
    for name, checksum in manifest["comparison"]["files"].items():
        verify_file(comparison / name, checksum)
    return comparison


def validate_browser(raw, policy, final, runner_pids):
    require(
        raw["status"] == "success" and not raw["errors"] and not raw["blocked"],
        "Browser result contains errors or blocked requests",
    )
    require(raw["gpu"]["hardware_accelerated"], "Browser used software rendering")
    browser = raw["browser"]
    require(
        browser["headed"] and browser["version"] == policy["chromium_version"],
        "Unexpected Chromium build or display mode",
    )
    require(
        browser["playwright"] == policy["playwright_version"]
        and browser["viewport"] == policy["viewport"],
        "Unexpected browser driver or viewport",
    )
    if final or "runtime" in browser:
        expected = {
            key: policy[key]
            for key in ("viewport", "device_scale_factor", "locale", "timezone")
        }
        require(
            browser["runtime"] == expected,
            "Browser runtime differs from the saved policy",
        )
        pid = browser["runner_pid"]
        require(pid not in runner_pids, "Two observations share a browser runner")
        runner_pids.add(pid)


def validate_visual(observation, adapter, elapsed_ms, policy):
    require(
        adapter["status"] == "success" and adapter["input_trusted"],
        "Timed GrapeTree input was unsuccessful or untrusted",
    )
    require(
        adapter["t0"]
        < adapter["t_visual"]
        <= adapter["geometry_capture_started"]
        <= adapter["geometry_capture_finished"]
        <= adapter["finished_at"],
        "First-visual timestamps are out of order",
    )
    require(
        abs(adapter["t_visual"] - adapter["t0"] - elapsed_ms) < 1e-6,
        "Recorded latency differs from the browser timestamps",
    )

    pixels = validate_raster(observation / "timed-tree.png", policy["raster"])
    require(
        pixels == adapter["visual"]["pixels"],
        "Saved raster differs from timed-frame receipt",
    )
    require(pixels["valid"], "Timed raster has insufficient visible tree geometry")
    namespace = "{http://www.w3.org/2000/svg}"
    svg = ET.parse(observation / "timed-tree.svg").getroot()
    require(svg.tag == namespace + "svg", "Timed geometry is not SVG")
    shapes = {child.tag for child in svg}
    require(
        len(svg) >= 2
        and shapes <= {namespace + name for name in ("path", "circle", "line")}
        and namespace + "line" in shapes,
        "Timed SVG must contain tree marks and a branch",
    )
    for child in svg:
        values = (
            child.attrib["transform"].removeprefix("matrix(").removesuffix(")").split()
        )
        require(
            len(values) == 6 and all(math.isfinite(float(value)) for value in values),
            "Timed SVG contains an invalid transform",
        )
    with (observation / "after.png").open("rb") as screenshot:
        require(
            screenshot.read(8) == b"\x89PNG\r\n\x1a\n",
            "Missing post-load PNG screenshot",
        )


def validate_representation(observation, source, alerts):
    with gzip.open(observation / "representation.json.gz", "rt") as stream:
        native = json.load(stream)
    require(
        native["original_nodes"] == source["native_ids"],
        "Unexpected native node identities",
    )
    edges = Counter(
        (edge["source"], edge["target"], edge["distance"])
        for edge in native["original_links"]
    )
    require(
        edges == Counter(source["edges"]),
        "Imported weighted structure differs under preorder mapping",
    )
    leaves = [member for members in native["groups"].values() for member in members]
    require(
        Counter(leaves) == Counter(source["leaf_labels"]),
        "Leaf membership omitted or duplicated",
    )
    require(
        set(native["public_metadata_ids"]) == set(source["leaf_labels"]),
        "Native metadata IDs differ from the input leaf labels",
    )
    nodes, edges = native["displayed_nodes"], native["displayed_edges"]
    require(
        (nodes, edges) == (native["dom_nodes"], native["dom_edges"]),
        "Native representation and rendered mark counts differ",
    )
    require(edges == nodes - 1, "Displayed representation is not a tree")

    # The pinned MS-TREE.js import collapses by the edge at this rank.
    distances = sorted((edge[2] for edge in source["edges"]), reverse=True)
    threshold = distances[20000] if len(distances) > 20000 else 0
    require(
        native["collapse_threshold"] == threshold,
        "Native branch-collapse threshold differs",
    )
    require(
        len(alerts) == int(threshold > 0), "Unexpected number of branch-collapse alerts"
    )
    missing = len(set(source["labels"]) - set(native["original_nodes"]))
    return {
        "displayed_nodes": nodes,
        "displayed_edges": edges,
        "collapse_threshold": threshold,
        "missing_source_labels": missing,
        "preserved_leaf_labels": len(leaves),
        "full_label_identity_preserved": missing == 0,
        "imported_weighted_structure_under_preorder_mapping": True,
        "weighted_display_equivalence": "not established; native collapse changes representation",
    }


def read_first_visual_observations(directory, allow_validation=False):
    manifest = read_json(directory / "manifest.json")
    comparison = verify_run(directory, manifest, allow_validation)
    old_rows = read_json(comparison / "observations.json")
    rows = [
        json.loads(line)
        for line in (directory / "observations.jsonl").read_text().splitlines()
    ]
    validate_matrix(rows, manifest)
    sources = {}
    for item in manifest["inputs"]:
        path = verify_file(directory / item["retained_path"], item["sha256"])
        nodes = item["nodes"]
        require(
            {row["source_sha256"] for row in old_rows if row["nodes"] == nodes}
            == {item["sha256"]},
            f"Input differs from the retained three-tool comparison: {path.name}",
        )
        source = parse_fullmst(path.read_text())
        require(
            len(source["labels"]) == nodes
            and len(source["leaf_labels"]) == item["leaves"],
            f"Retained Newick counts differ: {path.name}",
        )
        sources[nodes] = (item, source)

    details, runner_pids = [], set()
    for row in rows:
        observation = directory / row["observation"]
        item, source = sources[row["nodes"]]
        try:
            require(
                read_json(observation / "observation.json") == row,
                "Observation receipt differs from the campaign record",
            )
            require(
                row["source_sha256"] == item["sha256"],
                "Observation recorded a different input",
            )
            if row["status"] != "success":
                continue
            raw = read_json(observation / "result.json")
            validate_browser(
                raw,
                manifest["policy"],
                manifest["classification"] == "final",
                runner_pids,
            )
            validate_visual(
                observation, raw["adapter"], row["elapsed_ms"], manifest["policy"]
            )
            fidelity = validate_representation(observation, source, raw["alerts"])
            details.append(
                {key: row[key] for key in ("nodes", "warmup", "repetition")} | fidelity
            )
        except EvidenceError as exc:
            raise EvidenceError(f"{row['observation']}: {exc}") from exc
    return manifest, rows, details, comparison


def validate_first_visual(directory, output, allow_validation=False):
    manifest, rows, details, comparison = read_first_visual_observations(
        directory, allow_validation
    )
    return write_first_visual_results(
        directory, output, manifest, rows, details, summarize(rows), comparison
    )


def write_first_visual_results(
    directory, output, manifest, rows, details, summary, comparison
):
    output.mkdir(parents=True, exist_ok=False)
    write_json(
        output / "summary.json",
        {
            "protocol": manifest["protocol"],
            "run_id": manifest["run_id"],
            "classification": manifest["classification"],
            "cells": summary,
        },
    )
    write_json(output / "fidelity.json", details)
    old_summary = read_json(comparison / "summary.json")
    combined = [
        {**r, "campaign": "retained-three-tool", "source": str(comparison)}
        for r in old_summary["cells"]
    ]
    if manifest["classification"] == "final":
        combined += [
            {**r, "campaign": manifest["run_id"], "source": str(directory)}
            for r in summary
        ]
    write_json(
        output / "four-tool-comparison.json",
        {
            "same_campaign": False,
            "retained_provenance": old_summary["provenance"],
            "grapetree_manifest_sha256": file_hash(directory / "manifest.json"),
            "cells": combined,
        },
    )
    with (output / "four-tool-comparison.csv").open("w") as stream:
        keys = [
            "tool",
            "nodes",
            "measured",
            "success",
            "median_ms",
            "p25_ms",
            "p75_ms",
            "campaign",
            "source",
        ]
        writer = csv.DictWriter(stream, fieldnames=keys, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(combined)
    result = {
        "passed": True,
        "classification": manifest["classification"],
        "observations": len(rows),
        "warmups": sum(r["warmup"] for r in rows),
        "measured": sum(not r["warmup"] for r in rows),
        "successes_measured": sum(
            not r["warmup"] and r["status"] == "success" for r in rows
        ),
        "raw_manifest_sha256": file_hash(directory / "manifest.json"),
        "raw_unchanged": True,
        "reports_sha256": {
            str(p.relative_to(output)): file_hash(p)
            for p in output.iterdir()
            if p.is_file()
        },
    }
    write_json(output / "validation.json", result)
    return result


# Resident-memory evidence


def read_memory_observations(directory):
    manifest = read_json(directory / "manifest.json")
    if not manifest["completed"] or manifest["classification"] != "comparison":
        raise ValueError("A completed comparison is required")
    for name, checksum in manifest["raw_sha256"].items():
        if file_hash(directory / name) != checksum:
            raise ValueError(f"Evidence changed: {name}")
    rows = read_json(directory / "observations.json")
    expected = {(tool, n, rep) for tool in TOOLS for n in SIZES for rep in range(4)}
    if (
        len(rows) != len(expected)
        or {(r["tool"], r["nodes"], r["repetition"]) for r in rows} != expected
    ):
        raise ValueError("Missing or repeated comparison cell")
    observations = []
    for row in rows:
        if row["warmup"]:
            continue
        path = directory / row["directory"]
        result_path = path / "result.json"
        # A saved success receipt is written after the screenshot and only
        # then can the memory runner enter cleanup. A cleanup timeout does
        # not invalidate a complete earlier observation.
        completed_before_timeout = (
            row.get("error", "").startswith("TimeoutExpired:")
            and result_path.is_file()
            and read_json(result_path)["status"] == "success"
        )
        if row["status"] != "success" and not completed_before_timeout:
            continue
        result = read_json(result_path)
        samples = read_json(path / "memory-samples.json")
        pid = str(read_json(path / "memory-ready.json")["browser_pid"])
        if (
            result["browser"]["version"] != "140.0.7339.16"
            or result["status"] != "success"
            or not result["gpu"]["hardware_accelerated"]
            or result["errors"]
            or result["blocked"]
            or not (path / "after.png").read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
        ):
            raise ValueError(f"Unverified browser result: {path}")
        offsets = [sample["offset_s"] for sample in samples]
        if (
            len(samples) < 20
            or offsets != sorted(set(offsets))
            or not 2.7 <= offsets[-1] < SAMPLE_S
            or any(
                pid not in s["browser_rss"]
                or len(s["browser_rss"]) < 3
                or bool(s["service_rss"]) != (row["tool"] == "phylolens")
                for s in samples
            )
        ):
            raise ValueError(f"Invalid process samples: {path}")
        browser = [sum(s["browser_rss"].values()) / MIB for s in samples]
        service = [sum(s["service_rss"].values()) / MIB for s in samples]
        observations.append(
            {
                **row,
                "memory_evidence": "complete_before_cleanup_timeout"
                if completed_before_timeout
                else "complete",
                "samples": len(samples),
                "browser_mib": median(browser),
                "service_mib": median(service),
                "combined_mib": median(a + b for a, b in zip(browser, service)),
            }
        )
    return rows, observations


def validate_memory(directory, output):
    rows, observations = read_memory_observations(directory)
    output.mkdir(parents=True, exist_ok=False)
    source = output / "observations.json"
    write_json(source, observations)
    result = {
        "passed": True,
        "scheduled": len(rows),
        "valid_measured": len(observations),
        "complete_before_cleanup_timeout": [
            row["directory"]
            for row in observations
            if row["memory_evidence"] == "complete_before_cleanup_timeout"
        ],
        "failed": [row for row in rows if row["status"] != "success"],
        "manifest_sha256": file_hash(directory / "manifest.json"),
        "observations_sha256": file_hash(source),
    }
    write_json(output / "validation.json", result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="measurement", required=True)
    memory = commands.add_parser("memory")
    timing = commands.add_parser("first-visual")
    timing.add_argument(
        "--allow-validation",
        action="store_true",
        help="Check a diagnostic campaign without including it in the paper results.",
    )
    for command in (memory, timing):
        command.add_argument("directory", type=Path, help="Saved raw campaign.")
        command.add_argument(
            "--output",
            type=Path,
            required=True,
            help="New directory for validated results.",
        )
    args = parser.parse_args()
    directory, output = args.directory.resolve(), args.output.resolve()
    if args.measurement == "memory":
        result = validate_memory(directory, output)
    else:
        result = validate_first_visual(directory, output, args.allow_validation)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
