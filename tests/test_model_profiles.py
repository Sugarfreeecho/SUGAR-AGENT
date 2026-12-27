import sys
import json
from pathlib import Path

import httpx
import pytest


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

import model_profiles


def test_profile_store_defaults_to_sugaragent_state_dir(tmp_path):
    assert (
        model_profiles.profile_store_path(tmp_path)
        == tmp_path / ".config" / "model_profiles.json"
    )


def test_retired_protocol_is_migrated_once_without_changing_explicit_profiles(tmp_path, monkeypatch):
    profiles = [
        {"id": "official-responses", "llm_type": "auto", "base_url": "https://api.openai.com/v1"},
        {"id": "official-messages", "llm_type": "auto", "base_url": "https://api.anthropic.com"},
        {"id": "gateway-chat", "llm_type": "auto", "base_url": "https://gateway.example/v1"},
        {"id": "explicit-messages", "llm_type": "anthropic", "base_url": "https://gateway.example/v1"},
    ]
    model_profiles.save_store(tmp_path, {"profiles": profiles})
    migrated = model_profiles.load_store(tmp_path)["profiles"]
    assert [profile["llm_type"] for profile in migrated] == [
        "openai-responses", "anthropic", "openai-compatible", "anthropic",
    ]
    persisted = json.loads(model_profiles.profile_store_path(tmp_path).read_text(encoding="utf-8"))
    assert persisted["profiles"] == migrated

    def unexpected_write(*args, **kwargs):
        raise AssertionError("an explicit store must not be rewritten during load")

    monkeypatch.setattr(model_profiles, "save_store", unexpected_write)
    assert model_profiles.load_store(tmp_path)["profiles"] == migrated


def test_profile_update_without_protocol_keeps_existing_explicit_choice(tmp_path):
    original = model_profiles.upsert_profile(tmp_path, {
        "llm_type": "anthropic", "base_url": "https://gateway.example/v1",
        "model": "claude-test", "api_key": "test-key",
    })
    updated = model_profiles.upsert_profile(tmp_path, {
        "id": original["id"], "base_url": original["base_url"], "model": original["model"],
    })
    assert updated["llm_type"] == "anthropic"
    assert updated["api_key"] == "test-key"


def test_models_table_is_bundled_inside_app():
    root = Path(__file__).resolve().parents[1]
    expected = root / "app" / "data" / "models_table.md"

    assert model_profiles.MODEL_LIMITS_TABLE_PATH == expected
    assert expected.is_file()
    # Check the live catalog independently of any particular release or price.
    lines = expected.read_text(encoding="utf-8").splitlines()
    rows = [line.strip("|").split("|") for line in lines if line.startswith("| ")][1:]
    assert rows
    for row in rows:
        model_id = row[1].strip()
        metadata = model_profiles.model_table_metadata_for_model(model_id)
        assert metadata and metadata["model_id"] == model_id, model_id
        assert metadata["context_window"] == int(row[3].replace(",", "")), model_id
        capabilities = model_profiles.infer_model_task_capabilities(model_id)
        for score, tag in ((row[10], "coding"), (row[11], "agent")):
            if score.strip() == "-":
                assert tag not in capabilities["capability_tags"], model_id


@pytest.fixture
def capability_table(monkeypatch):
    # Keep price, modality and score expectations stable across catalog updates.
    table = Path(__file__).parent / "fixtures" / "models_table.md"
    monkeypatch.setattr(model_profiles, "MODEL_LIMITS_TABLE_PATH", table)


def test_normalized_custom_model_name_selects_latest_table_match(capability_table):
    metadata = model_profiles.model_table_metadata_for_model("deepseekv4")
    limits = model_profiles.infer_model_limits("deepseekv4")
    capabilities = model_profiles.infer_model_task_capabilities("deepseekv4")

    assert metadata is not None
    assert metadata["model_id"] == "deepseek/deepseek-v4.1-flash"
    assert metadata["intel_score"] == 39.5
    assert metadata["coding_score"] is None
    assert metadata["agentic_score"] is None
    assert metadata["input_price_per_m"] == 0.3
    assert metadata["output_price_per_m"] == 1.2
    assert limits["context_window"] == 1048576
    assert limits["context_source"] == "table"
    assert capabilities["matched_model_id"] == "deepseek/deepseek-v4.1-flash"
    assert capabilities["capability_source"] == "automatic:models-table"
    assert capabilities["model_prices"] == {
        "input_per_m": 0.3,
        "output_per_m": 1.2,
    }
    assert capabilities["capability_description"] == (
        "适合：低成本/多并发、高难度、调查调研；"
        "多模态输入：图片"
    )


