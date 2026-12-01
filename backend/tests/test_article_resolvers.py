from __future__ import annotations

import asyncio
import json

import httpx

from app.services import article_summarizer
from app.services.article_summarizer import (
    extract_espn_article_id,
    fetch_article_full_text,
    fetch_espn_article_text,
    is_google_news_url,
    resolve_google_news_url,
)


def test_is_google_news_url():
    assert is_google_news_url("https://news.google.com/articles/CBMiW0FVX3lxTE1?hl=en-US") is True
    assert is_google_news_url("https://news.google.com/rss/articles/CBMiW0FVX3lxTE1?oc=5") is True
    assert is_google_news_url("https://news.google.com/topics/CAAqJggKIiBDQkFTRWdvSUwy") is False
    assert is_google_news_url("https://www.google.com/articles/123") is False
    assert is_google_news_url("not-a-url") is False


def test_extract_espn_article_id():
    assert (
        extract_espn_article_id("https://www.espn.com/nba/story/_/id/43219876/lakers-win-overtime")
        == "43219876"
    )
    assert extract_espn_article_id("https://espn.com/soccer/story/_/id/987654") == "987654"
    assert extract_espn_article_id("https://www.espn.com/nba/scoreboard") is None
    assert extract_espn_article_id("https://fakeespn.com/nba/story/_/id/12345") is None
    assert extract_espn_article_id("https://example.com/id/12345") is None


def test_resolve_google_news_url_success(monkeypatch):
    calls: list[tuple[str, str, dict | None]] = []

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def get(self, url: str, **kwargs):
            calls.append(("GET", url, None))
            req = httpx.Request("GET", url)
            html = '<div data-n-a-sg="SG_TOKEN_123" data-n-a-ts="1735689600"></div>'
            return httpx.Response(200, text=html, request=req)

        async def post(self, url: str, **kwargs):
            calls.append(("POST", url, kwargs.get("data")))
            req = httpx.Request("POST", url)
            inner = json.dumps(["garturlres", "https://www.reuters.com/world/sample-story/", 1])
            body = ")]}'\n\n" + json.dumps([["wrb.fr", "Fbv4je", inner, None, None, None, "generic"]])
            return httpx.Response(200, text=body, request=req)

    monkeypatch.setattr(article_summarizer.httpx, "AsyncClient", FakeAsyncClient)

    resolved = asyncio.run(
        resolve_google_news_url("https://news.google.com/rss/articles/CBMiTestArticleId?oc=5")
    )
    assert resolved == "https://www.reuters.com/world/sample-story/"
    assert calls[0] == ("GET", "https://news.google.com/articles/CBMiTestArticleId", None)
    assert calls[1][0] == "POST"
    assert calls[1][1] == "https://news.google.com/_/DotsSplashUi/data/batchexecute"
    assert "f.req" in (calls[1][2] or {})


def test_resolve_google_news_url_fallback_on_error(monkeypatch):
    class FailingAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def get(self, url: str, **kwargs):
            raise httpx.ConnectError("network down", request=httpx.Request("GET", url))

    monkeypatch.setattr(article_summarizer.httpx, "AsyncClient", FailingAsyncClient)

    resolved = asyncio.run(
        resolve_google_news_url("https://news.google.com/articles/CBMiTestArticleId")
    )
    assert resolved is None


def test_fetch_espn_article_text_success_and_error(monkeypatch):
    class FakeEspnClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def get(self, url: str, **kwargs):
            req = httpx.Request("GET", url)
            if url.endswith("/999999"):
                return httpx.Response(500, text="server error", request=req)
            payload = {
                "headlines": [
                    {
                        "headline": "Lakers rally in fourth quarter",
                        "description": "Los Angeles overcomes a 12-point deficit.",
                        "story": "<p>First paragraph of the game recap.</p><script>bad()</script><p>Second paragraph with key stats.</p>",
                    }
                ]
            }
            return httpx.Response(200, json=payload, request=req)

    monkeypatch.setattr(article_summarizer.httpx, "AsyncClient", FakeEspnClient)

    text = asyncio.run(fetch_espn_article_text("43219876"))
    assert "Lakers rally in fourth quarter" in text
    assert "Los Angeles overcomes a 12-point deficit." in text
    assert "First paragraph of the game recap." in text
    assert "Second paragraph with key stats." in text
    assert "bad()" not in text

    err_text = asyncio.run(fetch_espn_article_text("999999"))
    assert err_text == ""


