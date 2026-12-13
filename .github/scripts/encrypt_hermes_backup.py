#!/usr/bin/env python3
"""Encrypt and optionally chunk an archive with the repository backup token.

The whole archive is encrypted with AES-256 using a key derived from the
repository secret token, so no plaintext state (including session transcripts
that may quote credentials) is ever pushed. Chunk names are fixed and zero
padded.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

CHUNK_SIZE = int(os.environ.get("HERMES_BACKUP_CHUNK_BYTES", 90 * 1024 * 1024))


def encrypt(plaintext: Path, ciphertext: Path) -> None:
    ciphertext.unlink(missing_ok=True)
    env = dict(os.environ)
    # The passphrase stays in the environment, never in argv.
    env["HERMES_BACKUP_ENC_PASS"] = env["HERMES_BACKUP_TOKEN"]
    result = subprocess.run(
        ["openssl", "enc", "-aes-256-cbc", "-salt", "-pbkdf2", "-iter", "200000",
         "-in", str(plaintext), "-out", str(ciphertext), "-pass", "env:HERMES_BACKUP_ENC_PASS"],
        env=env, capture_output=True, text=True)
    if result.returncode:
        sys.stderr.write(result.stderr)
        raise SystemExit(result.returncode)


def chunk(ciphertext: Path, output_dir: Path, prefix: str) -> list[Path]:
    for old in output_dir.glob(f"{prefix}.part*"):
        old.unlink()
    parts = []
    with ciphertext.open("rb") as source:
        index = 0
        while True:
            data = source.read(CHUNK_SIZE)
            part = output_dir / f"{prefix}.part{index:03d}"
            part.write_bytes(data)
            parts.append(part)
            index += 1
            if len(data) < CHUNK_SIZE:
                break
    return parts


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("plaintext", type=Path)
    parser.add_argument("output_dir", type=Path)
    parser.add_argument("--name", default="hermes-state.zip")
    args = parser.parse_args()
    args.output_dir.mkdir(parents=True, exist_ok=True)
    encrypted_name = f"{args.name}.enc"
    ciphertext = args.output_dir / encrypted_name
    encrypt(args.plaintext, ciphertext)
    plaintext_bytes = args.plaintext.stat().st_size
    args.plaintext.unlink()
    report = {
        "name": encrypted_name,
        "plaintext_bytes": plaintext_bytes,
        "encrypted_bytes": ciphertext.stat().st_size,
        "chunked": False,
        "parts": [],
    }
    if ciphertext.stat().st_size > CHUNK_SIZE:
        parts = chunk(ciphertext, args.output_dir, encrypted_name)
        ciphertext.unlink()
        report["chunked"] = True
        report["parts"] = [{"path": part.name, "bytes": part.stat().st_size} for part in parts]
    (args.output_dir / f"{args.name}.encryption-report.json").write_text(
        json.dumps(report, indent=2) + "\n")
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
