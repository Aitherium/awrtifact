"""awrtifact fetch: base-URL and full-URL forms both land the named asset; a 404 is a
refusal with a non-zero exit, never a silent success.

Measured 2026-09-02 from inside a fleet container: `awrtifact fetch NAME --url https://<store>/`
(the README's documented form) fetched the BASE verbatim, got the worker's 404 for
the root, and the caller saw an empty output dir.

The asset here is a neutral placeholder on purpose: this file SHIPS in the sdist,
and the moat rule (AWRF005) is that a published package must not advertise which
models we serve. The behaviour under test is the URL join, not the name.
"""
from __future__ import annotations

import hashlib
import http.server
import socketserver
import sys
import threading
from pathlib import Path

import pytest

PKG = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PKG))

from awrtifact import cli  # noqa: E402
from awrtifact import fetch as fetch_mod  # noqa: E402

BODY = b"{\"hidden_size\": 1024}\n" * 40


class _Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_):  # quiet
        pass

    def _serve(self, head_only: bool) -> None:
        if self.path != "/example-model.config.json":
            self.send_response(404)
            self.end_headers()
            return
        rng = self.headers.get("Range")
        if rng:
            start = int(rng.split("=")[1].split("-")[0])
            data = BODY[start:]
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{len(BODY) - 1}/{len(BODY)}")
        else:
            data = BODY
            self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Accept-Ranges", "bytes")
        self.end_headers()
        if not head_only:
            self.wfile.write(data)

    def do_GET(self):
        self._serve(False)

    def do_HEAD(self):
        self._serve(True)


@pytest.fixture()
def server():
    httpd = socketserver.TCPServer(("127.0.0.1", 0), _Handler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}/"
    finally:
        httpd.shutdown()


def test_base_url_form_lands_the_named_asset(server, tmp_path):
    r = fetch_mod.fetch("example-model.config.json", server, tmp_path, expected=len(BODY),
                        lockfile=tmp_path / "lock.json")
    assert r["status"] == "fetched"
    assert (tmp_path / "example-model.config.json").read_bytes() == BODY
    assert r["sha256"] == hashlib.sha256(BODY).hexdigest()


def test_full_url_form_still_works(server, tmp_path):
    r = fetch_mod.fetch("example-model.config.json", server + "example-model.config.json",
                        tmp_path, expected=len(BODY), lockfile=tmp_path / "lock.json")
    assert r["status"] == "fetched"
    assert (tmp_path / "example-model.config.json").read_bytes() == BODY


def test_missing_asset_is_a_refusal_not_an_empty_dir(server, tmp_path):
    with pytest.raises(fetch_mod.FetchError, match="404"):
        fetch_mod.fetch("nope.json", server, tmp_path, expected=None,
                        lockfile=tmp_path / "lock.json")
    assert not (tmp_path / "nope.json").exists()
    # and the CLI surfaces it as a non-zero exit -- a shell `set -e` must stop here
    rc = cli.main(["fetch", "nope.json", "--url", server, "--out", str(tmp_path),
                   "--lock", str(tmp_path / "lock.json")])
    assert rc != 0


def test_fetch_manifest_direct_pwrite_and_retry(tmp_path):
    """Parallel pwrite assembles shards directly into final file, retries truncated shard."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading

    shards = [bytes([i + 1]) * (64 * 1024 + i * 137) for i in range(5)]
    whole = b"".join(shards)
    manifest = {
        "name": "model.gguf",
        "total": len(whole),
        "sha256": hashlib.sha256(whole).hexdigest(),
        "parts": [
            {
                "name": f"model.gguf.part{i}",
                "size": len(s),
                "sha256": hashlib.sha256(s).hexdigest(),
            }
            for i, s in enumerate(shards)
        ],
    }
    shard_map = {f"model.gguf.part{i}": s for i, s in enumerate(shards)}
    part2_hits = {"n": 0}
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            name = self.path.lstrip("/")
            if name not in shard_map:
                self.send_response(404)
                self.end_headers()
                return
            data = shard_map[name]
            if name == "model.gguf.part2":
                with lock:
                    part2_hits["n"] += 1
                    first = part2_hits["n"] == 1
                if first:
                    data = data[:1234]  # simulate truncated shard on attempt 1
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_args):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        out_dir = tmp_path / "out"
        r = fetch_mod.fetch_manifest_direct(
            manifest, f"http://127.0.0.1:{port}", out_dir, workers=4
        )
        assert r["status"] == "fetched"
        assert r["bytes"] == len(whole)
        assert r["parts_fetched"] == 5
        assert part2_hits["n"] == 2  # retried truncated part2 inline
        assert (out_dir / "model.gguf").read_bytes() == whole
        assert not (out_dir / "model.gguf.parts-done.json").exists()
        assert not (out_dir / "parts").exists()

        # Second call is an instant up-to-date no-op
        r2 = fetch_mod.fetch_manifest_direct(
            manifest, f"http://127.0.0.1:{port}", out_dir, workers=4
        )
        assert r2["status"] == "up-to-date"
        assert r2["parts_fetched"] == 0
    finally:
        srv.shutdown()
