"""Tests for GoFileResolver."""

from __future__ import annotations

import asyncio
import hashlib
import time
from unittest.mock import patch

import httpx
import pytest
import respx

from scavengarr.infrastructure.hoster_resolvers import gofile
from scavengarr.infrastructure.hoster_resolvers._errors import ResolutionUnavailable
from scavengarr.infrastructure.hoster_resolvers.gofile import (
    GoFileResolver,
    _extract_content_id,
    website_token,
)

_TOKEN_URL = "https://api.gofile.io/accounts"
_CONTENT_URL = "https://api.gofile.io/contents/abc123"
_DIRECT_URL = "https://store-eu-par-1.gofile.io/download/web/file1/movie.mkv"


@pytest.fixture(autouse=True)
def _reset_token_cache() -> None:
    """Reset module-level token cache before each test."""
    gofile._cached_token = None
    gofile._cached_token_ts = 0.0


def _content_payload() -> dict:
    return {
        "status": "ok",
        "data": {
            "type": "folder",
            "children": {
                "file1": {
                    "id": "file1",
                    "type": "file",
                    "name": "movie.mkv",
                    "size": 100,
                    "link": _DIRECT_URL,
                }
            },
        },
    }


class TestExtractContentId:
    def test_valid_url(self) -> None:
        assert _extract_content_id("https://gofile.io/d/abc123") == "abc123"

    def test_www_prefix(self) -> None:
        assert _extract_content_id("https://www.gofile.io/d/abc123") == "abc123"

    def test_http_scheme(self) -> None:
        assert _extract_content_id("http://gofile.io/d/abc123") == "abc123"

    def test_non_matching_domain(self) -> None:
        assert _extract_content_id("https://example.com/d/abc123") is None

    def test_lookalike_hostname_is_rejected(self) -> None:
        assert _extract_content_id("https://gofile.evil.com/d/abc123") is None

    def test_empty_url(self) -> None:
        assert _extract_content_id("") is None

    def test_invalid_url(self) -> None:
        assert _extract_content_id("not-a-url") is None

    def test_no_content_id(self) -> None:
        assert _extract_content_id("https://gofile.io/") is None

    def test_wrong_path_prefix(self) -> None:
        assert _extract_content_id("https://gofile.io/f/abc123") is None


class TestWebsiteToken:
    def test_matches_documented_formula(self) -> None:
        with (
            patch.object(gofile, "_USER_AGENT", "TestAgent/1.0"),
            patch.object(gofile, "_LANGUAGE", "de-DE"),
            patch.object(gofile, "_WT_SALT", "testsalt"),
        ):
            token = website_token("account123", now=14400 * 100 + 5)
        expected = hashlib.sha256(
            b"TestAgent/1.0::de-DE::account123::100::testsalt"
        ).hexdigest()
        assert token == expected

    def test_previous_window_offset(self) -> None:
        with patch.object(gofile, "_WT_SALT", "salt"):
            current = website_token("token", now=14400 * 100, window_offset=0)
            previous = website_token("token", now=14400 * 100, window_offset=-1)
        assert current != previous


