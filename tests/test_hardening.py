"""Regression tests for awrtifact manifest, upload, fetch, stitch, and gh hardening."""

from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

import pytest
from awrtifact import (
    envelope,
    fetch,
    fetchset,
    gh,
    ghapi,
    manifest,
    split,
    upload,
    verify,
)


def test_manifest_validate_rejects_bool_zero_part_size_bad_hex_and_traversal() -> None:
    good_sha = "a" * 64
    base = {
        "name": "model.gguf",
        "total": 10,
        "sha256": good_sha,
        "part_size": 10,
        "parts": [{"name": "model.gguf.part0", "size": 10, "sha256": good_sha}],
    }
    assert manifest.validate(dict(base))["name"] == "model.gguf"

    for bad_updates in (
        {"total": True},
        {"part_size": 0},
        {"part_size": -1},
        {"part_size": True},
        {"sha256": "z" * 64},
        {"name": ".."},
        {"name": ".hidden"},
        {"name": "a\x00b"},
        {"parts": [{"name": "model.gguf.part0", "size": True, "sha256": good_sha}]},
        {"parts": [{"name": "model.gguf.part0", "size": 10, "sha256": "g" * 64}]},
    ):
        cand = {**base, **bad_updates}
        with pytest.raises(ValueError):
            manifest.validate(cand)


def test_split_refuses_empty_file(tmp_path: Path) -> None:
    empty = tmp_path / "empty.bin"
    empty.write_bytes(b"")
    with pytest.raises(ValueError, match="empty"):
        split.split_file(empty, part_size=1024, out_dir=tmp_path / "out")


def test_upload_skips_manifest_when_part_upload_fails_and_handles_missing_manifest_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    uploads: list[str] = []

    def fake_run(args: list[str]) -> subprocess.CompletedProcess:
        if args[:2] == ["release", "view"]:
            return subprocess.CompletedProcess(["gh"], 0, stdout="", stderr="")
        if args[:2] == ["release", "upload"]:
            uploads.append(args[3])
            if args[3].endswith(".part1"):
                return subprocess.CompletedProcess(
                    ["gh"], 1, stdout="", stderr="network reset"
                )
            return subprocess.CompletedProcess(["gh"], 0, stdout="", stderr="")
        raise AssertionError(f"unexpected gh args: {args}")

    monkeypatch.setattr(gh, "_run", fake_run)
    sha0 = hashlib.sha256(b"01234").hexdigest()
    sha1 = hashlib.sha256(b"56789").hexdigest()
    whole = hashlib.sha256(b"0123456789").hexdigest()
    (tmp_path / "m.bin.part0").write_bytes(b"01234")
    (tmp_path / "m.bin.part1").write_bytes(b"56789")
    m = {
        "name": "m.bin",
        "total": 10,
        "sha256": whole,
        "part_size": 5,
        "parts": [
            {"name": "m.bin.part0", "size": 5, "sha256": sha0},
            {"name": "m.bin.part1", "size": 5, "sha256": sha1},
        ],
    }
    res = upload.upload_manifest(m, "you/store", "v1", tmp_path)
    assert res["manifest"] == "skipped"
    assert res["failed"]
    assert not any("manifest.json" in u for u in uploads)

    # Without manifest.json on disk, a clean upload still serializes the manifest asset.
    uploads.clear()

    def ok_run(args: list[str]) -> subprocess.CompletedProcess:
        if args[:2] == ["release", "view"]:
            return subprocess.CompletedProcess(["gh"], 0, stdout="", stderr="")
        if args[:2] == ["release", "upload"]:
            uploads.append(args[3])
            return subprocess.CompletedProcess(["gh"], 0, stdout="", stderr="")
        raise AssertionError(f"unexpected gh args: {args}")

    monkeypatch.setattr(gh, "_run", ok_run)
    res2 = upload.upload_manifest(m, "you/store", "v1", tmp_path)
    assert res2["manifest"] == "uploaded"
    assert not res2["failed"]
    assert any("m.bin.manifest.json" in u for u in uploads)


def test_fetch_refuses_traversal_name(tmp_path: Path) -> None:
    for bad in ("../escape", "a/b", "/etc/passwd", ".hidden", "x\x00y"):
        with pytest.raises(ValueError, match="unsafe"):
            fetch.fetch(bad, "https://example.invalid/", tmp_path, expected=10)


