"""Offline self-test for awrtifact (`awrtifact --self-test`).

Exercises the core stdlib pipeline end-to-end in a temporary directory without
touching the network:
  1. Split a synthetic binary payload into multiple `.partN` slices.
  2. Write and reload `manifest.json`.
  3. Verify every slice and the concatenated whole-file SHA-256.
  4. Corrupt one byte of a slice and confirm `verify_manifest` rejects it.
"""

from __future__ import annotations

import hashlib
import tempfile
from pathlib import Path

from . import __version__
from . import manifest as manifest_mod
from . import split as split_mod
from . import verify as verify_mod


def run() -> int:
    """Run the offline self-test. Returns 0 on success, 1 on failure."""
    failures: list[str] = []

    def check(label: str, cond: bool) -> None:
        if cond:
            print(f"  PASS  {label}")
        else:
            failures.append(label)
            print(f"  FAIL  {label}")

    try:
        with tempfile.TemporaryDirectory(prefix="awrtifact-selftest-") as tmp:
            root = Path(tmp)
            payload = bytes((i * 31 + 7) % 256 for i in range(4096))
            expected_sha = hashlib.sha256(payload).hexdigest()
            src = root / "sample.bin"
            src.write_bytes(payload)

            parts_dir = root / "parts"
            man = split_mod.split_file(src, part_size=1500, out_dir=parts_dir)
            check(
                "split produces expected multi-part manifest",
                man["name"] == "sample.bin"
                and man["total"] == len(payload)
                and man["sha256"] == expected_sha
                and len(man["parts"]) == 3,
            )

            man_path = parts_dir / "manifest.json"
            manifest_mod.write(man, man_path)
            loaded = manifest_mod.load(man_path)
            check("manifest round-trips through JSON", loaded == man)

            report = verify_mod.verify_manifest(loaded, parts_dir)
            check(
                "verify_manifest passes on intact parts",
                report["ok"] is True and report["whole"]["sha256"] == expected_sha,
            )

            # Corrupt a single byte in part1 and confirm verification fails closed.
            part1 = parts_dir / loaded["parts"][1]["name"]
            raw = bytearray(part1.read_bytes())
            raw[0] ^= 0xFF
            part1.write_bytes(bytes(raw))
            bad_report = verify_mod.verify_manifest(loaded, parts_dir)
            check(
                "verify_manifest detects single-byte part tamper",
                bad_report["ok"] is False and bad_report["checks"][1]["ok"] is False,
            )
    except Exception as exc:  # noqa: BLE001
        failures.append(f"unexpected error: {exc}")
        print(f"  FAIL  unexpected error: {exc}")

    if failures:
        print(f"awrtifact {__version__} self-test: FAILED ({len(failures)} check(s))")
        return 1
    print(f"awrtifact {__version__} self-test: OK")
    return 0
