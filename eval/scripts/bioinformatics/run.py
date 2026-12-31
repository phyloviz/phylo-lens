"""Collect the first-visual or resident-memory measurements for the paper."""

import argparse
import gzip
import io
import json
import os
import platform
import shutil
import signal
import subprocess
import sys
import tarfile
import time
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from pathlib import Path

import psutil

from eval.scripts.bioinformatics.protocol import (
    INTERVAL_S,
    SAMPLE_S,
    SETTLE_S,
    SIZES,
    TOOLS,
    parse_fullmst,
)
from eval.scripts.experiments.runtime import free_port, request
from eval.scripts.artifacts.evidence import (
    ROOT,
    checked_product,
    file_hash as digest,
    read_json as read,
    write_json as write,
)

EVAL = ROOT / "eval"
OLD = EVAL / "results/local/current-external-200k-final-20261002"
GRAPE = EVAL / "results/local/grapetree-external-final-20261208-001"
COMBINED = EVAL / "results/derived/grapetree-external-final-20261208-001"
RUNNERS = {
    tool: "grapetree-comparison-runner.mjs"
    if tool == "grapetree"
    else "external-comparison-runner.mjs"
    for tool in TOOLS
}


CONFIG = ROOT / "eval/config/grapetree-external-v1.json"
HARNESS = [
    "eval/config/grapetree-external-v1.json",
    "eval/scripts/bioinformatics/run.py",
    "eval/scripts/bioinformatics/validate.py",
    "eval/scripts/artifacts/evidence.py",
    "eval/scripts/bioinformatics/protocol.py",
    "eval/browser/src/grapetree-comparison-runner.mjs",
    "eval/browser/src/grapetree-visual.mjs",
    "eval/browser/package.json",
    "eval/browser/package-lock.json",
    "eval/browser/tests/grapetree-visual.test.mjs",
    "eval/tests/bioinformatics/test_grapetree.py",
]


@contextmanager
def browser_runner(path, control, script):
    control_path = path / "control.json"
    write(control_path, control)
    with (path / "browser.log").open("w") as log:
        child = subprocess.Popen(
            [
                "rtk",
                "proxy",
                "node",
                str(EVAL / "browser/src" / script),
                str(control_path),
                str(path / "result.json"),
            ],
            stdout=log,
            stderr=log,
            start_new_session=True,
        )
        try:
            yield child
        finally:
            if child.poll() is None:
                os.killpg(child.pid, signal.SIGTERM)
                try:
                    child.wait(5)
                except subprocess.TimeoutExpired:
                    os.killpg(child.pid, signal.SIGKILL)
                    child.wait()


# Resident-memory campaign


def stage_sources(directory):
    old, grape, audit = (
        read(OLD / "manifest.json"),
        read(GRAPE / "manifest.json"),
        read(COMBINED / "audit.json"),
    )
    if (
        not audit["passed"]
        or digest(GRAPE / "manifest.json") != audit["raw_manifest_sha256"]
    ):
        raise ValueError("GrapeTree source campaign has not been verified")
    if not read(OLD / "audit.json")["passed"]:
        raise ValueError("Retained PhyloLens campaign did not pass audit")
    checked_product(OLD, old, directory / "product-source")
    product_hashes = {
        name: checksum
        for name, checksum in old["product_source_sha256"].items()
        if ".ruff_cache" not in Path(name).parts
    }
    if digest(OLD / "client-bundle.js") != old["client_bundle_sha256"]:
        raise ValueError("PhyloLens archived browser bundle does not match")
    if any(
        digest(GRAPE / "upstream" / name) != checksum
        for name, checksum in grape["upstream_files"].items()
    ):
        raise ValueError("GrapeTree upstream differs from the audited source")
    bundle = directory / "wrappers/phylolens/phylolens-client.js"
    wrappers = {}
    for tool in TOOLS:
        if tool == "grapetree":
            continue
        original = OLD / "wrappers" / tool
        wrapper = directory / "wrappers" / tool
        shutil.copytree(
            original,
            wrapper,
            ignore=shutil.ignore_patterns("node_modules", ".DS_Store"),
        )
        modules = wrapper / "node_modules"
        modules.mkdir()
        for child in (original / "node_modules").iterdir():
            if not child.name.startswith("."):
                (modules / child.name).symlink_to(child.resolve(strict=True))
        if tool == "phylolens":
            shutil.copyfile(OLD / "client-bundle.js", bundle)
            (wrapper / "vite.config.js").write_text(
                "export default "
                + json.dumps(
                    {"resolve": {"alias": {"@phyloviz/phylo-lens": str(bundle)}}}
                )
                + ";\n"
            )
        wrappers[tool] = str(wrapper)
    harness = [
        Path(__file__),
        EVAL / "scripts/bioinformatics/protocol.py",
        EVAL / "scripts/experiments/runtime.py",
        EVAL / "scripts/artifacts/evidence.py",
        EVAL / "browser/package-lock.json",
        *(
            EVAL / "browser/src" / name
            for name in sorted(
                set(RUNNERS.values())
                | {"external-memory-window.mjs", "grapetree-visual.mjs"}
            )
        ),
    ]
    harness_dir = directory / "harness"
    harness_dir.mkdir()
    for path in harness:
        shutil.copyfile(path, harness_dir / path.name)
    return (
        wrappers,
        {
            "phylolens_version": old["package_version"],
            "phylolens_fingerprint": old["product_fingerprint"],
            "phylolens_bundle_sha256": digest(bundle),
            "phylolens_product_source_sha256": product_hashes,
            "grapetree_revision": grape["policy"]["upstream_commit"],
            "playwright": read(EVAL / "browser/node_modules/playwright/package.json")[
                "version"
            ],
            "wrapper_sha256": {
                str(p.relative_to(directory)): digest(p)
                for name in wrappers.values()
                for p in Path(name).rglob("*")
                if p.is_file() and "node_modules" not in p.parts
            },
            "harness_sha256": {p.name: digest(p) for p in harness_dir.iterdir()},
        },
        grape,
    )


