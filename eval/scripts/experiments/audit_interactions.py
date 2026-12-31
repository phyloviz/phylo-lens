"""Validate saved RQ2/RQ4 measurements and their prepared LoD hierarchy."""

import argparse
import gzip
import json
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

from eval.scripts.artifacts.evidence import (
    ROOT,
    EvidenceError,
    write_json,
    checked_product,
    evidence_root,
    file_hash,
    read_json,
    recorded_path,
    require,
    retained_input,
    verify_file,
)
from eval.scripts.experiments.analysis import (
    frames,
    summarize_interactions as summarize,
)

LEGACY_COMMIT = "2a315171ece6812fdee7c8f87aba825eca183451"
DATA_SHA = "81b2a8a2646335f9217ad957f3879f3f34011866373ed514879b1304e75e2059"
PHASES = (
    "input_to_request_ms",
    "http_interval_ms",
    "response_to_snapshot_ms",
    "snapshot_to_two_raf_ms",
)


def verify_campaign(directory, manifest):
    protocol = manifest["protocol"]
    require(
        protocol in ("current-source-evidence-v2", "final-local-pr39-evidence-v1"),
        f"Unsupported RQ2/RQ4 protocol: {protocol}",
    )
    if protocol == "final-local-pr39-evidence-v1":
        require(
            manifest["product_commit"] == LEGACY_COMMIT,
            "Unexpected legacy product commit",
        )
    require(manifest["dataset_sha256"] == DATA_SHA, "Unexpected RQ2/RQ4 input")
    for name, checksum in manifest["harness_sha256"].items():
        saved = directory / "harness" / name
        verify_file(saved if saved.is_file() else directory / Path(name).name, checksum)
    verify_file(directory / "client-bundle.js", manifest["client_bundle_sha256"])
    require(manifest["evaluation_bundle_sha256"], "Missing browser build inventory")
    for name, checksum in manifest["evaluation_bundle_sha256"].items():
        relative = Path(name).relative_to("eval/browser/dist")
        verify_file(directory / "browser-dist" / relative, checksum)


def validate_matrix(rows, manifest):
    expected_conditions = {"rq2-replay": 7, "rq2-integrated": 4, "rq4": 7}
    groups = {}
    for row in rows:
        key = (row["campaign"], row["condition"])
        groups.setdefault(key, []).append((row["warmup"], row["repetition"]))
    require(
        Counter(campaign for campaign, _ in groups) == expected_conditions,
        "Missing or unexpected RQ2/RQ4 conditions",
    )
    rq4_warmups = manifest.get("rq4_warmups_per_condition", 0)
    require(rq4_warmups in (0, 1), "Unexpected RQ4 warm-up count")
    for (campaign, condition), observations in groups.items():
        count = 1 if manifest.get("smoke") else (7 if campaign == "rq4" else 5)
        expected = [(False, number) for number in range(1, count + 1)]
        if campaign != "rq4" or rq4_warmups:
            expected.append((True, 0))
        require(
            Counter(observations) == Counter(expected),
            f"Invalid repetitions: {condition}",
        )


def validate_replay(raw):
    replay = raw["replay"]
    require(
        replay["post_initial_viewport_request_count"] == 0,
        "Isolated replay fetched viewport data during the observation",
    )
    require(
        replay["controlled_setup"]["allExpanded"]
        and raw["snapshot"]["fixture_congruent"],
        "Isolated replay did not show the expected expanded fixture",
    )
    require(len(set(replay["response_checksums"])) == 1, "Replay payload changed")
    fixture = raw["fixture"]
    count = fixture["node_count"] + fixture["edge_count"] + fixture["triangle_count"]
    require(
        fixture["expected_primitive_count"] == count, "Replay primitive count differs"
    )


