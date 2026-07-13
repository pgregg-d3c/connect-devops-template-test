"""Manifest persistence for the connect-template artifact deployer.

The Manifest (``artifacts/manifest.json``) is the durable record of resolved resource
identifiers, keyed by :class:`~common.config.TemplateConfig` Stage. It is read once at
the start of every run and rewritten after each successful deployer step so repeated
pipeline runs converge idempotently instead of creating duplicates.

Two correctness guarantees drive this module:

* A *missing* Manifest reads as an empty record (no resource identifiers), so the very
  first run starts cleanly without special-casing by every caller (Req 14.2).
* A *present-but-unparseable* Manifest is treated as corrupt: :func:`read_manifest`
  raises :class:`ManifestError` so the orchestrator can exit non-zero before any AWS
  mutation rather than silently discarding previously resolved identifiers (Req 14.3).

Writes are atomic and durable (Req 14.1): the new content is written to a temporary
file in the same directory, flushed to disk, then moved into place with
:func:`os.replace`, so an interruption can never leave a partially written Manifest.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any


class ManifestError(Exception):
    """Raised when an existing Manifest is present but cannot be parsed.

    The orchestrator treats this exception as a fail-fast signal: it is raised before
    any AWS create, update, or delete request so a corrupt Manifest causes a non-zero
    exit instead of overwriting previously resolved resource identifiers.
    """


def read_manifest(path: Path) -> dict[str, Any]:
    """Load resolved resource identifiers from the Manifest.

    A missing Manifest file is treated as an empty record containing no resource
    identifiers, so the first run of a fresh engagement starts cleanly (Req 14.2).

    Args:
        path: Path to the Manifest JSON file.

    Returns:
        The parsed Manifest as a mapping keyed by Stage, or an empty ``dict`` when the
        file does not exist.

    Raises:
        ManifestError: If the file exists but cannot be read or does not contain a JSON
            object. Callers should surface this and exit non-zero before any AWS
            mutation (Req 14.3).
    """
    if not path.is_file():
        return {}

    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ManifestError(f"Manifest at {path} is present but could not be read: {exc}") from exc

    stripped = raw.strip()
    if not stripped:
        return {}

    try:
        data = json.loads(stripped)
    except json.JSONDecodeError as exc:
        raise ManifestError(f"Manifest at {path} is corrupt and could not be parsed: {exc}") from exc

    if not isinstance(data, dict):
        raise ManifestError(
            f"Manifest at {path} is corrupt: expected a JSON object keyed by stage, "
            f"got {type(data).__name__}."
        )

    return data


def write_manifest(path: Path, manifest: dict[str, Any]) -> None:
    """Persist resolved resource identifiers to the Manifest atomically and durably.

    The Manifest content is written to a uniquely named temporary file in the same
    directory as ``path``, flushed and ``fsync``-ed to stable storage, then moved into
    place with :func:`os.replace`. Because :func:`os.replace` is atomic on the target
    filesystem, a crash or interruption can never leave a partially written Manifest:
    a reader observes either the previous content or the fully written new content
    (Req 14.1).

    Args:
        path: Path to the Manifest JSON file to write.
        manifest: The full Manifest mapping (keyed by Stage) to persist.
    """
    directory = path.parent
    directory.mkdir(parents=True, exist_ok=True)

    payload = json.dumps(manifest, indent=2, sort_keys=True) + "\n"

    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=directory)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def merge_stage_results(
    manifest: dict[str, Any], stage: str, results: dict[str, Any]
) -> dict[str, Any]:
    """Merge one deployer step's resolved identifiers into a Stage record.

    The Manifest is keyed by Stage; each Stage record stores resolved resource
    identifiers and, where they exist, their ARNs alongside the identifiers (Req 14.5).
    This helper shallow-merges ``results`` into the record for ``stage`` and returns the
    same ``manifest`` mapping (mutated in place) so the orchestrator can persist it after
    each successful step without recomputing the whole structure.

    Args:
        manifest: The full Manifest mapping keyed by Stage.
        stage: The Stage whose record should receive the results (e.g. ``dev``).
        results: The resolved identifiers/ARNs produced by a deployer step.

    Returns:
        The updated ``manifest`` mapping.
    """
    stage_record = manifest.setdefault(stage, {})
    stage_record.update(results)
    return manifest
