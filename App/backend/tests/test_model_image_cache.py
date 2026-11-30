from __future__ import annotations

import asyncio
from base64 import b64decode, b64encode
from threading import Event

import pytest

from App.backend.providers.shared.parsing import multimodal
from App.backend.services.model_image_cache import ModelImageCache


def test_model_request_loads_images_in_parallel_and_preserves_original_order(monkeypatch) -> None:
    monkeypatch.setattr(multimodal, "model_image_cache", ModelImageCache(max_bytes=64, max_downloads=2))
    originals = {"first": b"\x00\xfforiginal-1", "second": b"\xff\x00original-2"}
    calls: list[str] = []
    started = {key: Event() for key in originals}
    may_finish = {key: Event() for key in originals}
    second_finished = Event()

    def read(key: str) -> bytes:
        calls.append(key)
        started[key].set()
        assert may_finish[key].wait(5)
        if key == "second":
            second_finished.set()
        return originals[key]

    monkeypatch.setattr(multimodal, "_read_binary_part", lambda _part, key: read(key))
    monkeypatch.setattr(
        multimodal.chat_attachment_service,
        "to_data_url",
        lambda mime, data: f"data:{mime};base64,{b64encode(data).decode('ascii')}",
    )

    def image(key: str) -> dict[str, str]:
        return {"type": "image", "storage_key": key, "mime_type": "image/png"}

    messages = [{"role": "user", "content_parts": [image("first"), image("second"), image("first")]}]

    def convert(messages):
        return multimodal.build_openai_chat_content(messages[0]["content_parts"])

    async def exercise() -> None:
        request = asyncio.create_task(multimodal.build_multimodal_request(convert, messages))
        try:
            assert await asyncio.to_thread(started["first"].wait, 2)
            assert await asyncio.to_thread(started["second"].wait, 2)
            assert not request.done()
            may_finish["second"].set()
            assert await asyncio.to_thread(second_finished.wait, 2)
            may_finish["first"].set()
            payload = await asyncio.wait_for(request, timeout=2)
        finally:
            for event in may_finish.values():
                event.set()

        assert [b64decode(part["image_url"]["url"].split(",", 1)[1]) for part in payload] == [
            originals["first"], originals["second"], originals["first"],
        ]
        assert await multimodal.build_multimodal_request(convert, messages) == payload
        assert sorted(calls) == ["first", "second"]

    asyncio.run(exercise())


@pytest.mark.parametrize("provider_format", ["chat", "responses", "claude"])
def test_inline_image_encoding_is_reused_within_each_request(monkeypatch, provider_format) -> None:
    cache = ModelImageCache(max_bytes=64, max_downloads=1)
    monkeypatch.setattr(multimodal, "model_image_cache", cache)
    raw = b"\xff\x00image"
    key = "originals/image.png"
    cache.prefetch({key: lambda: raw})[key].result(timeout=2)
    image = {"type": "image", "source": "asset", "storage_key": key, "mime_type": "image/png"}
    messages = [{"role": "tool_results", "tool_results": [{"image_parts": [image, image]}]}]
    encoded = b64encode(raw).decode("ascii")
    url = f"data:image/png;base64,{encoded}"
    encodings = []

    def to_data_url(mime_type, data):
        encodings.append((mime_type, data))
        return f"data:{mime_type};base64,{b64encode(data).decode('ascii')}"

    monkeypatch.setattr(multimodal.chat_attachment_service, "to_data_url", to_data_url)

    def convert(messages):
        parts = messages[0]["tool_results"][0]["image_parts"]
        if provider_format == "chat":
            return multimodal.build_openai_chat_content(parts)
        if provider_format == "responses":
            return multimodal.build_openai_responses_content(parts, role="user")
        return multimodal.build_claude_content(parts)

    expected = {
        "chat": {"type": "image_url", "image_url": {"url": url}},
        "responses": {"type": "input_image", "image_url": url},
        "claude": {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": encoded}},
    }[provider_format]

    async def exercise() -> None:
        for request_count in (1, 2):
            result = await asyncio.wait_for(multimodal.build_multimodal_request(convert, messages), timeout=2)
            assert result == [expected, expected]
            assert encodings == [("image/png", raw)] * request_count

    asyncio.run(exercise())


def test_cache_shares_inflight_download_and_respects_worker_limit() -> None:
    cache = ModelImageCache(max_bytes=64, max_downloads=1)
    may_finish = Event()
    first_started = Event()
    second_started = Event()

    def read_first() -> bytes:
        first_started.set()
        assert may_finish.wait(5)
        return b"first"

    def read_second() -> bytes:
        second_started.set()
        return b"second"

    first = cache.prefetch({"first": read_first})["first"]
    try:
        assert first_started.wait(2)
        next_request = cache.prefetch({"first": read_first, "second": read_second})
        assert next_request["first"] is first
        assert not second_started.is_set()
    finally:
        may_finish.set()

    assert first.result(timeout=2) == b"first"
    assert next_request["second"].result(timeout=2) == b"second"


def test_cache_evicts_by_bytes_and_discards_deleted_entries() -> None:
    cache = ModelImageCache(max_bytes=4, max_downloads=1)

    def load(key: str, data: bytes) -> bytes:
        return cache.prefetch({key: lambda: data})[key].result(timeout=2)

    assert load("one", b"aa") == b"aa"
    assert load("two", b"bb") == b"bb"
    assert load("one", b"new") == b"aa"
    assert load("three", b"cc") == b"cc"
    assert load("two", b"new") == b"new"
    assert load("oversized", b"12345") == b"12345"
    assert load("oversized", b"abcde") == b"abcde"
    cache.discard("two")
    assert load("two", b"dd") == b"dd"


def test_failed_download_can_be_retried() -> None:
    cache = ModelImageCache(max_bytes=64, max_downloads=1)

    def fail() -> bytes:
        raise OSError("storage unavailable")

    with pytest.raises(OSError, match="storage unavailable"):
        cache.prefetch({"image": fail})["image"].result(timeout=2)

    assert cache.prefetch({"image": lambda: b"original"})["image"].result(timeout=2) == b"original"


def test_discard_during_download_does_not_restore_deleted_image() -> None:
    cache = ModelImageCache(max_bytes=64, max_downloads=1)
    started = Event()
    may_finish = Event()

    def read() -> bytes:
        started.set()
        assert may_finish.wait(5)
        return b"previous image"

    old_download = cache.prefetch({"image": read})["image"]
    try:
        assert started.wait(2)
        cache.discard("image")
    finally:
        may_finish.set()

    assert old_download.result(timeout=2) == b"previous image"
    assert cache.prefetch({"image": lambda: b"new image"})["image"].result(timeout=2) == b"new image"
