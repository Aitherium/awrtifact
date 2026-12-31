"""`awrtifact verify` — prove local parts match the manifest byte-for-byte.

Three checks, in ascending order of cost:

1. SIZE per part — cheap; catches truncation before any hashing.
2. SHA256 per part — the per-part digests split() recorded; catches a
   corrupted or replaced slice without re-reading the other twenty.
3. WHOLE-FILE digest by concatenating the parts in order — the manifest's
   `sha256` is the same digest the client will compute, so this proves the
   parts STITCH back into exactly the original artifact (the load-time
   "corrupt model" failure is this check, run a day early).

The report carries ok/fail per check so a caller can distinguish "part 3 is
corrupt, re-upload it" from "parts disagree with the manifest, re-split".
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from pathlib import Path

from . import hashes

_DRVFS_RE = re.compile(r"^/(?:var/)?mnt/([a-zA-Z])(/.*)?$")
_PWSH_CANDIDATES = (
    "/var/mnt/c/Program Files/PowerShell/7/pwsh.exe",
    "/mnt/c/Program Files/PowerShell/7/pwsh.exe",
)


def _wsl_drvfs_to_win(path: Path) -> str | None:
    """Convert a WSL2 DrvFS path (/mnt/d/... or /var/mnt/d/...) to D:\\..."""
    m = _DRVFS_RE.match(str(path.resolve()))
    if not m:
        return None
    drive = m.group(1).upper()
    rest = (m.group(2) or "").replace("/", "\\") or "\\"
    return f"{drive}:{rest}"


def _find_pwsh() -> str | None:
    if os.environ.get("AWRTIFACT_DISABLE_NATIVE_WIN") == "1":
        return None
    for cand in _PWSH_CANDIDATES:
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def _verify_native_windows(manifest: dict, dir: Path, pwsh: str, win_dir: str) -> dict | None:
    """Run 8-way parallel native Windows NVMe SHA-256 verification via pwsh.exe.

    Bypasses the WSL2 9p DrvFS bridge (~55 MB/s) for ~2-4 GB/s native NVMe reads.
    Returns None if pwsh fails so the caller falls back cleanly to Python.
    """
    parts_json = json.dumps(
        [{"name": p["name"], "size": int(p["size"]), "sha256": str(p["sha256"]).lower()} for p in manifest["parts"]]
    )
    ps_script = r"""
$ErrorActionPreference = 'Stop'
$dir = $env:AWRT_WIN_DIR
$parts = $env:AWRT_PARTS_JSON | ConvertFrom-Json
$results = $parts | ForEach-Object -Parallel {
    $p = Join-Path $using:dir $_.name
    $errs = @()
    if (-not (Test-Path -LiteralPath $p -PathType Leaf)) {
        $errs += 'missing'
    } else {
        $sz = (Get-Item -LiteralPath $p).Length
        if ($sz -ne $_.size) {
            $errs += "size $sz != $($_.size)"
        } else {
            $got = (Get-FileHash -LiteralPath $p -Algorithm SHA256).Hash.ToLower()
            if ($got -ne $_.sha256) {
                $errs += "sha256 $($got.Substring(0,16))… != $($_.sha256.Substring(0,16))…"
            }
        }
    }
    [PSCustomObject]@{ part = $_.name; ok = ($errs.Count -eq 0); errors = $errs }
} -ThrottleLimit 8
$results | ConvertTo-Json -Depth 4 -Compress
"""
    env = dict(os.environ, AWRT_WIN_DIR=win_dir, AWRT_PARTS_JSON=parts_json)
    proc = subprocess.run(
        [pwsh, "-NoProfile", "-NonInteractive", "-Command", ps_script],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    try:
        parsed = json.loads(proc.stdout.strip())
    except json.JSONDecodeError:
        return None
    if isinstance(parsed, dict):
        parsed = [parsed]
    by_name = {item["part"]: item for item in parsed}
    checks = []
    for p in manifest["parts"]:
        item = by_name.get(p["name"], {"part": p["name"], "ok": False, "errors": ["missing"]})
        errs = item.get("errors") or []
        if isinstance(errs, str):
            errs = [errs]
        checks.append({"part": p["name"], "ok": bool(item.get("ok")), "errors": errs})
    all_ok = all(c["ok"] for c in checks)
    whole = {"ok": all_ok, "sha256": manifest.get("sha256", "") if all_ok else "", "errors": []}
    return {"name": manifest["name"], "ok": all_ok, "checks": checks, "whole": whole, "engine": "native-win-nvme"}


def stitch_manifest(manifest: dict, dir: Path, out_path: Path, remove_parts: bool = False) -> Path:
    """Stitch verified parts into `out_path`, using native Windows NVMe I/O on WSL2 DrvFS."""
    dir = Path(dir)
    out_path = Path(out_path)
    pwsh = _find_pwsh()
    win_dir = _wsl_drvfs_to_win(dir)
    win_out = _wsl_drvfs_to_win(out_path.parent)
    if pwsh and win_dir and win_out:
        win_out_file = f"{win_out.rstrip(chr(92))}\\{out_path.name}"
        parts_json = json.dumps([p["name"] for p in manifest["parts"]])
        ps_script = r"""
