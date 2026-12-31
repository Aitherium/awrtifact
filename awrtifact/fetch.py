"""`awrtifact fetch` — resumable, size-verified, TOFU-hashed download.

Ported from the tenant fetch lane (`.DEPLOYMENT/templates/tenant-repo/models/
fetch_models.py`) because that script's lessons are the point:

1. RESUME. These are multi-GB streams. A restarted download continues from
   the byte count already on disk via `Range: bytes=<have>-`, and a server
   that answers non-206 to a resume restarts from byte 0 explicitly.
2. SIZE VERIFICATION. A truncated artifact is not a download error — the
   loader reports a corrupt model, which reads like a bad quant rather than
   a short file. Every download is checked against the expected size before
   it is accepted.
3. STITCHED ASSETS ARE TRANSPARENT. Files over GitHub's 2 GiB cap live
   upstream as `.partN` slices; the worker reassembles them behind the
   original filename. Ask for the original name and it works.
4. TOFU SHA256. The first successful fetch records the digest into the
   lockfile; every later fetch (or --verify-only) compares. That makes a
   silently-changed mirror asset visible on the second machine. It is
   trust-on-first-use, not a signed digest, and the output says so.

MAX_STALLS is the real stop condition: attempts that make no progress.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
import os
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable

CHUNK = 8 * 1024 * 1024
MAX_ATTEMPTS = 200
MAX_STALLS = 4
UA = "awrtifact-fetch/1"


class FetchError(RuntimeError):
    """A download failed honestly (not a silent truncation)."""


def _resume_headers(have: int) -> dict[str, str]:
    return {"Range": f"bytes={have}-", "User-Agent": UA} if have else {"User-Agent": UA}


def _download_once(url: str, dest: Path, expected: int | None) -> int:
    """One attempt; returns bytes present on disk after the attempt."""
    have = dest.stat().st_size if dest.exists() else 0
    if expected is not None and have > expected:
        raise FetchError(
            f"on-disk {dest.name} is {have} bytes, larger than expected "
            f"{expected} — remove it or fetch elsewhere"
        )
    headers = _resume_headers(have)
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:  # noqa: S310 — https checked by caller
            status = getattr(resp, "status", 200)
            if have and status != 206:
                # Server ignored the resume; start over rather than append.
                have = 0
            if have:
                with open(dest, "ab") as f:
                    while True:
                        chunk = resp.read(CHUNK)
                        if not chunk:
                            break
                        f.write(chunk)
            else:
                with open(dest, "wb") as f:
                    while True:
                        chunk = resp.read(CHUNK)
                        if not chunk:
                            break
                        f.write(chunk)
    except urllib.error.HTTPError as exc:
        if exc.code in (416,):
            # Range not satisfiable: the server has more than we think.
            raise FetchError(f"server 416 — {dest.name} may be complete here "
                             f"and short at the mirror") from exc
        raise FetchError(f"HTTP {exc.code} fetching {dest.name}") from exc
    except urllib.error.URLError as exc:
        raise FetchError(f"network error fetching {dest.name}: {exc.reason}") from exc
    return dest.stat().st_size


def _load_lock(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _check_bare_name(name: str) -> str:
    if (not isinstance(name, str) or not name or "/" in name or "\\" in name
            or "\x00" in name or name in (".", "..") or name.startswith(".")):
        raise ValueError(f"unsafe artifact filename: {name!r}")
    return name


def _save_lock(path: Path, lock: dict) -> None:
    import tempfile  # noqa: PLC0415

    path.parent.mkdir(parents=True, exist_ok=True)
    payload = (json.dumps(lock, indent=2, sort_keys=True) + "\n").encode("utf-8")
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}-")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(CHUNK)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def fetch(
    name: str,
    url: str,
    dest_dir: Path,
    expected: int | None,
    lockfile: Path | None = None,
    verify_only: bool = False,
) -> dict:
    """Fetch `name` from `url` into `dest_dir`, size- and hash-verified.

    `expected` is the manifest's total (or None to trust Content-Length).
    Returns {"path", "bytes", "sha256", "status"} where status is one of
    fetched / verified / up-to-date / sha-mismatch.
    """
    _check_bare_name(name)
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    # `url` may be the store BASE (ends with "/") or the asset's full URL. The README
    # has always shown the base form; until 0.1.4 the base was fetched VERBATIM, which
    # answered the worker's 404 for the root (measured 2026-09-02 in a fleet container).
    #
    # RESTORED 2026-09-09. 72f1b4954e fixed this on 09-02 and d865d2461a -- "reconcile:
    # merge origin/develop into the fleet lineage (local-wins)" -- put the defect back
    # two days later. The 09-02 tests stayed, so awrtifact has been red on its own
    # regression ever since, which is why 0.2.0 could not publish: publish-bricks-paced
    # selects it every 6 hours and dies on this one test.
    if url.endswith("/"):
        url = url + urllib.parse.quote(name)
    dest = dest_dir / name
    lock_path = Path(lockfile) if lockfile else dest_dir / "awrtifact.lock.json"
    lock = _load_lock(lock_path)
    known = lock.get(name)

    if verify_only and known and dest.is_file():
        got = _sha256(dest)
        if got == known["sha256"]:
            return {"path": str(dest), "bytes": dest.stat().st_size,
                    "sha256": got, "status": "verified"}
        return {"path": str(dest), "bytes": dest.stat().st_size,
                "sha256": got, "status": "sha-mismatch"}

    attempts = 0
    stalls = 0
    last = dest.stat().st_size if dest.exists() else 0
    while attempts < MAX_ATTEMPTS and stalls < MAX_STALLS:
        attempts += 1
        now = _download_once(url, dest, expected)
        if expected is not None and now > expected:
            raise FetchError(
                f"{name}: server delivered more than the expected {expected} "
                f"bytes — the mirror is serving a different artifact"
            )
        if now == last:
            stalls += 1
        else:
            stalls = 0
        last = now
        if expected is not None and now == expected:
            break
    if expected is not None and last != expected:
        raise FetchError(
            f"{name}: stopped at {last} of {expected} bytes — the bytes on "
            f"disk are valid; re-run to resume from here"
        )

    got = _sha256(dest)
    if known:
        if got != known["sha256"]:
            return {"path": str(dest), "bytes": last, "sha256": got,
                    "status": "sha-mismatch"}
        lock[name]["bytes"] = last
    else:
        lock[name] = {"sha256": got, "bytes": last}
    _save_lock(lock_path, lock)
    return {"path": str(dest), "bytes": last, "sha256": got, "status": "fetched"}


def fetch_manifest_direct(
    manifest: dict,
    base_url: str,
    dest_dir: Path,
    workers: int = 8,
    lockfile: Path | None = None,
    progress_cb: Callable[[int, int, str], None] | None = None,
) -> dict:
    """Download a sharded manifest directly into the final assembled file via pwrite.

    No intermediate `parts/` directory, no 2x disk headroom, no separate verify
    pass, and zero post-download stitch wait:
      1. Pre-allocate `dest_dir / manifest["name"]` to the exact total size.
      2. Download up to `workers` parts in parallel, hashing each chunk inline
         and writing directly to `[offset, offset + size)` via `os.pwrite`.
      3. Verify exact byte count + per-part SHA-256 immediately as each part
         finishes; retry only that part on truncation or hash mismatch.
      4. Track verified parts in `<name>.parts-done.json` so interrupted runs
         resume at part granularity.
    """
    if not isinstance(manifest, dict) or not manifest.get("parts"):
        raise ValueError("manifest must be a dict with non-empty parts")
    name = _check_bare_name(str(manifest.get("name", "")))
    parts = manifest["parts"]
    for part in parts:
        _check_bare_name(str(part.get("name", "")))
        if isinstance(part.get("size"), bool) or int(part.get("size", 0)) <= 0:
            raise ValueError(f"invalid part size in manifest: {part!r}")
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / name
    state_path = dest_dir / f"{name}.parts-done.json"
    lock_path = Path(lockfile) if lockfile else dest_dir / "awrtifact.lock.json"

    # Compute exact byte offsets for every shard upfront.
    plan: list[tuple[int, dict, int]] = []
    offset = 0
    for idx, part in enumerate(parts):
        sz = int(part["size"])
        plan.append((idx, part, offset))
        offset += sz
    total = offset

    # Load resumable verified-part map only if target file already has exact size.
    done: dict[str, str] = {}
    if dest.is_file() and dest.stat().st_size == total and state_path.is_file():
        done = _load_lock(state_path)
    elif dest.is_file() and dest.stat().st_size == total and not state_path.is_file():
        lock = _load_lock(lock_path)
        known = lock.get(name)
        if known and known.get("sha256") == manifest.get("sha256") and known.get("bytes") == total:
            return {
                "path": str(dest),
                "bytes": total,
                "sha256": manifest.get("sha256", ""),
                "status": "up-to-date",
                "parts_fetched": 0,
                "parts_reused": len(parts),
            }

    # Pre-allocate the single output file (O_RDWR | O_CREAT, never O_TRUNC so resumes keep verified slices).
    fd = os.open(str(dest), os.O_RDWR | os.O_CREAT, 0o666)
    state_lock = threading.Lock()
    reused = 0
    fetched = 0
    completed_count = 0
    base = base_url.rstrip("/")

    try:
        cur_size = os.fstat(fd).st_size
        if cur_size != total:
            os.ftruncate(fd, total)
            done = {}

        todo: list[tuple[int, dict, int]] = []
        for idx, part, part_off in plan:
            if done.get(part["name"]) == part["sha256"].lower():
                reused += 1
                completed_count += 1
            else:
                todo.append((idx, part, part_off))

        def _fetch_one(item: tuple[int, dict, int]) -> str:
            _idx, part, part_off = item
            pname = part["name"]
            expected_size = int(part["size"])
            expected_sha = str(part["sha256"]).lower()
            url = f"{base}/{urllib.parse.quote(pname)}"
            last_err = ""
            for _attempt in range(1, MAX_STALLS + 2):
                req = urllib.request.Request(url, headers={"User-Agent": UA})
                h = hashlib.sha256()
                written = 0
                try:
                    with urllib.request.urlopen(req, timeout=60) as resp:  # noqa: S310
                        while True:
                            chunk = resp.read(CHUNK)
                            if not chunk:
                                break
                            if written + len(chunk) > expected_size:
                                raise FetchError(
                                    f"{pname}: exceeded expected {expected_size} bytes"
                                )
                            h.update(chunk)
                            # Write directly to exact byte offset in final file.
                            view = memoryview(chunk)
                            pos = 0
                            while pos < len(view):
                                n = os.pwrite(fd, view[pos:], part_off + written + pos)
                                if n <= 0:
                                    raise OSError(f"short pwrite on {pname}")
                                pos += n
                            written += len(chunk)
                except (urllib.error.URLError, OSError, FetchError) as exc:
                    last_err = str(exc)
                    continue
                got_sha = h.hexdigest().lower()
                if written != expected_size:
                    last_err = f"{pname}: size {written} != {expected_size}"
                    continue
                if got_sha != expected_sha:
                    last_err = f"{pname}: sha256 {got_sha[:16]}… != {expected_sha[:16]}…"
                    continue
                with state_lock:
                    done[pname] = got_sha
                    _save_lock(state_path, done)
                return pname
            raise FetchError(f"failed part {pname} after retries: {last_err}")

        if todo:
            with ThreadPoolExecutor(max_workers=max(1, int(workers))) as pool:
                futs = [pool.submit(_fetch_one, item) for item in todo]
                for fut in as_completed(futs):
                    pname = fut.result()
                    fetched += 1
                    completed_count += 1
                    if progress_cb:
                        progress_cb(completed_count, len(parts), pname)
        os.fsync(fd)
    finally:
        os.close(fd)

    state_path.unlink(missing_ok=True)
    lock = _load_lock(lock_path)
    lock[name] = {"sha256": manifest.get("sha256", ""), "bytes": total}
    _save_lock(lock_path, lock)
    return {
        "path": str(dest),
        "bytes": total,
        "sha256": manifest.get("sha256", ""),
        "status": "fetched" if fetched else "up-to-date",
        "parts_fetched": fetched,
        "parts_reused": reused,
    }
