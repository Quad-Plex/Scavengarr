"""Tests for VoeResolver — VOE hoster video URL extraction."""

from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import respx

from scavengarr.infrastructure.hoster_resolvers import voe as voe_module
from scavengarr.infrastructure.hoster_resolvers.voe import (
    _MIRRORS_CACHE_KEY,
    _MIRRORS_CACHE_TTL_S,
    _SEED_MIRRORS,
    ResolutionUnavailable,
    VoePoolConfig,
    VoeResolver,
    _b64decode,
    _canonical_domain,
    _char_shift,
    _deobfuscate_mkgma,
    _discovery_candidates,
    _extract_tokens,
    _is_valid_video_url,
    _looks_like_player,
    _merge_hosts,
    _merge_pool,
    _mirror_urls,
    _parse_video_json,
    _replace_tokens,
    _rot13,
)


# ---------------------------------------------------------------------------
# Helper utilities tests
# ---------------------------------------------------------------------------
class TestRot13:
    def test_lowercase(self) -> None:
        assert _rot13("abc") == "nop"

    def test_uppercase(self) -> None:
        assert _rot13("ABC") == "NOP"

    def test_roundtrip(self) -> None:
        assert _rot13(_rot13("Hello World!")) == "Hello World!"

    def test_non_alpha(self) -> None:
        assert _rot13("123!@#") == "123!@#"


class TestReplaceTokens:
    def test_replaces_tokens(self) -> None:
        result = _replace_tokens("hello@$world^^test", ["@$", "^^"])
        assert result == "hello_world_test"

    def test_no_match(self) -> None:
        assert _replace_tokens("hello", ["@$"]) == "hello"


class TestCharShift:
    def test_shift_3(self) -> None:
        assert _char_shift("def", 3) == "abc"


class TestB64Decode:
    def test_standard(self) -> None:
        assert _b64decode("aGVsbG8=") == "hello"

    def test_without_padding(self) -> None:
        assert _b64decode("aGVsbG8") == "hello"


class TestIsValidVideoUrl:
    def test_valid_mp4(self) -> None:
        assert _is_valid_video_url("https://cdn.example.com/video.mp4") is True

    def test_valid_hls(self) -> None:
        assert _is_valid_video_url("https://cdn.example.com/master.m3u8") is True

    def test_bait_url(self) -> None:
        assert _is_valid_video_url("https://adserv.example.com/track.mp4") is False

    def test_not_http(self) -> None:
        assert _is_valid_video_url("ftp://example.com/video.mp4") is False


class TestExtractTokens:
    def test_extracts_from_html(self) -> None:
        html = """var x = ['@$','^^','~@','%?','*~','!!','#&'], y = 5;"""
        tokens = _extract_tokens(html)
        assert tokens == ["@$", "^^", "~@", "%?", "*~", "!!", "#&"]

    def test_extracts_double_quoted(self) -> None:
        html = """var x = ["@$","^^","~@","%?","*~","!!","#&"], y = 5;"""
        tokens = _extract_tokens(html)
        assert tokens == ["@$", "^^", "~@", "%?", "*~", "!!", "#&"]

    def test_returns_none_when_missing(self) -> None:
        assert _extract_tokens("<html></html>") is None


class TestParseVideoJson:
    def test_hls_file(self) -> None:
        data = {"file": "https://cdn.example.com/hls/master.m3u8", "source": None}
        assert _parse_video_json(data) == "https://cdn.example.com/hls/master.m3u8"

    def test_hls_source(self) -> None:
        data = {"source": "https://cdn.example.com/hls/master.m3u8"}
        assert _parse_video_json(data) == "https://cdn.example.com/hls/master.m3u8"

    def test_mp4_fallback(self) -> None:
        data = {
            "file": None,
            "fallbacks": [{"file": "https://cdn.example.com/video.mp4"}],
        }
        assert _parse_video_json(data) == "https://cdn.example.com/video.mp4"

    def test_empty_data(self) -> None:
        assert _parse_video_json({}) is None

    def test_non_http_ignored(self) -> None:
        data = {"file": "not-a-url"}
        assert _parse_video_json(data) is None


