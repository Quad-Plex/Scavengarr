"""Tests for the voe mirror-pool settings."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from scavengarr.infrastructure.config.schema import AppConfig, VoeConfig


class TestVoeConfig:
    def test_defaults(self) -> None:
        config = VoeConfig()

        assert config.failure_cooldown_seconds == 3600.0
        assert config.discovery_window == 12
        assert config.embed_deadline_seconds == 5.0

    @pytest.mark.parametrize(
        "values",
        [
            {"failure_cooldown_seconds": 59.0},
            {"failure_cooldown_seconds": 86_401.0},
            {"discovery_window": 0},
            {"discovery_window": 51},
            {"embed_deadline_seconds": 0.5},
            {"embed_deadline_seconds": 10.0},
        ],
    )
    def test_bounds(self, values: dict[str, object]) -> None:
        with pytest.raises(ValidationError):
            VoeConfig(**values)

    def test_yaml_section(self) -> None:
        config = AppConfig(voe={"failure_cooldown_seconds": 120.0})

        assert config.voe.failure_cooldown_seconds == 120.0
        assert config.voe.discovery_window == 12
