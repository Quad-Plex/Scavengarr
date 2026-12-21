"""MultiUp mirror resolver — free GoFile mirror for a MultiUp share.

German DDL release pages (Scnlog) link to ``multiup.io/download/<hash>/…``.
MultiUp's ``/fr/mirror/<hash>`` page lists the uploaded mirrors (GoFile,
1fichier, MegaUp, VikingFile, Mixdrop, DailyUploads, …). GoFile serves the
original file for free through the guest API and allows byte ranges, so it
is resolved through :class:`GoFileResolver` and proxied by Scavengarr.
"""

from __future__ import annotations

import html
import re
from urllib.parse import urlparse

import httpx
import structlog

from scavengarr.domain.entities.stremio import ResolvedStream
from scavengarr.infrastructure.captcha.detect import detect_challenge
from scavengarr.infrastructure.hoster_resolvers import extract_domain
from scavengarr.infrastructure.hoster_resolvers._errors import ResolutionUnavailable
from scavengarr.infrastructure.hoster_resolvers.gofile import GoFileResolver
from scavengarr.infrastructure.plugins.constants import DEFAULT_USER_AGENT

log = structlog.get_logger(__name__)

_DOMAINS = frozenset({"multiup"})
_MIRROR_HOST = "https://multiup.io"
_MIRROR_PATHS = ("/fr/mirror/{hash}", "/mirror/{hash}")
_HTTP_TIMEOUT = 6.0
_HASH_RE = re.compile(
    r"^/(?:[a-z]{2}(?:-[A-Z]{2})?/)?download/([a-f0-9]{16,64})(?:/|$)",
    re.IGNORECASE,
)
_GOFILE_LINK_RE = re.compile(
    r'''(?:href|link)\s*=\s*["']https?://(?:www\.)?gofile\.io/(?:d/|\?c=)([A-Za-z0-9]+)["']''',
    re.IGNORECASE,
)
_MIRROR_MISSING_RE = re.compile(
    r"(?i)(?:fichier\s+non\s+trouv[ée]|file\s+not\s+found|mirror\s+not\s+found|no\s+mirror)"
)
_MIRROR_PAGE_RE = re.compile(
    r"(?i)(?:nameHost=|mirror\s+list|liste\s+d.h[ée]bergeurs)"
)


def _extract_hash(url: str) -> str | None:
    try:
        if extract_domain(url) not in _DOMAINS:
            return None
        match = _HASH_RE.search(urlparse(url).path)
        return match.group(1).lower() if match else None
    except Exception:  # noqa: BLE001
        return None


class MultiupResolver:
    """Resolves MultiUp share pages to their GoFile mirror's direct file."""

    address_bound = True

    def __init__(
        self,
        http_client: httpx.AsyncClient,
        *,
        gofile: GoFileResolver | None = None,
    ) -> None:
        self._http = http_client
        self._gofile = gofile or GoFileResolver(http_client=http_client)

    @property
    def name(self) -> str:
        return "multiup"

    @property
    def supported_domains(self) -> frozenset[str]:
        return _DOMAINS

    async def _mirror_page(self, share_hash: str, url: str) -> str | None:
        """The mirror list page, trying the localized and plain path."""
        headers = {
            "User-Agent": DEFAULT_USER_AGENT,
            "Referer": url,
        }
        for path in _MIRROR_PATHS:
            mirror_url = f"{_MIRROR_HOST}{path.format(hash=share_hash)}"
            try:
                resp = await self._http.get(
                    mirror_url,
                    headers=headers,
                    follow_redirects=True,
                    timeout=_HTTP_TIMEOUT,
                )
            except httpx.HTTPError as exc:
                log.warning("multiup_mirror_request_failed", url=url)
                raise ResolutionUnavailable(
                    "multiup mirror request failed"
                ) from exc
            if resp.status_code == 404:
                continue
            if resp.status_code != 200:
                log.warning(
                    "multiup_mirror_http_error", status=resp.status_code
                )
                raise ResolutionUnavailable(
                    f"multiup mirror http {resp.status_code}"
                )
            challenge = detect_challenge(
                resp.status_code, resp.text, resp.headers
            )
            if challenge is not None:
                log.warning(
                    "multiup_mirror_challenge",
                    challenge=challenge,
                )
                raise ResolutionUnavailable(
                    f"multiup mirror challenge {challenge}"
                )
            if _MIRROR_MISSING_RE.search(resp.text):
                log.info("multiup_mirror_missing", mirror_url=mirror_url)
                continue
            if not _MIRROR_PAGE_RE.search(resp.text):
                log.warning("multiup_mirror_invalid_page", mirror_url=mirror_url)
                raise ResolutionUnavailable("multiup invalid mirror page")
            return resp.text
        log.info("multiup_mirror_not_found", url=url)
        return None

    async def resolve(self, url: str) -> ResolvedStream | None:
        share_hash = _extract_hash(url)
        if not share_hash:
            log.warning("multiup_invalid_url", url=url)
            return None

        page = await self._mirror_page(share_hash, url)
        if page is None:
            return None

        gofile_url = self._gofile_link(page)
        if not gofile_url:
            log.info("multiup_no_gofile_mirror", url=url)
            return None

        resolved = await self._gofile.resolve(gofile_url)
        if resolved is None:
            log.info(
                "multiup_gofile_mirror_failed",
                url=url,
                gofile_url=gofile_url,
            )
            return None
        log.debug("multiup_resolved", url=url, gofile_url=gofile_url)
        return resolved

    @staticmethod
    def _gofile_link(page: str) -> str | None:
        text = html.unescape(page).replace("\\/", "/")
        match = _GOFILE_LINK_RE.search(text)
        if not match:
            return None
        return f"https://gofile.io/d/{match.group(1)}"
