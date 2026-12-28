from __future__ import annotations

import csv
import json
import logging
import os
import stat
import subprocess
import tempfile
from dataclasses import dataclass, replace
from functools import cache, lru_cache
from hashlib import file_digest, sha256
from pathlib import Path
from threading import Lock

from phylo_lens_server.config.settings import phylolib_timeout_seconds
from phylo_lens_server.data.parsers import ParsedGraph, ParseError, parse_newick_forest
from phylo_lens_server.data.typing_profiles import (
    PreparedTypingProfiles,
    ProfileMember,
    ProfileMembership,
    collapse_profile_graph,
    select_goeburst_root,
    select_goeburst_roots,
    validate_goeburst_tree,
)
from phylo_lens_server.domain.connections import ConnectionContext, ConnectionLimitError
from phylo_lens_server.domain.typing import GoeBurstOptions, TypingOptions

logger = logging.getLogger(__name__)

# The bridge builds PhyloLib profiles and calls Hamming. Its CLI infers the tree.
JAVA_COMMAND = "java"
ENV_PHYLOLIB_JAR = "PHYLO_LENS_PHYLOLIB_JAR"
ENV_PHYLOLIB_JAVA = "PHYLO_LENS_PHYLOLIB_JAVA"
ENV_PHYLOLIB_BRIDGE = "PHYLO_LENS_PHYLOLIB_BRIDGE"
BRIDGE_CLASS = "PhyloLensDistances"
BRIDGE_SOURCE = Path(__file__).with_name("java") / f"{BRIDGE_CLASS}.java"
PINNED_JAR_CHECKSUM = Path(__file__).with_name("phylolib.jar.sha256")
_UNREPRESENTABLE_ALLELE_EXIT = 2
_bridge_build_lock = Lock()

# Defaults: Hamming for allelic MLST, then goeBURST Full MST. Full MST uses
# every observed locus-variant level, which is appropriate for cg/wgMLST data
# and normally produces one connected spanning tree.
GOEBURST_FULL_MST_ALGORITHM = "goeburstfullmst"
MATRIX_FORMAT_SYMMETRIC = "symmetric"
TREE_FORMAT_NEWICK = "newick"

PROFILES_FILENAME = "profiles.txt"
MATRIX_FILENAME = "matrix.txt"
TREE_FILENAME = "tree.nwk"
MEMBERSHIP_FILENAME = "membership.tsv"

# Error reasons surfaced to the caller so an operator can tell an unavailable
# PhyloLib runtime apart from an algorithm failure, mirroring the sfdp degrade
# reasons.
TYPING_PHYLOLIB_RUNTIME_MISSING = "phylolib_runtime_missing"
TYPING_PHYLOLIB_JAR_MISMATCH = "phylolib_jar_mismatch"
TYPING_PHYLOLIB_DISTANCE_FAILED = "phylolib_distance_failed"
TYPING_PHYLOLIB_ALLELE_UNREPRESENTABLE = "phylolib_allele_unrepresentable"
TYPING_PHYLOLIB_ALGORITHM_FAILED = "phylolib_algorithm_failed"
TYPING_PHYLOLIB_DISTANCE_TIMEOUT = "phylolib_distance_timeout"
TYPING_PHYLOLIB_ALGORITHM_TIMEOUT = "phylolib_algorithm_timeout"
TYPING_PHYLOLIB_EMPTY_TREE = "phylolib_empty_tree"

ERR_TYPING_PHYLOLIB_RUNTIME_MISSING = (
    "Typing-data ingest requires a readable PhyloLib JAR configured with "
    f"{ENV_PHYLOLIB_JAR}."
)
ERR_TYPING_DISTANCE_FAILED = (
    "PhyloLib failed to calculate allelic distances from the typing profiles."
)
ERR_TYPING_ALGORITHM_FAILED = (
    "PhyloLib failed to build a tree from the distance matrix."
)
ERR_TYPING_DISTANCE_TIMEOUT = (
    "PhyloLib timed out while calculating allelic distances from the typing profiles."
)
ERR_TYPING_ALGORITHM_TIMEOUT = (
    "PhyloLib timed out while building a tree from the distance matrix."
)
ERR_TYPING_EMPTY_TREE = "PhyloLib produced an empty Newick tree."


