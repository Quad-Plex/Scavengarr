"""Tests for MultiupResolver."""

from __future__ import annotations

import httpx
import pytest
import respx

from scavengarr.domain.entities.stremio import ResolvedStream
from scavengarr.infrastructure.hoster_resolvers._errors import ResolutionUnavailable
from scavengarr.infrastructure.hoster_resolvers.multiup import (
    MultiupResolver,
    _extract_hash,
)

_HASH = "2fc9622668605901d434460c6460af39"
_URL = f"https://multiup.io/download/{_HASH}/Movie.2026.German.DL.1080p.mkv"
_MIRROR_URL = f"https://multiup.io/fr/mirror/{_HASH}"
_DIRECT = ResolvedStream(
    video_url="https://store-eu-par-1.gofile.io/download/web/id/movie.mkv",
    headers={"Cookie": "accountToken=t"},
    address_bound=True,
)

_MIRROR_HTML = """
<html><head><meta name="description" content="Mirror list Movie.2026.mkv"></head><body>
<a href="https://vikingfile.com/f/abc">Télécharger</a>
<a href="https://gofile.io/d/xGF2EnE8">Télécharger</a>
<a href="https://1fichier.com/?abc">Télécharger</a>
</body></html>
"""


class _FakeGoFile:
    def __init__(self, result: ResolvedStream | None = _DIRECT) -> None:
        self.result = result
        self.urls: list[str] = []

    async def resolve(self, url: str) -> ResolvedStream | None:
        self.urls.append(url)
        return self.result


class TestExtractHash:
    def test_download_url(self) -> None:
        assert _extract_hash(_URL) == _HASH

    def test_uppercase_hash_is_lowered(self) -> None:
        assert (
            _extract_hash(f"https://multiup.io/download/{_HASH.upper()}/movie.mkv")
            == _HASH
        )

    def test_other_domain(self) -> None:
        assert _extract_hash(f"https://example.com/download/{_HASH}/x") is None

    def test_locale_prefixed_download_url(self) -> None:
        url = f"https://multiup.io/en/download/{_HASH}/movie.mkv"
        assert _extract_hash(url) == _HASH

    def test_wrong_path(self) -> None:
        assert _extract_hash("https://multiup.io/fr/mirror/" + _HASH) is None

    def test_short_hash(self) -> None:
        assert _extract_hash("https://multiup.io/download/abc/movie.mkv") is None


class TestMultiupResolver:
    def test_name_and_domain(self) -> None:
        resolver = MultiupResolver(http_client=httpx.AsyncClient())
        assert resolver.name == "multiup"
        assert resolver.supported_domains == frozenset({"multiup"})
        assert resolver.address_bound is True

    @respx.mock
    @pytest.mark.asyncio()
    async def test_resolves_through_gofile_mirror(self) -> None:
        route = respx.get(_MIRROR_URL).respond(200, text=_MIRROR_HTML)
        gofile = _FakeGoFile()
        async with httpx.AsyncClient() as client:
            result = await MultiupResolver(
                http_client=client,
                gofile=gofile,  # type: ignore[arg-type]
            ).resolve(_URL)
        assert result is _DIRECT
        assert gofile.urls == ["https://gofile.io/d/xGF2EnE8"]
        assert route.call_count == 1

    @respx.mock
    @pytest.mark.asyncio()
    async def test_returns_none_without_gofile_mirror(self) -> None:
        respx.get(_MIRROR_URL).respond(
            200,
            text='<meta name="description" content="Mirror list"><a href="https://megaup.net/abc/file.mkv">x</a>',
        )
        gofile = _FakeGoFile()
        async with httpx.AsyncClient() as client:
            result = await MultiupResolver(
                http_client=client,
                gofile=gofile,  # type: ignore[arg-type]
            ).resolve(_URL)
        assert result is None
        assert gofile.urls == []

    @respx.mock
    @pytest.mark.asyncio()
    async def test_returns_none_when_gofile_fails(self) -> None:
        respx.get(_MIRROR_URL).respond(200, text=_MIRROR_HTML)
        gofile = _FakeGoFile(result=None)
        async with httpx.AsyncClient() as client:
            result = await MultiupResolver(
                http_client=client,
                gofile=gofile,  # type: ignore[arg-type]
            ).resolve(_URL)
        assert result is None

    @respx.mock
    @pytest.mark.asyncio()
    async def test_mirror_http_error_raises_unavailable(self) -> None:
        respx.get(_MIRROR_URL).respond(503)
        async with httpx.AsyncClient() as client:
            with pytest.raises(ResolutionUnavailable):
                await MultiupResolver(
                    http_client=client,
                    gofile=_FakeGoFile(),  # type: ignore[arg-type]
                ).resolve(_URL)

    @respx.mock
    @pytest.mark.asyncio()
    async def test_mirror_network_error_raises_unavailable(self) -> None:
        respx.get(_MIRROR_URL).mock(side_effect=httpx.ConnectError("down"))
        async with httpx.AsyncClient() as client:
            with pytest.raises(ResolutionUnavailable):
                await MultiupResolver(
                    http_client=client,
                    gofile=_FakeGoFile(),  # type: ignore[arg-type]
                ).resolve(_URL)

    @respx.mock
    @pytest.mark.asyncio()
    async def test_both_mirror_paths_404_is_none(self) -> None:
        respx.get(_MIRROR_URL).respond(404)
        respx.get(f"https://multiup.io/mirror/{_HASH}").respond(404)
        async with httpx.AsyncClient() as client:
            result = await MultiupResolver(
                http_client=client,
                gofile=_FakeGoFile(),  # type: ignore[arg-type]
            ).resolve(_URL)
        assert result is None

    @respx.mock
    @pytest.mark.asyncio()
    async def test_plain_mirror_path_fallback_and_escaped_link(self) -> None:
        respx.get(_MIRROR_URL).respond(404)
        respx.get(f"https://multiup.io/mirror/{_HASH}").respond(
            200,
            text='<meta name="description" content="Mirror list">'
            + r'<a href="https:\/\/gofile.io\/d\/xGF2EnE8">x</a>',
        )
        gofile = _FakeGoFile()
        async with httpx.AsyncClient() as client:
            result = await MultiupResolver(
                http_client=client,
                gofile=gofile,  # type: ignore[arg-type]
            ).resolve(_URL)
        assert result is _DIRECT
        assert gofile.urls == ["https://gofile.io/d/xGF2EnE8"]

    @respx.mock
    @pytest.mark.asyncio()
    async def test_http_gofile_link_and_question_c_form(self) -> None:
        respx.get(_MIRROR_URL).respond(
            200,
            text='<meta name="description" content="Mirror list">'
            '<a href="http://gofile.io/?c=AbC123">x</a>',
        )
        gofile = _FakeGoFile()
        async with httpx.AsyncClient() as client:
            result = await MultiupResolver(
                http_client=client,
                gofile=gofile,  # type: ignore[arg-type]
            ).resolve(_URL)
        assert result is _DIRECT
        assert gofile.urls == ["https://gofile.io/d/AbC123"]

    @pytest.mark.asyncio()
    async def test_invalid_url(self) -> None:
        async with httpx.AsyncClient() as client:
            result = await MultiupResolver(
                http_client=client,
                gofile=_FakeGoFile(),  # type: ignore[arg-type]
            ).resolve("https://multiup.io/download/nothex/x")
        assert result is None