def test_fetchset_rejects_sibling_prefix_escape_and_unsafe_part_name(
    tmp_path: Path,
) -> None:
    dest = tmp_path / "out"
    dest.mkdir()
    sibling = tmp_path / "out_evil"
    sibling.mkdir()
    (dest / "link").symlink_to(sibling, target_is_directory=True)

    data = {
        "target": {"repo": "o/r", "release": "v1"},
        "files": [
            {"path": "link/pwned.txt", "size": 3, "asset": "a", "parts": []},
            {"path": "/etc/passwd", "size": 3, "asset": "b", "parts": []},
            {
                "path": "ok.bin",
                "size": 3,
                "asset": "ok.bin",
                "parts": [{"name": "../escape.part0", "size": 3}],
            },
        ],
    }

    def fake_dl(url: str, target: Path, expected: int) -> None:
        target.write_bytes(b"123")

    rep = fetchset.fetch_set(data, dest, downloader=fake_dl)
    assert rep["ok"] is False
    assert len(rep["failed"]) == 3
    assert not (sibling / "pwned.txt").exists()


def test_stitch_manifest_is_atomic_and_preserves_parts_on_digest_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AWRTIFACT_DISABLE_NATIVE_WIN", "1")
    src = tmp_path / "orig.bin"
    src.write_bytes(b"abcdefghij")
    m = split.split_file(src, part_size=5, out_dir=tmp_path / "parts")

    # Tamper whole-file sha256: stitch must fail, leave no output, and keep parts.
    bad_m = {**m, "sha256": "0" * 64}
    out = tmp_path / "stitched.bin"
    with pytest.raises(ValueError, match="sha256"):
        verify.stitch_manifest(bad_m, tmp_path / "parts", out, remove_parts=True)
    assert not out.exists()
    assert (tmp_path / "parts" / "orig.bin.part0").is_file()
    assert (tmp_path / "parts" / "orig.bin.part1").is_file()

    # Valid manifest stitches cleanly and removes parts when asked
    verify.stitch_manifest(m, tmp_path / "parts", out, remove_parts=True)
    assert out.read_bytes() == b"abcdefghij"
    assert not (tmp_path / "parts" / "orig.bin.part0").exists()


def test_ghapi_download_stream_refuses_non_https_redirect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GH_TOKEN", "test-tok")
    url = "http://api.github.com/repos/o/r/releases/assets/1"
    with pytest.raises(ghapi.GhApiError, match="non-HTTPS"):
        ghapi._download_stream(url, str(tmp_path / "x"))


def test_gh_delete_release_and_get_file_public_api(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[list[str]] = []

    def fake_run(args: list[str]) -> subprocess.CompletedProcess:
        seen.append(list(args))
        if args[:2] == ["release", "delete"]:
            return subprocess.CompletedProcess(["gh"], 0, stdout="", stderr="")
        if args[:1] == ["api"] and "contents/nodes/a.pub" in args[1]:
            return subprocess.CompletedProcess(
                ["gh"], 0, stdout="deadbeef\n", stderr=""
            )
        if args[:1] == ["api"] and "contents/nodes/missing.pub" in args[1]:
            return subprocess.CompletedProcess(
                ["gh"], 1, stdout="", stderr="HTTP 404 Not Found"
            )
        raise AssertionError(f"unexpected: {args}")

    monkeypatch.setenv("AWRTIFACT_GH_BACKEND", "cli")
    monkeypatch.setattr(gh, "_run", fake_run)
    assert gh.delete_release("o/r", "v1") is True
    assert gh.get_file("o/r", "nodes/a.pub") == "deadbeef\n"
    assert gh.get_file("o/r", "nodes/missing.pub") is None
    assert any(
        cmd[:3] == ["release", "delete", "v1"] and "--cleanup-tag" in cmd
        for cmd in seen
    )


def test_envelope_decrypt_part_wraps_malformed_iv_and_validates_iterations() -> None:
    key = b"\x01" * 32
    with pytest.raises(envelope.EnvelopeError, match="iv"):
        envelope.decrypt_part(key, "not-hex", b"x" * 32)
    with pytest.raises(envelope.EnvelopeError, match="iv"):
        envelope.decrypt_part(key, "0011", b"x" * 32)
    with pytest.raises(envelope.EnvelopeError, match="iterations"):
        envelope.validate_manifest({
            "version": 1,
            "kdf": "pbkdf2-sha256",
            "iterations": 0,
            "salt": "00" * 16,
            "name": "bk",
            "files": [],
        })