class TypingNormalizeError(ValueError):
    """Raised when the PhyloLib typing-data normalizer path cannot produce a tree.

    Carries a machine-readable ``reason`` (one of the ``TYPING_*`` constants)
    alongside the human-readable message.
    """

    def __init__(self, message: str, *, reason: str) -> None:
        super().__init__(message)
        self.reason = reason


def _configured_phylolib_jar() -> Path:
    jar_path = os.environ.get(ENV_PHYLOLIB_JAR)
    if jar_path:
        try:
            path = Path(jar_path).resolve(strict=True)
            info = path.stat()
            if stat.S_ISREG(info.st_mode):
                _verify_jar(
                    path, (info.st_dev, info.st_ino, info.st_size, info.st_ctime_ns)
                )
                return path
        except OSError as error:
            raise TypingNormalizeError(
                ERR_TYPING_PHYLOLIB_RUNTIME_MISSING,
                reason=TYPING_PHYLOLIB_RUNTIME_MISSING,
            ) from error
    raise TypingNormalizeError(
        ERR_TYPING_PHYLOLIB_RUNTIME_MISSING,
        reason=TYPING_PHYLOLIB_RUNTIME_MISSING,
    )


@lru_cache(maxsize=1)
def _verify_jar(path: Path, _file_version: tuple[int, int, int, int]) -> None:
    """Verify once per file version. Grouping and candidate pruning assume 1.0.1."""
    expected = PINNED_JAR_CHECKSUM.read_text(encoding="ascii").strip()
    with path.open("rb") as stream:
        if file_digest(stream, "sha256").hexdigest() != expected:
            raise TypingNormalizeError(
                f"{ENV_PHYLOLIB_JAR} must point to the pinned PhyloLib 1.0.1 JAR "
                f"(SHA-256 {expected}).",
                reason=TYPING_PHYLOLIB_JAR_MISMATCH,
            )


def phylolib_typing_provenance(profiles: PreparedTypingProfiles) -> str:
    return json.dumps(
        {
            "typing_missing_loci_policy": "phylolib_hamming_v1",
            "loci": profiles.loci,
            "typing_profiles_sha256": sha256(
                profiles.algorithm_content.encode("utf-8")
            ).hexdigest(),
        },
        sort_keys=True,
    )


def _java_command() -> str:
    return os.environ.get(ENV_PHYLOLIB_JAVA, JAVA_COMMAND)


def _run_phylolib_cli(
    args: list[str],
    *,
    failure_reason: str,
    failure_message: str,
    timeout_reason: str,
    timeout_message: str,
) -> None:
    """Run one PhyloLib CLI subcommand through the configured local JAR."""
    jar_path = _configured_phylolib_jar()
    command = [_java_command(), "-jar", str(jar_path), *args]
    _run_command(
        command,
        step=args[0] if args else "?",
        failure_reason=failure_reason,
        failure_message=failure_message,
        timeout_reason=timeout_reason,
        timeout_message=timeout_message,
    )


def _run_command(
    command: list[str],
    *,
    step: str,
    failure_reason: str,
    failure_message: str,
    timeout_reason: str,
    timeout_message: str,
) -> None:
    try:
        subprocess.run(
            command,
            capture_output=True,
            text=True,
            check=True,
            timeout=phylolib_timeout_seconds(),
        )
    except subprocess.TimeoutExpired as error:
        logger.warning(
            "PhyloLib step %s timed out after %.1f seconds.",
            step,
            phylolib_timeout_seconds(),
        )
        raise TypingNormalizeError(timeout_message, reason=timeout_reason) from error
    except (OSError, subprocess.CalledProcessError) as error:
        stderr = getattr(error, "stderr", "") or ""
        logger.warning(
            "PhyloLib step %s failed (%s): %s",
            step,
            type(error).__name__,
            stderr.strip(),
        )
        raise TypingNormalizeError(failure_message, reason=failure_reason) from error