class TestGoFileResolver:
    def test_name_and_domain(self) -> None:
        resolver = GoFileResolver(http_client=httpx.AsyncClient())
        assert resolver.name == "gofile"
        assert "gofile" in resolver.supported_domains
        assert resolver.address_bound is True

    @respx.mock
    @pytest.mark.asyncio()
    async def test_resolves_folder_to_direct_link_with_auth(self) -> None:
        url = "https://gofile.io/d/abc123"
        token_route = respx.post(_TOKEN_URL).respond(
            200, json={"status": "ok", "data": {"token": "testtoken123"}}
        )
        content_route = respx.get(url__startswith=_CONTENT_URL).respond(
            200, json=_content_payload()
        )

        async with httpx.AsyncClient() as client:
            result = await GoFileResolver(http_client=client).resolve(url)

        assert result is not None
        assert result.video_url == _DIRECT_URL
        assert result.address_bound is True
        assert result.headers["Authorization"] == "Bearer testtoken123"
        assert result.headers["Cookie"] == "accountToken=testtoken123"
        assert result.headers["Referer"] == "https://gofile.io/"

        request = content_route.calls[0].request
        assert request.headers["X-Website-Token"] == website_token("testtoken123")
        assert request.headers["X-BL"] == "en-US"
        assert request.headers["User-Agent"] == gofile._USER_AGENT
        assert request.url.params["pageSize"] == "1000"
        assert token_route.call_count == 1

    @respx.mock
    @pytest.mark.asyncio()
    async def test_resolves_file_payload_directly(self) -> None:
        url = "https://gofile.io/d/abc123"
        respx.post(_TOKEN_URL).respond(
            200, json={"status": "ok", "data": {"token": "t"}}
        )
        respx.get(url__startswith=_CONTENT_URL).respond(
            200,
            json={
                "status": "ok",
                "data": {
                    "type": "file",
                    "name": "movie.mp4",
                    "size": 50,
                    "link": "https://store.gofile.io/download/file2/movie.mp4",
                },
            },
        )

        async with httpx.AsyncClient() as client:
            result = await GoFileResolver(http_client=client).resolve(url)

        assert result is not None
        assert result.video_url.endswith("movie.mp4")

    @respx.mock
    @pytest.mark.asyncio()
    async def test_picks_largest_video_file(self) -> None:
        url = "https://gofile.io/d/abc123"
        respx.post(_TOKEN_URL).respond(
            200, json={"status": "ok", "data": {"token": "t"}}
        )
        respx.get(url__startswith=_CONTENT_URL).respond(
            200,
            json={
                "status": "ok",
                "data": {
                    "type": "folder",
                    "children": {
                        "a": {
                            "type": "file",
                            "name": "sample.mkv",
                            "size": 10,
                            "link": "https://cdn/sample.mkv",
                        },
                        "b": {
                            "type": "file",
                            "name": "movie.mkv",
                            "size": 500,
                            "link": "https://cdn/movie.mkv",
                        },
                        "c": {
                            "type": "file",
                            "name": "readme.txt",
                            "size": 9999,
                            "link": "https://cdn/readme.txt",
                        },
                    },
                },
            },
        )

        async with httpx.AsyncClient() as client:
            result = await GoFileResolver(http_client=client).resolve(url)

        assert result is not None
        assert result.video_url == "https://cdn/movie.mkv"

    @respx.mock
    @pytest.mark.asyncio()
    async def test_returns_none_for_not_found(self) -> None:
        url = "https://gofile.io/d/abc123"
        respx.post(_TOKEN_URL).respond(
            200, json={"status": "ok", "data": {"token": "testtoken123"}}
        )
        respx.get(url__startswith=_CONTENT_URL).respond(404)

        async with httpx.AsyncClient() as client:
            result = await GoFileResolver(http_client=client).resolve(url)
        assert result is None

    @respx.mock
    @pytest.mark.asyncio()
    async def test_returns_none_for_api_error(self) -> None:
        url = "https://gofile.io/d/abc123"
        respx.post(_TOKEN_URL).respond(
            200, json={"status": "ok", "data": {"token": "t"}}
        )
        respx.get(url__startswith=_CONTENT_URL).respond(
            200, json={"status": "error-notFound", "data": {}}
        )
        async with httpx.AsyncClient() as client:
            assert await GoFileResolver(http_client=client).resolve(url) is None

    @respx.mock
    @pytest.mark.asyncio()
    async def test_raises_when_token_fails(self) -> None:
        url = "https://gofile.io/d/abc123"
        respx.post(_TOKEN_URL).respond(500)
        async with httpx.AsyncClient() as client:
            with pytest.raises(ResolutionUnavailable):
                await GoFileResolver(http_client=client).resolve(url)

    @respx.mock
    @pytest.mark.asyncio()
    async def test_raises_on_network_error(self) -> None:
        url = "https://gofile.io/d/abc123"
        respx.post(_TOKEN_URL).respond(
            200, json={"status": "ok", "data": {"token": "t"}}
        )
        respx.get(url__startswith=_CONTENT_URL).mock(
            side_effect=httpx.ConnectError("failed")
        )
        async with httpx.AsyncClient() as client:
            with pytest.raises(ResolutionUnavailable):
                await GoFileResolver(http_client=client).resolve(url)

    @respx.mock
    @pytest.mark.asyncio()
    async def test_returns_none_for_invalid_url(self) -> None:
        async with httpx.AsyncClient() as client:
            assert (
                await GoFileResolver(http_client=client).resolve(
                    "https://example.com/d/abc123"
                )
                is None
            )

    @respx.mock
    @pytest.mark.asyncio()
    async def test_retries_not_premium_with_previous_window(self) -> None:
        url = "https://gofile.io/d/abc123"
        token_route = respx.post(_TOKEN_URL).respond(
            200, json={"status": "ok", "data": {"token": "t"}}
        )
        responses = [
            httpx.Response(
                401, json={"status": "error-notPremium", "data": {}}
            ),
            httpx.Response(200, json=_content_payload()),
        ]
        content_route = respx.get(url__startswith=_CONTENT_URL).mock(
            side_effect=responses
        )
        async with httpx.AsyncClient() as client:
            result = await GoFileResolver(http_client=client).resolve(url)
        assert result is not None
        assert token_route.call_count == 1
        assert content_route.call_count == 2
        previous = content_route.calls[1].request.headers["X-Website-Token"]
        assert previous == website_token("t", window_offset=-1)

    @respx.mock
    @pytest.mark.asyncio()
    async def test_raises_when_previous_window_also_refused(self) -> None:
        url = "https://gofile.io/d/abc123"
        respx.post(_TOKEN_URL).respond(
            200, json={"status": "ok", "data": {"token": "t"}}
        )
        content_route = respx.get(url__startswith=_CONTENT_URL).respond(
            401, json={"status": "error-notPremium", "data": {}}
        )
        async with httpx.AsyncClient() as client:
            with pytest.raises(ResolutionUnavailable):
                await GoFileResolver(http_client=client).resolve(url)
        assert content_route.call_count == 2

    @respx.mock
    @pytest.mark.asyncio()
    async def test_refreshes_expired_token(self) -> None:
        url = "https://gofile.io/d/abc123"
        token_route = respx.post(_TOKEN_URL).respond(
            200, json={"status": "ok", "data": {"token": "testtoken123"}}
        )
        respx.get(url__startswith=_CONTENT_URL).respond(
            200, json=_content_payload()
        )
        async with httpx.AsyncClient() as client:
            resolver = GoFileResolver(http_client=client)
            await resolver.resolve(url)
            expired_ts = time.monotonic() - gofile._TOKEN_TTL - 1
            with patch.object(gofile, "_cached_token_ts", expired_ts):
                await resolver.resolve(url)
        assert token_route.call_count == 2

    @respx.mock
    @pytest.mark.asyncio()
    async def test_renews_a_rejected_token_once(self) -> None:
        url = "https://gofile.io/d/abc123"
        gofile._cached_token = "stale"
        gofile._cached_token_ts = time.monotonic()
        token_route = respx.post(_TOKEN_URL).respond(
            200, json={"status": "ok", "data": {"token": "fresh"}}
        )

        def respond(request: httpx.Request) -> httpx.Response:
            if request.headers["Authorization"] == "Bearer fresh":
                return httpx.Response(200, json=_content_payload())
            return httpx.Response(
                401, json={"status": "error-wrongToken", "data": {}}
            )

        content_route = respx.get(url__startswith=_CONTENT_URL).mock(
            side_effect=respond
        )
        async with httpx.AsyncClient() as client:
            result = await GoFileResolver(http_client=client).resolve(url)
        assert result is not None
        assert token_route.call_count == 1
        assert content_route.call_count == 2
        assert gofile._cached_token == "fresh"

    @respx.mock
    @pytest.mark.asyncio()
    async def test_raises_when_the_new_token_is_rejected_too(self) -> None:
        url = "https://gofile.io/d/abc123"
        token_route = respx.post(_TOKEN_URL).respond(
            200, json={"status": "ok", "data": {"token": "t"}}
        )
        content_route = respx.get(url__startswith=_CONTENT_URL).respond(
            401, json={"status": "error-wrongToken", "data": {}}
        )
        async with httpx.AsyncClient() as client:
            with pytest.raises(ResolutionUnavailable):
                await GoFileResolver(http_client=client).resolve(url)
        assert token_route.call_count == 2
        assert content_route.call_count == 2

    @respx.mock
    @pytest.mark.asyncio()
    async def test_concurrent_resolves_share_one_guest_account(self) -> None:
        url = "https://gofile.io/d/abc123"

        async def _slow_token(request: httpx.Request) -> httpx.Response:
            await asyncio.sleep(0.01)
            return httpx.Response(200, json={"status": "ok", "data": {"token": "t"}})

        token_route = respx.post(_TOKEN_URL).mock(side_effect=_slow_token)
        respx.get(url__startswith=_CONTENT_URL).respond(
            200, json=_content_payload()
        )
        async with httpx.AsyncClient() as client:
            resolver = GoFileResolver(http_client=client)
            results = await asyncio.gather(
                *(resolver.resolve(url) for _ in range(5))
            )
        assert all(r is not None for r in results)
        assert token_route.call_count == 1

    @respx.mock
    @pytest.mark.asyncio()
    async def test_raises_on_token_api_error(self) -> None:
        url = "https://gofile.io/d/abc123"
        respx.post(_TOKEN_URL).respond(
            200, json={"status": "error", "data": {}}
        )
        async with httpx.AsyncClient() as client:
            with pytest.raises(ResolutionUnavailable):
                await GoFileResolver(http_client=client).resolve(url)

    @respx.mock
    @pytest.mark.asyncio()
    async def test_returns_none_when_no_file_entry(self) -> None:
        url = "https://gofile.io/d/abc123"
        respx.post(_TOKEN_URL).respond(
            200, json={"status": "ok", "data": {"token": "t"}}
        )
        respx.get(url__startswith=_CONTENT_URL).respond(
            200, json={"status": "ok", "data": {"type": "folder", "children": {}}}
        )
        async with httpx.AsyncClient() as client:
            assert await GoFileResolver(http_client=client).resolve(url) is None

    @respx.mock
    @pytest.mark.asyncio()
    async def test_raises_on_rate_limit(self) -> None:
        url = "https://gofile.io/d/abc123"
        respx.post(_TOKEN_URL).respond(
            200, json={"status": "ok", "data": {"token": "t"}}
        )
        respx.get(url__startswith=_CONTENT_URL).respond(
            429, json={"status": "error-rateLimit", "data": {}}
        )
        async with httpx.AsyncClient() as client:
            with pytest.raises(ResolutionUnavailable):
                await GoFileResolver(http_client=client).resolve(url)

    @respx.mock
    @pytest.mark.asyncio()
    async def test_returns_none_when_only_non_video_file(self) -> None:
        url = "https://gofile.io/d/abc123"
        respx.post(_TOKEN_URL).respond(
            200, json={"status": "ok", "data": {"token": "t"}}
        )
        respx.get(url__startswith=_CONTENT_URL).respond(
            200,
            json={
                "status": "ok",
                "data": {
                    "type": "folder",
                    "children": {
                        "a": {
                            "type": "file",
                            "name": "release.rar",
                            "size": 999,
                            "link": "https://cdn/release.rar",
                        }
                    },
                },
            },
        )
        async with httpx.AsyncClient() as client:
            assert await GoFileResolver(http_client=client).resolve(url) is None