def test_normalized_multiple_matches_prefer_latest_release_over_scores(tmp_path, monkeypatch):
    table_path = tmp_path / "models_table.md"
    table_path.write_text(
        "| Provider | Model ID | Name | Context | Modality | Input | Output | Input $/M | Output $/M | Intel | Coding | Agentic | Reasoning | Created |\n"
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|\n"
        "| vendor | vendor/family-v4-pro | Old Strong | 1,000,000 | text->text | text | text | - | - | 99 | 99 | 99 | Optional | 2025-01-01 |\n"
        "| vendor | vendor/family-v4-flash | New Weak | 128,000 | text->text | text | text | - | - | 1 | 1 | 1 | Optional | 2026-01-01 |\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(model_profiles, "MODEL_LIMITS_TABLE_PATH", table_path)

    metadata = model_profiles.model_table_metadata_for_model("familyv4")

    assert metadata is not None
    assert metadata["model_id"] == "vendor/family-v4-flash"
    assert metadata["created"] == "2026-01-01"


def test_table_multimodal_metadata_drives_capability_description(capability_table):
    capabilities = model_profiles.infer_model_task_capabilities("google/gemini-2.5-flash")

    assert "multimodal_candidate" in capabilities["capability_tags"]
    assert {"image", "audio", "video", "file"} <= set(capabilities["input_modalities"])
    assert "多模态输入：图片、音频、视频、文件" in capabilities["capability_description"]


def test_model_task_capabilities_come_only_from_table_metadata(capability_table):
    cases = {
        "deepseek-v4-flash": {"low_cost_concurrency", "coding", "agent", "long_context"},
        "MiniMax-M3": {"low_cost_concurrency", "multimodal_candidate", "coding", "agent"},
        "gpt-5.4": {"multimodal_candidate", "coding", "hard_reasoning", "research"},
        "claude-opus-4.8": {"hard_reasoning", "research", "multimodal_candidate", "coding", "agent"},
        "glm-5.2": {"coding", "agent"},
        "gemini-3.1-pro": {"multimodal_candidate", "long_context"},
        "grok-4.5": {"hard_reasoning", "research", "multimodal_candidate", "coding", "agent"},
        "mimo-v2.5-pro": {"low_cost_concurrency", "coding", "agent"},
        "qwen3.7-plus": {"multimodal_candidate", "coding", "agent"},
        "kimi-k2.6": {"multimodal_candidate", "coding", "agent"},
        "sonar-deep-research": {"long_context"},
    }

    for model, expected in cases.items():
        inferred = model_profiles.infer_model_task_capabilities(model, context_window=256_000)
        assert expected <= set(inferred["capability_tags"]), model

    deepseek = model_profiles.infer_model_task_capabilities("deepseek-v4-flash")
    assert "适合：低成本/多并发、代码、Agent" in deepseek["capability_description"]
    assert "Best for: low-cost/high-concurrency, coding, agent workflows" in deepseek["capability_description_en"]
    # Missing or lower table scores must not inherit capabilities from older releases.
    for model in ("deepseek-v4-flash", "MiniMax-M3", "glm-5.2", "mimo-v2.5-pro", "kimi-k2.6"):
        tags = set(model_profiles.infer_model_task_capabilities(model)["capability_tags"])
        assert not tags & {"hard_reasoning", "research"}, model
    assert "agent" not in model_profiles.infer_model_task_capabilities("gpt-5.4")["capability_tags"]
    assert "low_cost_concurrency" not in model_profiles.infer_model_task_capabilities("glm-5.2")["capability_tags"]

    unmatched = model_profiles.infer_model_task_capabilities("pixtral-large")
    assert unmatched == {
        "capability_tags": [],
        "capability_description": "",
        "capability_description_en": "",
        "capability_source": "unavailable",
    }


def test_long_context_uses_actual_configured_context_not_table_maximum(capability_table):
    normal = model_profiles.infer_model_task_capabilities(
        "deepseek-v4-pro", context_window=119_808
    )
    long = model_profiles.infer_model_task_capabilities(
        "deepseek-v4-pro", context_window=256_000
    )

    assert "long_context" not in normal["capability_tags"]
    assert "长上下文" not in normal["capability_description"]
    assert "long_context" in long["capability_tags"]
    assert "长上下文（实际配置 256,000 tokens）" in long["capability_description"]
    assert "long-context (256,000 tokens configured)" in long["capability_description_en"]


def test_negative_router_prices_are_not_treated_as_low_cost(capability_table):
    inferred = model_profiles.infer_model_task_capabilities(
        "openrouter/auto", context_window=512_000
    )

    assert inferred["model_prices"] == {"input_per_m": None, "output_per_m": None}
    assert "low_cost_concurrency" not in inferred["capability_tags"]


def test_public_profile_adds_automatic_capability_description(capability_table):
    public = model_profiles.public_profile({
        "name": "Research model",
        "model": "gemini-3.1-pro",
        "context_window": 1_000_000,
        "api_key": "secret",
    })

    assert public["capability_source"] == "automatic:models-table"
    assert {"multimodal_candidate", "long_context"} <= set(public["capability_tags"])
    assert "长上下文（实际配置 1,000,000 tokens）" in public["capability_description"]
    assert "多模态输入：图片、音频、视频、文件" in public["capability_description"]
    assert "long-context (1,000,000 tokens configured)" in public["capability_description_en"]
    assert "Multimodal input: image, audio, video, file" in public["capability_description_en"]


def test_model_profile_persists_editable_capability_description(tmp_path, capability_table):
    saved = model_profiles.upsert_profile(
        tmp_path,
        {
            "model": "minimax-m3",
            "base_url": "https://api.example.com/v1",
            "api_key": "test-key",
            "context_window": 128000,
            "max_output_tokens": 8192,
            "capability_description": "代码：常规修改；Agent：低复杂度工具任务",
        },
    )

    public = model_profiles.public_profile(saved)
    assert public["capability_source"] == "manual"
    assert public["capability_description"] == "代码：常规修改；Agent：低复杂度工具任务"

    cleared = model_profiles.upsert_profile(
        tmp_path,
        {
            **saved,
            "capability_description": "",
        },
    )
    automatic = model_profiles.public_profile(cleared)
    assert automatic["capability_source"] == "automatic:models-table"
    assert {"coding", "agent", "multimodal_candidate"} <= set(automatic["capability_tags"])
    assert automatic["capability_description"] != public["capability_description"]


def test_model_profile_multimodal_mode_controls_effective_capability(tmp_path, capability_table):
    automatic = model_profiles.upsert_profile(
        tmp_path,
        {
            "model": "gpt-5.4",
            "base_url": "https://api.example.com/v1",
            "api_key": "test-key",
            "context_window": 128000,
            "max_output_tokens": 8192,
        },
    )

    public = model_profiles.public_profile(automatic)
    assert public["multimodal_mode"] == "auto"
    assert public["multimodal_input"] is True
    assert public["multimodal_source"] == "automatic:models-table"
    assert "multimodal" in public["capability_tags"]

    disabled = model_profiles.upsert_profile(
        tmp_path,
        {
            **automatic,
            "multimodal_mode": "disabled",
        },
    )
    public_disabled = model_profiles.public_profile(disabled)
    assert public_disabled["multimodal_input"] is False
    assert public_disabled["multimodal_source"] == "manual"
    assert "multimodal" not in public_disabled["capability_tags"]
    assert "multimodal_candidate" not in public_disabled["capability_tags"]


def test_multimodal_send_failure_persists_text_only_profile_state(tmp_path):
    saved = model_profiles.upsert_profile(
        tmp_path,
        {
            "model": "vision-model",
            "base_url": "https://api.example.com/v1",
            "api_key": "test-key",
            "context_window": 128000,
            "max_output_tokens": 8192,
            "multimodal_mode": "enabled",
        },
    )

    failed = model_profiles.mark_profile_multimodal_failed(tmp_path, saved["id"])
    public = model_profiles.public_profile(failed)

    assert failed["multimodal_mode"] == "disabled"
    assert failed["multimodal_source"] == "failure"
    assert failed["multimodal_failure_reason"] == "provider_rejected_multimodal_input"
    assert public["multimodal_input"] is False
    assert model_profiles.load_store(tmp_path)["profiles"][0]["multimodal_mode"] == "disabled"


def test_specific_modality_failure_preserves_other_media_capabilities(tmp_path):
    saved = model_profiles.upsert_profile(
        tmp_path,
        {
            "model": "vision-model",
            "base_url": "https://api.example.com/v1",
            "api_key": "test-key",
            "context_window": 128000,
            "max_output_tokens": 8192,
            "multimodal_mode": "enabled",
            "input_modalities": ["text", "image", "audio"],
        },
    )

    failed = model_profiles.mark_profile_modalities_failed(
        tmp_path, saved["id"], ["image"], "provider rejected image_url"
    )
    public = model_profiles.public_profile(failed)

    assert failed["multimodal_mode"] == "enabled"
    assert public["effective_input_modalities"] == ["text", "audio"]
    assert public["multimodal_input"] is True
    assert public["multimodal_source"] == "partial_failure"
    assert public["failed_modalities"]["image"]["reason"] == "provider rejected image_url"


def test_load_store_migrates_legacy_app_location(tmp_path):
    legacy_dir = tmp_path / "app"
    legacy_dir.mkdir()
    (legacy_dir / "model_profiles.json").write_text(
        json.dumps({"profiles": [{"id": "legacy"}], "env_profile": {}}),
        encoding="utf-8",
    )

    assert model_profiles.load_store(tmp_path)["profiles"][0]["id"] == "legacy"
    assert not (legacy_dir / "model_profiles.json").exists()
    assert model_profiles.profile_store_path(tmp_path).is_file()


def test_load_store_migrates_legacy_root_location(tmp_path):
    legacy = tmp_path / "model_profiles.json"
    legacy.write_text(
        json.dumps({"profiles": [{"id": "legacy-root"}]}),
        encoding="utf-8",
    )

    assert model_profiles.load_store(tmp_path)["profiles"][0]["id"] == "legacy-root"
    assert not legacy.exists()
    assert model_profiles.profile_store_path(tmp_path).is_file()


def test_extract_context_window_from_error_message():
    assert model_profiles.extract_context_window_from_error("maximum context length is 128000 tokens") == 128000
    assert (
        model_profiles.extract_context_window_from_error(
            {"error": {"message": "This model's maximum context length is 128,000 tokens."}}
        )
        == 128000
    )


def test_recommended_unknown_model_windows_use_128k_default():
    assert model_profiles.recommended_model_windows(0) == {
        "model_context_window": 128000,
        "max_output_tokens": 8192,
        "context_window": 119808,
    }
    assert model_profiles.recommended_model_windows(128000) == {
        "model_context_window": 128000,
        "max_output_tokens": 8192,
        "context_window": 119808,
    }


def test_model_limits_map_exact_and_providerless_ids_from_markdown_table(tmp_path, monkeypatch):
    table_path = tmp_path / "models_table.md"
    table_path.write_text(
        "# Models\n\n"
        "| Provider | Model ID | Name | Context |\n"
        "|---|---|---|---|\n"
        "| xiaomi | xiaomi/mimo-v2.5 | MiMo | 1,050,000 |\n"
        "| deepseek | deepseek/deepseek-chat | DeepSeek | 163,840 |\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(model_profiles, "MODEL_LIMITS_TABLE_PATH", table_path)

    exact = model_profiles.infer_model_limits("xiaomi/mimo-v2.5")
    providerless = model_profiles.infer_model_limits("mimo-v2.5")

    assert exact["context_window"] == 1050000
    assert exact["max_output_tokens"] == 50000
    assert exact["context_source"] == "table"
    assert providerless["context_window"] == 1050000
    assert providerless["context_source"] == "table"


def test_huawei_domain_precedes_table_but_not_api_limits(tmp_path, monkeypatch):
    table_path = tmp_path / "models_table.md"
    table_path.write_text(
        "| Provider | Model ID | Name | Context |\n"
        "|---|---|---|---|\n"
        "| xiaomi | xiaomi/mimo-v2.5 | MiMo | 1,050,000 |\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(model_profiles, "MODEL_LIMITS_TABLE_PATH", table_path)
    huawei_url = "https://maas-api.cn-north-4.myhuaweicloud.com/v1"

    huawei = model_profiles.infer_model_limits("mimo-v2.5", base_url=huawei_url)
    api = model_profiles.infer_model_limits(
        "mimo-v2.5",
        {"context_window": 256000, "max_output_tokens": 12000},
        base_url=huawei_url,
    )

    assert model_profiles.is_huawei_api_domain("https://api.huawei.com/v1") is True
    assert model_profiles.is_huawei_api_domain(huawei_url) is True
    assert (
        model_profiles.is_huawei_api_domain(
            "http://ai.threecloud.huawei.com/models/tools/deepseekv4f/v1"
        )
        is True
    )
    assert model_profiles.is_huawei_api_domain("https://example.com/v1/huawei") is False
    assert huawei == {
        "context_window": 200000,
        "max_output_tokens": 20000,
        "context_source": "huawei",
        "output_source": "recommended",
    }
    assert api == {
        "context_window": 256000,
        "max_output_tokens": 12000,
        "context_source": "api",
        "output_source": "api",
    }


def test_unknown_model_falls_back_to_128k_model_window(tmp_path, monkeypatch):
    monkeypatch.setattr(model_profiles, "MODEL_LIMITS_TABLE_PATH", tmp_path / "missing.md")

    limits = model_profiles.infer_model_limits("not-in-model-table")

    assert limits == {
        "context_window": 128000,
        "max_output_tokens": 8192,
        "context_source": "default",
        "output_source": "recommended",
    }


def test_infer_model_limits_reads_nested_limit_block(tmp_path, monkeypatch):
    """OpenCode Zen/Go nest limits as {"limit": {"context": ..., "output": ...}}."""
    monkeypatch.setattr(model_profiles, "MODEL_LIMITS_TABLE_PATH", tmp_path / "missing.md")

    limits = model_profiles.infer_model_limits(
        "gateway-only-model",
        {"limit": {"context": 1_000_000, "output": 262_144}},
    )

    assert limits == {
        "context_window": 1_000_000,
        "max_output_tokens": 262_144,
        "context_source": "api",
        "output_source": "api",
    }


def test_api_reported_limits_beat_table_snapshot():
    """A table snapshot must never override what the gateway just reported."""
    table = model_profiles.infer_model_limits("minimax-m3", {"limit": {"context": 999_000}})
    flat = model_profiles.infer_model_limits("minimax-m3", {"context_window": 888_000})

    assert table["context_window"] == 999_000
    assert table["context_source"] == "api"
    assert flat["context_window"] == 888_000
    assert flat["context_source"] == "api"


def test_upsert_without_limits_saves_unknown_model_recommendation(tmp_path, monkeypatch):
    monkeypatch.setattr(model_profiles, "MODEL_LIMITS_TABLE_PATH", tmp_path / "missing.md")

    saved = model_profiles.upsert_profile(
        tmp_path,
        {
            "model": "not-in-model-table",
            "base_url": "https://api.example.com/v1",
            "api_key": "test-key",
        },
    )

    assert saved["model_context_window"] == 128000
    assert saved["max_output_tokens"] == 8192
    assert saved["context_window"] == 119808


def test_huawei_upsert_fills_only_missing_limits_and_preserves_manual_values(tmp_path):
    base = "https://maas-api.cn-north-4.myhuaweicloud.com/v1"
    automatic = model_profiles.upsert_profile(
        tmp_path,
        {
            "model": "mimo-v2.5",
            "base_url": base,
            "api_key": "test-key",
        },
    )
    manual = model_profiles.upsert_profile(
        tmp_path,
        {
            "model": "mimo-v2.5",
            "base_url": base,
            "api_key": "test-key",
            "model_context_window": 300000,
            "max_output_tokens": 24000,
            "context_window": 200000,
        },
    )

    # 华为域名默认 200K 窗口 / 180K 压缩阈值 / 20K 输出 / high 思考强度
    assert automatic["model_context_window"] == 200000
    assert automatic["max_output_tokens"] == 20000
    assert automatic["context_window"] == 180000
    assert automatic["reasoning_effort"] == "high"
    assert manual["model_context_window"] == 300000
    assert manual["max_output_tokens"] == 24000
    assert manual["context_window"] == 200000
    assert manual["reasoning_effort"] == "high"


def test_openai_completions_alias_and_ascend_defaults(tmp_path):
    saved = model_profiles.upsert_profile(
        tmp_path,
        {
            "model": "demo-ascend-model",
            "llm_type": "openai-completions",
            "base_url": "http://models.ascend.huawei.com/v1",
            "api_key": "test-key",
        },
    )

    assert saved["llm_type"] == "openai-compatible"
    assert saved["model_context_window"] == 200000
    assert saved["context_window"] == 180000
    assert saved["max_output_tokens"] == 20000
    assert saved["reasoning_effort"] == "high"


def test_probe_context_window_from_http_400_error():
    seen_urls = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        return httpx.Response(
            400,
            json={"error": {"message": "This model's maximum context length is 128000 tokens."}},
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        value, detail = model_profiles.probe_context_window_from_error_detail(
            client,
            "https://api.example.com/v1",
            {"Authorization": "Bearer test"},
            "demo-model",
        )

    assert value == 128000
    assert detail == ""
    assert seen_urls == ["https://api.example.com/v1/chat/completions"]


def test_probe_context_window_detail_reports_unmatched_400_body():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={"error": {"message": "model `demo-model` not found"}},
        )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        window, detail = model_profiles.probe_context_window_from_error_detail(
            client,
            "https://api.example.com/v1",
            {"Authorization": "Bearer test"},
            "demo-model",
        )

    assert window == 0
    assert "HTTP 400" in detail
    assert "not found" in detail


def test_probe_context_window_reads_tokenized_limit_wording():
    value = model_profiles.extract_context_window_from_error(
        {"error": {"message": "context window exceeds limit of 64000 tokens"}}
    )

    assert value == 64000


def test_probe_context_window_ignores_bare_error_codes():
    """MiniMax/OpenCode answers ``context window exceeds limit (2013)``.

    ``2013`` is a stable upstream error code, not the window, so the parser
    must not turn it into a 2013-token limit.
    """
    value = model_profiles.extract_context_window_from_error(
        {
            "error": {
                "message": "Upstream request failed: [bad_request_error] invalid params, "
                "context window exceeds limit (2013)"
            }
        }
    )

    assert value == 0


def test_probe_model_context_reads_opencode_catalog_with_session_header(monkeypatch):
    seen: list[tuple[str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, dict(request.headers)))
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "minimax-m4",
                        "limit": {"context": 1_000_000, "output": 262_144},
                    }
                ]
            },
        )

    class MockClient(httpx.Client):
        def __init__(self, *args, **kwargs):
            super().__init__(transport=httpx.MockTransport(handler))

    monkeypatch.setattr(model_profiles.httpx, "Client", MockClient)

    model = model_profiles.probe_model_context(
        "https://opencode.ai/zen/go/v1",
        "test-key",
        "minimax-m4",
        {},
    )

    assert [path for path, _headers in seen] == ["/zen/go/v1/models"]
    assert seen[0][1]["x-opencode-session"].startswith("ses-myagent-")
    assert model["context_window"] == 1_000_000
    assert model["max_output_tokens"] == 262_144
    assert model["limit_source"] == "catalog"
    assert model["probe_method"] == "catalog"
    assert model["probe_succeeded"] is True
    assert model["probe_error"] == ""


