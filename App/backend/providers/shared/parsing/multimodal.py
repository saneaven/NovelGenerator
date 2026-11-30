from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable
from concurrent.futures import Future
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import partial
from html import escape
from typing import Any, TypeVar

from ....models.db_models import RunMessageAttachmentModel
from ....services.chat_attachment_service import chat_attachment_service
from ....services.model_image_cache import model_image_cache


_Result = TypeVar("_Result")


@dataclass
class _RequestImages:
    downloads: dict[str, Future[bytes]]
    encoded: dict[tuple[str, str, bool], str] = field(default_factory=dict)


_request_images: ContextVar[_RequestImages | None] = ContextVar("request_images", default=None)


async def build_multimodal_request(
    build: Callable[..., _Result],
    messages: list[dict[str, Any]],
    *args: Any,
    skip_image_roles: tuple[str, ...] = (),
    image_reader: Callable[[str], bytes] | None = None,
) -> _Result:
    readers: dict[str, Callable[[], bytes]] = {}
    for message in messages:
        if message.get("role", "user") in skip_image_roles:
            continue
        for part in _message_parts_for_loading(message):
            if not isinstance(part, dict) or part.get("type") != "image":
                continue
            key = str(part.get("storage_key") or "").strip()
            if key and key not in readers and str(part.get("mime_type") or "").strip():
                read = image_reader if image_reader is not None else partial(_read_binary_part, part)
                readers[key] = partial(read, key)

    downloads = model_image_cache.prefetch(readers) if readers else {}
    pending = {future for future in downloads.values() if not future.done()}
    if pending:
        # One canceled chat must not cancel a download another chat may be using.
        # Let formatters raise read errors only for the parts they actually use.
        await asyncio.gather(
            *(asyncio.shield(asyncio.wrap_future(future)) for future in pending),
            return_exceptions=True,
        )

    def build_in_thread() -> _Result:
        # Canonical messages carry only references. Encodings live for this build.
        token = _request_images.set(_RequestImages(downloads))
        try:
            return build(messages, *args)
        finally:
            _request_images.reset(token)

    return await asyncio.to_thread(build_in_thread)


def _message_parts_for_loading(message: dict[str, Any]) -> Iterable[dict[str, Any]]:
    if message.get("role") != "tool_results":
        yield from get_canonical_content_parts(message)
        return

    for result in message.get("tool_results") or []:
        if isinstance(result, dict):
            yield from result.get("image_parts") or []


def get_canonical_content_parts(message: dict[str, Any]) -> list[dict[str, Any]]:
    parts = message.get("content_parts")
    if not isinstance(parts, list):
        return []
    return [part for part in parts if isinstance(part, dict)]


def extract_text_content(parts: list[dict[str, Any]]) -> str:
    chunks: list[str] = []
    for part in parts:
        if part.get("type") != "content":
            continue
        text = part.get("text")
        if isinstance(text, str) and text:
            chunks.append(text)
    return "".join(chunks)


def attachment_to_content_part(attachment: RunMessageAttachmentModel) -> dict[str, Any]:
    base: dict[str, Any] = {
        "mime_type": str(attachment.mime_type or "").strip(),
        "filename": str(attachment.original_filename or "").strip(),
        "storage_key": str(attachment.storage_key or "").strip(),
    }
    if attachment.kind == "image":
        base["width"] = int(attachment.width) if attachment.width is not None else None
        base["height"] = int(attachment.height) if attachment.height is not None else None
        return {"type": "image", **base}
    if attachment.kind == "text_file":
        return {"type": "text_file", **base}
    return {"type": "file", **base}


def _load_binary_part(part: dict[str, Any]) -> tuple[str, str, bytes]:
    mime_type = str(part.get("mime_type") or "").strip()
    filename = str(part.get("filename") or "").strip() or "attachment"
    storage_key = str(part.get("storage_key") or "").strip()
    if not mime_type or not storage_key:
        raise ValueError("Attachment content part is missing mime_type or storage_key")
    if part.get("type") == "image":
        data = read_model_image(storage_key, partial(_read_binary_part, part))
    else:
        data = _read_binary_part(part, storage_key)
    return mime_type, filename, data


def read_model_image(storage_key: str, read: Callable[[str], bytes]) -> bytes:
    images = _request_images.get()
    future = images.downloads.get(storage_key) if images is not None else None
    return future.result() if future is not None else read(storage_key)


def _encode_image_part(part: dict[str, Any], *, data_url: bool) -> tuple[str, str]:
    storage_key = str(part.get("storage_key") or "").strip()
    mime_type = str(part.get("mime_type") or "").strip()
    images = _request_images.get()
    # Only memoize bytes pinned by prefetch for this request.
    cache = images.encoded if images is not None and storage_key in images.downloads else None
    cache_key = (storage_key, mime_type, data_url)
    if cache is not None and cache_key in cache:
        return mime_type, cache[cache_key]

    mime_type, _filename, data = _load_binary_part(part)
    encoded = chat_attachment_service.to_data_url(mime_type, data)
    if not data_url:
        encoded = encoded.split(",", 1)[1]
    if cache is not None:
        cache[cache_key] = encoded
    return mime_type, encoded


