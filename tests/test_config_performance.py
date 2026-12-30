import asyncio
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config import Settings
from app.integrations import xui_api
from app.integrations.xui_api import AsyncXUIClient
from app.services.config_service import ConfigService, invalidate_xui_cache

SAMPLE_SERVER = {
    "name": "perf-s1",
    "url": "https://perf.example.com:2053",
    "api_token": "tok",
    "inbound_id": 1,
    "status": "enabled",
}


class TestConfigPerformance:
    def setup_method(self):
        invalidate_xui_cache()
        xui_api._inbound_map_cache.clear()
        xui_api._sub_settings_cache.clear()

    @pytest.mark.asyncio
    async def test_find_client_by_email_uses_direct_endpoint(self):
        settings = MagicMock(spec=Settings)
        settings.get_enabled_servers.return_value = [SAMPLE_SERVER]

        mock_xui = AsyncMock()
        mock_xui.get_client_by_email.return_value = {
            "id": "uuid-fast",
            "email": "123-fast",
            "enable": True,
            "totalGB": 5 * 1024**3,
            "expiryTime": 0,
            "inboundIds": [1],
            "subId": "sub1",
            "traffic": {"up": 0, "down": 0},
        }
        db = AsyncMock()

        with patch("app.services.config_service.build_xui_client", return_value=mock_xui):
            svc = ConfigService(db, settings)
            client, server = await svc.find_client_by_email("123-fast")

        assert client is not None
        assert client["uuid"] == "uuid-fast"
        assert server["name"] == "perf-s1"
        mock_xui.get_client_by_email.assert_awaited_once_with("123-fast")
        mock_xui.get_client_info.assert_not_called()

    @pytest.mark.asyncio
    async def test_shared_client_cache_persists_across_instances(self):
        settings = MagicMock(spec=Settings)
        db = AsyncMock()
        mock_xui = AsyncMock()
        mock_xui.base_url = "https://perf-cache.example.com:2053"
        mock_xui.get_client_info.return_value = [{"uuid": "u1", "email": "1-a"}]

        svc1 = ConfigService(db, settings)
        svc2 = ConfigService(db, settings)

        first = await svc1._get_clients_cached(mock_xui)
        second = await svc2._get_clients_cached(mock_xui)

        assert first == second
        mock_xui.get_client_info.assert_awaited_once()

        invalidate_xui_cache(mock_xui.base_url)
        await svc2._get_clients_cached(mock_xui)
        assert mock_xui.get_client_info.await_count == 2

    @pytest.mark.asyncio
    async def test_pooled_http_client_is_reused_per_server(self):
        xui1 = AsyncXUIClient(base_url="https://pool.example.com:2053", api_token="t")
        xui2 = AsyncXUIClient(base_url="https://pool.example.com:2053", api_token="t")

        c1 = xui1._get_pooled_client()
        c2 = xui2._get_pooled_client()
        assert c1 is c2
        assert not c1.is_closed

    @pytest.mark.asyncio
    async def test_inbound_map_and_sub_settings_cached_across_instances(self):
        url = "https://cache-meta.example.com:2053"
        xui1 = AsyncXUIClient(base_url=url, api_token="t")
        xui2 = AsyncXUIClient(base_url=url, api_token="t")

        fake_ib_resp = MagicMock(status_code=200)
        fake_ib_resp.json.return_value = {"obj": [{"id": 1, "remark": "Main"}]}
        fake_set_resp = MagicMock(status_code=200)
        fake_set_resp.json.return_value = {"success": True, "obj": {"subPort": 2096}}

        with patch.object(xui1, "_request", AsyncMock(side_effect=[fake_ib_resp, fake_set_resp])) as r1, \
             patch.object(xui2, "_request", AsyncMock()) as r2:
            m1 = await xui1.get_inbound_map()
            await xui1._ensure_sub_settings()
            m2 = await xui2.get_inbound_map()
            await xui2._ensure_sub_settings()

        assert m1 == m2 == {1: {"id": 1, "remark": "Main"}}
        assert xui2._panel_settings == {"subPort": 2096}
        assert r1.await_count == 2
        r2.assert_not_called()

    @pytest.mark.asyncio
    async def test_create_config_runs_post_create_calls_concurrently(self):
        settings = MagicMock(spec=Settings)
        settings.get_enabled_servers.return_value = [SAMPLE_SERVER]

        mock_xui = AsyncMock()
        mock_xui.base_url = SAMPLE_SERVER["url"]
        mock_xui.add_client_to_inbounds.return_value = {"success": True}

        async def slow_inbound_map():
            await asyncio.sleep(0.08)
            return {1: {"id": 1, "remark": "Main"}}

        async def slow_sub_link(_sub_id):
            await asyncio.sleep(0.08)
            return "https://sub.example.com/abc"

        mock_xui.get_inbound_map.side_effect = slow_inbound_map
        mock_xui.build_subscription_link.side_effect = slow_sub_link

        db = AsyncMock()
        db.settings.find_one.return_value = {"inbound_ids": [1]}

        with patch("app.services.config_service.build_xui_client", return_value=mock_xui):
            svc = ConfigService(db, settings)
            t0 = time.monotonic()
            resp = await svc.create_config(
                telegram_id=12345,
                name="speed",
                total_gb=1.0,
                duration_days=30,
            )
            elapsed = time.monotonic() - t0

        assert resp.subscription_link == "https://sub.example.com/abc"
        assert resp.inbound_names == ["Main"]
        # Concurrent calls (~0.08s) must be noticeably faster than sequential (~0.16s).
        assert elapsed < 0.14
