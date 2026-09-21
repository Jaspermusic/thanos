"""Coverage for the production-startup safety check (`main._check_production_config`):
refuses to boot with the placeholder JWT secret once `environment=production`.
"""

from __future__ import annotations

import pytest

from app.config import settings
from app.main import DEFAULT_SECRET_KEY, _check_production_config


def test_noop_outside_production(monkeypatch):
    monkeypatch.setattr(settings, "environment", "development")
    monkeypatch.setattr(settings, "secret_key", DEFAULT_SECRET_KEY)
    _check_production_config()  # must not raise


def test_refuses_default_secret_key_in_production(monkeypatch):
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "secret_key", DEFAULT_SECRET_KEY)
    with pytest.raises(RuntimeError, match="THANOS_SECRET_KEY"):
        _check_production_config()


def test_allows_production_with_real_secret_key(monkeypatch):
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "secret_key", "a-real-randomly-generated-secret")
    _check_production_config()  # must not raise
