"""Unit tests for the SerpApi search provider.

The request shape and the parsing live here. Transport-level failures live in
``test_search_provider_error_paths.py``, and ``test_provider_credential_disclosure.py``
holds that the key, which travels in the query string, never reaches the client.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from kindly_web_search_mcp_server.models import WebSearchResult
from kindly_web_search_mcp_server.search.serpapi import (
    SerpapiConfigError,
    SerpapiError,
    search_serpapi,
)

#: Captured before any case rebinds :class:`httpx.AsyncClient`, so the recording
#: double always subclasses the real client rather than an earlier double.
REAL_ASYNC_CLIENT = httpx.AsyncClient

API_KEY = "serpapi_test"


@pytest.fixture
def configured(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give SerpApi a dummy credential for the duration of one test.

    Args:
        monkeypatch: pytest's environment patcher, which restores the previous
            value when the test ends.
    """
    monkeypatch.setenv("SERPAPI_API_KEY", API_KEY)


async def run_search(
    payload: dict[str, Any],
    *,
    num_results: int = 3,
    query: str = "q",
    seen: list[httpx.Request] | None = None,
) -> list[WebSearchResult]:
    """Run ``search_serpapi`` against a mocked response.

    Args:
        payload: JSON body the mocked API returns.
        num_results: Value forwarded to ``search_serpapi``.
        query: Query forwarded to ``search_serpapi``.
        seen: When given, receives each outgoing request.

    Returns:
        The parsed results.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        return httpx.Response(200, json=payload)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        return await search_serpapi(query, num_results=num_results, http_client=client)


def results_payload(count: int) -> dict[str, Any]:
    """Build a response carrying ``count`` well-formed results.

    Args:
        count: How many results the payload holds.

    Returns:
        A SerpApi-shaped response body whose results are titled ``Result 0`` onward.
    """
    return {
        "organic_results": [
            {"title": f"Result {i}", "link": f"https://example.org/{i}", "snippet": "s"}
            for i in range(count)
        ]
    }


async def test_parses_documented_results(configured: None) -> None:
    """Parse a Google Light response into the server's result model"""
    results = await run_search(
        {
            "search_metadata": {"status": "Success"},
            "search_parameters": {"engine": "google_light", "q": "httpx async client python"},
            "search_information": {"organic_results_state": "Results for exact spelling"},
            "organic_results": [
                {
                    "position": 1,
                    "title": "Async Support - HTTPX",
                    "link": "https://www.python-httpx.org/async/",
                    "displayed_link": "www.python-httpx.org › async",
                    "snippet": "next-generation HTTP client for Python.",
                    "sitelinks": {
                        "inline": [
                            {
                                "title": "AsyncIO",
                                "link": "https://www.python-httpx.org/async/#asyncio",
                            }
                        ]
                    },
                }
            ],
        },
        num_results=1,
    )

    assert len(results) == 1
    assert results[0].title == "Async Support - HTTPX"
    assert results[0].link == "https://www.python-httpx.org/async/"
    assert results[0].snippet == "next-generation HTTP client for Python."
    # `page_content` is filled in later by the MCP tool, never by the provider.
    assert results[0].page_content == ""


@pytest.mark.parametrize("num_results", [1, 4, 500])
async def test_sends_one_documented_request(configured: None, num_results: int) -> None:
    """Send one GET with exactly these parameters, whatever count was asked for

    Args:
        configured: Fixture providing the dummy credential.
        num_results: The caller's bound, which must not change the request.
    """
    seen: list[httpx.Request] = []
    await run_search({"organic_results": []}, num_results=num_results, query="httpx", seen=seen)

    assert len(seen) == 1
    assert seen[0].method == "GET"
    assert str(seen[0].url.copy_with(query=None)) == "https://serpapi.com/search"
    assert seen[0].url.params.multi_items() == [
        ("engine", "google_light"),
        ("q", "httpx"),
        ("source", "kindly"),
        ("api_key", API_KEY),
    ]