def validate_integrated(raw):
    first = raw["first"]
    require(
        first["t0"] <= first["initial"]["timestamp"] <= first["t1"] <= first["t2"],
        "Integrated first-visual boundaries are out of order",
    )
    request = next((r for r in raw["request_trace"] if r.get("responseMetadata")), None)
    require(request is not None, "Missing integrated viewport response")
    body = request["body"]
    require(
        body["lod_target_representations"] == 1066
        and "max_nodes" not in body
        and "cluster_id" not in body,
        "Integrated viewport used a different selection rule",
    )
    require(
        request["responseMetadata"]["payload_bytes"] == request["encodedBodySize"],
        "Integrated viewport byte counts differ",
    )


def validate_interaction(row, raw):
    start = raw["input_event"]["timestamp"]
    event = raw["event"]
    require(raw["input_event"]["isTrusted"], "RQ4 input was not trusted")
    require(
        event["boundary"]["sequence"] > raw["pre_operation"]["boundary"]["sequence"],
        "Interaction reused the pre-operation snapshot",
    )
    require(
        start <= event["timestamp"] <= raw["t_settled"],
        "RQ4 boundaries are out of order",
    )

    if row["target"]:
        cluster = row["target"]["cluster_id"]
        count = row["target"]["member_count"]
        initial = next(
            (
                item
                for item in raw["initial"]["diagnostics"]["aggregateTargets"]
                if item["clusterId"] == cluster
            ),
            None,
        )
        require(
            initial is not None and initial["representedNodeCount"] == count,
            f"Initial cluster membership differs: {cluster}",
        )
        require(
            raw["target"]["clusterId"] == event["boundary"]["clusterId"] == cluster,
            f"Interaction targeted the wrong cluster: {cluster}",
        )
        if row["condition"].startswith("expand-"):
            response = row["response"]
            require(
                (
                    response["node_count"],
                    response["edge_count"],
                    response["total_node_count"],
                )
                == (count + 1, count, count),
                f"Expansion response counts differ: {cluster}",
            )
        else:
            restored = next(
                (
                    item
                    for item in event["diagnostics"]["aggregateTargets"]
                    if item["clusterId"] == cluster
                ),
                None,
            )
            require(
                restored is not None
                and restored["representedNodeCount"] == count
                and restored["structuralFingerprint"]
                == initial["structuralFingerprint"],
                f"Collapse did not restore the original cluster: {cluster}",
            )

    if row["response"]:
        timing = row["timing"]
        require(
            all(timing[phase] >= 0 for phase in PHASES), "Negative RQ4 phase duration"
        )
        require(
            abs(
                sum(timing[phase] for phase in PHASES)
                - timing["interaction_display_ms"]
            )
            < 1e-6,
            "RQ4 phase durations do not add up",
        )
    if row["condition"] == "navigation":
        timers = raw["timer_trace"]
        fired = [timer for timer in timers if "fired" in timer]
        require(fired, "Missing fired navigation timer")
        last = max(fired, key=lambda timer: timer["fired"])
        issued = raw["relevant_requests"][-1]["fetchInvocationTimestamp"]
        return {
            "repetition": row["repetition"],
            "scheduled_delay_ms": last["delay_ms"],
            "native_to_last_schedule_ms": last["scheduled"] - start,
            "last_schedule_to_fire_ms": last["fired"] - last["scheduled"],
            "timer_fire_to_request_ms": issued - last["fired"],
            "timer_count": len(timers),
            "fired_timer_count": len(fired),
        }
    return None


