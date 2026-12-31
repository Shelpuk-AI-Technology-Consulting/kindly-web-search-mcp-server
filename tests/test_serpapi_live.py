"""Live check that SerpApi answers the request ``search_serpapi`` sends.

Skipped by default. Each case spends one search:

    KINDLY_RUN_LIVE_TESTS=1 SERPAPI_API_KEY=... pytest tests/test_serpapi_live.py

Gated on ``KINDLY_RUN_LIVE_TESTS`` and marked ``live``, per section 6.3 of
``.system_design/TEST_SUITE.md``. The assertions are structural, because a real
results page changes between runs.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from kindly_web_search_mcp_server.search.serpapi import search_serpapi

pytestmark = pytest.mark.live


@pytest.fixture(autouse=True)
def live_key() -> None:
    """Skip when live tests are off, and fail when they are on without a key."""
    enabled = os.environ.get("KINDLY_RUN_LIVE_TESTS", "").strip().lower()
    if enabled not in ("1", "true", "yes"):
        pytest.skip("Live tests disabled; set KINDLY_RUN_LIVE_TESTS=1 to enable")

    assert os.environ.get("SERPAPI_API_KEY", "").strip(), (
        "KINDLY_RUN_LIVE_TESTS is set but SERPAPI_API_KEY is missing"
    )


async def test_returns_usable_results() -> None:
    """Parse a real results page, capped at the caller's bound"""
    results = await search_serpapi("model context protocol", num_results=3)

    assert len(results) == 3
    for result in results:
        assert result.title
        assert result.link.startswith("http")
        assert result.page_content == ""
    assert any(result.snippet for result in results)


async def test_a_query_that_matches_nothing_returns_no_results() -> None:
    """Read SerpApi's own "no results" answer as an empty list, not a failure"""
    results = await search_serpapi("site:zxqvkjw88213plomfrit.com qqzzxv", num_results=3)

    assert results == []