def test_discover_models_only_fetches_model_list(monkeypatch):
    seen_paths = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.path)
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "demo-model"}]})
        return httpx.Response(
            400,
            json={"error": {"message": "This model's maximum context length is 128000 tokens."}},
        )

    class MockClient(httpx.Client):
        def __init__(self, *args, **kwargs):
            super().__init__(transport=httpx.MockTransport(handler))

    monkeypatch.setattr(model_profiles.httpx, "Client", MockClient)

    models = model_profiles.discover_models("https://api.example.com/v1", "test-key")

    assert seen_paths == ["/v1/models"]
    assert models[0]["context_window"] == model_profiles.DEFAULT_UNKNOWN_MODEL_CONTEXT_WINDOW
    assert models[0]["model_context_window"] == model_profiles.DEFAULT_UNKNOWN_MODEL_CONTEXT_WINDOW
    assert models[0]["max_output_tokens"] == model_profiles.DEFAULT_UNKNOWN_OUTPUT_TOKENS
    assert models[0]["limit_source"] == "default"


def test_discover_models_maps_nested_limits_and_api_modalities(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "gateway-new-model",
                        "limit": {"context": 1_000_000, "output": 262_144},
                        "modalities": {
                            "input": ["text", "image/png", "video/mp4"],
                            "output": ["text"],
                        },
                        "capabilities": {
                            "tools": {"supported": True},
                            "reasoning": {"supported": True},
                        },
                    }
                ]
            },
        )

    class MockClient(httpx.Client):
        def __init__(self, *args, **kwargs):
            super().__init__(transport=httpx.MockTransport(handler))

    monkeypatch.setattr(model_profiles.httpx, "Client", MockClient)

    models = model_profiles.discover_models("https://opencode.ai/zen/go/v1", "test-key")
    model = models[0]

    assert model["context_window"] == 1_000_000
    assert model["model_context_window"] == 1_000_000
    assert model["max_output_tokens"] == 262_144
    assert model["limit_source"] == "api"
    assert model["input_modalities"] == ["text", "image", "video"]
    assert model["output_modalities"] == ["text"]
    assert model["multimodal_input"] is True
    assert model["supports_tools"] is True
    assert model["supports_reasoning"] is True
    assert model["capability_source"] == "api"
    assert "多模态输入：图片、视频" in model["capability_description"]


