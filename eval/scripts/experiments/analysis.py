"""Summary statistics for preparation, viewport and interaction studies."""

import math
import statistics


def frames(values):
    values = sorted(values)
    if not values:
        return {"count": 0}
    above = sum(value > 50 for value in values)
    return {
        "count": len(values),
        "median_ms": statistics.median(values),
        "p95_ms": values[math.ceil(0.95 * len(values)) - 1],
        "max_ms": max(values),
        "above_50ms_count": above,
        "above_50ms_proportion": above / len(values),
    }


def summarize_interactions(rows):
    result = {}
    for key in sorted({r["condition"] for r in rows}):
        selected = [r for r in rows if r["condition"] == key and not r["warmup"]]
        good = [r for r in selected if r["valid"]]
        metrics = {
            name: statistics.median(
                [
                    r["timing"][name]
                    for r in good
                    if isinstance(r["timing"].get(name), (float, int))
                ]
            )
            for name in {
                n
                for r in good
                for n, v in r["timing"].items()
                if isinstance(v, (float, int))
            }
        }
        result[key] = {
            "observations": len(selected),
            "valid": len(good),
            "median_timing": metrics,
            "pooled_frames": frames([v for r in good for v in r["frame_intervals_ms"]]),
            "response": good[0].get("response") if good else None,
            "target": good[0].get("target") if good else None,
            "median_heap_delta_bytes": statistics.median(
                [r["heap_delta"] for r in good if r["heap_delta"] is not None]
            )
            if any(r["heap_delta"] is not None for r in good)
            else None,
        }
    return result


def summarize_preparation(rows):
    result = []
    for key in sorted({(r["tool"], r["nodes"]) for r in rows}):
        measured = [
            r for r in rows if (r["tool"], r["nodes"]) == key and not r["warmup"]
        ]
        good = [r for r in measured if r["status"] == "success"]
        result.append(
            {
                "tool": key[0],
                "nodes": key[1],
                "measured": len(measured),
                "success": len(good),
                "failures": len(measured) - len(good),
                "median_ms": statistics.median(r["elapsed_ms"] for r in good)
                if good
                else None,
            }
        )
    return result
