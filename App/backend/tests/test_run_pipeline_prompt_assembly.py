from __future__ import annotations

import asyncio
from threading import get_ident
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from App.backend.services import prompt_cache_service
from App.backend.services.prompt_cache_service import annotate_conversation_render_indices
from App.backend.services.run_pipeline import prompt_assembly


@pytest.mark.parametrize("provider", ["gemini", "vertex"])
def test_resume_assembles_on_worker_and_reuses_existing_image_prompt_cache(monkeypatch, provider) -> None:
    run = SimpleNamespace(id=uuid4(), user_id=uuid4(), project_id=uuid4(), language="English")
    thread = SimpleNamespace(id=uuid4())
    user_message = {"role": "user", "content_parts": [{"type": "content", "text": "Read the image"}]}
    tool_result = {
        "role": "tool_results",
        "tool_results": [{
            "tool_call_id": "call-1",
            "tool_name": "read_image",
            "content": "Image metadata",
            "image_parts": [{"type": "image", "storage_key": "originals/a.png", "mime_type": "image/png"}],
        }],
    }
    captured = {
        "systemPrompt": "system",
        "segments": [{"block_order": 1, "open": True, "messages": [user_message]}],
        "cachePoints": [{"checkpoint_id": "image-prefix", "block_order": 2, "after_block_order": 1}],
    }
    worker = MagicMock()
    worker.__enter__.return_value = worker
    worker.query.return_value.filter.return_value.scalar.return_value = captured
    worker.query.return_value.filter.return_value.order_by.return_value.limit.return_value.scalar.return_value = "assistant"
    main_db = object()
    bundle = object()
    worker_thread = []
    caller_thread = get_ident()

    def db_factory():
        assert not worker_thread
        assert get_ident() != caller_thread
        worker_thread.append(get_ident())
        return worker

    def build_thread_messages(db, **kwargs):
        assert db is worker and get_ident() == worker_thread[0]
        assert kwargs == {
            "thread_id": thread.id, "language": run.language, "include_run_ids": [run.id],
            "archived_until_seq_in_thread": 7,
        }
        return [tool_result]

    monkeypatch.setattr(prompt_assembly.memory_state, "latest_archived_seq", lambda *_args, **_kwargs: 7)
    monkeypatch.setattr(prompt_assembly.McpMessageAssembler, "build_thread_messages", build_thread_messages)
    load_bundle = AsyncMock()
    monkeypatch.setattr(prompt_assembly, "_load_bundle_inputs", load_bundle)
    monkeypatch.setattr(prompt_assembly, "_build_scenario_bundle", lambda **_kwargs: bundle)
    target = prompt_assembly.ScenarioTarget(task_type="agent", task_subtype="agentMode")
    monkeypatch.setattr(prompt_assembly.ScenarioManager, "resolve_target", lambda *_args, **_kwargs: target)

    system_prompt, messages, result_bundle, boundaries = asyncio.run(prompt_assembly.assemble_resume(
        main_db, db_factory=db_factory, run=run, thread=thread, input_payload={},
    ))

    worker.__exit__.assert_called_once_with(None, None, None)
    assert system_prompt == "system"
    assert messages == [user_message, tool_result]
    assert result_bundle.task_type == target.task_type
    load_bundle.assert_not_awaited()
    assert captured["segments"][0]["messages"] == [user_message]
    original_prefix = prompt_assembly.flatten_prompt_snapshot({
        **captured,
        "segments": [{**captured["segments"][0], "messages": [user_message, tool_result]}],
    })[2][0]
    assert boundaries == [original_prefix]

    cached_row = SimpleNamespace(
        id=uuid4(), prefix_digest=original_prefix["prefix_digest_raw"], external_handle="cachedContents/existing",
    )
    monkeypatch.setattr(prompt_cache_service, "list_active_prompt_cache_rows", lambda *_args, **_kwargs: [cached_row])
    cache_plan = prompt_cache_service.build_prepared_cache_plan(
        db=main_db, thread_id=thread.id, provider=provider, model="gemini-2.5-flash",
        cache_settings={"enabled": True, "explicit": True}, cache_boundaries=boundaries,
        provider_messages_with_internal_keys=[{"role": "system"}, *annotate_conversation_render_indices(messages)],
    )
    assert cache_plan.selected_cache_handle == cached_row.external_handle

    assert asyncio.run(result_bundle.load_for_archive()) is bundle
    load_bundle.assert_awaited_once_with(main_db, run=run, thread=thread, input_text="", input_payload={}, target=target)


@pytest.mark.parametrize("captured_snapshot", [None, {}])
def test_resume_preserves_create_fallback(monkeypatch, captured_snapshot) -> None:
    run = SimpleNamespace(id=uuid4(), user_id=uuid4(), project_id=uuid4(), language="English")
    thread = SimpleNamespace(id=uuid4())
    worker = MagicMock()
    worker.__enter__.return_value = worker
    worker.query.return_value.filter.return_value.scalar.return_value = captured_snapshot
    worker.query.return_value.filter.return_value.order_by.return_value.limit.return_value.scalar.return_value = "user"
    main_db = object()
    fallback = AsyncMock(return_value=("system", [], object(), []))
    monkeypatch.setattr(prompt_assembly, "assemble_create", fallback)

    result = asyncio.run(prompt_assembly.assemble_resume(
        main_db, db_factory=lambda: worker, run=run, thread=thread, input_payload={"value": "original"},
    ))

    assert result is fallback.return_value
    assert fallback.await_args.args == (main_db,)
    assert fallback.await_args.kwargs["create_ctx"].input_payload == {"value": "original"}
    worker.__exit__.assert_called_once_with(None, None, None)