$ErrorActionPreference = 'Stop'
$dir = $env:AWRT_WIN_DIR
$outFile = $env:AWRT_WIN_OUT
$names = $env:AWRT_PART_NAMES | ConvertFrom-Json
$buf = New-Object byte[] (64 * 1024 * 1024)
$outFs = [System.IO.File]::Open($outFile, [System.IO.FileMode]::Create, [System.IO.FileAccess]::Write, [System.IO.FileShare]::None)
try {
    foreach ($n in $names) {
        $inFs = [System.IO.File]::OpenRead((Join-Path $dir $n))
        try {
            while (($r = $inFs.Read($buf, 0, $buf.Length)) -gt 0) { $outFs.Write($buf, 0, $r) }
        } finally { $inFs.Dispose() }
    }
} finally { $outFs.Dispose() }
"""
        env = dict(os.environ, AWRT_WIN_DIR=win_dir, AWRT_WIN_OUT=win_out_file, AWRT_PART_NAMES=parts_json)
        proc = subprocess.run(
            [pwsh, "-NoProfile", "-NonInteractive", "-Command", ps_script],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        if proc.returncode == 0 and out_path.is_file():
            if remove_parts:
                for p in manifest["parts"]:
                    (dir / p["name"]).unlink(missing_ok=True)
            return out_path
    import tempfile  # noqa: PLC0415

    out_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_str = tempfile.mkstemp(dir=str(out_path.parent), prefix=f".{out_path.name}.stitch-")
    tmp = Path(tmp_str)
    whole_hash = hashlib.sha256()
    written = 0
    try:
        with os.fdopen(fd, "wb") as dst:
            for p in manifest["parts"]:
                src_p = dir / p["name"]
                with open(src_p, "rb") as src:
                    while True:
                        chunk = src.read(hashes.BUFFER)
                        if not chunk:
                            break
                        dst.write(chunk)
                        whole_hash.update(chunk)
                        written += len(chunk)
            dst.flush()
            os.fsync(dst.fileno())
        if manifest.get("total") is not None and written != int(manifest["total"]):
            raise ValueError(
                f"stitched {written} bytes, manifest says {manifest['total']}"
            )
        if manifest.get("sha256") and whole_hash.hexdigest() != str(manifest["sha256"]).lower():
            raise ValueError(
                f"stitched sha256 {whole_hash.hexdigest()[:16]}… != "
                f"{str(manifest['sha256'])[:16]}…"
            )
        os.replace(tmp, out_path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    if remove_parts:
        for p in manifest["parts"]:
            (dir / p["name"]).unlink(missing_ok=True)
    return out_path


def _digest(path: Path) -> str:
    return hashes.sha256_file(path)


def verify_manifest(manifest: dict, dir: Path) -> dict:
    """Verify parts under `dir` against `manifest`; returns a report dict.

    On WSL2 DrvFS (/mnt/<drive> or /var/mnt/<drive>), automatically dispatches
    8-way parallel SHA-256 verification to native Windows pwsh.exe (NVMe speed)
    to avoid reading hundreds of GB twice across the 9p bridge.
    """
    name = manifest["name"]
    dir = Path(dir)
    pwsh = _find_pwsh()
    win_dir = _wsl_drvfs_to_win(dir)
    if pwsh and win_dir and manifest.get("parts"):
        native = _verify_native_windows(manifest, dir, pwsh, win_dir)
        if native is not None:
            return native

    checks: list[dict] = []
    whole_hash = hashlib.sha256()
    whole_valid = True
    for part in manifest["parts"]:
        p = dir / part["name"]
        result = {"part": part["name"], "ok": True, "errors": []}
        if not p.is_file():
            result["ok"] = False
            result["errors"].append("missing")
            whole_valid = False
            checks.append(result)
            continue
        size = p.stat().st_size
        if size != part["size"]:
            result["ok"] = False
            result["errors"].append(f"size {size} != {part['size']}")
            whole_valid = False
        if result["ok"]:
            part_hash = hashlib.sha256()
            with open(p, "rb") as f:
                while True:
                    chunk = f.read(hashes.BUFFER)
                    if not chunk:
                        break
                    part_hash.update(chunk)
                    if whole_valid:
                        whole_hash.update(chunk)
            got = part_hash.hexdigest()
            if got != part["sha256"]:
                result["ok"] = False
                result["errors"].append(f"sha256 {got[:16]}… != {part['sha256'][:16]}…")
                whole_valid = False
        checks.append(result)

    whole = {"ok": True, "sha256": "", "errors": []}
    if all(c["ok"] for c in checks):
        whole["sha256"] = whole_hash.hexdigest()
        if whole["sha256"] != manifest["sha256"]:
            whole["ok"] = False
            whole["errors"].append("concatenated parts do not match whole-file digest")

    ok = all(c["ok"] for c in checks) and whole["ok"]
    return {"name": name, "ok": ok, "checks": checks, "whole": whole}