class TestMalformedAndNonVideoPayloads:
    @respx.mock
    @pytest.mark.asyncio()
    async def test_direct_file_payload_must_be_video(self) -> None:
        url = "https://gofile.io/d/abc123"
        respx.post(_TOKEN_URL).respond(
            200, json={"status": "ok", "data": {"token": "t"}}
        )
        respx.get(url__startswith=_CONTENT_URL).respond(
            200,
            json={
                "status": "ok",
                "data": {
                    "type": "file",
                    "name": "release.rar",
                    "size": 50,
                    "link": "https://store.gofile.io/download/file2/release.rar",
                },
            },
        )
        async with httpx.AsyncClient() as client:
            result = await GoFileResolver(http_client=client).resolve(url)
        assert result is None

    @pytest.mark.parametrize("token_body", ["null", "[]"])
    @respx.mock
    @pytest.mark.asyncio()
    async def test_malformed_token_json_raises_unavailable(
        self, token_body: str
    ) -> None:
        url = "https://gofile.io/d/abc123"
        respx.post(_TOKEN_URL).respond(200, text=token_body)
        async with httpx.AsyncClient() as client:
            with pytest.raises(ResolutionUnavailable):
                await GoFileResolver(http_client=client).resolve(url)

    @respx.mock
    @pytest.mark.asyncio()
    async def test_token_payload_data_not_a_dict_raises_unavailable(self) -> None:
        url = "https://gofile.io/d/abc123"
        respx.post(_TOKEN_URL).respond(
            200, json={"status": "ok", "data": "not-a-dict"}
        )
        async with httpx.AsyncClient() as client:
            with pytest.raises(ResolutionUnavailable):
                await GoFileResolver(http_client=client).resolve(url)

    @pytest.mark.parametrize("content_body", ["null", "[]"])
    @respx.mock
    @pytest.mark.asyncio()
    async def test_malformed_content_json_raises_unavailable(
        self, content_body: str
    ) -> None:
        url = "https://gofile.io/d/abc123"
        respx.post(_TOKEN_URL).respond(
            200, json={"status": "ok", "data": {"token": "t"}}
        )
        respx.get(url__startswith=_CONTENT_URL).respond(200, text=content_body)
        async with httpx.AsyncClient() as client:
            with pytest.raises(ResolutionUnavailable):
                await GoFileResolver(http_client=client).resolve(url)

    @respx.mock
    @pytest.mark.asyncio()
    async def test_content_data_not_a_dict_raises_unavailable(self) -> None:
        url = "https://gofile.io/d/abc123"
        respx.post(_TOKEN_URL).respond(
            200, json={"status": "ok", "data": {"token": "t"}}
        )
        respx.get(url__startswith=_CONTENT_URL).respond(
            200, json={"status": "ok", "data": []}
        )
        async with httpx.AsyncClient() as client:
            with pytest.raises(ResolutionUnavailable):
                await GoFileResolver(http_client=client).resolve(url)