def test_probe_model_context_uses_context_probe_for_one_selected_model(monkeypatch):
    seen_paths = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.path)
        return httpx.Response(
            400,
            json={"error": {"message": "This model's maximum context length is 128000 tokens."}},
        )

    class MockClient(httpx.Client):
        def __init__(self, *args, **kwargs):
            super().__init__(transport=httpx.MockTransport(handler))

    monkeypatch.setattr(model_profiles.httpx, "Client", MockClient)

    model = model_profiles.probe_model_context(
        "https://api.example.com/v1",
        "test-key",
        "demo-model",
        {"max_output_tokens": 8192},
    )

    assert seen_paths == ["/v1/chat/completions"]
    assert model["context_window"] == 128000
    assert model["model_context_window"] == 128000
    assert model["max_output_tokens"] == 8192
    assert model["limit_source"] == "probe"
    assert model["probe_succeeded"] is True
    assert model["probe_error"] == ""


def test_probe_model_context_returns_raw_error_detail(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"message": "Invalid API key provided"}})

    class MockClient(httpx.Client):
        def __init__(self, *args, **kwargs):
            super().__init__(transport=httpx.MockTransport(handler))

    monkeypatch.setattr(model_profiles.httpx, "Client", MockClient)

    model = model_profiles.probe_model_context(
        "https://api.example.com/v1",
        "bad-key",
        "demo-model",
        {"max_output_tokens": 8192},
    )

    assert model["probe_attempted"] is True
    assert model["probe_succeeded"] is False
    assert "HTTP 401" in model["probe_error"]
    assert "Invalid API key provided" in model["probe_error"]


def test_probe_model_context_returns_transport_error_detail(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    class MockClient(httpx.Client):
        def __init__(self, *args, **kwargs):
            super().__init__(transport=httpx.MockTransport(handler))

    monkeypatch.setattr(model_profiles.httpx, "Client", MockClient)

    model = model_profiles.probe_model_context(
        "https://api.example.com/v1",
        "test-key",
        "demo-model",
        {},
    )

    assert model["probe_succeeded"] is False
    assert "connection refused" in model["probe_error"]


def test_probe_model_context_uses_responses_protocol(monkeypatch):
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            400,
            json={"error": {"message": "maximum context length is 200000 tokens"}},
        )

    class MockClient(httpx.Client):
        def __init__(self, *args, **kwargs):
            super().__init__(transport=httpx.MockTransport(handler))

    monkeypatch.setattr(model_profiles.httpx, "Client", MockClient)
    model = model_profiles.probe_model_context(
        "https://api.openai.com/v1",
        "test-key",
        "gpt-test",
        {"llm_type": "openai-responses"},
    )

    assert seen["path"] == "/v1/responses"
    assert "input" in seen["body"]
    assert "messages" not in seen["body"]
    assert seen["body"]["max_output_tokens"] == 1
    assert model["context_window"] == 200000


