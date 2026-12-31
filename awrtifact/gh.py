"""GitHub access — `gh` CLI by default, the REST API when there is no `gh`.

Deliberately shells the ambient `gh` CLI where one exists (like the lanes it
productizes — `seed-q1-mirror.ps1`, `build_webml_cdn.mjs`,
`mirror-hf-to-release.yml` all use it): the operator's existing auth is the
auth, no token handling here. Every call is size-bounded (release asset
lists) and text-decoded explicitly.

Backend selection (`AWRTIFACT_GH_BACKEND`):

    cli    always shell `gh` (the default when `gh` is on PATH)
    api    always `ghapi.py` over urllib with GH_TOKEN / GITHUB_TOKEN
    auto   `gh` if on PATH, else the API when a token is present, else a
           GhError that names BOTH missing things — a container with neither
           must fail at the first call, not at the first upload.

Tests pin `cli` (conftest) and monkeypatch `_run`; a CI box that happens to
carry a token but no `gh` would otherwise route the fakes to the real API.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from typing import Sequence

from . import ghapi


class GhError(RuntimeError):
    """A gh invocation failed — message carries gh's stderr."""


# The public model mirror. Aitherium/aitherkvcache is STRICTLY for model
# weights (and its own library releases). Company deliverables, media, films,
# preview/content/brand/Discord packs, and shop zips belong in the private
# Aitherium/aither-artifacts repo (owner 2026-11-17, hardened 2026-11-29).
PUBLIC_MIRROR_REPOS = frozenset({"aitherium/aitherkvcache"})
PRIVATE_ARTIFACTS_REPO = "Aitherium/aither-artifacts"
_NON_MODEL_WORDS = (
    "discord",
    "sticker",
    "emoji",
    "soundboard",
    "expression-pack",
    "eusyra",
    "preview-pack",
    "content-pack",
    "brand-pack",
    "site-media",
    "land-siting",
    "showcase",
    "mdm-film",
    "vibe-coded",
    "household-mesh",
    "aitherium-family",
    "every-device-is-compute",
    "shop-",
    "poster",
)
_NON_MODEL_EXTS = frozenset({
    ".mp4", ".mov", ".mkv", ".webm", ".avi",
    ".jpg", ".jpeg", ".png", ".webp", ".gif", ".svg", ".psd",
    ".srt", ".vtt",
    ".mp3", ".wav", ".flac", ".ogg",
    ".pdf", ".docx", ".pptx", ".xlsx",
    ".zip", ".exe", ".dmg", ".pkg", ".msi", ".apk",
})


class PublicMirrorRefusedError(GhError):
    """A non-model artifact was aimed at the public model-only mirror repo."""


def _strip_chunk_suffixes(filename: str) -> str:
    """Strip awrtifact chunk/manifest suffixes to inspect the underlying asset ext."""
    low = filename.lower()
    if low.endswith(".manifest.json"):
        low = low[: -len(".manifest.json")]
    elif low.endswith(".sha256"):
        low = low[: -len(".sha256")]
    head, sep, tail = low.rpartition(".part")
    if sep and tail.isdigit():
        low = head
    return low


def refuse_pack_on_public_mirror(repo: str, *names: str) -> None:
    """Raise if ``repo`` is the public model mirror and any name is non-model."""
    if repo.strip().lower() not in PUBLIC_MIRROR_REPOS:
        return
    for name in names:
        base = os.path.basename(str(name)).lower()
        hit = next((w for w in _NON_MODEL_WORDS if w in base), None)
        if hit:
            raise PublicMirrorRefusedError(
                f"refused: {name!r} ({hit!r}) is not a model weight, and {repo} is the "
                f"PUBLIC model-only mirror. Use {PRIVATE_ARTIFACTS_REPO} (private) instead."
            )
        underlying = _strip_chunk_suffixes(base)
        _, ext = os.path.splitext(underlying)
        if ext in _NON_MODEL_EXTS:
            raise PublicMirrorRefusedError(
                f"refused: {name!r} (extension {ext!r}) is not a model weight, and {repo} "
                f"is the PUBLIC model-only mirror. Use {PRIVATE_ARTIFACTS_REPO} (private) instead."
            )


