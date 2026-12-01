"""Checking an evidence package someone hands back: that its files are the ones its manifest lists, and that its signed chain is ours (#653).

An export writes a ZIP with ``integrity.json`` (the SHA-256 and size of every other member) and, for signed footage, ``chain.json``. This
module answers "is this package what was exported?" from the uploaded bytes alone: it never extracts a file and never checks that the
video plays. A case package is a package of packages and uses the same checks for itself and for each clip inside it (``app.cases``).

It was part of ``app/exports.py``, which makes packages; checking one is a separate job with separate callers, so it is on its own.
Everything here bounds what it reads (``app.package_checks``): a package is something a person uploads."""
from __future__ import annotations

import hashlib
import io
import json
import os
import zipfile
from pathlib import Path
from typing import IO, Any

from . import footage_chain, package_checks

MAX_VERIFY_PACKAGE_BYTES = 2 * 1024**3


def verify_chain_member(archive: zipfile.ZipFile, installation_key: str | None = None) -> dict[str, Any]:
    """Check the package's signed chain extract offline, with the public key it carries.

    With ``installation_key``, a chain signed by any other key is invalid: a package can carry a key of its own making."""
    try:
        package = package_checks.read_json(archive, "chain.json")
        cameras = []
        for camera in package["cameras"]:
            if not camera.get("chain"):
                cameras.append({"camera_id": camera.get("camera_id"), "status": "not_signed", "error": None})
                continue
            result = footage_chain.verify_extract(camera["chain"], camera.get("sources", []))
            entry = {"camera_id": camera.get("camera_id"), "status": "valid" if result["valid"] else "invalid", "error": result["error"],
                     "public_key": result["public_key"], "unsigned_segments": result["unsigned"]}
            # A chain is signed for one camera. Another camera's valid chain placed under this camera's name proves nothing about it (#363).
            owners = {camera["chain"].get("camera_id")} | {link.get("camera_id") for link in camera["chain"].get("links") or []}
            if entry["status"] == "valid" and owners != {camera.get("camera_id")}:
                entry.update(status="invalid", error="the chain under this camera belongs to another camera")
            if installation_key is not None:
                entry["signed_by_this_installation"] = result["public_key"] == installation_key
                if entry["status"] == "valid" and not entry["signed_by_this_installation"]:
                    entry.update(status="invalid", error="the chain was signed with a key that is not this installation's")
            cameras.append(entry)
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        return {"valid": False, "cameras": [], "error": f"chain.json is not a valid chain: {str(exc)[:200]}"}
    return {"valid": all(item["status"] != "invalid" for item in cameras), "cameras": cameras, "error": None}


HASH_CHUNK = 1024 * 1024


def member_digest(archive: zipfile.ZipFile, name: str) -> tuple[int, str]:
    """A member's size and SHA-256, read a piece at a time: a package's video is never held whole in memory (#359)."""
    digest, size = hashlib.sha256(), 0
    with archive.open(name) as member:
        while chunk := member.read(HASH_CHUNK):
            digest.update(chunk)
            size += len(chunk)
    return size, digest.hexdigest()


def verify_evidence_bytes(package: bytes, expected_export_id: str | None = None, installation_key: str | None = None) -> dict[str, Any]:
    """``verify_evidence_file`` for a package already in memory (a small one, or a test's)."""
    return verify_evidence_file(io.BytesIO(package), expected_export_id, installation_key)


def read_integrity_manifest(archive: zipfile.ZipFile, budget: "package_checks.Budget | None" = None) -> tuple[list[str], dict[str, Any]]:
    """The member names and the integrity manifest of an uploaded package, once it has passed the checks made before any file is read: no
    path that is absolute or climbs out, no name given twice, no more uncompressed content than the limit (the ``budget``, which a case
    package shares with its clips, #503), and one manifest of the known kind, itself not larger than a genuine one. Raises ValueError saying
    which failed. Shared by the evidence and case package verifiers (#387)."""
    infos = archive.infolist()
    names = [item.filename for item in infos]
    if len(names) != len(set(names)) or any(name.startswith("/") or ".." in Path(name).parts for name in names):
        raise ValueError("invalid archive paths")
    (budget or package_checks.Budget(MAX_VERIFY_PACKAGE_BYTES)).take(sum(item.file_size for item in infos))
    if names.count("integrity.json") != 1:
        raise ValueError("integrity manifest is missing or duplicated")
    manifest = package_checks.read_json(archive, "integrity.json")
    if manifest.get("algorithm") != "sha256" or not isinstance(manifest.get("files"), list):
        raise ValueError("unsupported integrity manifest")
    return names, manifest


def verify_evidence_file(package: "str | os.PathLike[str] | IO[bytes]", expected_export_id: str | None = None, installation_key: str | None = None,
                         budget: "package_checks.Budget | None" = None) -> dict[str, Any]:
    """Verify the evidence manifest against the exact uploaded ZIP member bytes, reading the package from a file.

    This deliberately does not extract files or validate that media is playable. Blocking: callers on an event loop run it in a thread.
    """
    try:
        package_checks.check_directory(package)
        with zipfile.ZipFile(package) as archive:
            names, manifest = read_integrity_manifest(archive, budget)
            expected = {entry["path"]: entry for entry in manifest["files"]}
            if len(expected) != len(manifest["files"]):
                raise ValueError("integrity manifest contains duplicate paths")
            delivered = set(names) - {"integrity.json"}
            if delivered != set(expected):
                return {"checksums_valid": False, "files": [], "error": "package contents do not match the integrity manifest"}
            if expected_export_id is not None:
                metadata = package_checks.read_json(archive, "metadata.json")
                if not isinstance(metadata, dict) or metadata.get("export_id") != expected_export_id or metadata.get("audit_reference") != {"resource_type": "export", "resource_id": expected_export_id}:
                    return {"checksums_valid": False, "files": [], "error": "package identity does not match the requested export"}
            files = []
            valid = True
            for name in sorted(delivered):
                size, digest = member_digest(archive, name)
                entry = expected[name]
                matches = size == entry.get("size_bytes") and digest == entry.get("sha256")
                valid = valid and matches
                files.append({"path": name, "size_bytes": size, "sha256": digest, "matches": matches})
            chain = verify_chain_member(archive, installation_key) if "chain.json" in delivered else None
            return {"checksums_valid": valid, "files": files, "chain": chain,
                    "error": None if valid else "one or more file checksums do not match"}
    except (zipfile.BadZipFile, KeyError, TypeError, ValueError, AttributeError, json.JSONDecodeError) as exc:
        return {"checksums_valid": False, "files": [], "error": f"invalid evidence package: {str(exc)[:200]}"}
