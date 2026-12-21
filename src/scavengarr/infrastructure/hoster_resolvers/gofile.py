"""GoFile hoster resolver — guest API lookup to a direct download URL.

GoFile's public share pages list files through the API with a short-lived
guest account, not a premium one. The content call needs a rotating
``X-Website-Token`` that the site's own JavaScript computes as::

    sha256("{userAgent}::{language}::{accountToken}::{window}::{salt}")

where ``window`` is ``floor(unix_time / 14400)`` and ``salt`` is the
constant embedded in ``/js/wt.obf.js`` (override with
``SCAVENGARR_GOFILE_WT_SALT`` if GoFile rotates it). The ``User-Agent`` and
``X-BL`` headers sent on the request must match the values hashed into the
token.

The file's ``link`` on GoFile's CDN needs the account credentials; the
resolved stream carries them as request headers and is marked
``address_bound`` so Scavengarr proxies the byte ranges (the same pattern
as Mixdrop's player URL).

Guest account creation is throttled by GoFile, so the token is cached and
shared across concurrent lookups.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import time
from typing import Any
from urllib.parse import urlparse

import httpx
import structlog

from scavengarr.domain.entities.stremio import ResolvedStream, StreamQuality
from scavengarr.infrastructure.hoster_resolvers import extract_domain
from scavengarr.infrastructure.hoster_resolvers._errors import ResolutionUnavailable
from scavengarr.infrastructure.plugins.constants import DEFAULT_USER_AGENT

log = structlog.get_logger(__name__)

_DOMAINS = frozenset({"gofile"})

# Content ID: alphanumeric from /d/ path
_CONTENT_ID_RE = re.compile(r"^/d/([A-Za-z0-9]+)$")

_API_BASE = "https://api.gofile.io"

# Keep each call well below the registry's 15 s resolve bound so a retry
# window or a failed token request does not turn into a circuit-breaker
# timeout.
_HTTP_TIMEOUT = 5.0

# Guest accounts and their website token are short-lived; re-mint well
# before GoFile drops them (the API answers error-wrongToken when stale).
_TOKEN_TTL = 25 * 60

# Header values the website-token formula hashes; both must go on the wire.
_LANGUAGE = "en-US"
_USER_AGENT = DEFAULT_USER_AGENT
_WT_WINDOW_SECONDS = 14400
_WT_SALT = os.environ.get("SCAVENGARR_GOFILE_WT_SALT", "12af056dacea0b")

_CONTENT_PARAMS = {
    "contentFilter": "",
    "page": 1,
    "pageSize": 1000,
    "sortField": "name",
    "sortDirection": 1,
}

_VIDEO_EXTENSIONS = frozenset(
    {
        ".avi",
        ".flv",
        ".m4v",
        ".mkv",
        ".mov",
        ".mp4",
        ".mpeg",
        ".mpg",
        ".ts",
        ".webm",
        ".wmv",
    }
)

# Module-level token cache, shared by every GoFileResolver instance the
# registry and its Multiup resolver use.
_cached_token: str | None = None
_cached_token_ts: float = 0.0


def _extract_content_id(url: str) -> str | None:
    """Extract the content ID from a GoFile URL."""
    try:
        if extract_domain(url) not in _DOMAINS:
            return None
        parsed = urlparse(url)
        match = _CONTENT_ID_RE.search(parsed.path)
        return match.group(1) if match else None
    except Exception:  # noqa: BLE001
        return None


def _api_status(resp: httpx.Response) -> str | None:
    """The ``status`` field of a GoFile API answer (None if not JSON)."""
    try:
        data = resp.json()
    except ValueError:
        return None
    return data.get("status") if isinstance(data, dict) else None


def website_token(
    account_token: str,
    *,
    now: float | None = None,
    window_offset: int = 0,
) -> str:
    """The X-Website-Token GoFile's web client sends for *account_token*."""
    timestamp = time.time() if now is None else now
    window = int(timestamp // _WT_WINDOW_SECONDS) + window_offset
    payload = (
        f"{_USER_AGENT}::{_LANGUAGE}::{account_token}::"
        f"{window}::{_WT_SALT}"
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def _base_headers() -> dict[str, str]:
    return {
        "User-Agent": _USER_AGENT,
        "Accept-Language": _LANGUAGE,
        "Origin": "https://gofile.io",
        "Referer": "https://gofile.io/",
    }


def _is_video_name(name: str) -> bool:
    return any(name.lower().endswith(ext) for ext in _VIDEO_EXTENSIONS)


def _pick_file(data: dict[str, Any]) -> dict[str, Any] | None:
    """The video download entry in a GoFile folder/file API payload.

    A folder's children are a ``{id: entry}`` mapping; the largest video
    file wins. Non-video files (archives, subtitles, readmes) are ignored.
    """
    if data.get("type") == "file":
        return data if _is_video_name(str(data.get("name") or "")) else None
    children = data.get("children")
    if not isinstance(children, dict):
        return None
    files = [
        child
        for child in children.values()
        if isinstance(child, dict)
        and child.get("type") == "file"
        and _is_video_name(str(child.get("name") or ""))
    ]
    if not files:
        return None
    return max(files, key=lambda child: int(child.get("size") or 0))


class GoFileResolver:
    """Resolves GoFile share links via the guest contents API."""

    address_bound = True

    def __init__(self, http_client: httpx.AsyncClient) -> None:
        self._http = http_client
        # One guest account at a time: GoFile throttles their creation (429)
        self._token_lock = asyncio.Lock()

    @property
    def name(self) -> str:
        return "gofile"

    @property
    def supported_domains(self) -> frozenset[str]:
        return _DOMAINS

    async def _get_guest_token(self, rejected: str | None = None) -> str:
        """Obtain or reuse the cached guest token.

        *rejected* is a token the API refused; it is dropped unless a
        concurrent resolve has already replaced it. A token endpoint failure
        is no verdict on the file, so it raises ``ResolutionUnavailable``.
        """
        global _cached_token, _cached_token_ts  # noqa: PLW0603

        async with self._token_lock:
            if rejected is not None and _cached_token == rejected:
                _cached_token = None
            now = time.monotonic()
            if _cached_token and (now - _cached_token_ts) < _TOKEN_TTL:
                return _cached_token
            token = await self._request_guest_token()
            _cached_token = token
            _cached_token_ts = now
            log.debug("gofile_token_acquired")
            return token

    async def _request_guest_token(self) -> str:
        """Create a guest account and return its token."""
        try:
            resp = await self._http.post(
                f"{_API_BASE}/accounts",
                json={},
                headers=_base_headers(),
                timeout=_HTTP_TIMEOUT,
            )
        except httpx.HTTPError as exc:
            log.warning("gofile_token_request_failed")
            raise ResolutionUnavailable("gofile token request failed") from exc

        if resp.status_code != 200:
            log.warning("gofile_token_http_error", status=resp.status_code)
            raise ResolutionUnavailable("gofile token endpoint unavailable")

        try:
            data = resp.json()
        except ValueError as exc:
            log.warning("gofile_token_invalid_json")
            raise ResolutionUnavailable("gofile token invalid response") from exc

        if not isinstance(data, dict):
            log.warning("gofile_token_invalid_response")
            raise ResolutionUnavailable("gofile token invalid response")

        if data.get("status") != "ok":
            log.warning("gofile_token_api_error", status=data.get("status"))
            raise ResolutionUnavailable("gofile account creation refused")

        payload = data.get("data")
        token = payload.get("token") if isinstance(payload, dict) else None
        if not token:
            log.warning("gofile_token_missing")
            raise ResolutionUnavailable("gofile token missing")
        return str(token)

    async def _fetch_content(
        self, content_id: str, *, window_offset: int = 0
    ) -> tuple[httpx.Response, str]:
        """GET the content API; a token GoFile rejects is renewed once.

        Returns ``(response, token)`` so the caller can build the CDN's
        account headers from the same token.
        """
        rejected: str | None = None
        resp: httpx.Response | None = None
        token: str | None = None
        for _attempt in range(2):
            token = await self._get_guest_token(rejected)
            headers = {
                **_base_headers(),
                "Authorization": f"Bearer {token}",
                "X-Website-Token": website_token(
                    token, window_offset=window_offset
                ),
                "X-BL": _LANGUAGE,
            }
            try:
                resp = await self._http.get(
                    f"{_API_BASE}/contents/{content_id}",
                    params=_CONTENT_PARAMS,
                    headers=headers,
                    timeout=_HTTP_TIMEOUT,
                )
            except httpx.HTTPError as exc:
                log.warning("gofile_request_failed", content_id=content_id)
                raise ResolutionUnavailable(
                    "gofile content request failed"
                ) from exc
            if _api_status(resp) != "error-wrongToken":
                break
            # GoFile dropped the token before our TTL ended
            log.info("gofile_token_rejected", content_id=content_id)
            rejected = token
        assert resp is not None and token is not None
        return resp, token

    async def _content_response(
        self, content_id: str
    ) -> tuple[httpx.Response | None, str | None]:
        """GET the content, retrying a refused website token's window once.

        ``(None, None)`` only for a content that is proven gone (404). A
        rate limit, server error, rejected token or token-endpoint failure
        raises ``ResolutionUnavailable`` so the registry does not cache the
        link as dead.
        """
        resp, token = await self._fetch_content(content_id)
        if resp.status_code == 404:
            log.info("gofile_content_not_found", content_id=content_id)
            return None, None
        if _api_status(resp) == "error-notPremium":
            # A rejected website token and a 4-hour-window boundary both look
            # like this; retry once with the previous window.
            log.info("gofile_retry_previous_window", content_id=content_id)
            previous, previous_token = await self._fetch_content(
                content_id, window_offset=-1
            )
            resp, token = previous, previous_token
            if _api_status(resp) == "error-notPremium":
                log.warning("gofile_guest_access_refused", content_id=content_id)
                raise ResolutionUnavailable("gofile website token rejected")
        if resp.status_code == 404:
            log.info("gofile_content_not_found", content_id=content_id)
            return None, None
        status = _api_status(resp)
        if resp.status_code == 429 or status == "error-rateLimit":
            log.warning("gofile_rate_limited", content_id=content_id)
            raise ResolutionUnavailable("gofile rate limit")
        if resp.status_code != 200:
            log.warning(
                "gofile_http_error",
                status=resp.status_code,
                content_id=content_id,
            )
            raise ResolutionUnavailable(
                f"gofile http {resp.status_code}"
            )
        return resp, token

    def _resolved_from_response(
        self, resp: httpx.Response, token: str, content_id: str
    ) -> ResolvedStream | None:
        try:
            data = resp.json()
        except ValueError as exc:
            log.warning("gofile_invalid_json", content_id=content_id)
            raise ResolutionUnavailable("gofile invalid content response") from exc
        if not isinstance(data, dict):
            log.warning("gofile_invalid_content_response", content_id=content_id)
            raise ResolutionUnavailable("gofile invalid content response")

        status = data.get("status")
        if status != "ok":
            if status == "error-notFound":
                log.info(
                    "gofile_content_not_found", content_id=content_id, status=status
                )
                return None
            log.warning(
                "gofile_content_api_error", content_id=content_id, status=status
            )
            raise ResolutionUnavailable(f"gofile api {status}")
        content = data.get("data")
        if not isinstance(content, dict):
            log.warning("gofile_invalid_content_data", content_id=content_id)
            raise ResolutionUnavailable("gofile invalid content data")
        file_entry = _pick_file(content)
        if not file_entry:
            log.info("gofile_no_video_file", content_id=content_id)
            return None
        direct = str(file_entry.get("link") or "").strip()
        if not direct:
            log.info("gofile_file_no_link", content_id=content_id)
            return None
        log.debug(
            "gofile_resolved",
            content_id=content_id,
            size=file_entry.get("size"),
        )
        return ResolvedStream(
            video_url=direct,
            headers={
                "Authorization": f"Bearer {token}",
                "Cookie": f"accountToken={token}",
                "Referer": "https://gofile.io/",
                "User-Agent": _USER_AGENT,
            },
            quality=StreamQuality.UNKNOWN,
            address_bound=True,
        )

    async def resolve(self, url: str) -> ResolvedStream | None:
        """Resolve a GoFile share to its file's direct CDN URL."""
        content_id = _extract_content_id(url)
        if not content_id:
            log.warning("gofile_invalid_url", url=url)
            return None
        resp, token = await self._content_response(content_id)
        if resp is None or token is None:
            return None
        return self._resolved_from_response(resp, token, content_id)