def backend() -> str:
    mode = (os.getenv("AWRTIFACT_GH_BACKEND") or "auto").strip().lower()
    if mode == "cli":
        return "cli"
    if mode == "api":
        return "api"
    if shutil.which("gh"):
        return "cli"
    if ghapi.token():
        return "api"
    raise GhError("no `gh` on PATH and no GH_TOKEN/GITHUB_TOKEN — install gh "
                  "or export a token (AWRTIFACT_GH_BACKEND=api)")


def _api() -> bool:
    return backend() == "api"


# Env vars that carry key material (archive private key, its passphrase).
# They are stripped from every child environment: a `gh` child, a gh
# extension or a GH_DEBUG wrapper must never inherit them.
_NEVER_INHERIT: set[str] = set()


def never_inherit(name: str) -> None:
    if name:
        _NEVER_INHERIT.add(name.upper() if os.name == "nt" else name)


def child_env() -> dict[str, str]:
    """os.environ minus every never_inherit() name (case-insensitive on Windows)."""
    norm = (lambda k: k.upper()) if os.name == "nt" else (lambda k: k)
    return {k: v for k, v in os.environ.items() if norm(k) not in _NEVER_INHERIT}


def _run(args: Sequence[str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["gh", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        env=child_env(),
    )


def _wrap(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except ghapi.GhApiError as exc:
        raise GhError(str(exc)) from exc


def release_assets(repo: str, release: str) -> set[str]:
    """Asset names currently in the release. Empty set on a missing release."""
    if _api():
        return _wrap(ghapi.release_assets, repo, release)
    proc = _run(
        [
            "release",
            "view",
            release,
            "--repo",
            repo,
            "--json",
            "assets",
            "--jq",
            ".assets[].name",
        ]
    )
    if proc.returncode != 0:
        return set()
    names = {line.strip() for line in proc.stdout.splitlines() if line.strip()}
    return names


def release_exists(repo: str, release: str) -> bool:
    if _api():
        return _wrap(ghapi.release_exists, repo, release)
    proc = _run(["release", "view", release, "--repo", repo])
    return proc.returncode == 0


def create_release(repo: str, release: str, title: str, notes: str) -> None:
    refuse_pack_on_public_mirror(repo, release, title)
    if _api():
        _wrap(ghapi.create_release, repo, release, title, notes)
        return
    proc = _run(
        [
            "release",
            "create",
            release,
            "--repo",
            repo,
            "--title",
            title,
            "--notes",
            notes,
        ]
    )
    if proc.returncode != 0:
        raise GhError(f"gh release create {release}: {proc.stderr.strip()}")


def delete_release(repo: str, release: str, *, cleanup_tag: bool = True) -> bool:
    """Delete a release (and optionally its git tag). Returns True if deleted."""
    if _api():
        return _wrap(ghapi.delete_release, repo, release, cleanup_tag=cleanup_tag)
    args = ["release", "delete", release, "--repo", repo, "--yes"]
    if cleanup_tag:
        args.append("--cleanup-tag")
    proc = _run(args)
    if proc.returncode != 0:
        if "release not found" in (proc.stderr or "").lower():
            return False
        raise GhError(f"gh release delete {release}: {proc.stderr.strip()}")
    return True


def upload(repo: str, release: str, path: str) -> None:
    """Upload one asset with --clobber (idempotent re-upload)."""
    refuse_pack_on_public_mirror(repo, release, path)
    if _api():
        _wrap(ghapi.upload, repo, release, path)
        return
    proc = _run(
        ["release", "upload", release, path, "--repo", repo, "--clobber"]
    )
    if proc.returncode != 0:
        raise GhError(f"gh release upload {path}: {proc.stderr.strip()}")


def workflow_dispatch(
    repo: str, workflow: str, inputs: dict[str, str]
) -> None:
    """Fire a workflow_dispatch with string inputs (mirror lane)."""
    if _api():
        _wrap(ghapi.workflow_dispatch, repo, workflow, inputs)
        return
    args = ["workflow", "run", workflow, "--repo", repo]
    for key, value in sorted(inputs.items()):
        args.extend(["-f", f"{key}={value}"])
    proc = _run(args)
    if proc.returncode != 0:
        raise GhError(f"gh workflow run {workflow}: {proc.stderr.strip()}")


def asset_sizes(repo: str, release: str) -> dict[str, int]:
    """name -> size for the release's assets (verify/plan use this)."""
    if _api():
        return _wrap(ghapi.asset_sizes, repo, release)
    proc = _run(
        [
            "release",
            "view",
            release,
            "--repo",
            repo,
            "--json",
            "assets",
            "--jq",
            '.assets[] | "\\(.name)\t\\(.size)"',
        ]
    )
    if proc.returncode != 0:
        return {}
    out: dict[str, int] = {}
    for line in proc.stdout.splitlines():
        if "\t" not in line:
            continue
        name, size = line.split("\t", 1)
        try:
            out[name] = int(size)
        except ValueError:
            continue
    return out


def workflow_exists(repo: str, workflow: str) -> bool:
    """Is the named workflow present in the repo (backup-catalog gate)?"""
    if _api():
        return _wrap(ghapi.workflow_exists, repo, workflow)
    proc = _run(["workflow", "view", workflow, "--repo", repo])
    return proc.returncode == 0


def repo_view(repo: str) -> dict | None:
    """Repo metadata (provision-repo uses .url). None when it does not exist."""
    if _api():
        return _wrap(ghapi.repo_view, repo)
    proc = _run(
        ["repo", "view", repo, "--json", "url", "--jq", ".url"]
    )
    if proc.returncode != 0:
        return None
    return {"url": proc.stdout.strip()}


def repo_private(repo: str) -> bool | None:
    """True private, False public OR internal, None when the repo does not exist.

    Raises GhError when visibility cannot be READ for an existing repo -- a
    caller deciding "is it safe to put names here" must fail closed, never
    treat an unreadable answer as private.
    """
    if _api():
        info = _wrap(ghapi.repo_view, repo)
        if info is None:
            return None
        private = info.get("private")
        if private is None:
            raise GhError(f"GitHub API {repo}: response carries no visibility")
        return private is True
    proc = _run(["repo", "view", repo, "--json", "visibility", "--jq", ".visibility"])
    if proc.returncode != 0:
        if repo_view(repo) is None:
            return None
        raise GhError(f"gh repo view {repo}: cannot read visibility: {proc.stderr.strip()}")
    vis = proc.stdout.strip().upper()
    if vis == "PRIVATE":
        return True
    # INTERNAL is readable by every member of the enterprise: NOT private.
    if vis in ("PUBLIC", "INTERNAL"):
        return False
    raise GhError(f"gh repo view {repo}: unknown visibility {vis!r}")


def list_releases(repo: str, prefix: str = "") -> list[str]:
    """Release tags in the repo (newest first as GitHub orders them), filtered
    by `prefix`. Empty list when the repo has none."""
    if _api():
        tags = _wrap(ghapi.list_releases, repo)
    else:
        proc = _run(["release", "list", "--repo", repo, "--limit", "1000",
                     "--json", "tagName", "--jq", ".[].tagName"])
        if proc.returncode != 0:
            raise GhError(f"gh release list {repo}: {proc.stderr.strip()}")
        tags = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
    return [t for t in tags if t.startswith(prefix)]


def repo_create(repo: str, public: bool) -> None:
    """Create the repo under the authed account/org. The gh CLI keeps the
    invite/confirm prompts off with --confirm; the visibility flag is the
    only decision."""
    if _api():
        _wrap(ghapi.repo_create, repo, public)
        return
    proc = _run(
        [
            "repo",
            "create",
            repo,
            "--confirm",
            "--private" if not public else "--public",
        ]
    )
    if proc.returncode != 0:
        raise GhError(f"gh repo create {repo}: {proc.stderr.strip()}")


def get_file(repo: str, path: str) -> str | None:
    """Read one text file via the contents API, or None when absent (404)."""
    if _api():
        got = _wrap(ghapi.get_file, repo, path)
        return None if got is None else got["content"].decode("utf-8")
    proc = _run(
        [
            "api",
            f"repos/{repo}/contents/{path}",
            "-H",
            "Accept: application/vnd.github.raw",
        ]
    )
    if proc.returncode == 0:
        return proc.stdout
    if "404" in proc.stderr or "Not Found" in proc.stderr:
        return None
    raise GhError(f"gh api contents/{path}: {proc.stderr.strip()}")


def put_file(repo: str, path: str, content: str, message: str | None = None) -> str:
    """Seed one file (contents API). Idempotent: an existing file is left
    alone (returns "present"); otherwise "created"."""
    message = message or f"awrtifact provision: {path}"
    if _api():
        return _wrap(ghapi.put_file, repo, path, content, message, True)
    import base64
    proc = _run(
        [
            "api",
            "-X",
            "PUT",
            f"repos/{repo}/contents/{path}",
            "-f",
            f"message={message}",
            "-f",
            f"content={base64.b64encode(content.encode()).decode()}",
        ]
    )
    if proc.returncode == 0:
        return "created"
    # A 422 is "content already exists" — the file is already there.
    if "422" in proc.stderr:
        return "present"
    raise GhError(f"seeding {path}: {proc.stderr.strip()}")


def enable_pages(repo: str) -> bool:
    """Enable Pages from main:/ — False (never raise) when the plan refuses."""
    if _api():
        return _wrap(ghapi.enable_pages, repo)
    proc = _run(
        [
            "api",
            "-X",
            "POST",
            f"repos/{repo}/pages",
            "-f",
            "source[branch]=main",
            "-f",
            "source[path]=/",
        ]
    )
    return proc.returncode == 0


def download_asset(repo: str, release: str, name: str, dest: str) -> int:
    """Download one release asset to `dest` (private repos included). Bytes."""
    if _api():
        return _wrap(ghapi.download_asset, repo, release, name, dest)
    proc = _run(["release", "download", release, "--repo", repo, "-p", name,
                 "-O", dest, "--clobber"])
    if proc.returncode != 0:
        raise GhError(f"gh release download {name}: {proc.stderr.strip()}")
    import os as _os
    return _os.path.getsize(dest)


def secret_set(repo: str, name: str, value: str) -> None:
    """Store an Actions secret in `repo`. The value goes to `gh secret set` on
    STDIN -- never argv, never a log line, never the error text."""
    if _api():
        raise GhError("storing a secret needs the gh CLI (AWRTIFACT_GH_BACKEND=cli)")
    proc = subprocess.run(
        ["gh", "secret", "set", name, "--repo", repo],
        input=value,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        env=child_env(),
    )
    if proc.returncode != 0:
        raise GhError(f"gh secret set {name} --repo {repo} failed (exit {proc.returncode})")


def auth_login() -> str:
    """The login of the account this auth acts as ("" when unknown)."""
    if _api():
        return _wrap(ghapi.auth_login)
    proc = _run(["api", "user", "--jq", ".login"])
    if proc.returncode != 0:
        raise GhError(f"gh api user: {proc.stderr.strip()}")
    return proc.stdout.strip()


def org_role(org: str) -> str | None:
    """This account's role in `org` ("admin" / "member"), None when it is not
    a member or `org` is not an organisation."""
    if _api():
        return _wrap(ghapi.org_role, org)
    proc = _run(["api", f"user/memberships/orgs/{org}", "--jq", ".role"])
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def print_json(payload: dict) -> None:
    print(json.dumps(payload, indent=2, sort_keys=True))