def test_probe_model_context_uses_anthropic_messages_protocol(monkeypatch):
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["headers"] = request.headers
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            400,
            json={"error": {"message": "context window limit is 180000 tokens"}},
        )

    class MockClient(httpx.Client):
        def __init__(self, *args, **kwargs):
            super().__init__(transport=httpx.MockTransport(handler))

    monkeypatch.setattr(model_profiles.httpx, "Client", MockClient)
    model = model_profiles.probe_model_context(
        "https://api.anthropic.com",
        "test-key",
        "claude-test",
        {"llm_type": "anthropic"},
    )

    assert seen["path"] == "/v1/messages"
    assert seen["headers"]["x-api-key"] == "test-key"
    assert seen["headers"]["anthropic-version"] == "2023-06-01"
    assert "messages" in seen["body"]
    assert "input" not in seen["body"]
    assert seen["body"]["max_tokens"] == 1
    assert model["context_window"] == 180000


def test_model_order_contains_only_saved_profiles(tmp_path):
    saved = model_profiles.upsert_profile(
        tmp_path,
        {
            "name": "saved",
            "model": "saved-model",
            "base_url": "https://api.example.com/v1",
            "api_key": "test-key",
            "context_window": 128000,
            "max_output_tokens": 8192,
        },
    )
    assert [p["id"] for p in model_profiles.sorted_profiles(tmp_path)] == [saved["id"]]
    assert model_profiles.top_profile(tmp_path)["id"] == saved["id"]


def test_legacy_env_profile_metadata_is_discarded_on_save(tmp_path):
    path = model_profiles.profile_store_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"env_profile": {"priority": 1}, "profiles": []}),
        encoding="utf-8",
    )

    assert model_profiles.load_store(tmp_path) == {"profiles": []}
    model_profiles.save_store(tmp_path, model_profiles.load_store(tmp_path))
    assert "env_profile" not in json.loads(path.read_text(encoding="utf-8"))


def test_local_profile_is_usable_without_api_key(tmp_path):
    profile = model_profiles.upsert_profile(
        tmp_path,
        {
            "model": "qwen3",
            "llm_type": "local",
            "base_url": "http://localhost:11434/v1",
            "context_window": 32768,
            "max_output_tokens": 4096,
        },
    )

    assert model_profiles.is_usable_profile(profile) is True


def test_legacy_dotenv_model_config_is_registered_once(tmp_path):
    env = {
        "EXECUTOR_LLM": "legacy-model",
        "EXECUTOR_LLM_TYPE": "openai",
        "OPENAI_BASE_URL": "https://api.example.com/v1",
        "OPENAI_API_KEY": "legacy-key",
        "CONTEXT_WINDOW": "128000",
        "MAX_OUTPUT_TOKENS": "8192",
        "EXECUTOR_TEMPERATURE": "0.2",
        "LLM_THINKING_MODE": "disabled",
    }

    first = model_profiles.register_legacy_env_model_profile(tmp_path, env)
    second = model_profiles.register_legacy_env_model_profile(
        tmp_path,
        {**env, "EXECUTOR_LLM": "changed-after-import"},
    )

    assert first["action"] == "created"
    assert second["action"] == "already_imported"
    profiles = model_profiles.sorted_profiles(tmp_path)
    assert len(profiles) == 1
    assert profiles[0]["model"] == "legacy-model"
    assert profiles[0]["name"] == "legacy-model"
    assert profiles[0]["api_key"] == "legacy-key"
    assert profiles[0]["llm_type"] == "openai-compatible"
    assert profiles[0]["temperature"] == "0.2"
    assert profiles[0][model_profiles.LEGACY_ENV_IMPORT_MARKER] is True
    assert model_profiles.is_usable_profile(profiles[0]) is True


def test_legacy_dotenv_import_matches_existing_profile_without_duplicate(tmp_path):
    existing = model_profiles.upsert_profile(
        tmp_path,
        {
            "name": "already saved",
            "model": "same-model",
            "base_url": "https://api.example.com/v1",
            "api_key": "same-key",
            "context_window": 64000,
            "max_output_tokens": 4096,
        },
    )

    result = model_profiles.register_legacy_env_model_profile(
        tmp_path,
        {
            "EXECUTOR_LLM": "same-model",
            "OPENAI_BASE_URL": "https://api.example.com/v1/",
            "OPENAI_API_KEY": "same-key",
            "CONTEXT_WINDOW": "64000",
            "MAX_OUTPUT_TOKENS": "4096",
        },
    )

    assert result["action"] == "matched_existing"
    assert result["profile"]["id"] == existing["id"]
    assert len(model_profiles.sorted_profiles(tmp_path)) == 1


def test_incomplete_legacy_dotenv_model_config_is_not_registered(tmp_path):
    result = model_profiles.register_legacy_env_model_profile(
        tmp_path,
        {"EXECUTOR_LLM": "missing-connection-settings"},
    )

    assert result == {"ok": True, "action": "skipped_incomplete", "profile": None}
    assert model_profiles.sorted_profiles(tmp_path) == []


def test_local_legacy_dotenv_model_config_uses_local_fields(tmp_path):
    result = model_profiles.register_legacy_env_model_profile(
        tmp_path,
        {
            "EXECUTOR_LLM_TYPE": "local",
            "LOCAL_LLM": "qwen3:8b",
            "LOCAL_LLM_HOST": "http://localhost:11434",
            "CONTEXT_WINDOW": "32768",
            "MAX_OUTPUT_TOKENS": "4096",
        },
    )

    assert result["action"] == "created"
    assert result["profile"]["model"] == "qwen3:8b"
    assert result["profile"]["base_url"] == "http://localhost:11434/v1"
    assert result["profile"].get("api_key", "") == ""
    assert model_profiles.is_usable_profile(result["profile"]) is True


