# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause

"""Verify configured extra headers reach LLM providers."""

from argparse import Namespace
import json
import logging
import os

# Keep LiteLLM's import from fetching the remote model cost map.
os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")

import httpx
import litellm
import pytest
from litellm.llms.custom_httpx.http_handler import HTTPHandler
import litellm.llms.custom_httpx.llm_http_handler as litellm_http_handler
import litellm.llms.anthropic.chat.handler as anthropic_handler

from patchwise.patch_review.ai_agent import apply_ai_args
from patchwise.patch_review.ai_agent.agent import Agent

USER_ID_HEADER = "x-test-user-id"
USER_ID_VALUE = "patchwise-test-user"
CUSTOM_HEADER = "x-patchwise-test"
CUSTOM_HEADER_VALUE = "configured-header-value"


@pytest.fixture
def agent(monkeypatch):
    for name in (
        "model",
        "api_base",
        "api_key",
        "reasoning_effort",
        "extra_headers",
        "docs_dir",
    ):
        monkeypatch.setattr(Agent, name, getattr(Agent, name))
    apply_ai_args(
        Namespace(
            model="openai/Pro",
            provider="https://openai-compatible-provider.test/v1/",
            reasoning_effort=None,
            docs_dir="",
        ),
        {
            "ai": {
                "api_key": "offline-test-key",
                "extra_headers": {
                    USER_ID_HEADER: USER_ID_VALUE,
                    CUSTOM_HEADER: CUSTOM_HEADER_VALUE,
                },
            }
        },
    )

    instance = Agent.__new__(Agent)
    instance.logger = logging.getLogger(__name__)
    instance.time_waiting_for_ai_response = 0.0
    for name in (
        "tokens_used",
        "input_tokens",
        "cached_tokens",
        "reasoning_tokens",
        "output_tokens",
        "last_prompt_tokens",
        "peak_prompt_tokens",
    ):
        setattr(instance, name, 0)
    return instance


@pytest.fixture
def provider_requests(monkeypatch):
    """Capture the HTTP request LiteLLM sends to the provider."""
    requests = []

    def respond(request):
        requests.append(request)
        if request.url.path.endswith("/messages"):
            body = {
                "id": "msg_test",
                "type": "message",
                "role": "assistant",
                "model": "claude-3-5-sonnet-20240620",
                "content": [{"type": "text", "text": "ok"}],
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {"input_tokens": 1, "output_tokens": 1},
            }
        elif request.url.path.endswith("/responses"):
            body = {
                "id": "resp_test",
                "object": "response",
                "created_at": 0,
                "status": "completed",
                "model": "Pro",
                "output": [
                    {
                        "type": "message",
                        "id": "msg_test",
                        "status": "completed",
                        "role": "assistant",
                        "content": [
                            {
                                "type": "output_text",
                                "text": "ok",
                                "annotations": [],
                            }
                        ],
                    }
                ],
                "usage": {
                    "input_tokens": 1,
                    "output_tokens": 1,
                    "total_tokens": 2,
                },
            }
        else:
            body = {
                "id": "chatcmpl_test",
                "object": "chat.completion",
                "created": 0,
                "model": "Pro",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": "ok"},
                    }
                ],
                "usage": {
                    "prompt_tokens": 1,
                    "completion_tokens": 1,
                    "total_tokens": 2,
                },
            }
        return httpx.Response(200, request=request, json=body)

    client = httpx.Client(
        transport=httpx.MockTransport(respond),
        trust_env=False,
    )
    http_handler = HTTPHandler(client=client)
    monkeypatch.setattr(litellm, "client_session", client)
    monkeypatch.setattr(
        litellm_http_handler,
        "get_httpx_client",
        lambda params=None: http_handler,
    )
    monkeypatch.setattr(
        anthropic_handler,
        "get_httpx_client",
        lambda params=None: http_handler,
    )
    yield requests
    client.close()


@pytest.mark.parametrize(
    "model, expected_model, api_base, expected_host, expected_path",
    [
        (
            "openai/Pro",
            "Pro",
            "https://openai-compatible-provider.test/v1/",
            "openai-compatible-provider.test",
            "/v1/chat/completions",
        ),
        (
            "openai/responses/gpt-6-luna",
            "gpt-6-luna",
            "https://openai-compatible-provider.test/v1/",
            "openai-compatible-provider.test",
            "/v1/responses",
        ),
        (
            "anthropic/claude-3-5-sonnet-20240620",
            "claude-3-5-sonnet-20240620",
            "https://anthropic-provider.test",
            "anthropic-provider.test",
            "/v1/messages",
        ),
    ],
)
def test_completion_forwards_configured_headers_to_provider(
    agent,
    provider_requests,
    model,
    expected_model,
    api_base,
    expected_host,
    expected_path,
):
    response = Agent.completion_with_retry.__wrapped__(
        agent,
        model=model,
        messages=[{"role": "user", "content": "hello"}],
        api_base=api_base,
        timeout=5,
        max_retries=0,
        num_retries=0,
    )

    assert len(provider_requests) == 1
    request = provider_requests[0]
    assert request.url.host == expected_host
    assert request.url.path == expected_path
    assert request.headers.get(USER_ID_HEADER) == USER_ID_VALUE
    assert request.headers.get(CUSTOM_HEADER) == CUSTOM_HEADER_VALUE
    payload = json.loads(request.content)
    assert payload["model"] == expected_model
    assert USER_ID_HEADER not in payload
    assert CUSTOM_HEADER not in payload
    assert response.choices[0].message.content == "ok"