@cache
def _compile_bridge(jar_path: Path) -> tempfile.TemporaryDirectory[str]:
    """Keep local compiled classes for the life of this process."""
    directory = tempfile.TemporaryDirectory(prefix="phylolib-classes-")
    try:
        _run_command(
            [
                "javac",
                "--release",
                "21",
                "-cp",
                str(jar_path),
                "-d",
                directory.name,
                str(BRIDGE_SOURCE),
            ],
            step="compile distance bridge",
            failure_reason=TYPING_PHYLOLIB_RUNTIME_MISSING,
            failure_message="Could not compile the PhyloLib bridge. Source execution requires a Java 21 JDK (javac on PATH).",
            timeout_reason=TYPING_PHYLOLIB_DISTANCE_TIMEOUT,
            timeout_message=ERR_TYPING_DISTANCE_TIMEOUT,
        )
    except Exception:
        directory.cleanup()
        raise
    return directory


def _run_distance_bridge(
    mode: str, profiles: PreparedTypingProfiles, output: Path, *args: str
) -> None:
    jar_path = _configured_phylolib_jar()
    classes = os.environ.get(ENV_PHYLOLIB_BRIDGE)
    if not classes:
        with _bridge_build_lock:
            classes = _compile_bridge(jar_path).name
    input_path = output.with_name(PROFILES_FILENAME)
    input_path.write_text(profiles.algorithm_content, encoding="utf-8")
    try:
        _run_command(
            [
                _java_command(),
                "-cp",
                os.pathsep.join((classes, str(jar_path))),
                BRIDGE_CLASS,
                mode,
                str(input_path),
                str(output),
                *args,
            ],
            step=mode,
            failure_reason=TYPING_PHYLOLIB_DISTANCE_FAILED,
            failure_message=ERR_TYPING_DISTANCE_FAILED,
            timeout_reason=TYPING_PHYLOLIB_DISTANCE_TIMEOUT,
            timeout_message=ERR_TYPING_DISTANCE_TIMEOUT,
        )
    except TypingNormalizeError as error:
        cause = error.__cause__
        if (
            isinstance(cause, subprocess.CalledProcessError)
            and cause.returncode == _UNREPRESENTABLE_ALLELE_EXIT
        ):
            raise TypingNormalizeError(
                (cause.stderr or "").strip() or "PhyloLib cannot represent an allele.",
                reason=TYPING_PHYLOLIB_ALLELE_UNREPRESENTABLE,
            ) from error
        raise


def _read_membership(
    profiles: PreparedTypingProfiles, output: Path
) -> ProfileMembership:
    representatives: dict[str, str] = {}
    with output.open(encoding="utf-8", newline="") as stream:
        for row in csv.reader(stream, delimiter="\t"):
            if len(row) != 2 or row[0] in representatives:
                raise ParseError("Invalid PhyloLib profile membership.")
            representatives[row[0]] = row[1]
    return profiles.membership(representatives)


def phylolib_profile_membership(profiles: PreparedTypingProfiles) -> ProfileMembership:
    with tempfile.TemporaryDirectory(prefix="phylolib-groups-") as directory:
        output = Path(directory) / MEMBERSHIP_FILENAME
        _run_distance_bridge("groups", profiles, output)
        return _read_membership(profiles, output)


def phylolib_connections(
    profiles: PreparedTypingProfiles,
    context: ConnectionContext,
    threshold: int,
    limit: int,
) -> list[tuple[str, str, float]]:
    with tempfile.TemporaryDirectory(prefix="phylolib-connections-") as directory:
        context_path = Path(directory) / "context.tsv"
        with context_path.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream, delimiter="\t", lineterminator="\n")
            writer.writerows(
                ("node", node, owner) for node, owner in context.node_components.items()
            )
            writer.writerows(
                ("edge", *sorted((edge.source, edge.target)))
                for edge in context.tree_edges
            )
        output = Path(directory) / "connections.tsv"
        count = len(context.node_components)
        max_pairs = count * (count - 1) // 2
        _run_distance_bridge(
            "connections",
            profiles,
            output,
            str(context_path),
            str(min(threshold, len(profiles.loci))),
            str(min(limit, max_pairs)),
        )
        pairs = []
        with output.open(encoding="utf-8", newline="") as stream:
            for row in csv.reader(stream, delimiter="\t"):
                if row == ["limit_exceeded"]:
                    raise ConnectionLimitError.for_limit(limit)
                if len(row) != 3:
                    raise ParseError("Invalid PhyloLib connection result.")
                source, target, distance = row
                pairs.append((source, target, float(distance)))
        return pairs