def test_agent_harness_imports_model_fields_from_dotenv_file(tmp_path, monkeypatch):
    import agent_harness

    env_path = tmp_path / ".env"
    env_path.write_text(
        "\ufeffEXECUTOR_LLM=file-model\n"
        "EXECUTOR_LLM_TYPE=openai\n"
        "OPENAI_BASE_URL=https://api.example.com/v1\n"
        "OPENAI_API_KEY=file-key\n"
        "CONTEXT_WINDOW=96000\n"
        "MAX_OUTPUT_TOKENS=6000\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(agent_harness, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(agent_harness, "dotenv_file_path", lambda: env_path)

    result = agent_harness._register_legacy_dotenv_model_profile()

    assert result["action"] == "created"
    profile = model_profiles.top_profile(tmp_path)
    assert profile is not None
    assert profile["model"] == "file-model"
    assert profile["context_window"] == 96000


def test_model_profile_can_be_disabled_and_reenabled_without_deleting_config(tmp_path):
    primary = model_profiles.upsert_profile(
        tmp_path,
        {
            "name": "primary",
            "model": "model-a",
            "base_url": "https://api.example.com/v1",
            "api_key": "test-key",
            "context_window": 128000,
            "max_output_tokens": 8192,
        },
    )
    backup = model_profiles.upsert_profile(
        tmp_path,
        {
            "name": "backup",
            "model": "model-b",
            "base_url": "https://api.example.com/v1",
            "api_key": "test-key",
            "context_window": 64000,
            "max_output_tokens": 4096,
        },
    )

    disabled = model_profiles.set_profile_enabled(tmp_path, primary["id"], False)

    assert disabled is not None
    assert disabled["enabled"] is False
    assert model_profiles.is_usable_profile(disabled) is False
    assert model_profiles.public_profile(disabled)["enabled"] is False
    assert model_profiles.top_profile(tmp_path)["id"] == backup["id"]
    assert model_profiles.get_profile(tmp_path, primary["id"])["model"] == "model-a"

    restored = model_profiles.set_profile_enabled(tmp_path, primary["id"], True)

    assert restored is not None
    assert model_profiles.is_usable_profile(restored) is True
    assert model_profiles.top_profile(tmp_path)["id"] == primary["id"]


def test_editing_model_profile_preserves_disabled_state(tmp_path):
    profile = model_profiles.upsert_profile(
        tmp_path,
        {
            "model": "model-a",
            "base_url": "https://api.example.com/v1",
            "api_key": "test-key",
            "context_window": 128000,
            "max_output_tokens": 8192,
        },
    )
    model_profiles.set_profile_enabled(tmp_path, profile["id"], False)

    edited = model_profiles.upsert_profile(
        tmp_path,
        {
            "id": profile["id"],
            "name": "renamed",
            "model": "model-a",
            "base_url": "https://api.example.com/v1",
            "context_window": 128000,
            "max_output_tokens": 8192,
        },
    )

    assert edited["enabled"] is False
    assert edited["api_key"] == "test-key"


def test_settings_model_profile_list_wires_drag_drop_reordering():
    root = Path(__file__).resolve().parents[1]
    html = (root / "app/templates/static/settings/sections_basic.js").read_text(encoding="utf-8")

    assert 'class="st-lrow st-profile-row"' in html
    assert "handle.draggable = true;" in html
    assert "st-drag-handle" in html
    assert "handle.addEventListener('dragstart'" in html
    assert "row.addEventListener('dragstart'" not in html
    assert "list.addEventListener('dragover'" in html
    assert "list.addEventListener('drop'" in html
    assert "data-act='up'" not in html
    assert "data-act='down'" not in html
    assert "animateProfileRows" in html
    assert "if (!state.dropped) { restore(state.beforeIds); return; }" in html
    assert "api('/api/model_profiles/reorder'" in html
    assert "ordered_ids: ids" in html
    assert "'ArrowUp'" in html and "'ArrowDown'" in html
    assert 'data-field="capability_description"' in html
    assert "payload.capability_description = dialogValue('capability_description')" in html
    assert "limit.dataset.autoValue" in html
    assert 'data-field="multimodal_mode"' in html
    assert "['auto', 'enabled', 'disabled']" in html
    assert "data-input-modality" in html
    assert "payload.input_modalities =" in html
    assert "payload.multimodal_mode = dialogValue('multimodal_mode')" in html
    assert 'data-field="system_prompt_mode"' in html
    assert "payload.system_prompt_mode = dialogValue('system_prompt_mode')" in html


def test_probe_failure_surfaces_raw_error_in_model_config_ui():
    root = Path(__file__).resolve().parents[1]
    html = (root / "app/templates/static/settings/sections_basic.js").read_text(encoding="utf-8")

    assert "const detail = String(result.probe_error || '').trim();" in html
    assert "上下文探测失败，已使用列表/默认窗口：" in html
    assert "Context probe failed; using listed/default window: " in html


def test_reorder_profiles_persists_dragged_priority(tmp_path):
    first = model_profiles.upsert_profile(
        tmp_path,
        {
            "name": "first",
            "model": "model-a",
            "base_url": "https://api.example.com/v1",
            "api_key": "key-a",
            "context_window": 64000,
            "max_output_tokens": 4096,
        },
    )
    second = model_profiles.upsert_profile(
        tmp_path,
        {
            "name": "second",
            "model": "model-b",
            "base_url": "https://api.example.com/v1",
            "api_key": "key-b",
            "context_window": 64000,
            "max_output_tokens": 4096,
        },
    )

    reordered = model_profiles.reorder_profiles(tmp_path, [second["id"], first["id"]])
    reloaded = model_profiles.sorted_profiles(tmp_path)

    assert [item["id"] for item in reordered] == [second["id"], first["id"]]
    assert [item["id"] for item in reloaded] == [second["id"], first["id"]]
    assert [item["priority"] for item in reloaded] == [1, 2]


# ── 连通性探测 ────────────────────────────────────────────────────────────

SSE_OK = (
    b'data: {"choices":[{"delta":{"content":"p"}}]}\n\n'
    b'data: {"choices":[{"delta":{"content":"ong"}}]}\n\n'
    b"data: [DONE]\n\n"
)


def _mock_http(monkeypatch, handler):
    class MockClient(httpx.Client):
        def __init__(self, *args, **kwargs):
            super().__init__(transport=httpx.MockTransport(handler))

    monkeypatch.setattr(model_profiles.httpx, "Client", MockClient)


def test_connectivity_probe_reports_available_with_first_frame_latency(monkeypatch):
    _mock_http(
        monkeypatch,
        lambda request: httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=SSE_OK
        ),
    )

    result = model_profiles.probe_model_connectivity(
        "https://api.example.com/v1", "test-key", "demo-model"
    )

    assert result["state"] == "available"
    assert result["label"] == "可用"
    assert result["http_status"] == 200
    assert result["streamed"] is True
    assert result["frames"] == 2
    assert result["ttft_ms"] >= 1
    assert result["latency_ms"] >= result["ttft_ms"]
    assert result["detail"] == ""


def test_connectivity_probe_sends_one_minimal_streaming_ping(monkeypatch):
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["body"] = json.loads(request.content.decode("utf-8"))
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=SSE_OK
        )

    _mock_http(monkeypatch, handler)

    model_profiles.probe_model_connectivity(
        "https://api.example.com/v1", "test-key", "demo-model"
    )

    assert seen["path"] == "/v1/chat/completions"
    assert seen["auth"] == "Bearer test-key"
    assert seen["body"]["model"] == "demo-model"
    assert seen["body"]["stream"] is True
    assert seen["body"]["max_tokens"] == model_profiles.CONNECTIVITY_MAX_TOKENS
    assert seen["body"]["messages"] == [{"role": "user", "content": "ping"}]


def test_connectivity_probe_keeps_retry_after_on_rate_limit(monkeypatch):
    _mock_http(
        monkeypatch,
        lambda request: httpx.Response(
            429,
            headers={"retry-after": "7"},
            json={"error": {"message": "Rate limit reached for this model"}},
        ),
    )

    result = model_profiles.probe_model_connectivity(
        "https://api.example.com/v1", "test-key", "demo-model"
    )

    assert result["state"] == "throttled"
    assert result["retry_after"] == "7"
    assert "HTTP 429" in result["detail"]
    assert "Rate limit reached" in result["detail"]


