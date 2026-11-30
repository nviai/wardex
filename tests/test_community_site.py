# SPDX-License-Identifier: Apache-2.0
"""Wardex keeps the upstream omlx.ai community site off unless opted in."""

import asyncio

import pytest
from fastapi import HTTPException

from wardex.admin import routes
from wardex.admin.community import ENV_VAR, community_site_enabled


@pytest.mark.parametrize("value", ["", "0", "false", "no"])
def test_off_by_default(monkeypatch, value):
    monkeypatch.setenv(ENV_VAR, value)
    assert community_site_enabled() is False


def test_off_when_unset(monkeypatch):
    monkeypatch.delenv(ENV_VAR, raising=False)
    assert community_site_enabled() is False


@pytest.mark.parametrize("value", ["1", "true", "YES", "on"])
def test_opt_in(monkeypatch, value):
    monkeypatch.setenv(ENV_VAR, value)
    assert community_site_enabled() is True


def test_lookups_never_reach_the_network_when_off(monkeypatch):
    monkeypatch.delenv(ENV_VAR, raising=False)

    def boom(*args, **kwargs):
        raise AssertionError("omlx.ai must not be contacted")

    monkeypatch.setattr(routes.requests, "get", boom)
    with pytest.raises(HTTPException) as err:
        asyncio.run(routes._fetch_omlx_ai("https://omlx.ai/api/benchmarks/x"))
    assert err.value.status_code == 503
    with pytest.raises(HTTPException) as err:
        asyncio.run(routes.refresh_presets(is_admin=True))
    assert err.value.status_code == 503


def test_device_info_hides_owner_hash_when_off(monkeypatch):
    monkeypatch.delenv(ENV_VAR, raising=False)
    monkeypatch.setattr(routes, "get_io_platform_uuid", lambda: "UUID-1234")
    info = asyncio.run(routes.get_device_info(is_admin=True))
    assert info["community_site"] is False
    assert info["owner_hash"] is None
