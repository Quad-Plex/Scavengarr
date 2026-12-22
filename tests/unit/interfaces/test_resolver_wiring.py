"""Tests for the hoster resolvers the composition registers."""

from __future__ import annotations

import inspect
from pathlib import Path
from typing import cast

import httpx
import pytest

from scavengarr.infrastructure.browser.clearance_store import ClearanceStore
from scavengarr.infrastructure.browser.stealth_pool import StealthPool
from scavengarr.infrastructure.config import load_config
from scavengarr.infrastructure.hoster_resolvers.generic_ddl import (
    ALL_DDL_CONFIGS,
    GenericDDLResolver,
)
from scavengarr.infrastructure.hoster_resolvers.voe import VoePoolConfig
from scavengarr.infrastructure.hoster_resolvers.xfs import ALL_XFS_CONFIGS, XFSResolver
from scavengarr.infrastructure.plugins.httpx_base import HttpxPluginBase
from scavengarr.infrastructure.plugins.playwright_base import PlaywrightPluginBase
from scavengarr.interfaces.app import create_app
from scavengarr.interfaces.app_state import AppState
from scavengarr.interfaces.composition import build_hoster_resolvers


def _generic(resolver: object) -> bool:
    return isinstance(resolver, XFSResolver | GenericDDLResolver)


async def test_every_xfs_and_ddl_config_is_registered() -> None:
    async with httpx.AsyncClient() as client:
        resolvers = build_hoster_resolvers(client, None)

    xfs = [r.name for r in resolvers if isinstance(r, XFSResolver)]
    ddl = [r.name for r in resolvers if isinstance(r, GenericDDLResolver)]
    assert xfs == [config.name for config in ALL_XFS_CONFIGS]
    assert ddl == [config.name for config in ALL_DDL_CONFIGS]


async def test_the_specific_resolvers_come_before_the_generic_ones() -> None:
    """A domain two resolvers claim stays with the first one registered."""
    async with httpx.AsyncClient() as client:
        resolvers = build_hoster_resolvers(client, None)

    kinds = [_generic(r) for r in resolvers]
    assert kinds == sorted(kinds)
    assert not kinds[0]


async def test_no_two_resolvers_share_a_name() -> None:
    async with httpx.AsyncClient() as client:
        names = [r.name for r in build_hoster_resolvers(client, None)]

    assert len(names) == len(set(names))


async def test_every_resolver_that_captures_gets_the_stealth_pool() -> None:
    pool = cast(StealthPool, object())
    async with httpx.AsyncClient() as client:
        resolvers = build_hoster_resolvers(client, pool)

    capturing = [
        r
        for r in resolvers
        if "stealth_pool" in inspect.signature(type(r).__init__).parameters
    ]
    assert {r.name for r in capturing} >= {
        "filemoon",
        "doodstream",
        "supervideo",
        "vixeo",
    }
    assert all(getattr(r, "_stealth_pool", None) is pool for r in capturing)


async def test_filemoon_reads_the_kept_capture_state() -> None:
    """Its captcha pass tells Filemoon a cold capture (row 121)."""
    pool = cast(StealthPool, object())
    store = cast(ClearanceStore, object())
    async with httpx.AsyncClient() as client:
        resolvers = build_hoster_resolvers(client, pool, clearance_store=store)

    (filemoon,) = [r for r in resolvers if r.name == "filemoon"]
    assert getattr(filemoon, "_clearance_store", None) is store


async def test_the_registry_playback_check_can_replace_resolver_cdn_checks() -> None:
    """With verify_streams on, the registry's playback check is the only
    CDN check; resolvers with their own HEAD skip it."""
    async with httpx.AsyncClient() as client:
        resolvers = build_hoster_resolvers(client, None, resolver_cdn_precheck=False)

    by_name = {r.name: r for r in resolvers}
    for name in ("voe", "streamtape", "upns", "rpmplay", "mediathek", "vidhide"):
        assert getattr(by_name[name], "cdn_precheck", None) is False


_PLUGIN_GLOBALS: tuple[tuple[type, str], ...] = (
    (HttpxPluginBase, "_shared_http_client"),
    (HttpxPluginBase, "_cache"),
    (HttpxPluginBase, "_browser_fetcher"),
    (PlaywrightPluginBase, "_clearance_store"),
    (PlaywrightPluginBase, "_page_timeout_ms"),
)


@pytest.mark.parametrize("verify_streams", [True, False])
async def test_lifespan_wires_verify_streams_to_the_resolver_precheck(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verify_streams: bool
) -> None:
    for base, name in _PLUGIN_GLOBALS:
        monkeypatch.setattr(base, name, getattr(base, name))

    async def _no_warmup(_pool: StealthPool) -> None:
        return None

    monkeypatch.setattr(StealthPool, "warmup", _no_warmup)
    plugins = tmp_path / "plugins"
    plugins.mkdir()
    config = load_config(
        cli_overrides={
            "plugin_dir": plugins,
            "cache_dir": tmp_path / "cache",
            "scoring": {"enabled": False},
            "stremio": {"verify_streams": verify_streams},
        }
    )
    app = create_app(config)
    async with app.router.lifespan_context(app):
        registry = cast(AppState, app.state).hoster_resolver_registry
        assert registry._verify_playback is verify_streams
        for name in ("voe", "streamtape", "upns", "rpmplay", "mediathek", "vidhide"):
            assert registry._resolvers[name].cdn_precheck is not verify_streams


async def test_voe_reads_the_mirror_cache_and_config() -> None:
    cache = cast(object, object())
    settings = VoePoolConfig(discovery_window=7)
    async with httpx.AsyncClient() as client:
        resolvers = build_hoster_resolvers(
            client, None, cache=cache, voe_config=settings
        )

    (voe,) = [r for r in resolvers if r.name == "voe"]
    assert getattr(voe, "_cache", None) is cache
    assert getattr(voe, "_settings", None) is settings