@dataclass(frozen=True)
class RootedTypingForest:
    forest: ParsedGraph
    roots: tuple[str, ...]
    membership: ProfileMembership


def typing_profiles_to_rooted_forest(
    profiles: PreparedTypingProfiles,
    options: TypingOptions | None = None,
) -> RootedTypingForest:
    """Run PhyloLib's Full MST or bounded goeBURST and root each component.

    The bridge writes profile membership and a symmetric matrix. The PhyloLib CLI
    turns the matrix into a Newick tree or forest. Raises
    :class:`TypingNormalizeError` when no PhyloLib runtime is available or either
    stage fails.
    """
    bounded = isinstance(options, GoeBurstOptions)
    max_level = min(options.nlv, len(profiles.loci)) if bounded else None

    with tempfile.TemporaryDirectory(prefix="phylolib-") as tmp:
        files_dir = Path(tmp)
        membership_path = files_dir / MEMBERSHIP_FILENAME
        matrix_path = files_dir / MATRIX_FILENAME
        tree_path = files_dir / TREE_FILENAME
        _run_distance_bridge(
            "bounded" if bounded else "full",
            profiles,
            membership_path,
            str(matrix_path),
        )
        membership = _read_membership(profiles, membership_path)
        if len(membership) == 1:
            node_id = next(iter(membership))
            forest = ParsedGraph(
                (node_id,), (), component_roots=(node_id,), explicit_node_ids={node_id}
            )
            return RootedTypingForest(forest, (node_id,), membership)

        matrix_ref = f"{MATRIX_FORMAT_SYMMETRIC}:{matrix_path}"
        tree_ref = f"{TREE_FORMAT_NEWICK}:{tree_path}"
        _run_phylolib_cli(
            [
                "algorithm",
                "goeburst" if bounded else GOEBURST_FULL_MST_ALGORITHM,
                f"--matrix={matrix_ref}",
                f"--out={tree_ref}",
                *([f"--lvs={max_level}"] if bounded else []),
            ],
            failure_reason=TYPING_PHYLOLIB_ALGORITHM_FAILED,
            failure_message=ERR_TYPING_ALGORITHM_FAILED,
            timeout_reason=TYPING_PHYLOLIB_ALGORITHM_TIMEOUT,
            timeout_message=ERR_TYPING_ALGORITHM_TIMEOUT,
        )

        newick = (
            tree_path.read_text(encoding="utf-8").strip() if tree_path.exists() else ""
        )
        if not newick:
            logger.warning(ERR_TYPING_EMPTY_TREE)
            raise TypingNormalizeError(
                ERR_TYPING_EMPTY_TREE, reason=TYPING_PHYLOLIB_EMPTY_TREE
            )

        parsed = parse_newick_forest(newick)
        if bounded:
            # Standard goeBURST skips zero-distance links, so its matrix contains
            # representatives only. Isolate membership remains in the input.
            distinct = collapse_profile_graph(
                parsed,
                {node_id: (ProfileMember(node_id, node_id),) for node_id in membership},
            )
            validate_goeburst_tree(distinct, membership, max_level=max_level)
            roots = select_goeburst_roots(
                matrix_path,
                profiles,
                membership,
                graph=distinct,
                max_level=max_level,
                matrix_ids=membership.keys(),
            )
            # Separate components are expected here; Newick is only the CLI
            # serialization, so its input-forest warning does not apply.
            return RootedTypingForest(replace(distinct, warnings=()), roots, membership)

        root = select_goeburst_root(matrix_path, profiles, membership)
        distinct = collapse_profile_graph(parsed, membership)
        validate_goeburst_tree(distinct, membership)
        return RootedTypingForest(distinct, (root,), membership)
