"""Unit tests for Manifest persistence (``common.state``).

These tests exercise the durable Manifest read/write/merge helpers that let repeated
pipeline runs converge idempotently:

* :func:`common.state.read_manifest` treats a missing or empty Manifest as an empty
  record and raises :class:`common.state.ManifestError` on a corrupt one.
* :func:`common.state.write_manifest` writes atomically, leaving no temp files behind
  and producing valid JSON that round-trips back to the same structure.
* :func:`common.state.merge_stage_results` records resolved identifiers and ARNs keyed
  by Stage without clobbering other stages.

Validates: Requirements 14.1, 14.2, 14.3, 14.5
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from common.state import ManifestError, merge_stage_results, read_manifest, write_manifest


def test_read_manifest_missing_returns_empty(tmp_path: Path) -> None:
    """A non-existent Manifest path reads as an empty record.

    Validates: Requirement 14.2.
    """
    missing = tmp_path / "manifest.json"

    assert read_manifest(missing) == {}


def test_read_manifest_empty_file_returns_empty(tmp_path: Path) -> None:
    """An empty file reads as an empty record.

    Validates: Requirement 14.2.
    """
    empty = tmp_path / "manifest.json"
    empty.write_text("", encoding="utf-8")

    assert read_manifest(empty) == {}


def test_read_manifest_whitespace_only_returns_empty(tmp_path: Path) -> None:
    """A whitespace-only file reads as an empty record.

    Validates: Requirement 14.2.
    """
    blank = tmp_path / "manifest.json"
    blank.write_text("   \n\t  \n", encoding="utf-8")

    assert read_manifest(blank) == {}


def test_write_then_read_round_trips_structure(tmp_path: Path) -> None:
    """``write_manifest`` followed by ``read_manifest`` returns the same structure.

    Validates: Requirement 14.1.
    """
    path = tmp_path / "manifest.json"
    manifest = {
        "dev": {
            "connectInstanceId": "11111111-2222-3333-4444-555555555555",
            "knowledgeBaseId": "kb-0001",
        },
        "prod": {"connectInstanceId": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"},
    }

    write_manifest(path, manifest)

    assert read_manifest(path) == manifest


def test_write_leaves_no_leftover_temp_files(tmp_path: Path) -> None:
    """An atomic write leaves only the Manifest file in the directory.

    Validates: Requirement 14.1.
    """
    path = tmp_path / "manifest.json"

    write_manifest(path, {"dev": {"connectInstanceId": "id-1"}})

    entries = list(tmp_path.iterdir())
    assert entries == [path]
    assert not any(entry.name.endswith(".tmp") for entry in entries)


def test_write_produces_valid_json(tmp_path: Path) -> None:
    """The written Manifest file contains valid, parseable JSON.

    Validates: Requirement 14.1.
    """
    path = tmp_path / "manifest.json"
    manifest = {"dev": {"connectInstanceId": "id-1", "queueArns": ["arn:aws:..."]}}

    write_manifest(path, manifest)

    parsed = json.loads(path.read_text(encoding="utf-8"))
    assert parsed == manifest


def test_write_overwrites_existing_manifest_atomically(tmp_path: Path) -> None:
    """A second write replaces the prior content and leaves no temp files.

    Validates: Requirement 14.1.
    """
    path = tmp_path / "manifest.json"

    write_manifest(path, {"dev": {"connectInstanceId": "old"}})
    write_manifest(path, {"dev": {"connectInstanceId": "new"}})

    assert read_manifest(path) == {"dev": {"connectInstanceId": "new"}}
    assert list(tmp_path.iterdir()) == [path]


def test_read_manifest_invalid_json_raises(tmp_path: Path) -> None:
    """A file containing invalid JSON is reported as corrupt.

    Validates: Requirement 14.3.
    """
    corrupt = tmp_path / "manifest.json"
    corrupt.write_text("{ not valid json ", encoding="utf-8")

    with pytest.raises(ManifestError):
        read_manifest(corrupt)


def test_read_manifest_json_list_raises(tmp_path: Path) -> None:
    """A JSON non-object (a list) is reported as corrupt.

    Validates: Requirement 14.3.
    """
    not_object = tmp_path / "manifest.json"
    not_object.write_text(json.dumps(["dev", "prod"]), encoding="utf-8")

    with pytest.raises(ManifestError):
        read_manifest(not_object)


def test_merge_stores_ids_and_arns_under_stage_key() -> None:
    """Merged results are stored under the stage key with both IDs and ARNs.

    Validates: Requirement 14.5.
    """
    manifest: dict[str, object] = {}
    results = {
        "knowledgeBaseId": "kb-0001",
        "knowledgeBaseArn": "arn:aws:bedrock:us-east-1:123456789012:knowledge-base/kb-0001",
    }

    merged = merge_stage_results(manifest, "dev", results)

    assert merged["dev"] == results
    assert merged["dev"]["knowledgeBaseArn"].startswith("arn:aws:bedrock:")


def test_merge_different_stage_does_not_clobber_first() -> None:
    """Merging a second stage leaves the first stage's record intact.

    Validates: Requirement 14.5.
    """
    manifest: dict[str, object] = {}

    merge_stage_results(manifest, "dev", {"connectInstanceId": "dev-instance"})
    merge_stage_results(manifest, "prod", {"connectInstanceId": "prod-instance"})

    assert manifest["dev"] == {"connectInstanceId": "dev-instance"}
    assert manifest["prod"] == {"connectInstanceId": "prod-instance"}


def test_merge_into_existing_stage_updates_and_extends() -> None:
    """Merging into an existing stage updates overlapping keys and adds new ones.

    Validates: Requirement 14.5.
    """
    manifest: dict[str, object] = {}

    merge_stage_results(
        manifest,
        "dev",
        {"connectInstanceId": "instance-old", "knowledgeBaseId": "kb-0001"},
    )
    merge_stage_results(
        manifest,
        "dev",
        {"connectInstanceId": "instance-new", "wisdomAssistantArn": "arn:aws:wisdom:..."},
    )

    assert manifest["dev"] == {
        "connectInstanceId": "instance-new",
        "knowledgeBaseId": "kb-0001",
        "wisdomAssistantArn": "arn:aws:wisdom:...",
    }


def test_stage_keyed_records_survive_write_read_round_trip(tmp_path: Path) -> None:
    """Stage-keyed records with ARNs alongside IDs round-trip through write/read.

    Validates: Requirements 14.1, 14.5.
    """
    path = tmp_path / "manifest.json"
    manifest: dict[str, object] = {}

    merge_stage_results(
        manifest,
        "dev",
        {
            "connectInstanceId": "11111111-2222-3333-4444-555555555555",
            "knowledgeBaseId": "kb-0001",
            "knowledgeBaseArn": "arn:aws:bedrock:us-east-1:123456789012:knowledge-base/kb-0001",
        },
    )
    merge_stage_results(
        manifest,
        "prod",
        {"connectInstanceId": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"},
    )

    write_manifest(path, manifest)
    reloaded = read_manifest(path)

    assert reloaded == manifest
    assert reloaded["dev"]["knowledgeBaseArn"].endswith("knowledge-base/kb-0001")
    assert "knowledgeBaseId" in reloaded["dev"]
