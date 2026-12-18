from __future__ import annotations

import asyncio
import json
import os
from urllib.parse import unquote, urlsplit

import httpx

from ..models import WebSearchResult

SEARCH_URL = "https://api.context.dev/v1/web/search"
MAX_RESPONSE_BYTES = 2 * 1024 * 1024


class ContextError(RuntimeError):
    pass


class ContextConfigError(ContextError):
    pass


async def search_context(
    query: str,
    *,
    num_results: int,
    http_client: httpx.AsyncClient | None = None,
) -> list[WebSearchResult]:
    """Search Context.dev with query-relevant Highlights enabled.

    Args:
        query: Search query of 1–500 characters.
        num_results: Maximum results, between 1 and 100.
        http_client: Optional client to reuse for the request.

    Returns:
        Results with Highlights in the snippet, or a labelled search description.
        Page content is populated by the existing MCP content resolver.
    """
    if not isinstance(query, str) or not query.strip() or len(query) > 500:
        raise ContextError("Context search requires a query of 1–500 characters.")
    if type(num_results) is not int or not 1 <= num_results <= 100:
        raise ContextError("Context num_results must be an integer between 1 and 100.")
    api_key = os.environ.get("CONTEXT_DEV_API_KEY", "").strip()
    if (
        not api_key
        or api_key.casefold() in {"your_context_api_key", "...", "<token>"}
        or any(not 33 <= ord(char) <= 126 for char in api_key)
    ):
        raise ContextConfigError(
            "Set a valid CONTEXT_DEV_API_KEY environment variable."
        )

    async def run(client: httpx.AsyncClient) -> list[WebSearchResult]:
        async with client.stream(
            "POST",
            SEARCH_URL,
            headers={"Authorization": f"Bearer {api_key}"},
            json={
                "query": query,
                "numResults": num_results,
                "highlightsOptions": {"enabled": True},
            },
            follow_redirects=False,
            timeout=30,
        ) as response:
            response.raise_for_status()
            body = bytearray()
            async for chunk in response.aiter_bytes():
                if len(chunk) > MAX_RESPONSE_BYTES - len(body):
                    raise ContextError("Context response exceeded the size limit.")
                body.extend(chunk)
        try:
            data = json.loads(body)
        except ValueError:
            raise ContextError("Context response was not valid JSON.") from None
        if not isinstance(data, dict):
            raise ContextError("Context response was not a JSON object.")
        if (
            not isinstance(data.get("results"), list)
            or data.get("partial", False) is not False
        ):
            raise ContextError("Context returned invalid or partial results.")
        results = []
        for item in data["results"]:
            if not isinstance(item, dict) or not isinstance(item.get("title"), str):
                raise ContextError("Context returned an invalid result.")
            link = item.get("url")
            if not isinstance(link, str) or any(
                char.isspace() or ord(char) < 32 or ord(char) == 127 or char == "\\"
                for char in link
            ):
                raise ContextError("Context returned an invalid URL.")
            parsed = urlsplit(link)
            host = unquote(parsed.hostname or "")
            if (
                parsed.scheme not in {"http", "https"}
                or not host
                or parsed.username is not None
                or parsed.password is not None
                or (parsed.port is not None and not 1 <= parsed.port <= 65535)
                or any(
                    char.isspace()
                    or ord(char) < 32
                    or ord(char) == 127
                    or char in "/\\?#@"
                    for char in host
                )
            ):
                raise ContextError("Context returned an invalid URL.")
            description = item.get("description")
            if description is not None and not isinstance(description, str):
                raise ContextError("Context returned an invalid description.")
            passages = []
            highlights = item.get("highlights")
            if highlights is not None:
                if not isinstance(highlights, dict) or not isinstance(
                    highlights.get("code"), str
                ):
                    raise ContextError("Context returned invalid Highlights.")
                if highlights["code"] == "SUCCESS":
                    passages = highlights.get("highlights")
                    if not isinstance(passages, list) or any(
                        not isinstance(p, str) for p in passages
                    ):
                        raise ContextError("Context returned invalid Highlights.")
                    passages = [p for p in passages if p.strip()]
            snippet = (
                "Highlights:\n" + "\n".join(passages)
                if passages
                else "Description: " + (description or "")
            )
            results.append(
                WebSearchResult(
                    title=item["title"], link=link, snippet=snippet, page_content=""
                )
            )
        return results[:num_results]

    error: Exception
    safe_request = httpx.Request("POST", SEARCH_URL)
    try:
        async with asyncio.timeout(30):
            if http_client is not None:
                return await run(http_client)
            async with httpx.AsyncClient(timeout=30) as client:
                return await run(client)
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        error = httpx.HTTPStatusError(
            f"Context search failed (HTTP {status}).",
            request=safe_request,
            response=httpx.Response(status, request=safe_request),
        )
    except (TimeoutError, httpx.TimeoutException):
        error = httpx.ReadTimeout("Context search timed out.", request=safe_request)
    except httpx.HTTPError:
        error = httpx.RequestError(
            "Context search request failed.", request=safe_request
        )
    except ContextError as exc:
        error = ContextError(str(exc))
    except Exception:  # noqa: BLE001 - keep provider payloads out of exception traces.
        error = ContextError("Context search returned invalid data.")
    raise error
