import pytest

pytest_plugins = ("pytest_asyncio",)


@pytest.fixture(autouse=True)
def _clear_caches():
    from app.integrations.xui_api import (
        _cookie_cache,
        _csrf_cache,
        _prefix_cache,
        _fallback_cookie_servers,
        _inbound_map_cache,
        _sub_settings_cache,
    )
    from app.services.config_service import invalidate_xui_cache
    _cookie_cache.clear()
    _csrf_cache.clear()
    _prefix_cache.clear()
    _fallback_cookie_servers.clear()
    _inbound_map_cache.clear()
    _sub_settings_cache.clear()
    invalidate_xui_cache()
