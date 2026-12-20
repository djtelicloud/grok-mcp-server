import asyncio
from types import SimpleNamespace

import pytest

from unigrok_public import xai_api


class FakeConversation:
    def __init__(self) -> None:
        self.messages = []

    def append(self, message) -> None:
        self.messages.append(message)

    def sample(self):
        return SimpleNamespace(
            content="API_OK",
            model="grok-api-live",
            finish_reason="final_answer",
            id="response_test",
            cost_usd=0.01,
            usage=SimpleNamespace(prompt_tokens=2, completion_tokens=1),
            citations=["https://example.com/source"],
            tool_outputs=[],
        )


class FakeChat:
    def __init__(self) -> None:
        self.params = None
        self.conversation = FakeConversation()

    def create(self, **params):
        self.params = params
        return self.conversation


class FakeFiles:
    def __init__(self) -> None:
        self.deleted = None

    def upload(self, content, **params):
        assert content == b"hello"
        assert params["filename"] == "note.txt"
        return SimpleNamespace(id="file_test", filename="note.txt", size=5)

    def list(self, **params):
        assert params == {"limit": 10}
        return SimpleNamespace(data=[SimpleNamespace(id="file_test", filename="note.txt", size=5)])

    def get(self, file_id):
        assert file_id == "file_test"
        return SimpleNamespace(id=file_id, filename="note.txt", size=5)

    def content(self, file_id):
        assert file_id == "file_test"
        return b"hello"

    def delete(self, file_id):
        self.deleted = file_id


class FakeClient:
    def __init__(self) -> None:
        self.closed = False
        self.chat = FakeChat()
        self.models = SimpleNamespace(
            list_language_models=lambda: [
                SimpleNamespace(name="grok-api-live", max_prompt_length=123_000),
                SimpleNamespace(name="grok-api-new", max_prompt_length=456_000),
            ],
            list_image_generation_models=lambda: [
                SimpleNamespace(name="grok-image-live"),
                SimpleNamespace(name="grok-image-new"),
            ],
        )
        self.image_params = None
        self.image = SimpleNamespace(sample_batch=self._sample_batch)
        self.video_params = None
        self.video = SimpleNamespace(generate=self._generate_video, extend=self._extend_video)
        self.files = FakeFiles()

    def _sample_batch(self, **params):
        self.image_params = params
        return [SimpleNamespace(url="https://example.com/image.png", cost_usd=0.02)]

    def _generate_video(self, **params):
        self.video_params = params
        return SimpleNamespace(url="https://example.com/video.mp4", duration=4, cost_usd=0.03)

    def _extend_video(self, **params):
        self.video_params = params
        return SimpleNamespace(url="https://example.com/extended.mp4", duration=6, cost_usd=0.04)

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def fake_client(monkeypatch: pytest.MonkeyPatch) -> FakeClient:
    client = FakeClient()
    monkeypatch.setenv("XAI_API_KEY", "test-only")
    monkeypatch.setattr(xai_api, "_client", lambda **_: client)
    return client