def rss_tree(root):
    members = {root.pid: root.memory_info().rss}
    for child in root.children(recursive=True):
        try:
            members[child.pid] = child.memory_info().rss
        except psutil.NoSuchProcess:
            continue
    return members


@contextmanager
def serve_phylolens(product, path):
    port = free_port()
    url = f"http://127.0.0.1:{port}"
    env = {
        **os.environ,
        "PYTHONPATH": str(product / "code/server/src"),
        "PHYLO_LENS_PREPARED_LAYOUT_STORE_DIR": str(path / "persistence"),
        "PHYLO_LENS_PREPARE_JOB_BACKEND": "local",
        "PHYLO_LENS_CORS_ORIGINS": "*",
    }
    with (path / "server.log").open("w") as log:
        process = subprocess.Popen(
            [
                "rtk",
                "proxy",
                sys.executable,
                "-m",
                "uvicorn",
                "phylo_lens_server.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
            ],
            cwd=product,
            env=env,
            stdout=log,
            stderr=log,
        )
        try:
            deadline = time.monotonic() + 30
            while True:
                try:
                    request(url + "/health", timeout=1)
                    break
                except OSError:
                    if process.poll() is not None or time.monotonic() >= deadline:
                        raise RuntimeError(
                            f"PhyloLens startup failed: {path / 'server.log'}"
                        )
                    time.sleep(0.1)
            yield url, process, path / "persistence"
        finally:
            process.terminate()
            try:
                process.wait(10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def sample_window(child, path, service_pid, deadline):
    while not (path / "memory-ready.json").is_file():
        if child.poll() is not None:
            return
        if time.monotonic() >= deadline:
            raise TimeoutError("Native visual did not reach memory window")
        time.sleep(0.1)
    browser = psutil.Process(read(path / "memory-ready.json")["browser_pid"])
    if child.pid not in {p.pid for p in browser.parents()}:
        raise RuntimeError("Browser PID is not owned by this observation")
    service = psutil.Process(service_pid) if service_pid else None
    start = time.monotonic() + SETTLE_S
    end = start + SAMPLE_S
    time.sleep(SETTLE_S)
    samples = []
    while time.monotonic() < end:
        sample_time = time.monotonic() - start
        browser_rss = rss_tree(browser)
        if len(browser_rss) < 3 or min(browser_rss.values()) < 0:
            raise RuntimeError("Missing Chromium process or renderer")
        service_rss = rss_tree(service) if service else {}
        if set(browser_rss) & set(service_rss):
            raise RuntimeError("Browser and service process trees overlap")
        samples.append(
            {
                "offset_s": sample_time,
                "browser_rss": browser_rss,
                "service_rss": service_rss,
            }
        )
        time.sleep(max(0, INTERVAL_S - (time.monotonic() - start - sample_time)))
    if len(samples) < 20 or samples[-1]["offset_s"] < 2.7:
        raise RuntimeError("Incomplete memory sampling window")
    write(path / "memory-samples.json", samples)
    (path / "memory-done").touch()


def observe_memory(tool, control, path, service_pid):
    with browser_runner(path, control, RUNNERS[tool]) as child:
        deadline = time.monotonic() + (525 if tool == "phylolens" else 165)
        sample_window(child, path, service_pid, deadline)
        code = child.wait(max(5, deadline - time.monotonic()))
    if code or not (path / "result.json").is_file():
        raise RuntimeError(f"Browser runner exited {code}")
    result = read(path / "result.json")
    if result["status"] != "success" or not result["gpu"]["hardware_accelerated"]:
        raise RuntimeError(
            result.get("error") or "Native viewer did not finish successfully"
        )
    if (
        not (path / "memory-samples.json").is_file()
        or not (path / "after.png").is_file()
    ):
        raise RuntimeError("Missing window or visual evidence")


def collect_memory(directory, pilot):
    if shutil.disk_usage(ROOT).free < 3 * 2**30:
        raise OSError("Insufficient free space for transient PhyloLens preparation")
    directory.mkdir(parents=True, exist_ok=False)
    wrappers, source, grape = stage_sources(directory)
    if source["playwright"] != "1.55.0":
        raise ValueError("Expected Playwright 1.55.0")
    sizes = [12500] if pilot else SIZES
    repetitions = [1] if pilot else list(range(4))
    inputs = []
    for count in sizes:
        item = next(i for i in grape["inputs"] if i["nodes"] == count)
        path = GRAPE / item["retained_path"]
        if digest(path) != item["sha256"]:
            raise ValueError(f"Audited input changed: {path}")
        inputs.append({"nodes": count, "path": str(path), "sha256": item["sha256"]})
    manifest = {
        "classification": "pilot" if pilot else "comparison",
        "sizes": sizes,
        "repetitions": repetitions,
        "tools": list(TOOLS),
        "measurement": "Median sampled sum of process resident set sizes after the initial native view opens",
        "settle_s": SETTLE_S,
        "sample_s": SAMPLE_S,
        "interval_s": INTERVAL_S,
        "host": platform.platform(),
        "host_ram_bytes": psutil.virtual_memory().total,
        "graphviz": subprocess.check_output(
            ["rtk", "proxy", "sfdp", "-V"], stderr=subprocess.STDOUT, text=True
        ).strip(),
        "inputs": inputs,
        "source": source,
        "completed": False,
    }
    write(directory / "manifest.json", manifest)
    rows = []
    for item in inputs:
        count = item["nodes"]
        canonical = parse_fullmst(Path(item["path"]).read_text())
        expected = {
            "nodes": count,
            "edges": count - 1,
            "leaves": len(canonical["leaf_labels"]),
            "name": f"tree_fullmst_{count}",
        }
        for rep in repetitions:
            for tool in TOOLS:
                path = (
                    directory
                    / tool
                    / str(count)
                    / ("warmup" if rep == 0 else f"measured-{rep}")
                )
                path.mkdir(parents=True)
                control = {"dataset": item["path"], "memory": str(path)}
                if tool == "grapetree":
                    control.update(
                        upstream=str(GRAPE / "upstream"),
                        policy=grape["policy"],
                        directory=str(path),
                    )
                else:
                    control.update(
                        tool=tool,
                        wrapper=wrappers[tool],
                        expected=expected,
                        labels=canonical["labels"],
                        screenshot=str(path / "after.png"),
                    )
                service = (
                    serve_phylolens(directory / "product-source", path)
                    if tool == "phylolens"
                    else nullcontext((None, None, None))
                )
                row = {
                    "tool": tool,
                    "nodes": count,
                    "repetition": rep,
                    "warmup": rep == 0,
                    "directory": str(path.relative_to(directory)),
                    "source_sha256": item["sha256"],
                }
                print(count, rep, tool, flush=True)
                try:
                    with service as (url, process, _):
                        if tool != "grapetree":
                            control.update(port=free_port(), apiUrl=url)
                        observe_memory(
                            tool, control, path, process.pid if process else None
                        )
                    row.update(status="success")
                except Exception as error:
                    row.update(
                        status="failure", error=f"{type(error).__name__}: {error}"
                    )
                finally:
                    if (path / "persistence").exists():
                        shutil.rmtree(path / "persistence")
                rows.append(row)
                write(directory / "observations.json", rows)
                print(row["status"], row.get("error", ""), flush=True)
    manifest["completed"] = True
    manifest["raw_sha256"] = {
        str(p.relative_to(directory)): digest(p)
        for p in directory.rglob("*")
        if p.is_file() and "node_modules" not in p.parts and p.name != "manifest.json"
    }
    write(directory / "manifest.json", manifest)


# First-visual campaign


def command(*args):
    return subprocess.check_output(["rtk", "proxy", *map(str, args)], text=True).strip()


def observe_first_visual(control, directory, parent_timeout):
    try:
        with browser_runner(directory, control, RUNNERS["grapetree"]) as child:
            code = child.wait(timeout=parent_timeout)
    except subprocess.TimeoutExpired:
        return {
            "status": "timeout",
            "elapsed_ms": None,
            "error": f"{parent_timeout} s observation process-group watchdog",
        }
    if code or not (directory / "result.json").exists():
        return {
            "status": "failure",
            "elapsed_ms": None,
            "error": f"Browser runner exited {code}; inspect browser.log",
        }
    result = json.loads((directory / "result.json").read_text())
    if result["status"] != "success":
        return {
            "status": result["status"],
            "elapsed_ms": None,
            "error": result.get("error") or "Invalid browser observation",
        }
    return {"status": "success", "elapsed_ms": result["elapsed_ms"], "error": None}


def collect_first_visual(args):
    policy = json.loads(CONFIG.read_text())
    nodes = args.nodes or policy["nodes"]
    if nodes != sorted(set(nodes)) or any(n not in policy["nodes"] for n in nodes):
        raise ValueError("Use unique increasing sizes from the retained series")
    if not args.validation and nodes != policy["nodes"]:
        raise ValueError("A final campaign requires all ten sizes")
    baseline = args.comparison.resolve()
    if not json.loads((baseline / "audit.json").read_text())["passed"]:
        raise ValueError("Existing comparison has not passed audit")
    old_rows = json.loads((baseline / "observations.json").read_text())
    inputs = []
    for count in nodes:
        source = args.thesis_root / f"data/salmonella/fullmst/tree_fullmst_{count}.nwk"
        identity = digest(source)
        if {r["source_sha256"] for r in old_rows if r["nodes"] == count} != {identity}:
            raise ValueError(f"Input differs from retained comparison: {count}")
        parsed = parse_fullmst(source.read_text())
        if len(parsed["labels"]) != count or len(parsed["edges"]) != count - 1:
            raise ValueError(f"Incorrect canonical size: {source}")
        inputs.append(
            {
                "nodes": count,
                "path": str(source.resolve()),
                "sha256": identity,
                "leaves": len(parsed["leaf_labels"]),
            }
        )
    installed = json.loads(
        (ROOT / "eval/browser/node_modules/playwright/package.json").read_text()
    )
    if installed["version"] != policy["playwright_version"]:
        raise ValueError("Pinned Playwright 1.55.0 is required")
    if shutil.disk_usage(ROOT).free < 2 * 1024**3:
        raise OSError(
            "At least 2 GiB free space is required for retained SVG/raster evidence"
        )
    directory = args.directory.resolve()
    directory.mkdir(parents=True, exist_ok=False)
    upstream = directory / "upstream"
    upstream.mkdir()
    archive = subprocess.check_output(
        [
            "rtk",
            "proxy",
            "git",
            "-C",
            str(args.upstream_repo),
            "archive",
            policy["upstream_commit"],
            "MSTree_holder.html",
            "static",
            "LICENSE",
            "README.md",
        ]
    )
    (directory / "upstream.tar.gz").write_bytes(gzip.compress(archive, mtime=0))
    with tarfile.open(fileobj=io.BytesIO(archive)) as source:
        source.extractall(upstream, filter="data")
    for rel in HARNESS:
        target = directory / "harness" / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / rel, target)
    for item in inputs:
        target = directory / "inputs" / f"tree_fullmst_{item['nodes']}.nwk"
        target.parent.mkdir(exist_ok=True)
        shutil.copyfile(item["path"], target)
        item["retained_path"] = str(target.relative_to(directory))
    environment = {
        "platform": platform.platform(),
        "python": platform.python_version(),
        "node": command("node", "--version"),
        "cpu": command("sysctl", "-n", "machdep.cpu.brand_string"),
        "memory_bytes": int(command("sysctl", "-n", "hw.memsize")),
        "display_metadata": json.loads(
            command("system_profiler", "-json", "SPDisplaysDataType")
        ),
    }
    manifest = {
        "protocol": policy["protocol"],
        "classification": "validation" if args.validation else "final",
        "state": "running",
        "run_id": directory.name,
        "created_utc": datetime.now(timezone.utc).isoformat(),
        "policy": policy,
        "conditions": nodes,
        "inputs": inputs,
        "environment": environment,
        "upstream_archive_sha256": digest(directory / "upstream.tar.gz"),
        "upstream_files": {
            str(p.relative_to(upstream)): digest(p)
            for p in sorted(upstream.rglob("*"))
            if p.is_file()
        },
        "harness_sha256": {rel: digest(ROOT / rel) for rel in HARNESS},
        "comparison": {
            "path": str(baseline),
            "files": {
                p: digest(baseline / p)
                for p in ("audit.json", "summary.json", "observations.json")
            },
        },
        "repository_head": command("git", "rev-parse", "HEAD"),
        "warmups": 0 if args.validation else policy["warmups"],
        "measured_repetitions": 1
        if args.validation
        else policy["measured_repetitions"],
        "timing": "Trusted native Confirm capture; already-staged Newick; 500 ms UI delay and normal collapsing included",
        "validation": "Immutable same-callback tree-only SVG raster, after timestamp; no later-frame retry",
        "setup_network": "Offline static viewer; exact MicroReact decorative logo replaced locally; expected backend probe 501 retained",
        "comparability": "Separate GrapeTree campaign; existing three-tool raw evidence and identities remain unchanged",
    }
    write(directory / "manifest.json", manifest)
    failed_sizes, stopped = 0, False
    for item in inputs:
        count = item["nodes"]
        cell = []
        for repetition in range(manifest["warmups"] + manifest["measured_repetitions"]):
            warmup = repetition < manifest["warmups"]
            number = repetition - manifest["warmups"] + 1
            observation = (
                directory
                / "grapetree"
                / str(count)
                / ("warmup" if warmup else f"measured-{number:03}")
            )
            observation.mkdir(parents=True)
            print(
                count,
                "warmup" if warmup else f"measured-{number}",
                "skipped" if stopped else "running",
                flush=True,
            )
            row = {
                "tool": "grapetree",
                "nodes": count,
                "warmup": warmup,
                "repetition": 0 if warmup else number,
                "source_sha256": item["sha256"],
                "observation": str(observation.relative_to(directory)),
            }
            if stopped:
                row.update(
                    status="skipped_scaling_stop",
                    elapsed_ms=None,
                    error="Two consecutive all-measured-failure sizes",
                )
            else:
                control = {
                    "upstream": str(upstream),
                    "policy": policy,
                    "dataset": str(directory / item["retained_path"]),
                    "directory": str(observation),
                }
                try:
                    row.update(
                        observe_first_visual(
                            control, observation, policy["parent_timeout_seconds"]
                        )
                    )
                except (
                    Exception
                ) as error:  # Retain terminal infrastructure failures; never retry.
                    row.update(
                        status="failure",
                        elapsed_ms=None,
                        error=f"{type(error).__name__}: {error}",
                    )
            write(observation / "observation.json", row)
            with (directory / "observations.jsonl").open("a") as output:
                output.write(json.dumps(row) + "\n")
            if not warmup:
                cell.append(row)
            print("  ", row["status"], row["elapsed_ms"], flush=True)
        if not stopped:
            failed_sizes = (
                failed_sizes + 1 if all(r["status"] != "success" for r in cell) else 0
            )
            stopped = failed_sizes >= policy["stop_after_consecutive_failed_sizes"]
    manifest["state"] = "completed"
    manifest["finished_utc"] = datetime.now(timezone.utc).isoformat()
    manifest["harness_unchanged"] = all(
        digest(ROOT / rel) == identity
        for rel, identity in manifest["harness_sha256"].items()
    )
    manifest["artifact_sha256"] = {
        str(p.relative_to(directory)): digest(p)
        for p in sorted(directory.rglob("*"))
        if p.is_file() and p.name != "manifest.json"
    }
    write(directory / "manifest.json", manifest)
    print("COMPLETED", directory, flush=True)
    return directory


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="measurement", required=True)
    memory = commands.add_parser(
        "memory", help="Sample browser and server RSS after opening."
    )
    memory.add_argument(
        "--pilot", action="store_true", help="Run the 12,500-node check."
    )
    timing = commands.add_parser(
        "first-visual", help="Measure the GrapeTree supplement."
    )
    timing.add_argument("--upstream-repo", type=Path, default=ROOT.parent / "GrapeTree")
    timing.add_argument("--thesis-root", type=Path, default=ROOT.parent / "Thesis")
    timing.add_argument(
        "--comparison",
        type=Path,
        default=EVAL / "results/derived/current-external-combined-20261002",
    )
    timing.add_argument(
        "--validation", action="store_true", help="Collect a diagnostic run."
    )
    timing.add_argument("--nodes", type=int, nargs="+")
    for command in (memory, timing):
        command.add_argument(
            "directory", type=Path, help="New directory for the raw campaign."
        )
    args = parser.parse_args()
    if args.measurement == "memory":
        collect_memory(args.directory.resolve(), args.pilot)
    else:
        collect_first_visual(args)


if __name__ == "__main__":
    main()