def validate_observations(directory, manifest, rows):
    enriched, timer_evidence = [], []
    for row in rows:
        repetition = "warmup" if row["warmup"] else f"{row['repetition']:03}"
        relative = Path(row["campaign"], row["condition"], repetition, "result.json")
        require(
            relative.parts == Path(row["artifact"]).parts[-4:],
            f"Browser artifact is outside its observation directory: {row['artifact']}",
        )
        artifact = directory / relative
        if not artifact.is_file() and manifest.get("medium_rerun"):
            lineage = manifest["medium_rerun"]
            previous = recorded_path(directory, lineage["previous_run"])
            artifact = verify_file(
                previous / relative,
                lineage["previous_run_file_sha256"][relative.as_posix()],
            )
        try:
            require(artifact.is_file(), f"Missing browser observation: {artifact}")
            raw = read_json(artifact)
            require(
                row["valid"] and raw["status"] == "success",
                "Browser observation failed",
            )
            require(
                raw["gpu"]["hardware_accelerated"] and raw["gpu"]["backend"] == "Metal",
                "Expected hardware-accelerated Metal",
            )
            samples = row["frame_intervals_ms"]
            interaction = row["campaign"] == "rq4"
            # Capture-to-rAF is a partial gap, not an interval between frames.
            used = samples[1:] if interaction else samples
            item = row | {
                "frames": frames(used),
                "frame_intervals_ms": used,
                "partial_initial_frame_gap_ms": samples[0]
                if interaction and samples
                else None,
            }
            if row["campaign"] == "rq2-replay":
                validate_replay(raw)
            else:
                if row.get("response"):
                    response = row["response"]
                    require(
                        response["payload_bytes"] > 0
                        and response["truncated"] is False,
                        "Missing or truncated HTTP response",
                    )
                    timing = {
                        name: float(value)
                        for name, value in re.findall(
                            r"([a-z_]+);dur=([0-9.]+)", response["server_timing"] or ""
                        )
                    }
                    require(
                        {
                            "query",
                            "construction",
                            "json_serialization",
                            "schema_serialization",
                        }
                        <= timing.keys(),
                        "Incomplete Server-Timing phases",
                    )
                    require(
                        timing["schema_serialization"] >= timing["json_serialization"],
                        "Schema serialization is shorter than its JSON phase",
                    )
                    item["server_timing_ms"] = timing
                    item["displayed_elements"] = (
                        response["node_count"] + response["edge_count"]
                    )
                if interaction:
                    timer = validate_interaction(row, raw)
                    if timer:
                        timer_evidence.append(timer)
                else:
                    validate_integrated(raw)
            enriched.append(item)
        except EvidenceError as exc:
            raise EvidenceError(
                f"{row['condition']} repetition {row['repetition']}: {exc}"
            ) from exc
    return enriched, timer_evidence


def copy_database(directory, manifest, temporary):
    saved = recorded_path(directory, manifest["prepared_database"])
    root = evidence_root(directory)
    archive = saved.with_suffix(saved.suffix + ".gz")
    checksum = manifest.get("prepared_database_sha256")
    if checksum is None:
        ledger = root / "eval/results/derived/storage-compaction-masters-20261002.jsonl"
        if ledger.is_file():
            relative = saved.relative_to(root).as_posix()
            checksum = next(
                (
                    entry["original_sha256"]
                    for entry in map(json.loads, ledger.read_text().splitlines())
                    if entry["original"] == relative
                ),
                None,
            )
    copy = temporary / saved.name
    if saved.is_file() and checksum:
        shutil.copyfile(saved, copy)
    else:
        require(archive.is_file(), f"Missing prepared database: {archive}")
        if not checksum:
            bundle = root / "BUNDLE_MANIFEST.json"
            require(
                bundle.is_file(), f"No recorded hash for prepared database: {saved}"
            )
            files = read_json(bundle)["files"]
            relative = archive.relative_to(root).as_posix()
            require(
                relative in files,
                f"Prepared database is absent from the archive inventory: {relative}",
            )
            verify_file(archive, files[relative]["sha256"])
        with gzip.open(archive, "rb") as source, copy.open("wb") as target:
            shutil.copyfileobj(source, target)
    return verify_file(copy, checksum) if checksum else copy


