"""SerpApi search provider.

Queries SerpApi's Google Light engine and maps its ``organic_results`` onto
:class:`~kindly_web_search_mcp_server.models.WebSearchResult`. It serves a query only
when no provider before it in
:data:`~kindly_web_search_mcp_server.search.PROVIDERS` is configured.
"""

from __future__ import annotations

import os
from typing import Any

import httpx

from ..models import WebSearchResult

SEARCH_ENDPOINT = "https://serpapi.com/search"


class SerpapiError(RuntimeError):
    """Report a SerpApi response this provider cannot turn into results."""


class SerpapiConfigError(SerpapiError):
    """Report that SerpApi was called without a usable ``SERPAPI_API_KEY``."""


def _get_serpapi_api_key() -> str:
    """Read the SerpApi API key from the environment.

    Returns:
        The key, with surrounding whitespace removed.

    Raises:
        SerpapiConfigError: If ``SERPAPI_API_KEY`` is unset, empty, or only
            whitespace.
    """
    api_key = os.environ.get("SERPAPI_API_KEY", "").strip()
    if not api_key:
        raise SerpapiConfigError(
            "SERPAPI_API_KEY is not set. Configure it as an environment variable in your IDE/run configuration."
        )
    return api_key


def _reports_no_results(data: dict[str, Any]) -> bool:
    """Tell whether SerpApi reported a search that matched nothing.

    Such a response is an HTTP 200 without an ``organic_results`` list.

    Args:
        data: The decoded response body.

    Returns:
        ``True`` when SerpApi states that the organic results are empty.
    """
    information = data.get("search_information")
    return (
        isinstance(information, dict)
        and information.get("organic_results_state") == "Fully empty"
    )


async def search_serpapi(
    query: str,
    *,
    num_results: int,
    http_client: httpx.AsyncClient | None = None,
) -> list[WebSearchResult]:
    """Query SerpApi and return parsed organic results.

    SerpApi endpoint:

    - ``GET https://serpapi.com/search``
    - Query string: ``engine=google_light``, ``q=<query>``, ``source=kindly``,
      ``api_key=<key>``

    SerpApi accepts the key only in the query string, so no message raised here
    quotes the URL or the response body.

    The engine has no result-count parameter. It returns one page of about ten
    results, which is capped at ``num_results`` here.

    Docs: https://serpapi.com/google-light-api

    Args:
        query: The search query. A blank query returns no results without a request.
        num_results: Maximum number of results to return. A value below 1 returns no
            results without a request.
        http_client: Client to send the request with. A short-lived client with a
            30-second timeout is created when omitted.

    Returns:
        At most ``num_results`` results, in the order Google ranked them, each with
        an empty ``page_content``.

    Raises:
        SerpapiConfigError: If ``SERPAPI_API_KEY`` is not usable.
        SerpapiError: If the response is not a JSON object, has no
            ``organic_results`` list without saying that nothing matched, or holds
            results none of which could be parsed.
        httpx.HTTPError: If the request fails or SerpApi answers with an error
            status. The router converts it so the request URL is not quoted.
        httpx.InvalidURL: If the query makes the URL longer than httpx accepts.
            It is not an :class:`httpx.HTTPError`, so the router passes it
            through; its message carries neither the URL nor the key.
    """
    if not query.strip():
        return []

    if num_results < 1:
        return []

    params = {
        "engine": "google_light",
        "q": query,
        "source": "kindly",
        "api_key": _get_serpapi_api_key(),
    }

    async def _do_request(client: httpx.AsyncClient) -> dict[str, Any]:
        """Send the search request and decode its JSON object.

        Args:
            client: The client to send the request with.

        Returns:
            The decoded response body.

        Raises:
            SerpapiError: If the body is not valid JSON or not a JSON object.
            httpx.HTTPError: If the request fails or SerpApi answers with an
                error status.
        """
        resp = await client.get(SEARCH_ENDPOINT, params=params)
        resp.raise_for_status()
        try:
            data = resp.json()
        except ValueError as exc:
            raise SerpapiError("SerpApi response was not valid JSON.") from exc
        if not isinstance(data, dict):
            raise SerpapiError("SerpApi response was not a JSON object.")
        return data

    if http_client is None:
        async with httpx.AsyncClient(timeout=30) as client:
            data = await _do_request(client)
    else:
        data = await _do_request(http_client)

    raw = data.get("organic_results")
    if raw is None and _reports_no_results(data):
        return []
    if not isinstance(raw, list):
        raise SerpapiError("SerpApi response missing `organic_results` list.")

    results: list[WebSearchResult] = []
    for item in raw:
        if not isinstance(item, dict):
            continue

        title = item.get("title")
        link = item.get("link")
        if not isinstance(title, str) or not isinstance(link, str):
            continue

        snippet = item.get("snippet")
        if not isinstance(snippet, str):
            snippet = ""

        # `page_content` is populated later by the MCP tool (best-effort).
        results.append(WebSearchResult(title=title, link=link, snippet=snippet, page_content=""))
        if len(results) >= num_results:
            break

    # An empty list here would read as "no matches" and hide a schema change.
    if raw and not results:
        raise SerpapiError(
            f"SerpApi returned {len(raw)} result(s) but none could be parsed; "
            "each needs a string `title` and `link`. The response schema may have changed."
        )

    return results