@pytest.mark.asyncio
async def test_probe_discovery_failure_reuses_last_good_catalog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A later list failure must not erase a catalog that already proved the key."""
    xai_api.reset_probe_models_cache()
    calls = {"n": 0}

    class FlakyClient:
        def __init__(self) -> None:
            self.closed = False

        def close(self) -> None:
            self.closed = True

        @property
        def models(self):
            def list_language_models():
                calls["n"] += 1
                if calls["n"] > 1:
                    raise RuntimeError("discovery down")
                return [SimpleNamespace(name="grok-4.7", max_prompt_length=500_000)]

            return SimpleNamespace(
                list_language_models=list_language_models,
                list_image_generation_models=lambda: [],
            )

    monkeypatch.setenv("XAI_API_KEY", "test-only")
    monkeypatch.setattr(xai_api, "_client", lambda **_: FlakyClient())
    monkeypatch.delenv("UNIGROK_API_MODEL", raising=False)

    first = await xai_api.probe_models()
    assert first["ready"] is True
    assert first["default_model"] == "grok-4.7"

    second = await xai_api.probe_models(refresh=True)
    assert second["ready"] is True
    assert second["catalog_stale"] is True
    assert second["degraded"] is True
    assert second["default_model"] == "grok-4.7"
    assert second["reason"] == "model discovery failed"
    assert calls["n"] == 2


@pytest.mark.asyncio
async def test_probe_discovers_language_and_image_catalogs(fake_client: FakeClient) -> None:
    status = await xai_api.probe_models()
    assert [item["id"] for item in status["language_models"]] == [
        "grok-api-live",
        "grok-api-new",
    ]
    assert [item["id"] for item in status["image_models"]] == [
        "grok-image-live",
        "grok-image-new",
    ]
    assert status["ready"] is True
    assert fake_client.closed is True


@pytest.mark.asyncio
async def test_api_chat_returns_metered_receipt(fake_client: FakeClient) -> None:
    result = await xai_api.chat(
        "hello",
        model="grok-api-live",
        reasoning_effort="high",
        system_prompt="public boundary",
        allow_web=True,
        max_turns=3,
    )
    assert result["text"] == "API_OK"
    assert result["plane"] == "xai_api_key"
    assert result["billing_class"] == "metered_api"
    assert result["usage"]["total_tokens"] == 3
    assert fake_client.chat.params["model"] == "grok-api-live"
    assert fake_client.chat.params["reasoning_effort"] == "high"
    assert fake_client.chat.params["max_turns"] == 3
    assert len(fake_client.chat.params["tools"]) == 1


@pytest.mark.asyncio
async def test_media_parameters_are_forwarded_without_model_allowlist(
    fake_client: FakeClient,
) -> None:
    image = await xai_api.generate_image(
        "draw",
        model="provider-image-model-not-hard-coded",
        image_urls=[],
        n=1,
        aspect_ratio="1:1",
        resolution="1k",
    )
    assert image["images"][0]["url"] == "https://example.com/image.png"
    assert fake_client.image_params["model"] == "provider-image-model-not-hard-coded"

    video = await xai_api.generate_video(
        "move",
        model="provider-video-model-not-hard-coded",
        image_url=None,
        video_url=None,
        reference_image_urls=[],
        duration=4,
        aspect_ratio="16:9",
        resolution="720p",
    )
    assert video["video"]["duration_seconds"] == 4
    assert fake_client.video_params["model"] == "provider-video-model-not-hard-coded"

    extended = await xai_api.extend_video(
        "continue",
        model="provider-video-model-not-hard-coded",
        video_url="https://example.com/video.mp4",
        duration=2,
    )
    assert extended["video"]["duration_seconds"] == 6
    assert fake_client.video_params["video_url"] == "https://example.com/video.mp4"


@pytest.mark.asyncio
async def test_xai_file_lifecycle_wrappers(fake_client: FakeClient) -> None:
    uploaded = await xai_api.upload_file(b"hello", filename="note.txt", expires_after_seconds=3600)
    assert uploaded["file_id"] == "file_test"
    assert (await xai_api.list_files(10))["files"][0]["filename"] == "note.txt"
    assert (await xai_api.get_file("file_test"))["size_bytes"] == 5
    content = await xai_api.get_file_content("file_test", max_bytes=5)
    assert content["content"] == "hello"
    assert content["truncated"] is False
    assert (await xai_api.delete_file("file_test"))["deleted"] is True
    assert fake_client.files.deleted == "file_test"


@pytest.mark.asyncio
async def test_file_saturation_does_not_block_generation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B1 contract: N in-flight file reads must not HOL-block generation."""
    file_pool = asyncio.Semaphore(2)
    gen_pool = asyncio.Semaphore(4)
    monkeypatch.setattr(xai_api, "_API_FILE_WORKERS", file_pool)
    monkeypatch.setattr(xai_api, "_API_GENERATION_WORKERS", gen_pool)
    monkeypatch.setattr(xai_api, "_API_WORKERS", gen_pool)

    file_hold = asyncio.Event()
    gen_done = asyncio.Event()

    async def hold_file_slot() -> str:
        async with file_pool:
            await file_hold.wait()
            return "held"

    holders = [asyncio.create_task(hold_file_slot()) for _ in range(2)]
    await asyncio.sleep(0)

    async def run_gen() -> str:
        async with gen_pool:
            gen_done.set()
            return "gen"

    gen_task = asyncio.create_task(run_gen())
    await asyncio.wait_for(gen_done.wait(), timeout=1.0)
    assert await gen_task == "gen"

    file_hold.set()
    await asyncio.gather(*holders)