def test_fetch_article_full_text_google_news_then_html(monkeypatch):
    requested_urls: list[str] = []

    class FakeFlowClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def get(self, url: str, **kwargs):
            requested_urls.append(url)
            req = httpx.Request("GET", url)
            if url == "https://news.google.com/articles/CBMiDecoded123":
                return httpx.Response(
                    200,
                    text='<div data-n-a-sg="SG_OK" data-n-a-ts="1735689600"></div>',
                    request=req,
                )
            if url == "https://example.org/decoded-article":
                html = (
                    "<html><body><article>"
                    "<p>This is a decoded target article paragraph with enough length to be extracted.</p>"
                    "</article></body></html>"
                )
                return httpx.Response(
                    200,
                    text=html,
                    headers={"content-type": "text/html; charset=utf-8"},
                    request=req,
                )
            return httpx.Response(404, request=req)

        async def post(self, url: str, **kwargs):
            requested_urls.append(url)
            req = httpx.Request("POST", url)
            inner = json.dumps(["garturlres", "https://example.org/decoded-article", 1])
            body = ")]}'\n\n" + json.dumps([["wrb.fr", "Fbv4je", inner, None, None, None, "generic"]])
            return httpx.Response(200, text=body, request=req)

    monkeypatch.setattr(article_summarizer.httpx, "AsyncClient", FakeFlowClient)

    result = asyncio.run(
        fetch_article_full_text("https://news.google.com/rss/articles/CBMiDecoded123?oc=5")
    )
    assert "This is a decoded target article paragraph" in result
    assert requested_urls == [
        "https://news.google.com/articles/CBMiDecoded123",
        "https://news.google.com/_/DotsSplashUi/data/batchexecute",
        "https://example.org/decoded-article",
    ]


def test_fetch_article_full_text_google_news_decode_failed_skips_shell(monkeypatch):
    requested_urls: list[str] = []

    class FakeFailDecodeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def get(self, url: str, **kwargs):
            requested_urls.append(url)
            req = httpx.Request("GET", url)
            return httpx.Response(200, text="<html>no tokens</html>", request=req)

    monkeypatch.setattr(article_summarizer.httpx, "AsyncClient", FakeFailDecodeClient)

    result = asyncio.run(
        fetch_article_full_text("https://news.google.com/articles/CBMiNoTokens?hl=en-US")
    )
    assert result == ""
    assert requested_urls == ["https://news.google.com/articles/CBMiNoTokens"]


def test_fetch_article_full_text_espn_prefers_api(monkeypatch):
    requested_urls: list[str] = []

    class FakeEspnFlowClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def get(self, url: str, **kwargs):
            requested_urls.append(url)
            req = httpx.Request("GET", url)
            if url == "https://now.core.api.espn.com/v1/sports/news/43219876":
                return httpx.Response(
                    200,
                    json={
                        "headlines": [
                            {
                                "headline": "ESPN API Headline",
                                "description": "ESPN API Description",
                                "story": "<p>ESPN API story paragraph content.</p>",
                            }
                        ]
                    },
                    request=req,
                )
            raise AssertionError(f"Unexpected HTML fallback request: {url}")

    monkeypatch.setattr(article_summarizer.httpx, "AsyncClient", FakeEspnFlowClient)

    result = asyncio.run(
        fetch_article_full_text("https://www.espn.com/nba/story/_/id/43219876/sample-game")
    )
    assert "ESPN API Headline" in result
    assert "ESPN API story paragraph content." in result
    assert requested_urls == ["https://now.core.api.espn.com/v1/sports/news/43219876"]
