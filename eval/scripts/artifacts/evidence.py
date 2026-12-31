"""Read and verify the evidence saved by an evaluation campaign."""

import hashlib
import json
import tarfile
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parents[3]
ARCHIVE = Path("eval/results/publication/phylo-lens-thesis-evidence-20261002.tar.gz")
HISTORICAL_DATASET = "code/server/src/phylo_lens_server/domain/dataset.py"
ARCHIVED_DATASET = HISTORICAL_DATASET.replace("dataset.py", "models.py")


class EvidenceError(ValueError):
    """The retained evidence does not satisfy the evaluation protocol."""


def require(condition, message):
    if not condition:
        raise EvidenceError(message)


def read_json(path):
    return json.loads(path.read_text())


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2, default=str) + "\n")


def file_hash(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify_file(path, expected):
    require(path.is_file(), f"Missing retained file: {path}")
    require(file_hash(path) == expected, f"Retained file hash differs: {path}")
    return path


def evidence_root(campaign):
    for parent in campaign.resolve().parents:
        if parent.name == "eval" and (parent / "results").is_dir():
            return parent.parent
    return ROOT


def recorded_path(campaign, recorded):
    """Rebase repository-relative evidence paths after extraction."""
    parts = Path(recorded).parts
    for index in range(len(parts) - 1):
        if parts[index : index + 2] == ("eval", "results"):
            return evidence_root(campaign).joinpath(*parts[index:])
    return Path(recorded)


def archive_for(campaign):
    return evidence_root(campaign) / ARCHIVE


def checked_product(campaign, manifest, destination=None):
    """Verify recorded product bytes, recovering the frozen archive if needed."""
    hashes = {
        name: checksum
        for name, checksum in manifest.get("product_source_sha256", {}).items()
        if ".ruff_cache" not in PurePosixPath(name).parts
    }
    require(hashes, "Campaign does not record product source hashes")
    for name in hashes:
        relative = PurePosixPath(name)
        require(
            not relative.is_absolute() and ".." not in relative.parts,
            f"Invalid product source path: {name}",
        )
    snapshot = campaign / "product-source"
    filenames = {name: name for name in hashes}
    if HISTORICAL_DATASET in hashes and not (snapshot / HISTORICAL_DATASET).is_file():
        filenames[HISTORICAL_DATASET] = ARCHIVED_DATASET
    if all(
        (snapshot / filenames[name]).is_file()
        and file_hash(snapshot / filenames[name]) == checksum
        for name, checksum in hashes.items()
    ):
        if destination is None:
            return snapshot
        for name, checksum in hashes.items():
            target = destination / filenames[name]
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes((snapshot / filenames[name]).read_bytes())
            verify_file(target, checksum)
        return destination

    archive = archive_for(campaign)
    require(archive.is_file(), f"Missing frozen product archive: {archive}")
    prefix = f"eval/results/local/{campaign.name}/product-source/"
    recovered = set()
    with tarfile.open(archive, "r|gz") as source:
        for entry in source:
            if not entry.isfile() or not entry.name.startswith(prefix):
                continue
            name = entry.name.removeprefix(prefix)
            key = name
            if name == ARCHIVED_DATASET and name not in hashes:
                key = HISTORICAL_DATASET
            if key not in hashes:
                continue
            require(key not in recovered, f"Duplicate frozen source file: {name}")
            with source.extractfile(entry) as stream:
                content = stream.read()
            require(
                hashlib.sha256(content).hexdigest() == hashes[key],
                f"Frozen source hash differs: {name}",
            )
            if destination is not None:
                relative = PurePosixPath(name)
                require(
                    not relative.is_absolute() and ".." not in relative.parts,
                    f"Invalid frozen source path: {name}",
                )
                target = destination / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
            recovered.add(key)
            if recovered == hashes.keys():
                break
    require(
        recovered == hashes.keys(),
        f"Missing frozen product files for {campaign.name}: {sorted(hashes.keys() - recovered)}",
    )
    return destination


def retained_input(campaign, recorded, checksum, directory):
    name = Path(recorded).name
    return retained_inputs(campaign, {name: checksum}, directory)[name]


def retained_inputs(campaign, hashes, directory):
    inputs = {}
    for name, checksum in hashes.items():
        require(Path(name).name == name, f"Expected a retained input filename: {name}")
        for folder in (campaign / "inputs", evidence_root(campaign) / "inputs/fullmst"):
            path = folder / name
            if path.is_file():
                inputs[name] = verify_file(path, checksum)
                break
    pending = {f"inputs/fullmst/{name}": name for name in hashes.keys() - inputs.keys()}
    if not pending:
        return inputs
    archive = archive_for(campaign)
    require(archive.is_file(), f"Missing retained inputs and archive {archive}")
    with tarfile.open(archive, "r|gz") as source:
        for entry in source:
            if entry.name not in pending or not entry.isfile():
                continue
            name = pending.pop(entry.name)
            target = directory / name
            with source.extractfile(entry) as stream:
                target.write_bytes(stream.read())
            inputs[name] = verify_file(target, hashes[name])
            if not pending:
                break
    require(not pending, f"Missing frozen inputs: {sorted(pending.values())}")
    return inputs