@pytest.mark.asyncio
async def test_api_chat_omits_reasoning_effort_for_grok_build_and_non_reasoning_models(
    fake_client: FakeClient,
) -> None:
    fake_client.models = SimpleNamespace(
        list_language_models=lambda: [
            SimpleNamespace(name="grok-4-1-fast-non-reasoning", max_prompt_length=123_000),
            SimpleNamespace(name="grok-build-0.1", max_prompt_length=123_000),
            SimpleNamespace(name="grok-4.20", max_prompt_length=123_000),
        ],
        list_image_generation_models=lambda: [],
    )
    assert xai_api._model_supports_reasoning_effort("grok-build-0.1") is False
    assert xai_api._model_supports_reasoning_effort("grok-4-1-fast-non-reasoning") is False
    assert xai_api._model_supports_reasoning_effort("grok-4.20") is True

    await xai_api.chat(
        "hello",
        model="grok-build-0.1",
        reasoning_effort="low",
        system_prompt="public boundary",
    )
    assert "reasoning_effort" not in fake_client.chat.params

    await xai_api.chat(
        "hello",
        model="grok-4-1-fast-non-reasoning",
        reasoning_effort="high",
        system_prompt="public boundary",
    )
    assert "reasoning_effort" not in fake_client.chat.params


def test_lead_model_api_skips_grok_build_cli_default() -> None:
    from unigrok_public import server

    catalogs = {
        "cli": {
            "ready": True,
            "models": ["grok-build-0.1"],
            "default_model": "grok-build-0.1",
        },
        "api": {
            "ready": True,
            "models": [{"id": "grok-build-0.1"}, {"id": "grok-4-1-fast-reasoning"}],
            "default_model": "grok-4-1-fast-reasoning",
        },
        "local": {},
    }
    assert server._lead_model(catalogs, "cli") == "grok-build-0.1"
    assert server._lead_model(catalogs, "api") == "grok-4-1-fast-reasoning"


@pytest.mark.asyncio
async def test_probe_models_selects_newest_flagship_over_lexical_first(
    fake_client: FakeClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(xai_api, "DEFAULT_API_MODEL", None)
    live_ids = [
        "grok-4.20-0309-non-reasoning",
        "grok-4.20-0309-reasoning",
        "grok-4.20-multi-agent-0309",
        "grok-4.3",
        "grok-4.5",
        "grok-4.6",
        "grok-4.7",
        "grok-build-0.1",
    ]
    fake_client.models = SimpleNamespace(
        list_language_models=lambda: [
            SimpleNamespace(name=mid, max_prompt_length=500_000) for mid in live_ids
        ],
        list_image_generation_models=lambda: [],
    )
    status = await xai_api.probe_models()
    assert status["default_model"] == "grok-4.7"
    assert await xai_api.resolve_model(None) == "grok-4.7"
    assert (
        xai_api._select_default_api_model([*live_ids, "grok-4.8", "grok-5.0"])
        == "grok-5.0"
    )
    assert (
        xai_api._select_default_api_model(live_ids, preferred="grok-4.6")
        == "grok-4.6"
    )



