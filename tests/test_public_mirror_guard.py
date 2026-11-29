"""The public model mirror refuses non-model deliverables (owner 2026-11-17, 2026-11-29)."""

import pytest
from awrtifact import gh


@pytest.mark.parametrize(
    "release,path",
    [
        ("discord-pack-2026-11-13", "x/aitherium-collective-discord-pack.zip.part0"),
        ("discord-expression-pack-v1", "pack.zip.part0"),
        ("fleet-v1", "x/stickers-v2.zip.part0"),
        ("fleet-v1", "aither_emoji.zip"),
        ("eusyra-preview-packs-2026-12-01", "holiday-mini-preview.zip"),
        ("site-media-land-siting-2026-11", "12-cabins-master-4k60-narrated.mp4.part0"),
        ("land-siting-flex-2026-11", "12-cabins-poster.jpg.part0"),
        ("fleet-v1", "promo-video.mp4.manifest.json"),
        ("shop-saga-v1.0.1", "saga-1.0.1.zip"),
        ("fleet-v1", "deep-research-agent.exe"),
    ],
)
def test_non_model_upload_to_public_mirror_is_refused(monkeypatch, release, path):
    calls = []
    monkeypatch.setattr(gh, "_api", lambda: False)
    monkeypatch.setattr(gh, "_run", lambda args: calls.append(args))
    with pytest.raises(gh.PublicMirrorRefusedError):
        gh.upload("Aitherium/AitherKVCache", release, path)
    with pytest.raises(gh.PublicMirrorRefusedError):
        gh.create_release("aitherium/aitherkvcache", release, f"awrtifact: {path}", "n")
    assert calls == []


def test_model_mirror_and_private_artifacts_repo_still_pass():
    gh.refuse_pack_on_public_mirror(
        "Aitherium/aitherkvcache", "hf-hexgrad--Kokoro-82M-f3ff357", "kokoro.part0"
    )
    gh.refuse_pack_on_public_mirror(
        "Aitherium/aitherkvcache", "bonsai25-v1", "Ternary-Bonsai-2.5-27B-PQ2_0.gguf.part0"
    )
    gh.refuse_pack_on_public_mirror(
        "Aitherium/aither-artifacts", "eusyra-preview-packs-2026-12-01", "holiday-mini-preview.zip"
    )
    gh.refuse_pack_on_public_mirror(
        "Aitherium/aither-artifacts", "site-media-land-siting-2026-11", "12-cabins-master-4k60.mp4.part0"
    )