@pytest.mark.parametrize(
    "status,body,expected",
    [
        (401, {"error": {"message": "Invalid API key provided"}}, "auth"),
        (403, {"error": {"message": "Country not supported in your region"}}, "region"),
        (403, {"error": {"message": "Forbidden"}}, "unavailable"),
        (404, {"error": {"message": "The model `demo` does not exist"}}, "unavailable"),
        (404, {"error": {"message": "Not Found"}}, "rejected"),
        (500, {"error": {"message": "upstream exploded"}}, "unavailable"),
        (400, {"error": {"message": "unsupported parameter"}}, "rejected"),
    ],
)
def test_connectivity_probe_maps_http_failures_to_actionable_states(
    monkeypatch, status, body, expected
):
    _mock_http(monkeypatch, lambda request: httpx.Response(status, json=body))

    result = model_profiles.probe_model_connectivity(
        "https://api.example.com/v1", "test-key", "demo-model"
    )

    assert result["state"] == expected
    assert result["label"] == model_profiles.CONNECTIVITY_STATES[expected]


def test_connectivity_probe_treats_in_band_error_frame_as_unavailable(monkeypatch):
    """200 不代表答话：流里夹着 error 帧时不能记成可用。"""
    frames = (
        b'data: {"choices":[{"delta":{"content":"p"}}]}\n\n'
        b'data: {"error":{"message":"model is unavailable"}}\n\n'
    )
    _mock_http(
        monkeypatch,
        lambda request: httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=frames
        ),
    )

    result = model_profiles.probe_model_connectivity(
        "https://api.example.com/v1", "test-key", "demo-model"
    )

    assert result["state"] == "unavailable"
    assert "model is unavailable" in result["detail"]


def test_connectivity_probe_names_the_model_that_actually_answered(monkeypatch):
    """网关类服务会替人换模型：请求 A、实际由 B 答，必须写出来。"""
    frames = (
        b'data: {"model":"fallback-model","choices":[{"delta":{"content":"p"}}]}\n\n'
        b"data: [DONE]\n\n"
    )
    _mock_http(
        monkeypatch,
        lambda request: httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=frames
        ),
    )

    result = model_profiles.probe_model_connectivity(
        "https://api.example.com/v1", "test-key", "requested-model"
    )

    assert result["state"] == "available"
    assert result["served_model"] == "fallback-model"
    assert "fallback-model" in result["detail"]
    assert "requested-model" in result["detail"]


def test_connectivity_probe_stays_quiet_when_the_requested_model_answers(monkeypatch):
    frames = (
        b'data: {"model":"demo-model","choices":[{"delta":{"content":"p"}}]}\n\n'
        b"data: [DONE]\n\n"
    )
    _mock_http(
        monkeypatch,
        lambda request: httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=frames
        ),
    )

    result = model_profiles.probe_model_connectivity(
        "https://api.example.com/v1", "test-key", "demo-model"
    )

    assert result["state"] == "available"
    assert result["served_model"] == "demo-model"
    assert result["detail"] == ""


def test_connectivity_probe_flags_a_stream_that_never_speaks(monkeypatch):
    _mock_http(
        monkeypatch,
        lambda request: httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=b""
        ),
    )

    result = model_profiles.probe_model_connectivity(
        "https://api.example.com/v1", "test-key", "demo-model"
    )

    assert result["state"] == "unknown"
    assert "数据帧" in result["detail"]
    assert result["frames"] == 0


def test_connectivity_probe_keeps_transport_error_text(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    _mock_http(monkeypatch, handler)

    result = model_profiles.probe_model_connectivity(
        "https://api.example.com/v1", "test-key", "demo-model"
    )

    assert result["state"] == "unknown"
    assert "ConnectError" in result["detail"]
    assert "connection refused" in result["detail"]


@pytest.mark.parametrize(
    "llm_type,path,header_name,header_value",
    [
        ("openai-responses", "/v1/responses", "authorization", "Bearer test-key"),
        ("anthropic", "/v1/messages", "x-api-key", "test-key"),
    ],
)
def test_connectivity_probe_uses_the_profile_protocol(
    monkeypatch, llm_type, path, header_name, header_value
):
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["header"] = request.headers.get(header_name)
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=SSE_OK
        )

    _mock_http(monkeypatch, handler)

    model_profiles.probe_model_connectivity(
        "https://api.example.com/v1", "test-key", "demo-model", llm_type
    )

    assert seen["path"] == path
    assert seen["header"] == header_value


def test_discover_reuses_the_saved_key_of_an_existing_profile(tmp_path, monkeypatch):
    """编辑已有档案时密钥只写不回显：前端只传 profile_id，后端回落到存档里的那份。

    否则空 Key 让 discover_models 不带 Authorization，已配好的接口直接 401 —— 就是
    「编辑模型时不重新填一次 Key 就报错」的来源。
    """
    from fastapi.testclient import TestClient

    import webui

    monkeypatch.setattr(webui, "PROJECT_ROOT", tmp_path)
    saved = model_profiles.upsert_profile(
        tmp_path,
        {
            "model": "demo-model",
            "base_url": "http://127.0.0.1:8787/v1",
            "api_key": "stored-key",
        },
    )
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json={"data": [{"id": "demo-model"}]})

    _mock_http(monkeypatch, handler)

    response = TestClient(webui.fastapi_app).post(
        "/api/model_profiles/discover",
        json={
            "base_url": "http://127.0.0.1:8787/v1",
            "api_key": "",
            "profile_id": saved["id"],
        },
    )

    assert response.status_code == 200
    assert [model["id"] for model in response.json()["models"]] == ["demo-model"]
    assert seen["auth"] == "Bearer stored-key"


def test_discover_keeps_a_typed_key_and_explains_401_in_plain_words(monkeypatch):
    from fastapi.testclient import TestClient

    import webui

    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(401, json={"error": {"message": "Invalid API key"}})

    _mock_http(monkeypatch, handler)

    response = TestClient(webui.fastapi_app).post(
        "/api/model_profiles/discover",
        json={"base_url": "http://127.0.0.1:8787/v1", "api_key": "typed-key", "profile_id": ""},
    )

    assert seen["auth"] == "Bearer typed-key"
    assert response.status_code == 400
    error = response.json()["error"]
    assert "401" in error
    assert "Client error" not in error


