#!/usr/bin/env python3
"""Filter a Hermes backup archive and prepare GitHub-safe chunk(s).

The source archive is produced by `hermes backup`. This script removes
regenerable build/cache trees and secret values, then writes either one zip or
fixed-name 90 MiB parts. Secret directory presence is retained as empty entries.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import zipfile
from pathlib import Path

CHUNK_SIZE = 90 * 1024 * 1024
MAX_GITHUB_FILE_SIZE = 100 * 1024 * 1024

EXCLUDED_DIRS = {
    "target", "node_modules", ".gradle", "build", ".cxx", "installs",
    "hermes-agent", "pnpm-store", ".git", "__pycache__", ".venv", "venv",
    "site-packages", ".cache", ".pytest_cache", ".mypy_cache", ".ruff_cache",
}
EXCLUDED_SUFFIXES = (".aar", ".so")
# The upstream backup intentionally includes these credential stores. The public
# backup repository must never receive their values.
SECRET_ROOT_DIRS = {"secrets"}
SECRET_FILE_NAMES = {".env", "auth.json", "vault.key", "vault.json.enc"}
# Config files are required, but credential-bearing scalar values are not.
# Redact values while preserving the key and YAML structure.
SENSITIVE_CONFIG_KEYS = {"api_key", "secret", "password_hash", "token"}
# Keep only durable, generally small cache material. Media caches can be large
# and are not required to restore conversational state.
KEPT_CACHE_SUBDIRS = {"citations", "generated"}


def exclusion_reason(rel: Path) -> str | None:
    parts = rel.parts
    for index, part in enumerate(parts):
        if part in EXCLUDED_DIRS:
            return "/".join(parts[: index + 1]) + "/"
        if part == "cache" and index == 0:
            child = parts[index + 1] if index + 1 < len(parts) else ""
            if child not in KEPT_CACHE_SUBDIRS:
                return "cache/"
    if rel.name.endswith(EXCLUDED_SUFFIXES):
        return str(rel)
    return None


def is_secret_value(rel: Path) -> bool:
    """True when the member contains a credential value.

    Root-level and profile-level ``secrets/`` directories are credential stores.
    A root ``.env`` / ``auth.json`` is also a credential store. Profile config
    files are configuration, not secret values, and remain in the archive.
    """
    parts = rel.parts
    if rel.name in {"auth.json", "vault.key", "vault.json.enc"}:
        return True
    if rel.name == ".env":
        # Root and profile .env files are credential stores. The workflow
        # recreates the live .env after import from GitHub secrets.
        return True
    for index, part in enumerate(parts):
        if part not in SECRET_ROOT_DIRS:
            continue
        # Root secrets/, profiles/<name>/secrets/, and
        # profiles/<name>/skills/<skill>/secrets/ are all credential stores.
        return True
    return False


def redact_config(data: bytes) -> bytes:
    """Blank credential-bearing YAML scalars while preserving all other config."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return data
    lines = []
    changed = False
    for line in text.splitlines(keepends=True):
        match = re.match(r"^(\s*)([^#:\n]+):(\s*)(.*?)(\r?\n)?$", line)
        if match and match.group(2).strip().lower() in SENSITIVE_CONFIG_KEYS:
            ending = match.group(5) or ""
            lines.append(f"{match.group(1)}{match.group(2)}:{match.group(3)}\"\"{ending}")
            changed = True
        else:
            lines.append(line)
    return "".join(lines).encode("utf-8") if changed else data


def filter_archive(source: Path, destination: Path) -> dict:
    excluded_files = 0
    secret_files = 0
    selected_files = 0
    empty_secret_dirs: set[str] = set()
    destination.unlink(missing_ok=True)
    with zipfile.ZipFile(source, "r") as zin, zipfile.ZipFile(
            destination, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zout:
        for info in zin.infolist():
            rel = Path(info.filename)
            reason = exclusion_reason(rel)
            if reason:
                if not info.is_dir():
                    excluded_files += 1
                continue
            if is_secret_value(rel):
                if not info.is_dir():
                    secret_files += 1
                parent = rel.parent
                while str(parent) not in {"", "."}:
                    empty_secret_dirs.add(str(parent))
                    parent = parent.parent
                continue
            if info.is_dir():
                zout.writestr(info, b"")
            else:
                data = zin.read(info)
                if rel.name == "config.yaml":
                    data = redact_config(data)
                zout.writestr(info, data)
                selected_files += 1
        for directory in sorted(empty_secret_dirs):
            zout.writestr(directory + "/", b"")
    with zipfile.ZipFile(destination, "r") as zf:
        members = [item for item in zf.infolist() if not item.is_dir()]
        largest = max(members, key=lambda item: item.file_size) if members else None
        report = {
            "selected_files": selected_files,
            "excluded_files": excluded_files,
            "secret_value_files_removed": secret_files,
            "preserved_secret_directories": sorted(empty_secret_dirs),
            "uncompressed_bytes": sum(item.file_size for item in members),
            "zip_bytes": destination.stat().st_size,
            "files_over_100mb": sum(1 for item in members if item.file_size > MAX_GITHUB_FILE_SIZE),
            "largest_file": None if largest is None else {
                "path": largest.filename, "bytes": largest.file_size},
            "top_level": sorted({item.filename.split("/", 1)[0] for item in zf.infolist()}),
        }
    return report


def write_chunks(archive: Path, output_dir: Path) -> list[Path]:
    for old in output_dir.glob("hermes-state.zip.part*"):
        old.unlink()
    parts = []
    with archive.open("rb") as source:
        index = 0
        while True:
            data = source.read(CHUNK_SIZE)
            if not data and index:
                break
            part = output_dir / f"hermes-state.zip.part{index:03d}"
            part.write_bytes(data)
            parts.append(part)
            index += 1
            if not data:
                break
    return parts


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("source", type=Path)
    parser.add_argument("output_dir", type=Path)
    args = parser.parse_args()
    args.output_dir.mkdir(parents=True, exist_ok=True)
    filtered = args.output_dir / "hermes-state.zip"
    report = filter_archive(args.source, filtered)
    if report["zip_bytes"] <= CHUNK_SIZE:
        report["chunked"] = False
        report["parts"] = []
        (args.output_dir / "backup-report.json").write_text(json.dumps(report, indent=2) + "\n")
        print(json.dumps(report, indent=2))
        return 0
    parts = write_chunks(filtered, args.output_dir)
    filtered.unlink()
    report["chunked"] = True
    report["parts"] = [{"path": part.name, "bytes": part.stat().st_size} for part in parts]
    (args.output_dir / "backup-report.json").write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