class TestMirrorFallbackHelpers:
    def test_mirror_urls_for_primary(self) -> None:
        urls = _mirror_urls("https://voe.sx/e/abc123")
        assert "https://goofy-banana.com/e/abc123" in urls
        assert all("voe.sx" not in url for url in urls)

    def test_mirror_urls_keep_query(self) -> None:
        urls = _mirror_urls("https://voe.sx/e/abc123?default_audio_language=de")
        assert urls[0].endswith("/e/abc123?default_audio_language=de")

    def test_mirror_urls_for_known_mirror_fall_back(self) -> None:
        urls = _mirror_urls("https://goofy-banana.com/e/abc123")
        assert "https://juliaeachsomeone.com/e/abc123" in urls
        assert all("goofy-banana.com" not in url for url in urls)
        assert _mirror_urls("https://example.com/e/abc123") == []

    def test_looks_like_player(self) -> None:
        assert _looks_like_player('<script>MKGMa = "x"</script>')
        assert _looks_like_player(
            "<script>var c = {'hls': 'https://cdn.example/x.m3u8'}</script>"
        )
        assert not _looks_like_player("<script>var c = {'hls': 'x'}</script>")
        assert not _looks_like_player("<html>Checking your browser</html>")

    def test_canonical_domain(self) -> None:
        html = (
            "var base = 'https://juliaeachsomeone.com'; "
            "var base_domain = 'juliaeachsomeone.com';"
        )
        assert _canonical_domain(html) == "juliaeachsomeone.com"
        assert _canonical_domain("var domain = document.domain;") is None
        assert _canonical_domain("var base_domain = '169.254.169.254';") is None
        assert _canonical_domain("var base_domain = '127.0.0.1';") is None

    def test_discovery_candidates_filter_ads(self) -> None:
        hosts = _discovery_candidates()
        assert "goofy-banana.com" in hosts
        assert not any("unblock" in host for host in hosts)
        assert "voe.sx" not in hosts
        assert all(host.endswith(".com") for host in hosts)

    def test_merge_hosts(self) -> None:
        assert _merge_hosts(["a.com", "a.com", "voe.sx"], ["b.com"]) == [
            "a.com",
            "b.com",
        ]

    def test_merge_pool_reserves_seeds(self) -> None:
        learned = [f"m{i}.com" for i in range(20)]
        pool = _merge_pool([*learned, *_SEED_MIRRORS], max_mirrors=6)

        assert len(pool) == 6
        assert all(seed in pool for seed in _SEED_MIRRORS)
        assert pool[0] == "m0.com"
        assert (
            _merge_hosts(["127.0.0.1", "a@evil.com", "evil.com:8080", "evil.com/x"])
            == []
        )


class _FakeCache:
    """The cache methods the resolver uses; a dict in memory."""

    def __init__(self) -> None:
        self.data: dict[str, object] = {}
        self.ttls: dict[str, int | None] = {}

    async def get(self, key: str) -> object | None:
        return self.data.get(key)

    async def set(self, key: str, value: object, *, ttl: int | None = None) -> None:
        self.data[key] = value
        self.ttls[key] = ttl


# ---------------------------------------------------------------------------
# MKGMa deobfuscation tests
# ---------------------------------------------------------------------------
class TestDeobfuscateMkgma:
    def test_returns_none_on_invalid_input(self) -> None:
        assert _deobfuscate_mkgma("invalid", ["@$"]) is None

    def test_returns_none_on_empty_tokens(self) -> None:
        assert _deobfuscate_mkgma("test", []) is None


