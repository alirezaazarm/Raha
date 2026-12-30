from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.notifications import (
    broadcast,
    build_joined_filter,
    create_broadcast_job,
    resolve_broadcast_targets,
    run_broadcast_job,
)


class _AsyncCursor:
    def __init__(self, items):
        self._items = list(items)

    def __aiter__(self):
        self._idx = 0
        return self

    async def __anext__(self):
        if self._idx >= len(self._items):
            raise StopAsyncIteration
        item = self._items[self._idx]
        self._idx += 1
        return item


class TestJoinedDateFilter:
    def test_preset_1d_7d_30d(self):
        for preset, min_days in (("1d", 0.9), ("7d", 6.9), ("30d", 29.9)):
            q = build_joined_filter(joined_preset=preset)
            assert "created_at" in q
            since = q["created_at"]["$gte"]
            delta_days = (datetime.now(timezone.utc) - since).total_seconds() / 86400
            assert min_days <= delta_days <= min_days + 0.2

    def test_custom_date_range_inclusive_end_of_day(self):
        q = build_joined_filter(joined_from="2026-12-01", joined_to="2026-12-10")
        assert q["created_at"]["$gte"] == datetime(2026, 12, 1, 0, 0, 0, tzinfo=timezone.utc)
        assert q["created_at"]["$lte"] == datetime(2026, 12, 10, 23, 59, 59, 999999, tzinfo=timezone.utc)

    def test_empty_returns_empty_dict(self):
        assert build_joined_filter() == {}


class TestResolveBroadcastTargets:
    @pytest.mark.asyncio
    async def test_joined_range_passes_created_at_query(self):
        db = MagicMock()
        captured = {}

        def fake_find(query, proj):
            captured["query"] = query
            return _AsyncCursor([{"telegram_id": 101}, {"telegram_id": 202}])

        db.users.find.side_effect = fake_find
        ids = await resolve_broadcast_targets(
            db, "joined_range", joined_from="2026-12-01", joined_to="2026-12-05"
        )
        assert ids == [101, 202]
        assert "$gte" in captured["query"]["created_at"]
        assert "$lte" in captured["query"]["created_at"]

    @pytest.mark.asyncio
    async def test_active_configs_queries_xui_not_loans(self):
        db = MagicMock()
        db.loans.find.side_effect = AssertionError("Should not query db.loans for active_configs")
        settings = MagicMock()
        settings.get_enabled_servers.return_value = [{"name": "s1"}]

        mock_xui = AsyncMock()
        mock_xui.get_client_info.return_value = [
            {"email": "111-a", "enable": True},
            {"email": "222-b", "enable": False},
            {"email": "333-c", "enable": True},
        ]

        with patch("app.services.notifications.build_xui_client", return_value=mock_xui):
            ids = await resolve_broadcast_targets(db, "active_configs", settings=settings)

        assert set(ids) == {111, 333}

    @pytest.mark.asyncio
    async def test_invalid_target_raises(self):
        db = MagicMock()
        with pytest.raises(ValueError, match="Unknown broadcast target"):
            await resolve_broadcast_targets(db, "bogus")


class TestBroadcastAccuracyAndJobs:
    @pytest.mark.asyncio
    async def test_counts_telegram_failures_accurately(self):
        db = MagicMock()
        db.users.update_one = AsyncMock()

        async def fake_send(_client, _tok, tid, _text):
            return tid == 1

        with patch("app.services.notifications._send_telegram_pooled", side_effect=fake_send):
            res = await broadcast(
                db,
                "fake-token",
                title="Test",
                message="Hello",
                target="all",
                target_ids=[1, 2, 3],
                send_as_notification=False,
                send_via_telegram=True,
            )

        assert res == {
            "sent": 1,
            "failed": 2,
            "total": 3,
            "telegram_sent": 1,
            "telegram_failed": 2,
        }

    @pytest.mark.asyncio
    async def test_background_job_persists_completion(self):
        db = MagicMock()
        db.broadcast_jobs.insert_one = AsyncMock()
        db.broadcast_jobs.update_one = AsyncMock()
        db.users.update_one = AsyncMock()
        db.users.find_one = AsyncMock(return_value={"notifications": []})

        job = await create_broadcast_job(
            db,
            title="Notice",
            message="Hi",
            target="joined_range",
            total=2,
            send_as_notification=True,
            send_via_telegram=False,
            joined_preset="7d",
        )
        assert job["status"] == "running"
        assert job["total"] == 2

        await run_broadcast_job(
            db,
            None,
            job["job_id"],
            title="Notice",
            message="Hi",
            target="joined_range",
            target_ids=[10, 20],
            send_as_notification=True,
            send_via_telegram=False,
        )
        last_update = db.broadcast_jobs.update_one.await_args_list[-1]
        assert last_update.args[0] == {"job_id": job["job_id"]}
        assert last_update.args[1]["$set"]["status"] == "completed"
        assert last_update.args[1]["$set"]["sent"] == 2
        assert last_update.args[1]["$set"]["failed"] == 0
