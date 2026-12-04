from __future__ import annotations

import json
import traceback

import httpx
import pytest

from kindly_web_search_mcp_server.search.context import (
    ContextConfigError,
    ContextError,
    search_context,
)


def result():
    return {
        "title": "Python documentation",
        "url": "https://docs.python.org/3/",
        "description": "Search description",
        "highlights": {"code": "SUCCESS", "highlights": ["Relevant passage", " "]},
    }


async def request(payload, monkeypatch, *, count=3, status=200):
    monkeypatch.setenv("CONTEXT_DEV_API_KEY", "synthetic-context-key")

    def handler(req):
        assert req.method == "POST"
        assert str(req.url) == "https://api.context.dev/v1/web/search"
        assert req.headers["Authorization"] == "Bearer synthetic-context-key"
        assert json.loads(req.content) == {
            "query": "Python docs",
            "numResults": count,
            "highlightsOptions": {"enabled": True},
        }
        return httpx.Response(status, json=payload)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        return await search_context(
            "Python docs", num_results=count, http_client=client
        )


async def test_context_returns_highlights_and_native_result_shape(monkeypatch):
    rows = await request({"results": [result(), result()]}, monkeypatch, count=1)
    assert len(rows) == 1
    assert rows[0].link == "https://docs.python.org/3/"
    assert rows[0].snippet == "Highlights:\nRelevant passage"
    assert rows[0].page_content == ""


@pytest.mark.parametrize(
    "highlights", [None, {"code": "FAILED"}, {"code": "SUCCESS", "highlights": []}]
)
async def test_context_labels_unavailable_highlights_as_description(
    monkeypatch, highlights
):
    row = result()
    row["highlights"] = highlights
    rows = await request({"results": [row]}, monkeypatch)
    assert rows[0].snippet == "Description: Search description"


async def test_context_accepts_empty_results(monkeypatch):
    assert await request({"results": []}, monkeypatch) == []


@pytest.mark.parametrize(
    "payload",
    [
        None,
        [],
        {},
        {"results": None},
        {"results": [], "partial": True},
        {"results": [], "partial": None},
        {"results": [None]},
    ],
)
async def test_context_rejects_malformed_and_partial_responses(monkeypatch, payload):
    with pytest.raises(ContextError):
        await request(payload, monkeypatch)


@pytest.mark.parametrize(
    "highlights",
    [[], {}, {"code": 1}, {"code": "SUCCESS"}, {"code": "SUCCESS", "highlights": [1]}],
)
async def test_context_rejects_malformed_highlights(monkeypatch, highlights):
    row = result()
    row["highlights"] = highlights
    with pytest.raises(ContextError):
        await request({"results": [row]}, monkeypatch)


@pytest.mark.parametrize(
    "url",
    [
        "ftp://example.com",
        "https://user:pass@example.com",
        "https://example.com:0",
        "https://exa%20mple.com",
        "https://example.com/\\x",
        "https://example.com/\x7f",
        " https://example.com",
    ],
)
async def test_context_rejects_invalid_citation_urls(monkeypatch, url):
    row = result()
    row["url"] = url
    with pytest.raises(ContextError):
        await request({"results": [row]}, monkeypatch)


@pytest.mark.parametrize(
    "query,count",
    [("", 3), (" ", 3), ("a" * 501, 3), ("query", 0), ("query", 101), ("query", True)],
)
async def test_context_invalid_input_sends_no_request(monkeypatch, query, count):
    monkeypatch.setenv("CONTEXT_DEV_API_KEY", "synthetic-context-key")
    with pytest.raises(ContextError):
        await search_context(query, num_results=count)


@pytest.mark.parametrize(
    "key", ["", " ", "bad\nkey", "bad\x7fkey", "your_context_api_key", "..."]
)
async def test_context_invalid_key_sends_no_request(monkeypatch, key):
    monkeypatch.setenv("CONTEXT_DEV_API_KEY", key)
    with pytest.raises(ContextConfigError):
        await search_context("query", num_results=3)


async def test_context_transport_trace_does_not_echo_credentials(monkeypatch):
    secret = 'synthetic-"\\-context-token'
    monkeypatch.setenv("CONTEXT_DEV_API_KEY", secret)

    def handler(req):
        raise httpx.ReadTimeout(secret, request=req)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(httpx.ReadTimeout) as error:
            await search_context("query", num_results=3, http_client=client)
    trace = "".join(traceback.format_exception(error.value))
    assert secret not in trace
    assert repr(secret)[1:-1] not in trace
    assert error.value.__context__ is None


async def test_context_response_is_bounded(monkeypatch):
    with pytest.raises(ContextError, match="size limit"):
        await request({"results": [], "padding": "x" * (2 * 1024 * 1024)}, monkeypatch)