class TestMultiupMirrorPageHardening:
    @respx.mock
    @pytest.mark.asyncio()
    async def test_soft_not_found_on_first_path_tries_plain_path(self) -> None:
        respx.get(_MIRROR_URL).respond(
            200, text="<title>Fichier non trouvé - MultiUp</title>"
        )
        plain = respx.get(f"https://multiup.io/mirror/{_HASH}").respond(
            200, text=_MIRROR_HTML
        )
        gofile = _FakeGoFile()
        async with httpx.AsyncClient() as client:
            result = await MultiupResolver(
                http_client=client,
                gofile=gofile,  # type: ignore[arg-type]
            ).resolve(_URL)
        assert result is _DIRECT
        assert gofile.urls == ["https://gofile.io/d/xGF2EnE8"]
        assert plain.call_count == 1

    @respx.mock
    @pytest.mark.asyncio()
    async def test_soft_not_found_on_both_paths_is_none(self) -> None:
        missing = "<title>Fichier non trouvé - MultiUp</title>"
        respx.get(_MIRROR_URL).respond(200, text=missing)
        respx.get(f"https://multiup.io/mirror/{_HASH}").respond(200, text=missing)
        async with httpx.AsyncClient() as client:
            result = await MultiupResolver(
                http_client=client,
                gofile=_FakeGoFile(),  # type: ignore[arg-type]
            ).resolve(_URL)
        assert result is None

    @respx.mock
    @pytest.mark.asyncio()
    async def test_generic_200_page_raises_unavailable(self) -> None:
        respx.get(_MIRROR_URL).respond(200, text="<html>maintenance</html>")
        async with httpx.AsyncClient() as client:
            with pytest.raises(ResolutionUnavailable):
                await MultiupResolver(
                    http_client=client,
                    gofile=_FakeGoFile(),  # type: ignore[arg-type]
                ).resolve(_URL)

    @respx.mock
    @pytest.mark.asyncio()
    async def test_gofile_url_outside_link_attributes_is_ignored(self) -> None:
        respx.get(_MIRROR_URL).respond(
            200,
            text='<meta name="description" content="Mirror list">'
            '<script>var x = "https://gofile.io/d/Injected";</script>'
            '<a href="https://megaup.net/abc/file.mkv">x</a>',
        )
        gofile = _FakeGoFile()
        async with httpx.AsyncClient() as client:
            result = await MultiupResolver(
                http_client=client,
                gofile=gofile,  # type: ignore[arg-type]
            ).resolve(_URL)
        assert result is None
        assert gofile.urls == []