def _read_binary_part(part: dict[str, Any], storage_key: str) -> bytes:
    if part.get("source") == "asset":
        from ....services.storage_service import storage_service

        return storage_service.read_asset_file(storage_key)
    return chat_attachment_service.load_attachment_bytes(storage_key)


def _load_text_part(part: dict[str, Any]) -> str:
    _mime_type, _filename, data = _load_binary_part(part)
    return data.decode("utf-8", errors="replace")


def _format_text_file(filename: str, mime_type: str, text: str) -> str:
    safe_filename = escape(str(filename or "attachment"), quote=True)
    safe_mime_type = escape(str(mime_type or "text/plain"), quote=True)
    return f'<attached_file name="{safe_filename}" type="{safe_mime_type}">\n{text}\n</attached_file>'


def build_openai_chat_content(parts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for part in parts:
        part_type = part.get("type")
        if part_type == "content":
            text = part.get("text")
            if isinstance(text, str) and text:
                out.append({"type": "text", "text": text})
            continue
        if part_type == "text_file":
            out.append(
                {
                    "type": "text",
                    "text": _format_text_file(
                        str(part.get("filename") or ""),
                        str(part.get("mime_type") or ""),
                        _load_text_part(part),
                    ),
                }
            )
            continue
        if part_type == "image":
            _mime_type, url = _encode_image_part(part, data_url=True)
            out.append(
                {
                    "type": "image_url",
                    "image_url": {"url": url},
                }
            )
            continue
        if part_type == "file":
            mime_type, filename, data = _load_binary_part(part)
            out.append(
                {
                    "type": "file",
                    "file": {
                        "filename": filename,
                        "file_data": chat_attachment_service.to_data_url(mime_type, data),
                    },
                }
            )
    return out


def build_openai_responses_content(parts: list[dict[str, Any]], *, role: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for part in parts:
        part_type = part.get("type")
        if part_type == "content":
            text = part.get("text")
            if isinstance(text, str) and text:
                out.append({"type": "output_text" if role == "assistant" else "input_text", "text": text})
            continue
        if part_type == "text_file":
            out.append(
                {
                    "type": "output_text" if role == "assistant" else "input_text",
                    "text": _format_text_file(
                        str(part.get("filename") or ""),
                        str(part.get("mime_type") or ""),
                        _load_text_part(part),
                    ),
                }
            )
            continue
        if role == "assistant":
            continue
        if part_type == "image":
            _mime_type, url = _encode_image_part(part, data_url=True)
            out.append({"type": "input_image", "image_url": url})
            continue
        if part_type == "file":
            mime_type, filename, data = _load_binary_part(part)
            out.append(
                {
                    "type": "input_file",
                    "filename": filename,
                    "file_data": chat_attachment_service.to_data_url(mime_type, data),
                }
            )
    return out


def build_claude_content(parts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for part in parts:
        part_type = part.get("type")
        if part_type == "content":
            text = part.get("text")
            if isinstance(text, str) and text:
                out.append({"type": "text", "text": text})
            continue
        if part_type == "text_file":
            out.append(
                {
                    "type": "text",
                    "text": _format_text_file(
                        str(part.get("filename") or ""),
                        str(part.get("mime_type") or ""),
                        _load_text_part(part),
                    ),
                }
            )
            continue
        if part_type == "image":
            mime_type, encoded = _encode_image_part(part, data_url=False)
            out.append(
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": mime_type,
                        "data": encoded,
                    },
                }
            )
            continue
        if part_type == "file":
            mime_type, _filename, data = _load_binary_part(part)
            out.append(
                {
                    "type": "document",
                    "source": {
                        "type": "base64",
                        "media_type": mime_type,
                        "data": chat_attachment_service.to_data_url(mime_type, data).split(",", 1)[1],
                    },
                }
            )
    return out


def build_gemini_binary_parts(parts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for part in parts:
        part_type = part.get("type")
        if part_type == "content":
            text = part.get("text")
            if isinstance(text, str) and text:
                out.append({"type": "text", "text": text})
            continue
        if part_type == "text_file":
            out.append(
                {
                    "type": "text",
                    "text": _format_text_file(
                        str(part.get("filename") or ""),
                        str(part.get("mime_type") or ""),
                        _load_text_part(part),
                    ),
                }
            )
            continue
        if part_type in {"image", "file"}:
            mime_type, filename, data = _load_binary_part(part)
            out.append({"type": "binary", "mime_type": mime_type, "filename": filename, "data": data})
    return out