@pytest.mark.parametrize(
    "query",
    ["c++ & rust", "a/b", "what?", "c# lang", "100%", "héllo 東京", "x&api_key=other&engine=bing"],
    ids=["plus-and-ampersand", "slash", "question-mark", "hash", "percent", "non-ascii", "injection"],
)
async def test_the_query_reaches_the_api_unchanged(configured: None, query: str) -> None:
    """Encode reserved characters so a query cannot add or replace a parameter

    Args:
        configured: Fixture providing the dummy credential.
        query: The query as the caller wrote it.
    """
    seen: list[httpx.Request] = []
    await run_search({"organic_results": []}, query=query, seen=seen)

    assert seen[0].url.params.multi_items() == [
        ("engine", "google_light"),
        ("q", query),
        ("source", "kindly"),
        ("api_key", API_KEY),
    ]


async def test_returns_the_first_num_results_in_order(configured: None) -> None:
    """Stop at the caller's bound, keeping the API's ranking"""
    results = await run_search(results_payload(3), num_results=2)

    assert [result.title for result in results] == ["Result 0", "Result 1"]


async def test_keeps_a_result_that_has_no_snippet(configured: None) -> None:
    """Keep a usable link even with no snippet, since page_content is fetched later"""
    results = await run_search({"organic_results": [{"title": "Result", "link": "https://example.org"}]})

    assert [(result.title, result.snippet) for result in results] == [("Result", "")]


@pytest.mark.parametrize("snippet", [None, 123], ids=["null", "number"])
async def test_treats_a_non_string_snippet_as_absent(
    configured: None, snippet: object
) -> None:
    """Store an empty snippet when the API returns something other than text

    Args:
        configured: Fixture providing the dummy credential.
        snippet: The malformed value the API returns.
    """
    results = await run_search(
        {"organic_results": [{"title": "Result", "link": "https://example.org", "snippet": snippet}]}
    )

    assert results[0].snippet == ""


async def test_skips_an_entry_whose_title_is_not_a_string(configured: None) -> None:
    """Drop a result with a usable link but no usable title"""
    results = await run_search(
        {
            "organic_results": [
                {"title": 7, "link": "https://odd-title.example/", "snippet": "s"},
                {"title": "Good", "link": "https://good.example/", "snippet": "ok"},
            ]
        }
    )

    assert [result.title for result in results] == ["Good"]


async def test_raises_when_no_returned_result_is_usable(configured: None) -> None:
    """Fail loudly instead of returning nothing when the schema does not match"""
    with pytest.raises(SerpapiError, match=r"returned 3 result\(s\) but none could be parsed"):
        await run_search(
            {
                "organic_results": [
                    {"headline": "no title or link"},
                    "not an object",
                    {"title": "Result", "link": 123},
                ]
            }
        )


async def test_returns_empty_when_the_api_found_nothing(configured: None) -> None:
    """Return no results, without error, when the query genuinely matched nothing

    The body is a live one, trimmed: SerpApi answers 200 with an ``error`` sentence
    and leaves ``organic_results`` out.
    """
    body = {
        "search_metadata": {"status": "Success"},
        "search_information": {"organic_results_state": "Fully empty"},
        "error": "Google Light hasn't returned any results for this query.",
    }

    assert await run_search(body) == []


async def test_returns_empty_for_an_empty_results_list(configured: None) -> None:
    """Accept an empty list as an answer too"""
    assert await run_search({"organic_results": []}) == []


async def test_an_error_body_raises_without_being_quoted(configured: None) -> None:
    """Fail on a search that errored, and keep its text out of the message

    The body stands in for one that echoes the request, key included.
    """
    body = {
        "search_metadata": {"status": "Error"},
        "search_information": "unavailable",
        "error": f"failed: api_key={API_KEY}",
    }

    with pytest.raises(SerpapiError, match="missing `organic_results` list") as raised:
        await run_search(body)

    assert API_KEY not in str(raised.value)