def validate_layout(directory, manifest):
    with tempfile.TemporaryDirectory(prefix="phylolens-layout-audit-") as work:
        temporary = Path(work)
        product = checked_product(directory, manifest, temporary / "product-source")
        dataset = retained_input(
            directory, manifest["dataset_path"], manifest["dataset_sha256"], temporary
        )
        database = copy_database(directory, manifest, temporary)
        frozen_validator = directory / "harness/eval/scripts/run_local_rq34.py"
        if not frozen_validator.is_file():
            frozen_validator = directory / manifest.get(
                "layout_validator", "run_local_rq34.py"
            )
        result = subprocess.run(
            [
                sys.executable,
                "-E",
                "-B",
                "-m",
                "eval.scripts.experiments.validate_final_layout",
                str(product),
                str(dataset),
                str(database),
                str(frozen_validator),
                str(directory / "rq4-targets.json"),
                manifest["layout_version"],
            ],
            capture_output=True,
            cwd=ROOT,
            text=True,
            check=False,
        )
        require(
            result.returncode == 0,
            f"Saved hierarchy failed validation:\n{result.stderr}",
        )
        return json.loads(result.stdout)


def audit(directory, output):
    manifest = read_json(directory / "manifest.json")
    rows = read_json(directory / "observations.json")
    targets = read_json(directory / "rq4-targets.json")
    verify_campaign(directory, manifest)
    validate_matrix(rows, manifest)
    require(
        len({t["member_count"] for t in targets["targets"]}) == 3,
        "RQ4 target membership counts are not distinct",
    )
    enriched, timer_evidence = validate_observations(directory, manifest, rows)
    rq3 = validate_layout(directory, manifest)
    measured = Counter(row["campaign"] for row in rows if not row["warmup"])
    result = {
        "valid": True,
        "manifest_sha256": file_hash(directory / "manifest.json"),
        "total_observations": len(rows),
        "measured_observations": sum(measured.values()),
        "warmups": sum(row["warmup"] for row in rows),
        "rq2_replay_measured": measured["rq2-replay"],
        "rq2_integrated_measured": measured["rq2-integrated"],
        "rq4_measured": measured["rq4"],
        "global_representations": [row["representations"] for row in rq3],
    }
    write_reports(output, manifest, enriched, rq3, timer_evidence, result)
    return result


def write_reports(output, manifest, enriched, rq3, timer_evidence, audit):
    output.mkdir(parents=True, exist_ok=False)
    write_json(output / "analysis-observations.json", enriched)
    write_json(output / "navigation-timer-audit.json", timer_evidence)
    write_json(output / "rq3-link-validation.json", rq3)
    summary = summarize(enriched)
    write_json(output / "summary.json", summary)

    dispersion = {}
    for condition, cell in summary.items():
        observed = [
            row
            for row in enriched
            if row["condition"] == condition and not row["warmup"]
        ]
        metrics = {}
        for metric in cell["median_timing"]:
            values = [
                row["timing"][metric]
                for row in observed
                if row["timing"].get(metric) is not None
            ]
            quartiles = (
                statistics.quantiles(values, n=4, method="inclusive")
                if len(values) > 1
                else [values[0]] * 3
            )
            metrics[metric] = {
                "n": len(values),
                "median": statistics.median(values),
                "p25": quartiles[0],
                "p75": quartiles[2],
                "min": min(values),
                "max": max(values),
            }
        dispersion[condition] = metrics
    write_json(
        output / "timing-dispersion.json",
        {
            "quantile_method": "linear inclusive; warm-ups excluded",
            "conditions": dispersion,
        },
    )
    provenance = {
        key: manifest.get(key)
        for key in (
            "protocol",
            "product_commit",
            "product_fingerprint",
            "package_version",
            "published_release",
        )
    }
    write_json(
        output / "summary-with-provenance.json",
        {"provenance": provenance, "scenarios": summary},
    )

    audit["reports_sha256"] = {p.name: file_hash(p) for p in sorted(output.iterdir())}
    write_json(output / "audit.json", audit)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    audit(args.directory.resolve(), args.output.resolve())
    print(f"Audit passed: {args.output}")