# ---------------------------------------------------------------------------
# VoeResolver integration tests
# ---------------------------------------------------------------------------
class TestVoeResolver:
    def test_name(self) -> None:
        client = MagicMock(spec=httpx.AsyncClient)
        resolver = VoeResolver(http_client=client)
        assert resolver.name == "voe"

    @pytest.mark.asyncio
    async def test_returns_none_on_http_error(self) -> None:
        mock_resp = MagicMock()
        mock_resp.status_code = 404

        client = AsyncMock(spec=httpx.AsyncClient)
        client.get = AsyncMock(return_value=mock_resp)

        resolver = VoeResolver(http_client=client)
        result = await resolver.resolve("https://voe.sx/e/abc123")
        assert result is None

    @pytest.mark.asyncio
    async def test_network_error_is_not_a_verdict(self) -> None:
        """Every mirror unreachable: no dead cache, the registry retries."""
        client = AsyncMock(spec=httpx.AsyncClient)
        client.get = AsyncMock(side_effect=httpx.ConnectError("failed"))

        resolver = VoeResolver(http_client=client, discovery=False)
        with pytest.raises(ResolutionUnavailable):
            await resolver.resolve("https://voe.sx/e/abc123")
        assert client.get.call_count == 4

    @pytest.mark.asyncio
    async def test_direct_mp4_regex(self) -> None:
        html = """
        <html><script>
        var config = {'mp4': 'https://cdn.voe.sx/video/abc123.mp4', 'other': 'x'};
        </script></html>
        """
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = html

        head_resp = MagicMock()
        head_resp.status_code = 200

        client = AsyncMock(spec=httpx.AsyncClient)
        client.get = AsyncMock(return_value=mock_resp)
        client.head = AsyncMock(return_value=head_resp)

        resolver = VoeResolver(http_client=client)
        result = await resolver.resolve("https://voe.sx/e/abc123")

        assert result is not None
        assert result.video_url == "https://cdn.voe.sx/video/abc123.mp4"
        assert result.is_hls is False

    @pytest.mark.asyncio
    async def test_direct_hls_regex(self) -> None:
        html = """
        <html><script>
        var config = {'hls': 'https://cdn.voe.sx/engine/hls/master.m3u8'};
        </script></html>
        """
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = html

        head_resp = MagicMock()
        head_resp.status_code = 200

        client = AsyncMock(spec=httpx.AsyncClient)
        client.get = AsyncMock(return_value=mock_resp)
        client.head = AsyncMock(return_value=head_resp)

        resolver = VoeResolver(http_client=client)
        result = await resolver.resolve("https://voe.sx/e/abc123")

        assert result is not None
        assert result.is_hls is True

    @pytest.mark.asyncio
    async def test_engine_hls_url(self) -> None:
        html = """
        <html><script>
        var player = "https://delivery.voe.sx/engine/hls/abc123/master.m3u8";
        </script></html>
        """
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = html

        head_resp = MagicMock()
        head_resp.status_code = 200

        client = AsyncMock(spec=httpx.AsyncClient)
        client.get = AsyncMock(return_value=mock_resp)
        client.head = AsyncMock(return_value=head_resp)

        resolver = VoeResolver(http_client=client)
        result = await resolver.resolve("https://voe.sx/e/abc123")

        assert result is not None
        assert "engine/hls" in result.video_url
        assert result.is_hls is True

    @pytest.mark.asyncio
    async def test_b64_hls(self) -> None:
        import base64

        url = "https://cdn.voe.sx/engine/hls/master.m3u8"
        b64 = base64.b64encode(url.encode()).decode()
        html = f"""
        <html><script>
        var config = {{'hls': '{b64}'}};
        </script></html>
        """
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = html

        head_resp = MagicMock()
        head_resp.status_code = 200

        client = AsyncMock(spec=httpx.AsyncClient)
        client.get = AsyncMock(return_value=mock_resp)
        client.head = AsyncMock(return_value=head_resp)

        resolver = VoeResolver(http_client=client)
        result = await resolver.resolve("https://voe.sx/e/abc123")

        assert result is not None
        assert result.video_url == url
        assert result.is_hls is True

    @pytest.mark.asyncio
    async def test_b64_wc0_variable(self) -> None:
        import base64

        url = "https://cdn.voe.sx/video/abc123.mp4"
        b64 = base64.b64encode(url.encode()).decode()
        html = f"""
        <html><script>
        var wc0 = '{b64}';
        </script></html>
        """
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = html

        head_resp = MagicMock()
        head_resp.status_code = 200

        client = AsyncMock(spec=httpx.AsyncClient)
        client.get = AsyncMock(return_value=mock_resp)
        client.head = AsyncMock(return_value=head_resp)

        resolver = VoeResolver(http_client=client)
        result = await resolver.resolve("https://voe.sx/e/abc123")

        assert result is not None
        assert result.video_url == url

    @pytest.mark.asyncio
    async def test_b64_reversed_json(self) -> None:
        import base64
        import json

        video_data = json.dumps({"file": "https://cdn.voe.sx/engine/hls/master.m3u8"})
        # Reverse then base64 encode (the decoder reverses strings starting with "}")
        reversed_data = video_data[::-1]
        b64 = base64.b64encode(reversed_data.encode()).decode()
        # Wrap in a variable that looks like base64 starting with "ey"
        # Actually for this test we use wc0
        html = f"""
        <html><script>
        var wc0 = '{b64}';
        </script></html>
        """
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = html

        head_resp = MagicMock()
        head_resp.status_code = 200

        client = AsyncMock(spec=httpx.AsyncClient)
        client.get = AsyncMock(return_value=mock_resp)
        client.head = AsyncMock(return_value=head_resp)

        resolver = VoeResolver(http_client=client)
        result = await resolver.resolve("https://voe.sx/e/abc123")

        assert result is not None
        assert result.is_hls is True

    @pytest.mark.asyncio
    async def test_returns_none_when_all_methods_fail(self) -> None:
        html = "<html><body><h1>No video here</h1></body></html>"
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = html

        client = AsyncMock(spec=httpx.AsyncClient)
        client.get = AsyncMock(return_value=mock_resp)

        resolver = VoeResolver(http_client=client)
        result = await resolver.resolve("https://voe.sx/e/abc123")
        assert result is None

    @pytest.mark.asyncio
    async def test_filters_bait_urls(self) -> None:
        html = """
        <html><script>
        var config = {'mp4': 'https://adserv.tracker.com/banner.mp4'};
        </script></html>
        """
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = html

        client = AsyncMock(spec=httpx.AsyncClient)
        client.get = AsyncMock(return_value=mock_resp)

        resolver = VoeResolver(http_client=client)
        result = await resolver.resolve("https://voe.sx/e/abc123")
        assert result is None

    @pytest.mark.asyncio
    async def test_js_redirect_followed(self) -> None:
        """VOE's JS redirect page should be detected and followed."""
        redirect_html = (
            "<!DOCTYPE html><html><head>"
            "<title>Redirecting...</title></head><body><script>"
            "window.location.href = 'https://lauradaydo.com/e/abc123';"
            "</script></body></html>"
        )
        embed_html = """
        <html><script>
        var config = {'mp4': 'https://cdn.example.com/video.mp4'};
        </script></html>
        """

        redirect_resp = MagicMock()
        redirect_resp.status_code = 200
        redirect_resp.text = redirect_html
        redirect_resp.url = "https://voe.sx/e/abc123"

        embed_resp = MagicMock()
        embed_resp.status_code = 200
        embed_resp.text = embed_html
        embed_resp.url = "https://lauradaydo.com/e/abc123"

        head_resp = MagicMock()
        head_resp.status_code = 200

        client = AsyncMock(spec=httpx.AsyncClient)
        client.get = AsyncMock(side_effect=[redirect_resp, embed_resp])
        client.head = AsyncMock(return_value=head_resp)

        resolver = VoeResolver(http_client=client)
        result = await resolver.resolve("https://voe.sx/e/abc123")

        assert result is not None
        assert result.video_url == "https://cdn.example.com/video.mp4"
        assert client.get.call_count == 2

    @pytest.mark.asyncio
    async def test_js_redirect_target_fails(self) -> None:
        """If the redirect target returns an error, resolve returns None."""
        redirect_html = (
            "<html><head><title>Redirecting...</title></head><body>"
            "<script>window.location.href = "
            "'https://lauradaydo.com/e/abc123';</script></body></html>"
        )

        redirect_resp = MagicMock()
        redirect_resp.status_code = 200
        redirect_resp.text = redirect_html
        redirect_resp.url = "https://voe.sx/e/abc123"

        target_resp = MagicMock()
        target_resp.status_code = 503
        target_resp.url = "https://lauradaydo.com/e/abc123"

        dead_mirror = MagicMock()
        dead_mirror.status_code = 404
        dead_mirror.url = "https://goofy-banana.com/e/abc123"

        client = AsyncMock(spec=httpx.AsyncClient)
        client.get = AsyncMock(
            side_effect=[
                redirect_resp,
                target_resp,
                dead_mirror,
                dead_mirror,
                dead_mirror,
            ]
        )

        resolver = VoeResolver(http_client=client, discovery=False)
        with pytest.raises(ResolutionUnavailable):
            await resolver.resolve("https://voe.sx/e/abc123")
        # The failed redirect target is followed by the mirror candidates.
        assert client.get.call_count == 5

    @pytest.mark.asyncio
    async def test_primary_403_falls_back_to_mirror(self) -> None:
        """A DDoS-Guard refusal on voe.sx is retried on the first mirror."""
        primary = MagicMock()
        primary.status_code = 403
        primary.url = "https://voe.sx/e/abc123"

        mirror = MagicMock()
        mirror.status_code = 200
        mirror.text = """
        <html><script>
        var config = {'mp4': 'https://cdn.example.com/video.mp4'};
        </script></html>
        """
        mirror.url = "https://goofy-banana.com/e/abc123"

        head_resp = MagicMock()
        head_resp.status_code = 200

        client = AsyncMock(spec=httpx.AsyncClient)
        client.get = AsyncMock(side_effect=[primary, mirror])
        client.head = AsyncMock(return_value=head_resp)

        resolver = VoeResolver(http_client=client)
        result = await resolver.resolve("https://voe.sx/e/abc123")

        assert result is not None
        assert result.video_url == "https://cdn.example.com/video.mp4"
        assert "goofy-banana.com" in client.get.call_args_list[1].args[0]

    @pytest.mark.asyncio
    async def test_primary_403_with_mirror_404_is_not_dead(self) -> None:
        """A 404 from one mirror while the primary is blocked is no verdict."""
        primary = MagicMock()
        primary.status_code = 403
        primary.url = "https://voe.sx/e/abc123"

        dead_mirror = MagicMock()
        dead_mirror.status_code = 404
        dead_mirror.url = "https://goofy-banana.com/e/abc123"

        client = AsyncMock(spec=httpx.AsyncClient)
        client.get = AsyncMock(
            side_effect=[primary, dead_mirror, dead_mirror, dead_mirror]
        )

        resolver = VoeResolver(http_client=client, discovery=False)
        with pytest.raises(ResolutionUnavailable):
            await resolver.resolve("https://voe.sx/e/abc123")
        assert client.get.call_count == 4

    @pytest.mark.asyncio
    async def test_all_reachable_mirrors_dead_is_a_verdict(self) -> None:
        """A mirror source and every other mirror reachable and 404: dead."""
        dead_mirror = MagicMock()
        dead_mirror.status_code = 404
        dead_mirror.url = "https://goofy-banana.com/e/abc123"

        client = AsyncMock(spec=httpx.AsyncClient)
        client.get = AsyncMock(return_value=dead_mirror)

        resolver = VoeResolver(http_client=client, discovery=False)
        result = await resolver.resolve("https://goofy-banana.com/e/abc123")

        assert result is None
        # source + the two other seeds; the source is not repeated
        assert client.get.call_count == 3

    @pytest.mark.asyncio
    async def test_mirror_source_403_is_not_dead(self) -> None:
        blocked = MagicMock()
        blocked.status_code = 403
        blocked.url = "https://goofy-banana.com/e/abc123"

        client = AsyncMock(spec=httpx.AsyncClient)
        client.get = AsyncMock(return_value=blocked)

        resolver = VoeResolver(http_client=client, discovery=False)
        with pytest.raises(ResolutionUnavailable):
            await resolver.resolve("https://goofy-banana.com/e/abc123")
        assert client.get.call_count == 3

    @pytest.mark.asyncio
    async def test_mirror_source_falls_back(self) -> None:
        blocked = MagicMock()
        blocked.status_code = 403
        blocked.url = "https://goofy-banana.com/e/abc123"

        mirror = MagicMock()
        mirror.status_code = 200
        mirror.text = (
            "<html><script>var c = {'mp4': "
            "'https://cdn.example.com/video.mp4'};</script></html>"
        )
        mirror.url = "https://juliaeachsomeone.com/e/abc123"

        head = MagicMock()
        head.status_code = 200

        client = AsyncMock(spec=httpx.AsyncClient)
        client.get = AsyncMock(side_effect=[blocked, mirror])
        client.head = AsyncMock(return_value=head)

        resolver = VoeResolver(http_client=client, discovery=False)
        result = await resolver.resolve("https://goofy-banana.com/e/abc123")

        assert result is not None
        assert "juliaeachsomeone.com" in client.get.call_args_list[1].args[0]

    @pytest.mark.asyncio
    async def test_primary_200_challenge_falls_back(self) -> None:
        challenge = MagicMock()
        challenge.status_code = 200
        challenge.text = "<html><title>Just a moment...</title></html>"
        challenge.url = "https://voe.sx/e/abc123"

        mirror = MagicMock()
        mirror.status_code = 200
        mirror.text = (
            "<html><script>var c = {'mp4': "
            "'https://cdn.example.com/video.mp4'};</script></html>"
        )
        mirror.url = "https://goofy-banana.com/e/abc123"

        head = MagicMock()
        head.status_code = 200

        client = AsyncMock(spec=httpx.AsyncClient)
        client.get = AsyncMock(side_effect=[challenge, mirror])
        client.head = AsyncMock(return_value=head)

        resolver = VoeResolver(http_client=client, discovery=False)
        result = await resolver.resolve("https://voe.sx/e/abc123")

        assert result is not None
        assert client.get.call_count == 2

    @pytest.mark.asyncio
    async def test_canonical_cannot_poison_pool(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(voe_module, "_discovery_candidates", lambda: [])

        primary = MagicMock()
        primary.status_code = 403
        primary.url = "https://voe.sx/e/abc123"

        mirror = MagicMock()
        mirror.status_code = 200
        mirror.text = (
            "<html><script>var base_domain = 'attacker.example';"
            "var c = {'mp4': 'https://cdn.example.com/video.mp4'};</script></html>"
        )
        mirror.url = "https://goofy-banana.com/e/abc123"

        head = MagicMock()
        head.status_code = 200

        cache = _FakeCache()
        client = AsyncMock(spec=httpx.AsyncClient)
        client.get = AsyncMock(side_effect=[primary, mirror])
        client.head = AsyncMock(return_value=head)

        resolver = VoeResolver(http_client=client, cache=cache)
        result = await resolver.resolve("https://voe.sx/e/abc123")

        assert result is not None
        assert "attacker.example" not in resolver._mirrors
        assert "attacker.example" not in cache.data.get("voe:mirrors:v1", [])

    @pytest.mark.asyncio
    async def test_concurrent_load_uses_learned_pool(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            voe_module,
            "_discovery_candidates",
            lambda: ["bethshouldercan.com"],
        )

        class _SlowCache(_FakeCache):
            async def get(self, key: str) -> object | None:
                await asyncio.sleep(0)
                return await super().get(key)

        cache = _SlowCache()
        cache.data["voe:mirrors:v1"] = [
            "bethshouldercan.com",
            "goofy-banana.com",
        ]
        client = MagicMock(spec=httpx.AsyncClient)
        resolver = VoeResolver(http_client=client, cache=cache)

        await asyncio.gather(resolver._ensure_mirrors(), resolver._ensure_mirrors())

        assert resolver._mirrors[0] == "bethshouldercan.com"

    @pytest.mark.asyncio
    async def test_discovery_cleanup_cancels_task(self) -> None:
        started = asyncio.Event()

        async def slow(url: str) -> None:
            started.set()
            await asyncio.sleep(60)

        client = MagicMock(spec=httpx.AsyncClient)
        resolver = VoeResolver(http_client=client, cache=_FakeCache())
        resolver._discover = slow  # type: ignore[method-assign]
        resolver._start_discovery("https://voe.sx/e/abc123")
        task = resolver._discovery_task
        assert task is not None

        await started.wait()
        await resolver.cleanup()

        assert task.cancelled()
        assert resolver._discovery_task is None

    @pytest.mark.asyncio
    async def test_request_timeout_is_bounded(self) -> None:
        """A hanging request is cut at the candidate timeout, retries included."""

        async def slow(*args, **kwargs):
            await asyncio.sleep(10)

        client = AsyncMock(spec=httpx.AsyncClient)
        client.get = AsyncMock(side_effect=slow)
        resolver = VoeResolver(
            http_client=client,
            discovery=False,
            config=VoePoolConfig(primary_timeout_seconds=0.05),
        )

        outcome = await resolver._try_embed(
            "https://voe.sx/e/abc123",
            resolver._headers(),
            time.monotonic() + 1.0,
            is_primary=True,
        )

        assert outcome.kind == "blocked"

    @pytest.mark.asyncio
    async def test_uncontacted_mirror_stays_available(self) -> None:
        """Hanging seeds use up the deadline; the healthy one is used later."""
        blocked = MagicMock()
        blocked.status_code = 403

        player = MagicMock()
        player.status_code = 200
        player.text = (
            "<html><script>var c = {'mp4': "
            "'https://cdn.example.com/video.mp4'};</script></html>"
        )
        player.url = "https://jeremyparticipantanything.com/e/abc123"

        async def get(url: str, **kwargs: object) -> MagicMock:
            if "voe.sx" in url:
                return blocked
            if "jeremyparticipantanything.com" in url:
                return player
            await asyncio.sleep(10)
            raise AssertionError("the request must be cut at its timeout")

        head = MagicMock()
        head.status_code = 200

        client = AsyncMock(spec=httpx.AsyncClient)
        client.get = AsyncMock(side_effect=get)
        client.head = AsyncMock(return_value=head)
        # Two hanging seeds leave at most 0.2 s, below the 0.3 s threshold.
        resolver = VoeResolver(
            http_client=client,
            discovery=False,
            config=VoePoolConfig(
                mirror_timeout_seconds=0.6,
                embed_deadline_seconds=1.4,
                failures_before_cooldown=2,
                failure_cooldown_seconds=60.0,
            ),
        )

        for _ in range(2):
            with pytest.raises(ResolutionUnavailable):
                await resolver.resolve("https://voe.sx/e/abc123")

        assert "jeremyparticipantanything.com" not in resolver._failures
        assert "jeremyparticipantanything.com" not in resolver._cooldown
        assert set(resolver._cooldown) == {
            "goofy-banana.com",
            "juliaeachsomeone.com",
        }

        result = await resolver.resolve("https://voe.sx/e/abc123")

        assert result is not None
        assert result.video_url == "https://cdn.example.com/video.mp4"
        assert result.headers == {"Referer": player.url}

    @pytest.mark.asyncio
    async def test_uncontacted_redirect_target_is_not_a_failure(self) -> None:
        redirect = MagicMock()
        redirect.status_code = 200
        redirect.text = (
            "<html><title>Redirecting...</title><script>"
            "window.location.href = 'https://target.example/e/abc123';"
            "</script></html>"
        )
        redirect.url = "https://goofy-banana.com/e/abc123"

        def slow_redirect(*args: object, **kwargs: object) -> MagicMock:
            # Blocks on purpose: the request must use up the deadline without
            # its own asyncio timeout firing.
            time.sleep(0.75)
            return redirect

        client = AsyncMock(spec=httpx.AsyncClient)
        client.get = AsyncMock(side_effect=slow_redirect)
        resolver = VoeResolver(
            http_client=client,
            discovery=False,
            config=VoePoolConfig(embed_deadline_seconds=1.0),
        )

        with pytest.raises(ResolutionUnavailable):
            await resolver.resolve("https://goofy-banana.com/e/abc123")

        client.get.assert_awaited_once()
        assert "target.example" not in resolver._failures
        assert resolver._failures == {}

    @pytest.mark.asyncio
    async def test_discover_and_fail_without_budget_records_no_failure(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            voe_module,
            "_discovery_candidates",
            lambda: ["one.example", "two.example", "three.example"],
        )
        client = AsyncMock(spec=httpx.AsyncClient)
        resolver = VoeResolver(http_client=client)
        await resolver._ensure_mirrors()

        with pytest.raises(ResolutionUnavailable):
            await resolver._discover_and_fail(
                "https://voe.sx/e/abc123", resolver._headers(), time.monotonic()
            )

        discovery_started = resolver._discovery_task is not None
        await resolver.cleanup()

        client.get.assert_not_awaited()
        assert resolver._failures == {}
        assert resolver._cooldown == {}
        assert discovery_started

    @pytest.mark.asyncio
    async def test_background_discovery_without_budget_records_no_failure(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            voe_module, "_discovery_candidates", lambda: ["one.example"]
        )
        client = AsyncMock(spec=httpx.AsyncClient)
        resolver = VoeResolver(
            http_client=client,
            config=VoePoolConfig(discovery_deadline_seconds=0.0),
        )
        await resolver._ensure_mirrors()

        await resolver._discover("https://voe.sx/e/abc123")

        client.get.assert_not_awaited()
        assert resolver._failures == {}

    @pytest.mark.asyncio
    async def test_timeout_cut_by_the_deadline_is_a_failure(self) -> None:
        """A request that was sent counts, even with a shortened timeout."""

        async def hang(*args: object, **kwargs: object) -> None:
            await asyncio.sleep(10)

        client = AsyncMock(spec=httpx.AsyncClient)
        client.get = AsyncMock(side_effect=hang)
        resolver = VoeResolver(
            http_client=client,
            discovery=False,
            config=VoePoolConfig(
                mirror_timeout_seconds=5.0, embed_deadline_seconds=0.8
            ),
        )

        with pytest.raises(ResolutionUnavailable):
            await resolver.resolve("https://goofy-banana.com/e/abc123")

        client.get.assert_awaited_once()
        assert resolver._failures["goofy-banana.com"] == 1

    @pytest.mark.asyncio
    async def test_primary_player_with_challenge_marker_is_used(self) -> None:
        page = MagicMock()
        page.status_code = 200
        page.text = (
            "<html><script src='/cdn-cgi/challenge-platform/scripts/jsd/main.js'>"
            "</script><script>var c = {'mp4': "
            "'https://cdn.example.com/video.mp4'};</script></html>"
        )
        page.url = "https://voe.sx/e/abc123"

        head = MagicMock()
        head.status_code = 200

        client = AsyncMock(spec=httpx.AsyncClient)
        client.get = AsyncMock(return_value=page)
        client.head = AsyncMock(return_value=head)

        resolver = VoeResolver(http_client=client, discovery=False)
        result = await resolver.resolve("https://voe.sx/e/abc123")

        assert result is not None
        assert result.video_url == "https://cdn.example.com/video.mp4"
        client.get.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_cache_corruption_falls_back_to_seeds(self) -> None:
        cache = _FakeCache()
        cache.data["voe:mirrors:v1"] = {"hosts": "not-a-list"}
        client = MagicMock(spec=httpx.AsyncClient)

        resolver = VoeResolver(http_client=client, cache=cache)
        await resolver._ensure_mirrors()

        assert resolver._mirrors[0] == "goofy-banana.com"

    @pytest.mark.asyncio
    async def test_primary_404_does_not_try_mirrors(self) -> None:
        """A deleted video is not retried: mirrors cannot have it either."""
        primary = MagicMock()
        primary.status_code = 404
        primary.url = "https://voe.sx/e/abc123"

        client = AsyncMock(spec=httpx.AsyncClient)
        client.get = AsyncMock(return_value=primary)

        resolver = VoeResolver(http_client=client)
        result = await resolver.resolve("https://voe.sx/e/abc123")

        assert result is None
        client.get.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_primary_403_all_mirrors_blocked_raises(self) -> None:
        """Blocked everywhere is not a dead link: the registry retries."""
        blocked = MagicMock()
        blocked.status_code = 403
        blocked.url = "https://voe.sx/e/abc123"

        client = AsyncMock(spec=httpx.AsyncClient)
        client.get = AsyncMock(return_value=blocked)

        resolver = VoeResolver(http_client=client, discovery=False)
        with pytest.raises(ResolutionUnavailable):
            await resolver.resolve("https://voe.sx/e/abc123")

        # primary + the three seed mirrors
        assert client.get.call_count == 4

    @pytest.mark.asyncio
    async def test_learned_mirror_persists(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            voe_module,
            "_discovery_candidates",
            lambda: ["mirror.example"],
        )
        cache = _FakeCache()
        client = MagicMock(spec=httpx.AsyncClient)

        first = VoeResolver(http_client=client, cache=cache)
        await first._ensure_mirrors()
        await first._remember("mirror.example")
        assert first._mirrors[0] == "mirror.example"
        # The app cache's default TTL (3600 s) would drop the pool after an
        # hour; the learned list must carry the explicit long TTL.
        assert cache.ttls[_MIRRORS_CACHE_KEY] == _MIRRORS_CACHE_TTL_S
        assert _MIRRORS_CACHE_TTL_S > 3600

        second = VoeResolver(http_client=client, cache=cache)
        await second._ensure_mirrors()
        assert second._mirrors[0] == "mirror.example"

    @pytest.mark.asyncio
    async def test_resolver_learns_canonical(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            voe_module,
            "_discovery_candidates",
            lambda: ["canonical.example"],
        )
        primary = MagicMock()
        primary.status_code = 403
        primary.url = "https://voe.sx/e/abc123"

        mirror = MagicMock()
        mirror.status_code = 200
        mirror.text = (
            "<html><script>var base = 'https://canonical.example';"
            "var base_domain = 'canonical.example';"
            "var c = {'mp4': 'https://cdn.example.com/video.mp4'};</script></html>"
        )
        mirror.url = "https://goofy-banana.com/e/abc123"

        head_resp = MagicMock()
        head_resp.status_code = 200

        cache = _FakeCache()
        client = AsyncMock(spec=httpx.AsyncClient)
        client.get = AsyncMock(side_effect=[primary, mirror])
        client.head = AsyncMock(return_value=head_resp)

        resolver = VoeResolver(http_client=client, cache=cache)
        result = await resolver.resolve("https://voe.sx/e/abc123")

        assert result is not None
        assert resolver._mirrors[0] == "canonical.example"
        assert "goofy-banana.com" in resolver._mirrors
        assert "canonical.example" in cache.data["voe:mirrors:v1"]

    @pytest.mark.asyncio
    async def test_synchronous_discovery(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """All seeds blocked: a fresh domain from the list is tried now."""
        primary = MagicMock()
        primary.status_code = 403
        primary.url = "https://voe.sx/e/abc123"

        blocked = MagicMock()
        blocked.status_code = 403
        blocked.url = "https://goofy-banana.com/e/abc123"

        fresh = MagicMock()
        fresh.status_code = 200
        fresh.text = (
            "<html><script>var c = {'mp4': "
            "'https://cdn.example.com/video.mp4'};</script></html>"
        )
        fresh.url = "https://fresh-mirror.example/e/abc123"

        head_resp = MagicMock()
        head_resp.status_code = 200

        monkeypatch.setattr(
            voe_module,
            "_discovery_candidates",
            lambda: ["fresh-mirror.example"],
        )
        cache = _FakeCache()
        client = AsyncMock(spec=httpx.AsyncClient)
        client.get = AsyncMock(side_effect=[primary, blocked, blocked, blocked, fresh])
        client.head = AsyncMock(return_value=head_resp)

        resolver = VoeResolver(http_client=client, cache=cache)
        result = await resolver.resolve("https://voe.sx/e/abc123")

        assert result is not None
        assert resolver._mirrors[0] == "fresh-mirror.example"
        assert "fresh-mirror.example" in cache.data["voe:mirrors:v1"]

    @pytest.mark.asyncio
    async def test_background_discovery(self, monkeypatch: pytest.MonkeyPatch) -> None:
        fresh = MagicMock()
        fresh.status_code = 200
        fresh.text = (
            "<html><script>var c = {'mp4': "
            "'https://cdn.example.com/video.mp4'};</script></html>"
        )
        fresh.url = "https://fresh-mirror.example/e/abc123"

        monkeypatch.setattr(
            voe_module,
            "_discovery_candidates",
            lambda: ["fresh-mirror.example"],
        )
        cache = _FakeCache()
        client = AsyncMock(spec=httpx.AsyncClient)
        client.get = AsyncMock(return_value=fresh)

        resolver = VoeResolver(http_client=client, cache=cache)
        await resolver._discover("https://voe.sx/e/abc123")

        assert resolver._mirrors[0] == "fresh-mirror.example"
        assert "fresh-mirror.example" in cache.data["voe:mirrors:v1"]

    @pytest.mark.asyncio
    async def test_mkgma_with_loader_tokens(self) -> None:
        """MKGMa extraction fetches tokens from external loader.js."""
        import base64
        import json as json_mod

        # Build an encoded payload using the deobfuscation chain in reverse
        video_data = json_mod.dumps(
            {"source": "https://cdn.example.com/engine/hls/master.m3u8"}
        )
        step7_encoded = base64.b64encode(video_data.encode()).decode()
        reversed_step7 = step7_encoded[::-1]

        from scavengarr.infrastructure.hoster_resolvers.voe import (
            _rot13,
        )

        shifted = "".join(chr(ord(c) + 3) for c in reversed_step7)
        step4 = base64.b64encode(shifted.encode()).decode()
        # The chain: ROT13 → token replace → remove _ → b64decode = step4
        # We need to insert tokens so that after ROT13 and token replace
        # the underscores are removed to get step4.
        # Simplest approach: no tokens to replace, just ROT13
        rot13_of_step4 = _rot13(step4)

        embed_html = (
            '<html><script type="application/json">["' + rot13_of_step4 + '"]</script>'
            '<script src="/js/loader.abc123.js"></script></html>'
        )
        loader_js = "var x = ['@$','^^','~@','%?','*~','!!','#&'], y = 5;"

        embed_resp = MagicMock()
        embed_resp.status_code = 200
        embed_resp.text = embed_html
        embed_resp.url = "https://lauradaydo.com/e/abc123"

        loader_resp = MagicMock()
        loader_resp.status_code = 200
        loader_resp.text = loader_js

        head_resp = MagicMock()
        head_resp.status_code = 200

        client = AsyncMock(spec=httpx.AsyncClient)
        client.get = AsyncMock(side_effect=[embed_resp, loader_resp])
        client.head = AsyncMock(return_value=head_resp)

        resolver = VoeResolver(http_client=client)
        result = await resolver.resolve("https://voe.sx/e/abc123")

        assert result is not None
        assert "master.m3u8" in result.video_url
        assert result.is_hls is True

    @pytest.mark.asyncio
    async def test_loader_fetch_failure_graceful(self) -> None:
        """If loader.js fetch fails, MKGMa method fails gracefully."""
        embed_html = (
            '<html><script type="application/json">["encoded"]</script>'
            '<script src="/js/loader.abc123.js"></script></html>'
        )

        embed_resp = MagicMock()
        embed_resp.status_code = 200
        embed_resp.text = embed_html
        embed_resp.url = "https://lauradaydo.com/e/abc123"

        client = AsyncMock(spec=httpx.AsyncClient)
        client.get = AsyncMock(
            side_effect=[
                embed_resp,
                httpx.ConnectError("loader failed"),
            ]
        )

        resolver = VoeResolver(http_client=client)
        result = await resolver.resolve("https://voe.sx/e/abc123")
        assert result is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("head_status", [200, 206])
    async def test_head_accepts_200_and_206(self, head_status: int) -> None:
        """HEAD verification should accept both 200 and 206."""
        html = """
        <html><script>
        var config = {'mp4': 'https://cdn.voe.sx/video/abc123.mp4'};
        </script></html>
        """
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = html

        head_resp = MagicMock()
        head_resp.status_code = head_status

        client = AsyncMock(spec=httpx.AsyncClient)
        client.get = AsyncMock(return_value=mock_resp)
        client.head = AsyncMock(return_value=head_resp)

        resolver = VoeResolver(http_client=client)
        result = await resolver.resolve("https://voe.sx/e/abc123")

        assert result is not None
        assert result.video_url == "https://cdn.voe.sx/video/abc123.mp4"

    @pytest.mark.asyncio
    async def test_returns_none_when_head_verification_fails(self) -> None:
        """Video URL extracted successfully but HEAD returns 403 → None."""
        html = """
        <html><script>
        var config = {'mp4': 'https://cdn.voe.sx/video/abc123.mp4'};
        </script></html>
        """
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = html

        head_resp = MagicMock()
        head_resp.status_code = 403

        client = AsyncMock(spec=httpx.AsyncClient)
        client.get = AsyncMock(return_value=mock_resp)
        client.head = AsyncMock(return_value=head_resp)

        resolver = VoeResolver(http_client=client)
        result = await resolver.resolve("https://voe.sx/e/abc123")
        assert result is None
        client.head.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_returns_none_when_head_network_error(self) -> None:
        """Video URL extracted but HEAD request fails → None."""
        html = """
        <html><script>
        var config = {'mp4': 'https://cdn.voe.sx/video/abc123.mp4'};
        </script></html>
        """
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = html

        client = AsyncMock(spec=httpx.AsyncClient)
        client.get = AsyncMock(return_value=mock_resp)
        client.head = AsyncMock(side_effect=httpx.ConnectError("timeout"))

        resolver = VoeResolver(http_client=client)
        result = await resolver.resolve("https://voe.sx/e/abc123")
        assert result is None

    @pytest.mark.asyncio
    @respx.mock
    async def test_cdn_precheck_off_skips_the_head_verification(self) -> None:
        html = """
        <html><script>
        var config = {'mp4': 'https://cdn.voe.sx/video/abc123.mp4'};
        </script></html>
        """
        respx.get("https://voe.sx/e/abc123").respond(200, text=html)

        async with httpx.AsyncClient() as client:
            resolver = VoeResolver(http_client=client, cdn_precheck=False)
            result = await resolver.resolve("https://voe.sx/e/abc123")

        assert result is not None
        assert result.video_url == "https://cdn.voe.sx/video/abc123.mp4"