@pytest.mark.parametrize(
    "body", [{"query": "q"}, {"organic_results": None}, {"organic_results": {}}],
    ids=["missing", "null", "object"],
)
async def test_raises_when_there_is_no_results_list(
    configured: None, body: dict[str, Any]
) -> None:
    """Treat a missing or reshaped list as a schema change, not zero hits

    Args:
        configured: Fixture providing the dummy credential.
        body: The response body, which does not say that nothing matched.
    """
    with pytest.raises(SerpapiError, match="missing `organic_results` list"):
        await run_search(body)


@pytest.mark.parametrize("query", ["", "   "], ids=["empty", "whitespace"])
async def test_a_blank_query_returns_no_results_without_a_request(
    configured: None, query: str
) -> None:
    """Answer a blank query locally instead of spending a request on it

    Args:
        configured: Fixture providing the dummy credential.
        query: The blank query.
    """
    seen: list[httpx.Request] = []

    assert await run_search(results_payload(1), query=query, seen=seen) == []
    assert seen == []


@pytest.mark.parametrize("num_results", [0, -1])
async def test_a_non_positive_num_results_returns_no_results_without_a_request(
    configured: None, num_results: int
) -> None:
    """Answer a request for no results locally instead of sending it

    Args:
        configured: Fixture providing the dummy credential.
        num_results: The non-positive bound.
    """
    seen: list[httpx.Request] = []

    assert await run_search(results_payload(1), num_results=num_results, seen=seen) == []
    assert seen == []


@pytest.mark.parametrize("key", [None, "", "   "], ids=["unset", "empty", "whitespace"])
async def test_an_unusable_key_raises_config_error_without_a_request(
    monkeypatch: pytest.MonkeyPatch, key: str | None
) -> None:
    """Report an unusable SERPAPI_API_KEY as configuration, before any request

    Args:
        monkeypatch: pytest's environment patcher.
        key: The value of the variable, or ``None`` to leave it unset.
    """
    if key is None:
        monkeypatch.delenv("SERPAPI_API_KEY", raising=False)
    else:
        monkeypatch.setenv("SERPAPI_API_KEY", key)
    seen: list[httpx.Request] = []

    with pytest.raises(SerpapiConfigError):
        await run_search(results_payload(1), seen=seen)

    assert seen == []


async def test_surrounding_whitespace_is_removed_from_the_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Send a key pasted with a trailing newline without the newline

    Args:
        monkeypatch: pytest's environment patcher.
    """
    monkeypatch.setenv("SERPAPI_API_KEY", f" {API_KEY}\n")
    seen: list[httpx.Request] = []
    await run_search({"organic_results": []}, seen=seen)

    assert seen[0].url.params["api_key"] == API_KEY


async def test_the_default_client_arms_a_30_second_timeout(
    configured: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bound the request when the caller supplies no client

    Read from the outgoing request's ``timeout`` extension, which is what httpx
    applies, rather than from the constructor's arguments.

    Args:
        configured: Fixture providing the dummy credential.
        monkeypatch: pytest's patcher, which restores :class:`httpx.AsyncClient`.
    """
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"organic_results": []})

    class _RecordingClient(REAL_ASYNC_CLIENT):  # type: ignore[valid-type,misc]
        """An ``AsyncClient`` whose transport is always the recording double."""

        def __init__(self, *args: object, **kwargs: object) -> None:
            """Force the recording transport while keeping every other argument.

            Args:
                *args: Positional arguments forwarded to :class:`httpx.AsyncClient`.
                **kwargs: Keyword arguments forwarded likewise, with ``transport``
                    replaced.
            """
            kwargs["transport"] = httpx.MockTransport(handler)
            super().__init__(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(httpx, "AsyncClient", _RecordingClient)

    await search_serpapi("q", num_results=1)

    assert seen[0].extensions["timeout"] == {"connect": 30, "read": 30, "write": 30, "pool": 30}
