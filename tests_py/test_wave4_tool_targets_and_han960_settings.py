from __future__ import annotations

import sys
from pathlib import Path

import pytest
import yaml

from server.tts_exchange import _hash_model_settings, compute_voice_cache_key


def test_w4_1_dockerfile_and_compose_define_isolated_tts_runner_and_ncm_targets() -> None:
    dockerfile = Path("Dockerfile").read_text(encoding="utf-8")
    assert "FROM runtime AS tts-runner" in dockerfile
    assert "google-colab-cli==0.8.1" in dockerfile
    assert "google-auth" in dockerfile
    assert "PYTHONPATH=/app" in dockerfile
    assert "HEALTHCHECK NONE" in dockerfile
    assert "FROM node:24.15.0-slim AS ncm-cli" in dockerfile
    assert "@music163/ncm-cli@0.1.7" in dockerfile

    compose = yaml.safe_load(Path("docker-compose.yml").read_text(encoding="utf-8"))
    svcs = compose["services"]

    assert svcs["radio-web"]["build"]["target"] == "runtime"
    assert svcs["radio-worker"]["build"]["target"] == "runtime"

    tts = svcs["tts-runner"]
    assert tts["build"]["target"] == "tts-runner"
    assert tts["environment"]["PYTHONPATH"] == "/app"
    assert tts["healthcheck"]["disable"] is True
    assert any(":/private-tts:ro" in v for v in tts["volumes"])

    ncm = svcs["ncm-cli"]
    assert ncm["build"]["target"] == "ncm-cli"
    assert ncm["healthcheck"]["disable"] is True


def test_w4_1_han960_provider_settings_isolated_from_1_7b_cache_key() -> None:
    tts_dir = str(Path("tools/tts").resolve())
    if tts_dir not in sys.path:
        sys.path.insert(0, tts_dir)
    import private_batch as pb

    legacy_settings = pb.resolve_model_settings({"voiceVersion": "private-owner-v1"})
    assert legacy_settings == pb.SETTINGS

    # Missing weightsSha256 MUST be rejected for han960-w8
    with pytest.raises(ValueError, match="weightsSha256"):
        pb.resolve_model_settings({"provider": "han960-w8", "voiceVersion": "private-han960-v1"})

    han_sha = "a" * 64
    han_settings = pb.resolve_model_settings(
        {
            "provider": "han960-w8",
            "voiceVersion": "private-han960-v1",
            "weightsSha256": han_sha,
        }
    )
    assert han_settings["provider"] == "han960-w8"
    assert han_settings["weightsSha256"] == han_sha
    assert han_settings["backboneSchedule"] == "64->16"
    assert han_settings["vocoderBudget"] == "4/1000"

    # Cache keys for identical text + voice MUST NOT collide between 1.7B and Han960 W8 (or different weightsSha256)
    k_legacy = compute_voice_cache_key("sh1", "private-v1", _hash_model_settings(legacy_settings), reference_id="r1", purpose="production")
    k_han1 = compute_voice_cache_key("sh1", "private-v1", _hash_model_settings(han_settings), reference_id="r1", purpose="production")
    han_settings2 = pb.resolve_model_settings(
        {"provider": "han960-w8", "voiceVersion": "private-han960-v1", "weightsSha256": "b" * 64}
    )
    k_han2 = compute_voice_cache_key("sh1", "private-v1", _hash_model_settings(han_settings2), reference_id="r1", purpose="production")
    assert len({k_legacy, k_han1, k_han2}) == 3