def test_provider_crud_and_models_inherit_connection_updates(tmp_path):
    provider = model_profiles.upsert_provider(
        tmp_path,
        {
            "name": "My Gateway",
            "base_url": "https://api.deepseek.com/v1/",
            "api_key": "sk-provider-1",
            "headers": {"X-Provider": "one", "X-Shared": "from-provider"},
            "extra_body_json": '{"route": "fast", "provider_flag": true}',
        },
    )
    assert provider["id"].startswith("prov-")
    assert provider["base_url"] == "https://api.deepseek.com/v1"
    assert provider["extra_body_json"] == '{"route": "fast", "provider_flag": true}'

    # Models under the same provider can each choose their own API protocol (llm_type).
    m1 = model_profiles.upsert_profile(
        tmp_path,
        {
            "provider_id": provider["id"],
            "llm_type": "openai-completions",
            "model": "deepseek-chat",
            "headers": {"X-Shared": "from-model", "X-Model": "only-m1"},
        },
    )
    m2 = model_profiles.upsert_profile(
        tmp_path,
        {
            "provider_id": provider["id"],
            "llm_type": "anthropic",
            "model": "claude-sonnet-4",
        },
    )

    assert m1["base_url"] == "https://api.deepseek.com/v1"
    assert m1["api_key"] == "sk-provider-1"
    assert m1["llm_type"] == "openai-compatible"
    assert m1["provider_name"] == "My Gateway"
    assert m2["llm_type"] == "anthropic"
    assert m2["api_key"] == "sk-provider-1"
    assert json.loads(m2["extra_body_json"]) == {"route": "fast", "provider_flag": True}
    assert model_profiles.profile_request_headers(m1) == {
        "X-Provider": "one",
        "X-Shared": "from-model",
        "X-Model": "only-m1",
    }
    assert model_profiles.profile_request_headers(m2) == {
        "X-Provider": "one",
        "X-Shared": "from-provider",
    }

    # On disk, bound profiles store provider_id and their own llm_type, without duplicating api_key/base_url.
    raw = json.loads(model_profiles.profile_store_path(tmp_path).read_text(encoding="utf-8"))
    assert len(raw["providers"]) == 1
    for stored_profile in raw["profiles"]:
        assert stored_profile["provider_id"] == provider["id"]
        assert "api_key" not in stored_profile
        assert "base_url" not in stored_profile
        assert stored_profile["llm_type"] in {"openai-compatible", "anthropic"}
        assert stored_profile["extra_body_json"] == ""

    before_cache_key = model_profiles.profile_cache_key(m2)

    # Updating the provider rotates credentials, endpoint, and extra_body for every model under it,
    # while keeping each model's own llm_type untouched.
    updated_provider = model_profiles.upsert_provider(
        tmp_path,
        {
            "id": provider["id"],
            "name": "My Gateway Proxy",
            "base_url": "https://proxy.deepseek.test/v1",
            "api_key": "sk-provider-2",
            "extra_body_json": '{"route": "cheap"}',
        },
    )
    assert updated_provider["id"] == provider["id"]

    reloaded_m1 = model_profiles.get_profile(tmp_path, m1["id"])
    reloaded_m2 = model_profiles.get_profile(tmp_path, m2["id"])
    assert reloaded_m1["base_url"] == "https://proxy.deepseek.test/v1"
    assert reloaded_m1["api_key"] == "sk-provider-2"
    assert reloaded_m1["llm_type"] == "openai-compatible"
    assert reloaded_m1["provider_name"] == "My Gateway Proxy"
    assert reloaded_m2["llm_type"] == "anthropic"
    assert reloaded_m2["api_key"] == "sk-provider-2"
    assert json.loads(reloaded_m2["extra_body_json"]) == {"route": "cheap"}
    assert model_profiles.profile_cache_key(reloaded_m2) != before_cache_key


def test_legacy_flat_profiles_group_implicitly_and_materialize_on_new_model(tmp_path):
    p1 = model_profiles.upsert_profile(
        tmp_path,
        {"model": "qwen-a", "base_url": "http://models.ascend.huawei.com/v1", "api_key": "sk-hw"},
    )
    p2 = model_profiles.upsert_profile(
        tmp_path,
        {"model": "qwen-b", "base_url": "http://models.ascend.huawei.com/v1", "api_key": "sk-hw"},
    )
    p3 = model_profiles.upsert_profile(
        tmp_path,
        {"model": "gpt-5", "llm_type": "openai-responses", "base_url": "https://api.openai.com/v1", "api_key": "sk-oa"},
    )

    providers = model_profiles.list_providers(tmp_path)
    assert len(providers) == 2
    assert providers[0]["implicit"] is True
    assert providers[0]["name"] == "华为 Ascend"
    assert providers[0]["model_count"] == 2
    assert providers[1]["name"] == "OpenAI"
    assert providers[1]["model_count"] == 1

    # Adding a third model under the implicit provider materializes it and links p1/p2/p4.
    p4 = model_profiles.upsert_profile(
        tmp_path,
        {"provider_id": providers[0]["id"], "model": "qwen-c"},
    )
    assert p4["provider_id"].startswith("prov-")
    assert p4["api_key"] == "sk-hw"
    assert p4["base_url"] == "http://models.ascend.huawei.com/v1"

    updated_p1 = model_profiles.get_profile(tmp_path, p1["id"])
    updated_p2 = model_profiles.get_profile(tmp_path, p2["id"])
    updated_p3 = model_profiles.get_profile(tmp_path, p3["id"])
    assert updated_p1["provider_id"] == p4["provider_id"]
    assert updated_p2["provider_id"] == p4["provider_id"]
    assert not updated_p3.get("provider_id")


def test_delete_provider_protects_models_until_confirmed(tmp_path):
    provider = model_profiles.upsert_provider(
        tmp_path,
        {"name": "Demo", "base_url": "https://api.example.com/v1", "api_key": "sk-1"},
    )
    model_profiles.upsert_profile(tmp_path, {"provider_id": provider["id"], "model": "demo-1"})

    with pytest.raises(ValueError, match="provider still has models"):
        model_profiles.delete_provider(tmp_path, provider["id"], delete_models=False)

    result = model_profiles.delete_provider(tmp_path, provider["id"], delete_models=True)
    assert result == {"ok": True, "deleted": True, "deleted_models": 1}
    assert model_profiles.list_providers(tmp_path) == []
    assert model_profiles.sorted_profiles(tmp_path) == []


def test_provider_http_api_and_discover_connectivity_reuse(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    import webui

    monkeypatch.setattr(webui, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(webui, "_invalidate_executor_config_cache", lambda *a, **kw: None)
    monkeypatch.setattr(webui, "refresh_executor_client_from_env", lambda: None)
    client = TestClient(webui.fastapi_app)

    create_resp = client.post(
        "/api/model_providers",
        json={
            "name": "Gateway",
            "llm_type": "openai-completions",
            "base_url": "https://gw.example.test/v1",
            "api_key": "sk-gw-secret",
        },
    )
    assert create_resp.status_code == 200
    created_provider = create_resp.json()["provider"]
    assert created_provider["api_key_set"] is True
    assert "api_key" not in created_provider

    # Add a model by provider_id alone — no base_url or api_key required.
    model_resp = client.post(
        "/api/model_profiles",
        json={"provider_id": created_provider["id"], "model": "gw-model-1"},
    )
    assert model_resp.status_code == 200
    assert model_resp.json()["profile"]["provider_id"] == created_provider["id"]
    assert model_resp.json()["profile"]["provider_name"] == "Gateway"

    catalog = client.get("/api/model_profiles").json()
    assert len(catalog["providers"]) == 1
    assert catalog["providers"][0]["model_count"] == 1
    assert "api_key" not in catalog["providers"][0]

    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((str(request.url), request.headers.get("authorization")))
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "gw-model-1"}, {"id": "gw-model-2"}]})
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\ndata: [DONE]\n\n',
        )

    _mock_http(monkeypatch, handler)

    disc = client.post("/api/model_profiles/discover", json={"provider_id": created_provider["id"]})
    assert disc.status_code == 200
    assert [m["id"] for m in disc.json()["models"]] == ["gw-model-1", "gw-model-2"]

    conn = client.post(
        "/api/model_profiles/connectivity",
        json={"provider_id": created_provider["id"], "model": "gw-model-2"},
    )
    assert conn.status_code == 200
    assert conn.json()["probe"]["state"] == "available"
    assert all(auth == "Bearer sk-gw-secret" for _, auth in seen)

    # Deleting provider with models returns 400 unless delete_models=1 is supplied.
    blocked = client.delete(f"/api/model_providers/{created_provider['id']}")
    assert blocked.status_code == 400
    deleted = client.delete(f"/api/model_providers/{created_provider['id']}?delete_models=1")
    assert deleted.status_code == 200
    assert deleted.json()["deleted_models"] == 1
