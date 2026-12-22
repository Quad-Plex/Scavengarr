"""Pydantic configuration models with validation."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from pydantic import (
    AliasChoices,
    AliasPath,
    BaseModel,
    Field,
    PrivateAttr,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

from scavengarr.infrastructure.version import APP_USER_AGENT

Environment = Literal["dev", "test", "prod"]
LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR"]
LogFormat = Literal["json", "console"]


class TelemetryConfig(BaseModel):
    """Metrics and on-demand tracing (``docs/current/observability.md``)."""

    tracing_endpoint: str | None = Field(
        default=None,
        description=(
            "OTLP/HTTP base URL (e.g. http://192.168.1.2:4318) that turns "
            "tracing on: the core's stages go there as OpenTelemetry spans "
            "(/v1/traces is appended). Off when unset. An IP needs no DNS "
            "lookup (behind a VPN container, lookups go through the VPN)."
        ),
    )

    @field_validator("tracing_endpoint")
    @classmethod
    def _http_url(cls, value: str | None) -> str | None:
        # An empty value is off: compose files keep tracing optional with
        # ${TRACING_ENDPOINT:-}, and "" stopped the app at start
        if value is None or not value.strip():
            return None
        if not value.startswith(("http://", "https://")):
            raise ValueError("tracing_endpoint must start with http:// or https://")
        return value


class WatchdogConfig(BaseModel):
    """The stall monitor (``docs/current/observability.md``)."""

    stall_seconds: float = Field(
        default=120.0,
        ge=0,
        description=(
            "Seconds without an event-loop tick that make a stall: the stall "
            "monitor logs event_loop_stalled with the loop thread's stack and "
            "dumps every thread's traceback to standard error, and a "
            "faulthandler timer at twice the limit dumps them where no Python "
            "thread runs. 0 turns the monitor off."
        ),
    )
    exit_on_stall: bool = Field(
        default=False,
        description=(
            "End the process with code 3 after a stall's line and dump, so "
            "that the container's restart policy restarts it; after 3 exits "
            "within 30 min a stall is only logged. The faulthandler timer "
            "then exits too, with code 1, which the budget does not count. "
            "Off until readings of real stalls choose the limit."
        ),
    )


class ScoringConfig(BaseModel):
    """Background plugin scoring and probing configuration."""

    enabled: bool = Field(
        default=True,
        description="Enable background plugin scoring and probing.",
    )
    health_halflife_days: float = Field(
        default=2.0,
        description="EWMA half-life for health probes (days).",
    )
    search_halflife_weeks: float = Field(
        default=2.0,
        description="EWMA half-life for search probes (weeks).",
    )
    health_interval_hours: float = Field(
        default=24.0,
        description="Interval between health probe cycles (hours).",
    )
    search_runs_per_week: int = Field(
        default=2,
        description="Number of search probe runs per week per plugin.",
    )
    health_timeout_seconds: float = Field(
        default=5.0,
        description="Timeout for health probe requests (seconds).",
    )
    search_timeout_seconds: float = Field(
        default=10.0,
        description="Timeout for mini-search probe requests (seconds).",
    )
    search_max_items: int = Field(
        default=20,
        description="Max items per mini-search probe.",
    )
    health_concurrency: int = Field(
        default=5,
        description="Max parallel health probes.",
    )
    search_concurrency: int = Field(
        default=3,
        description="Max parallel search probes.",
    )
    score_ttl_days: int = Field(
        default=30,
        description="TTL for persisted score snapshots (days).",
    )
    w_health: float = Field(
        default=0.4,
        description="Weight of health score in composite.",
    )
    w_search: float = Field(
        default=0.6,
        description="Weight of search score in composite.",
    )


class PluginOverride(BaseModel):
    """Per-plugin configuration overrides."""

    timeout: float | None = Field(
        default=None,
        description="Override plugin timeout (seconds).",
    )
    max_concurrent: int | None = Field(
        default=None,
        description="Override plugin max concurrent requests.",
    )
    max_results: int | None = Field(
        default=None,
        description="Override plugin max results.",
    )
    enabled: bool = Field(
        default=True,
        description="Set False to disable this plugin entirely.",
    )


class PluginsConfig(BaseModel):
    """Plugin system configuration."""

    plugin_dir: Path = Field(
        default=Path("./plugins"),
        description="Directory containing Python plugins.",
    )
    overrides: dict[str, PluginOverride] = Field(
        default_factory=dict,
        description="Per-plugin setting overrides keyed by plugin name.",
    )


def _normalize_path(value: Any) -> Path:
    """
    Normalize a path-like value without causing filesystem side-effects.

    This function MUST NOT create directories or files.
    """
    if isinstance(value, Path):
        return value.expanduser()
    if isinstance(value, str):
        return Path(value).expanduser()
    raise TypeError(f"Expected path-like value, got: {type(value)!r}")


class CacheConfig(BaseModel):
    """Cache configuration (backend-agnostic).

    A plain model like the other sections: validated from the merged config
    dict, never from the environment (as a ``BaseSettings`` it read
    unprefixed ``CACHE_*`` variables below the YAML; the environment speaks
    through ``EnvOverrides``, ``SCAVENGARR_CACHE_*``).
    """

    backend: Literal["diskcache", "redis"] = Field(
        default="diskcache",
        description="Cache backend: 'diskcache' (SQLite) or 'redis'",
    )

    # Diskcache settings
    directory: Path = Field(
        default=Path("./.cache/scavengarr"),
        alias="dir",
        description="Diskcache SQLite DB path",
    )

    # Redis settings
    redis_url: str = Field(
        default="redis://localhost:6379/0",
        description="Redis connection URL (only when backend=redis)",
    )

    # Shared settings
    ttl_seconds: int = Field(
        default=3600,
        ge=0,
        description="Default TTL for cache entries (seconds)",
    )
    search_ttl_seconds: int = Field(
        default=900,
        description="TTL for cached search results (seconds). 0 = disabled.",
    )
    crawljob_ttl_seconds: int = Field(
        default=3600,
        gt=0,
        description=(
            "How long a grabbed result's CrawlJob stays downloadable (seconds); "
            "the grab answers 404 afterwards."
        ),
    )
    max_concurrent: int = Field(
        default=10,
        description="Max parallel cache ops (semaphore limit)",
    )


class StremioConfig(BaseModel):
    """Configuration for Stremio addon and stream sorting.

    All values configurable via YAML (stremio section) or ENV vars.
    """

    language_scores: dict[str, int] = Field(
        default={
            "de": 1000,
            "de-sub": 500,
            "en-sub": 200,
            "en": 150,
        },
        description="Language ranking scores (higher = preferred).",
    )
    default_language_score: int = Field(
        default=100,
        description="Score for unknown/undetected languages.",
    )

    quality_multiplier: int = Field(
        default=10,
        description="Multiplier for quality value in ranking score.",
    )

    audio_layout_bonus: int = Field(
        default=20,
        ge=0,
        le=1000,
        description=(
            "Ranking bonus for a stream with a surround audio layout "
            "(5.1/6.1/7.1, from RankedStream.audio). It is reserved from the "
            "bitrate tie-break margin so it raises 5.1 above otherwise equal "
            "stereo streams without outranking language or video quality; 0 "
            "disables the bonus."
        ),
    )

    hoster_scores: dict[str, int] = Field(
        default={
            "supervideo": 5,
            "voe": 4,
            "filemoon": 3,
            "streamtape": 2,
            "doodstream": 1,
        },
        description="Hoster reliability bonus (tie-breaker).",
    )

    max_concurrent_plugins: int = Field(
        default=5,
        description="Max parallel plugin searches for stream resolution.",
    )

    max_concurrent_playwright: int = Field(
        default=5,
        description=(
            "Upper bound for parallel Playwright plugin searches on the "
            "shared browser. The actual concurrency is dynamically capped "
            "at min(pw_plugin_count, this value) per request."
        ),
    )

    max_concurrent_plugins_auto: bool = Field(
        default=True,
        description=(
            "Auto-tune max_concurrent_plugins based on host CPU and memory. "
            "When enabled, overrides max_concurrent_plugins at startup."
        ),
    )

    auto_tune_all: bool = Field(
        default=True,
        description=(
            "Auto-tune ALL concurrency parameters (plugins, Playwright, probes, "
            "validation) based on detected container/host resources via cgroups. "
            "Supersedes max_concurrent_plugins_auto."
        ),
    )

    max_results_per_plugin: int = Field(
        default=100,
        description=(
            "Max results per plugin in Stremio search. Limits pagination "
            "to reduce response time. Torznab uses the plugin default (1000)."
        ),
    )

    plugin_timeout_seconds: float = Field(
        default=30.0,
        gt=0,
        description=(
            "Each plugin search, from the moment the plugin holds a "
            "concurrency slot; also the request's answer budget unless "
            "answer_budget_seconds is set. A plugin past it is cut; its "
            "earlier results stay."
        ),
    )
    answer_budget_seconds: float | None = Field(
        default=None,
        ge=1,
        description=(
            "The request's answer budget, counted from the request start (a "
            "stale search-cache entry's refresh: from its own start): the "
            "request stops waiting for the search then and answers with the "
            "results known so far; plugins still running are not cut, their "
            "results reach the search cache for the next request. Unset: the "
            "plugin timeout; a value above it counts as the plugin timeout."
        ),
    )
    post_budget_grace_seconds: float = Field(
        default=2.0,
        ge=0,
        description=(
            "After the answer budget, how long an answer still waits for "
            "resolutions already running before it goes out with what is "
            "resolved. Resolutions still running at the end of the grace are "
            "cancelled and resolve again in the background, for the next "
            "request; 0 answers at the budget, and the answer can otherwise "
            "wait until stream_deadline_seconds."
        ),
    )
    plugin_health_interval_seconds: float = Field(
        default=1800.0,
        ge=0,
        description=(
            "How often every Stremio plugin's site is checked (HEAD on its "
            "domains); searches skip plugins whose site did not answer (twice, "
            "30 s apart), and those are checked again 5 minutes later, then at "
            "doubling pauses up to this interval. 0 turns the check off."
        ),
    )
    stream_deadline_seconds: float = Field(
        default=60.0,
        gt=0,
        description=(
            "Latest answer of a Stremio stream request, from the request "
            "start: resolution stops then and the answer has what is "
            "resolved. Earlier when resolve_target_count streams resolved, "
            "or when the search and every resolution are done."
        ),
    )

    title_match_threshold: float = Field(
        default=0.7,
        description="Minimum title similarity score to keep a stream result.",
    )

    title_year_bonus: float = Field(
        default=0.2,
        description="Score bonus when result year matches reference year.",
    )
    title_sequel_penalty: float = Field(
        default=0.35,
        description="Score penalty when result has sequel number that reference lacks.",
    )
    title_extra_words_penalty: float = Field(
        default=0.35,
        description=(
            "Score penalty when the result adds words to the reference title "
            "(a word beyond the title); a matching year makes up part of it."
        ),
    )
    title_year_tolerance_movie: int = Field(
        default=1,
        description="Allowed year difference for movies (±N years).",
    )
    title_year_tolerance_series: int = Field(
        default=3,
        description="Allowed year difference for series (±N years).",
    )

    stream_link_ttl_seconds: int = Field(
        default=7 * 24 * 3600,
        description=(
            "How long the links behind /play and the HLS proxy are kept "
            "(seconds, default 7 days): Stremio plays a kept stream object "
            "later (autoplay, Continue Watching), and a link whose video URL "
            "is stale resolves again."
        ),
    )

    file_stall_timeout_seconds: float = Field(
        default=10.0,
        ge=1.0,
        le=30.0,
        description=(
            "Seconds a file played through Scavengarr's proxy may send no "
            "byte once it flowed before the proxy asks its CDN again from the "
            "next byte; also a resume attempt's wait for its answer and first "
            "byte. The bound times a piece of 64 KiB, not a byte: a body "
            "slower than 64 KiB per timeout counts as stalled while bytes "
            "flow (at 1 s, about 520 kbit/s). It must stay well under the "
            "60 s a player's proxy waits for a byte: three attempts and their "
            "waits of 0, 1 and 2 s end within 33 s at 10 s, and a new "
            "resolution after a refusal adds the resolution (up to the "
            "resolve bound) and one more attempt."
        ),
    )

    preferred_audio_language: str | None = Field(
        default=None,
        description=(
            'Language code (e.g. "de") of the audio track an HLS master '
            "playlist with several audio renditions starts with: the proxy "
            "marks that rendition DEFAULT=YES and the others DEFAULT=NO. "
            "Unset, the playlist's own default is kept."
        ),
    )

    allow_hls_transcoding: bool = Field(
        default=False,
        description=(
            "Let Stremio's streaming server transcode HLS streams. Stremio Web "
            "has the server probe every stream, and an HLS source then goes "
            "through the server's converter, which re-encodes the video (on the "
            "production host too slow for 1080p). Off, the HLS proxy refuses "
            "the server's ffmpeg the stream's playlist, and Stremio Web plays "
            "it itself."
        ),
    )

    verify_streams: bool = Field(
        default=True,
        description=(
            "Check every resolved video URL before returning it (first bytes "
            "with the playback headers); error pages, HTML and broken HLS "
            "playlists are dropped instead of shown in Stremio. Off, only "
            "resolvers without a check of their own (SuperVideo) are checked."
        ),
    )
    verify_hls_segment: bool = Field(
        default=True,
        description=(
            "Before a StreamUp (filmpalast) HLS stream is offered, fetch the "
            "first bytes of one segment (4 s in total, at most one segment per "
            "stream, in parallel for all candidates). A 403, 404 or 410 drops "
            "the stream; a timeout or network error keeps it."
        ),
    )
    min_stream_size_mb: int = Field(
        default=20,
        ge=0,
        description=(
            "A resolved file smaller than this is dropped as a stub (an ad "
            "or a placeholder, not the film): the playback check measured its "
            "size. A playlist has no size, the content-type probe is not "
            "checked, and 0 turns the floor off."
        ),
    )
    probe_concurrency: int = Field(
        default=10,
        description="Max parallel hoster resolutions at stream time.",
    )
    max_probe_count: int = Field(
        default=50,
        description="Max streams to resolve at stream time (top-ranked first).",
    )
    max_links_per_hoster: int = Field(
        default=2,
        ge=0,
        description=(
            "Max links per hoster, language and source in the probe window, "
            "with an aggregate cap of twice this across sources. A site that "
            "lists dozens of links for the same hosters would otherwise fill "
            "max_probe_count with them and push out another site's link (a "
            "1080p stream without a quality label ranks below a flood of "
            "720p guesses). 0 keeps every link."
        ),
    )
    probe_stealth_timeout_seconds: float = Field(
        default=15.0,
        description=(
            "Timeout of a resolver's stream capture in the stealth browser "
            "(Patchright), in seconds: the embed page's navigation and "
            "Cloudflare challenge. The httpx plugins' Cloudflare fallback "
            "has its own budget."
        ),
    )
    resolve_target_count: int = Field(
        default=5,
        description=(
            "The answer goes out once this many hosters have a resolved "
            "video stream (resolutions still running are cancelled), even "
            "while plugins still search. 0: the answer waits until the "
            "search and every resolution are done (or the deadline)."
        ),
    )

    # Scored plugin selection (requires scoring.enabled=True)
    scoring_enabled: bool = Field(
        default=False,
        description="Use scoring to limit plugin selection per request.",
    )
    max_plugins_scored: int = Field(
        default=5,
        description="Top-N plugins when scoring is active.",
    )
    exploration_probability: float = Field(
        default=0.15,
        description="Chance to include a random mid-score plugin.",
    )


class VoeConfig(BaseModel):
    """VOE mirror-pool tuning (YAML section: voe.*).

    The resolver keeps a closed-world pool of official mirrors. These are the
    operational knobs; the timeouts and batch sizes stay in the resolver.
    """

    failure_cooldown_seconds: float = Field(
        default=3600.0,
        ge=60.0,
        le=86_400.0,
        description=(
            "How long a mirror that answered blocked (403/5xx, timeout) or "
            "that 404ed every id stays out of the active pool, in seconds."
        ),
    )
    discovery_window: int = Field(
        default=12,
        ge=1,
        le=50,
        description=(
            "How many mirror candidates a background discovery probes when "
            "the known mirrors fail."
        ),
    )
    embed_deadline_seconds: float = Field(
        default=5.0,
        ge=1.0,
        le=9.0,
        description=(
            "Soft deadline for fetching the embed and its mirrors, in "
            "seconds, before extraction and playback verification."
        ),
    )


@dataclass(frozen=True)
class ConfigSource:
    """Where ``load_config`` took a configuration from, for the startup log."""

    file: Path | None = None
    # Dotted YAML paths no field accepts (sorted); loading ignored them
    unknown_keys: tuple[str, ...] = ()
    # The changed values' dotted paths and the layer that set each one:
    # "defaults", "yaml", "env" or "cli"
    value_sources: dict[str, str] = field(default_factory=dict)
    # SCAVENGARR_<SECTION>_<KEY> names no key of the section has (sorted)
    unknown_env: tuple[str, ...] = ()
    # (flat alias, sectioned name) pairs set to different values; the alias won
    env_conflicts: tuple[tuple[str, str], ...] = ()


class AppConfig(BaseModel):
    """
    Canonical application configuration (validated, final).

    Note:
    - YAML is expected to be sectioned (plugins/http/playwright/logging/cache).
    - Environment variables are handled by EnvOverrides(BaseSettings) to allow strict
      precedence control (defaults < YAML < ENV < CLI) in load.py.
    """

    # Set by load_config(); not a setting, so no layer can change it
    _source: ConfigSource = PrivateAttr(default_factory=ConfigSource)

    @property
    def source(self) -> ConfigSource:
        """Where ``load_config`` took this configuration from."""
        return self._source

    # General
    app_name: str = Field(default="scavengarr", description="Application name.")
    environment: Environment = Field(
        default="dev",
        description="Runtime environment (affects defaults like log format).",
    )

    # Plugins (YAML section: plugins)
    plugins: PluginsConfig = Field(default_factory=PluginsConfig)
    plugin_dir: Path = Field(
        default=Path("./plugins"),
        validation_alias=AliasChoices(
            "plugin_dir",
            AliasPath("plugins", "plugin_dir"),
        ),
        description="Directory containing Python plugins.",
    )

    # Scoring (YAML section: scoring)
    scoring: ScoringConfig = Field(default_factory=ScoringConfig)

    # Metrics and tracing (YAML section: telemetry)
    telemetry: TelemetryConfig = Field(default_factory=TelemetryConfig)

    # The stall monitor (YAML section: watchdog)
    watchdog: WatchdogConfig = Field(default_factory=WatchdogConfig)

    # HTTP engine (YAML section: http.*)
    http_timeout_seconds: float = Field(
        default=30.0,
        validation_alias=AliasChoices(
            "http_timeout_seconds",
            AliasPath("http", "timeout_seconds"),
        ),
        description="Default HTTP timeout in seconds (used by scraping engine).",
    )
    http_timeout_resolve_seconds: float = Field(
        default=15.0,
        validation_alias=AliasChoices(
            "http_timeout_resolve_seconds",
            AliasPath("http", "timeout_resolve_seconds"),
        ),
        description="HTTP timeout for hoster resolution requests.",
    )
    http_follow_redirects: bool = Field(
        default=True,
        validation_alias=AliasChoices(
            "http_follow_redirects",
            AliasPath("http", "follow_redirects"),
        ),
        description="Whether HTTP client follows redirects.",
    )
    http_user_agent: str = Field(
        default=APP_USER_AGENT,
        validation_alias=AliasChoices(
            "http_user_agent",
            AliasPath("http", "user_agent"),
        ),
        description="User-Agent for outgoing HTTP requests.",
    )
    http_http2: bool = Field(
        default=False,
        validation_alias=AliasChoices(
            "http_http2",
            AliasPath("http", "http2"),
        ),
        description=(
            "Offer HTTP/2 on outgoing connections (several requests to one host "
            "share a connection). Off by default: not faster per se, measure it."
        ),
    )

    # Link validation toggle
    validate_download_links: bool = Field(
        default=True,
        description="Enable download link validation (HEAD requests)",
    )
    validation_timeout_seconds: float = Field(
        default=5.0,
        description="Timeout per link validation (seconds)",
    )
    validation_max_concurrent: int = Field(
        default=20,
        description="Max parallel link validations",
    )

    # Playwright (YAML section: playwright.*)
    playwright_headless: bool = Field(
        default=False,
        validation_alias=AliasChoices(
            "playwright_headless",
            AliasPath("playwright", "headless"),
        ),
        description=(
            "Run the browser headless. Default false: headful when a display "
            "(DISPLAY, e.g. Xvfb) exists, needed to pass Cloudflare Turnstile; "
            "falls back to headless with a warning when there is no display."
        ),
    )
    playwright_browser_fallback: bool = Field(
        default=True,
        validation_alias=AliasChoices(
            "playwright_browser_fallback",
            AliasPath("playwright", "browser_fallback"),
        ),
        description=(
            "Let httpx plugins load Cloudflare-challenged pages through the "
            "shared browser (at most 2 pages at a time). Disable on hosts "
            "without RAM headroom for the browser."
        ),
    )
    playwright_solver_url: str | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "playwright_solver_url",
            AliasPath("playwright", "solver_url"),
        ),
        description=(
            "Base URL of an optional Byparr/FlareSolverr sidecar "
            "(e.g. http://byparr:8191). Loads Cloudflare-challenged pages when "
            "the own browser fails, or alone when browser_fallback is false."
        ),
    )
    playwright_timeout_ms: int = Field(
        default=30_000,
        validation_alias=AliasChoices(
            "playwright_timeout_ms",
            AliasPath("playwright", "timeout_ms"),
        ),
        description=(
            "Default timeout of the Playwright plugins' pages in milliseconds: "
            "navigation and actions without an explicit one. The Cloudflare "
            "wait has its own 30 s."
        ),
    )

    # Logging (YAML section: logging.*)
    log_level: LogLevel = Field(
        default="INFO",
        validation_alias=AliasChoices(
            "log_level",
            AliasPath("logging", "level"),
        ),
        description="Log level.",
    )
    log_format: LogFormat | None = Field(
        default=None,
        validation_alias=AliasChoices(
            "log_format",
            AliasPath("logging", "format"),
        ),
        description=(
            "Log renderer format (console/json). If unset, derived from environment."
        ),
    )

    # TMDB API key (required for Stremio addon)
    tmdb_api_key: str | None = Field(
        default=None,
        description="TMDB API key for Stremio catalog and title lookup.",
    )

    # Stremio addon configuration (YAML section: stremio.*)
    stremio: StremioConfig = Field(default_factory=StremioConfig)

    # VOE mirror-pool tuning (YAML section: voe.*)
    voe: VoeConfig = Field(default_factory=VoeConfig)

    # Cache (disk-only placeholder) (YAML section: cache.*)
    cache: CacheConfig = Field(default_factory=CacheConfig)

    @field_validator("plugin_dir", mode="before")
    @classmethod
    def _validate_paths(cls, v: Any) -> Path:
        return _normalize_path(v)

    # Rate limiting (YAML section: http.*)
    rate_limit_requests_per_second: float = Field(
        default=5.0,
        validation_alias=AliasChoices(
            "rate_limit_requests_per_second",
            AliasPath("http", "rate_limit_rps"),
        ),
        description="Default per-domain rate limit (requests/second). 0 = unlimited.",
    )
    api_rate_limit_rpm: int = Field(
        default=120,
        validation_alias=AliasChoices(
            "api_rate_limit_rpm",
            AliasPath("http", "api_rate_limit_rpm"),
        ),
        description="API rate limit per IP (requests/minute). 0 = unlimited.",
    )

    # Adaptive rate limiting (YAML section: http.*)
    rate_limit_adaptive: bool = Field(
        default=True,
        validation_alias=AliasChoices(
            "rate_limit_adaptive",
            AliasPath("http", "rate_limit_adaptive"),
        ),
        description=(
            "Enable adaptive rate limiting per domain. Both steps are "
            "multiplicative: the rate grows by 10 % on success and halves "
            "on 429/503."
        ),
    )
    rate_limit_min_rps: float = Field(
        default=0.5,
        validation_alias=AliasChoices(
            "rate_limit_min_rps",
            AliasPath("http", "rate_limit_min_rps"),
        ),
        description="Minimum adaptive rate per domain (rps).",
    )
    rate_limit_max_rps: float = Field(
        default=50.0,
        validation_alias=AliasChoices(
            "rate_limit_max_rps",
            AliasPath("http", "rate_limit_max_rps"),
        ),
        description="Maximum adaptive rate per domain (rps).",
    )

    # Retry on 429/502/503/504 (YAML section: http.*)
    http_retry_max_attempts: int = Field(
        default=3,
        validation_alias=AliasChoices(
            "http_retry_max_attempts",
            AliasPath("http", "retry_max_attempts"),
        ),
        description="Max retry attempts on 429/502/503/504 responses. 0 = no retries.",
    )
    http_retry_backoff_base: float = Field(
        default=1.0,
        validation_alias=AliasChoices(
            "http_retry_backoff_base",
            AliasPath("http", "retry_backoff_base"),
        ),
        description="Base delay in seconds for exponential backoff.",
    )
    http_retry_max_backoff: float = Field(
        default=30.0,
        validation_alias=AliasChoices(
            "http_retry_max_backoff",
            AliasPath("http", "retry_max_backoff"),
        ),
        description="Maximum backoff delay in seconds.",
    )

    @field_validator("http_timeout_seconds", "http_timeout_resolve_seconds")
    @classmethod
    def _validate_http_timeout(cls, v: float) -> float:
        if v <= 0:
            raise ValueError("HTTP timeout must be > 0")
        return v

    @field_validator("playwright_timeout_ms")
    @classmethod
    def _validate_playwright_timeout(cls, v: int) -> int:
        if v <= 0:
            raise ValueError("playwright_timeout_ms must be > 0")
        return v

    @model_validator(mode="after")
    def _derive_defaults(self) -> "AppConfig":
        # Default log format: console in dev/test, json in prod.
        if self.log_format is None:
            self.log_format = "json" if self.environment == "prod" else "console"
        return self


class EnvOverrides(BaseSettings):
    """
    Environment-variable overrides (all optional).

    Intended usage:
    - load.py creates EnvOverrides() to read SCAVENGARR_* variables,
      converts to dict of set values, merges into YAML/defaults,
      then validates AppConfig.
    - These are the explicit flat names; every other setting is read as
      SCAVENGARR_<SECTION>_<KEY> by load.py (``_env_layer``), and a flat
      name wins over the sectioned name of the same key.

    Supported env var examples (flat, explicit):
    - SCAVENGARR_PLUGIN_DIR
    - SCAVENGARR_HTTP_TIMEOUT_SECONDS
    - SCAVENGARR_PLAYWRIGHT_HEADLESS
    - SCAVENGARR_LOG_LEVEL
    """

    model_config = SettingsConfigDict(
        env_prefix="SCAVENGARR_",
        extra="ignore",
        case_sensitive=False,
    )

    app_name: str | None = None
    environment: Environment | None = None

    plugin_dir: Path | None = None

    http_timeout_seconds: float | None = None
    http_timeout_resolve_seconds: float | None = None
    http_follow_redirects: bool | None = None
    http_user_agent: str | None = None
    http_http2: bool | None = None

    rate_limit_requests_per_second: float | None = None
    rate_limit_adaptive: bool | None = None
    rate_limit_min_rps: float | None = None
    rate_limit_max_rps: float | None = None
    api_rate_limit_rpm: int | None = None

    http_retry_max_attempts: int | None = None
    http_retry_backoff_base: float | None = None
    http_retry_max_backoff: float | None = None

    playwright_headless: bool | None = None
    playwright_browser_fallback: bool | None = None
    playwright_solver_url: str | None = None
    playwright_timeout_ms: int | None = None

    log_level: LogLevel | None = None
    log_format: LogFormat | None = None

    cache_dir: Path | None = None
    cache_ttl_seconds: int | None = None
    cache_backend: Literal["diskcache", "redis"] | None = None
    cache_redis_url: str | None = None
    cache_max_concurrent: int | None = None

    tmdb_api_key: str | None = None

    telemetry_tracing_endpoint: str | None = None

    # Scoring env overrides (flat)
    scoring_enabled: bool | None = None
    scoring_w_health: float | None = None
    scoring_w_search: float | None = None

    @field_validator("plugin_dir", "cache_dir", mode="before")
    @classmethod
    def _validate_paths(cls, v: Any) -> Any:
        if v is None:
            return None
        return _normalize_path(v)

    def to_update_dict(self) -> dict[str, Any]:
        """
        Return only values that were actually provided (non-None), for merging.
        """
        data = self.model_dump(exclude_none=True)
        # Map flat scoring env vars into the scoring section.
        scoring: dict[str, Any] = {}
        for key in ("scoring_enabled", "scoring_w_health", "scoring_w_search"):
            if key in data:
                section_key = key.removeprefix("scoring_")
                scoring[section_key] = data.pop(key)
        if scoring:
            data.setdefault("scoring", {})
            data["scoring"].update(scoring)
        return data
