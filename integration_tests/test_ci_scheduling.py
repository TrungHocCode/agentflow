"""CI-P8 real-adapter gates on explicitly disposable PostgreSQL/Redis targets only."""

import asyncio
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4
from unittest.mock import AsyncMock, MagicMock

from integration_tests.environment import require_integration_environment

require_integration_environment()

from alembic import command
from alembic.config import Config
from sqlalchemy import text

from app.db.init_db import init_tables, seed_defaults
from app.db.postgres_client import AsyncSessionLocal, engine
from app.db.redis_client import close_redis_connection
from app.infrastructure.postgres.catalog_repository import PostgresCatalogRepository
from app.infrastructure.postgres.intelligence_repository import PostgresIntelligenceRepository
from app.infrastructure.postgres.intelligence_schedule_repository import PostgresScheduleRepository
from app.infrastructure.postgres.workflow_repository import PostgresWorkflowRepository
from app.modules.competitive_intelligence.models import CreateWatchlist
from app.modules.competitive_intelligence.scheduling_service import SchedulingService
from app.modules.competitive_intelligence.service import IntelligenceService
from app.modules.runs.models import RunDocument
from app.modules.workflows.contract import normalize_workflow_definition
from app.modules.workflows.validator import validate_workflow_references
from app.shared.errors import ConflictError

NOW = datetime(2026, 10, 9, tzinfo=timezone.utc)


def setUpModule() -> None:
    asyncio.run(init_tables())
    asyncio.run(seed_defaults())


class TestCIRealScheduling(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.owner = str(uuid4())
        self.session = AsyncSessionLocal()
        self.addAsyncCleanup(self.cleanup)
        self.repository = PostgresScheduleRepository()
        workflow_repo = PostgresWorkflowRepository(self.session)
        catalog = PostgresCatalogRepository(self.session)
        definition = await validate_workflow_references(normalize_workflow_definition({"tasks": [
            {"id": 1, "task_key": "collect", "node": "source_researcher", "tool_names": ["news_crawler"],
             "description": "Collect", "status": "pending"}]}), catalog)
        workflow = await workflow_repo.create("CI schedule fixture", None, self.owner, definition)
        self.version = workflow.version_id
        intelligence = IntelligenceService(PostgresIntelligenceRepository(), MagicMock())
        self.service = SchedulingService(self.repository, intelligence)
        request = CreateWatchlist.model_validate({"name": "Scheduled competitors", "config": {
            "goal": "Assess pricing changes", "dimensions": ["pricing"],
            "workflow_version_id": self.version,
            "comparison_criteria": [{"field": "price", "objective": "SMB affordability"}],
            "products": [{"name": "Ours", "kind": "own", "official_website": "https://ours.invalid/"},
                         {"name": "Rival", "kind": "competitor", "official_website": "https://rival.invalid/",
                          "sources": [{"url": "https://rival.invalid/pricing", "kind": "pricing"}]}]}})
        self.watchlist = await intelligence.create(request, self.owner)

    async def cleanup(self) -> None:
        await self.session.close()
        await close_redis_connection()
        await engine.dispose()

    async def test_schedule_crud_and_single_winner_claim(self) -> None:
        from app.modules.competitive_intelligence.schedule_contracts import CreateSchedule, UpdateSchedule
        created = await self.repository.create_schedule(
            str(self.watchlist.id), self.owner, "daily", "UTC", "08:00", None, NOW - timedelta(hours=2))
        self.assertGreater(created.next_due_at, NOW)
        # Simulate time passing: move the pointer into the past, then claim.
        async with AsyncSessionLocal() as session:
            async with session.begin():
                await session.execute(text("UPDATE ci_schedules SET next_due_at=:due WHERE id=:id"),
                                      {"due": NOW - timedelta(minutes=5), "id": str(created.id)})
        other = PostgresScheduleRepository()
        first, second = await asyncio.gather(
            self.repository.claim_due(NOW), other.claim_due(NOW))
        mine = [row for row in first if str(row.id) == str(created.id)]
        theirs = [row for row in second if str(row.id) == str(created.id)]
        self.assertEqual(len(mine) + len(theirs), 1)
        advanced = await self.repository.advance(str(created.id), self.owner, NOW)
        self.assertGreater(advanced.next_due_at, NOW)
        updated = await self.service.update_schedule(
            str(created.id), str(self.watchlist.id), self.owner,
            UpdateSchedule(active=False), NOW)
        self.assertFalse(updated.active)
        self.assertEqual(await self.repository.claim_due(NOW + timedelta(days=30)), [])

    async def _due_schedule(self):
        """Create one due schedule and deactivate this owner's other schedules."""
        schedule = await self.repository.create_schedule(
            str(self.watchlist.id), self.owner, "daily", "UTC", "08:00", None, NOW)
        async with AsyncSessionLocal() as session:
            async with session.begin():
                await session.execute(
                    text("UPDATE ci_schedules SET active=false WHERE owner_id=:owner"),
                    {"owner": self.owner},
                )
                await session.execute(
                    text("UPDATE ci_schedules SET active=true, next_due_at=:due WHERE id=:id"),
                    {"due": NOW - timedelta(minutes=5), "id": str(schedule.id)},
                )
        return schedule

    async def test_tick_fires_once_then_skips_overlap_and_blocks_unapproved(self) -> None:
        approved = self.watchlist.model_copy(update={
            "current_revision": self.watchlist.current_revision.model_copy(
                update={"approval_status": "approved"}),
        })
        run = RunDocument(run_id=str(uuid4()), flow_id="f", user_id=self.owner,
                          workflow_version_id=self.version, status="queued", plan=[])
        intelligence = AsyncMock()
        intelligence.get = AsyncMock(return_value=approved)
        intelligence.start = AsyncMock(return_value=run)
        self.service.intelligence = intelligence

        schedule = await self._due_schedule()
        reports = await self.service.tick(NOW)
        self.assertEqual(reports, [{"schedule_id": str(schedule.id), "outcome": "fired",
                                    "run_id": run.run_id}])
        intelligence.start.assert_awaited_once()
        self.assertEqual(await self.service.tick(NOW), [])

        schedule = await self._due_schedule()
        intelligence.start = AsyncMock(side_effect=ConflictError(
            "Active run.", code="watchlist_run_active"))
        reports = await self.service.tick(NOW)
        self.assertEqual(reports[0]["outcome"], "skipped")
        self.assertIn("already active", reports[0]["reason"])

        schedule = await self._due_schedule()
        intelligence.get = AsyncMock(return_value=self.watchlist)
        intelligence.start = AsyncMock()
        reports = await self.service.tick(NOW)
        self.assertEqual(reports[0]["outcome"], "blocked")
        self.assertIn("not approved", reports[0]["reason"])
        intelligence.start.assert_not_awaited()

    async def test_notifications_round_trip_and_isolation(self) -> None:
        stored = await self.repository.notify(self.owner, "schedule_fired", "Run started.",
                                              "Occurrence 20261009.", str(self.watchlist.id))
        items, unread, total = await self.service.list_notifications(self.owner, 50, False)
        self.assertEqual((len(items), unread, total), (1, 1, 1))
        read = await self.service.mark_notification_read(str(stored.id), self.owner, NOW)
        self.assertIsNotNone(read.read_at)
        items, unread, total = await self.service.list_notifications(self.owner, 50, True)
        self.assertEqual((len(items), unread), (0, 0))
        with self.assertRaises(Exception):
            await self.service.mark_notification_read(str(stored.id), str(uuid4()), NOW)

    async def test_legacy_schema_upgrade_adds_scheduling(self) -> None:
        schema = "ci_sched_" + uuid4().hex
        backend = Path(__file__).resolve().parents[1] / "backend"
        def migrate(connection, target: str) -> None:
            config = Config(str(backend.parent / "alembic.ini"))
            config.set_main_option("script_location", str(backend / "alembic"))
            config.attributes["connection"] = connection
            command.upgrade(config, target)
        async with engine.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        try:
            async with engine.begin() as connection:
                await connection.execute(text(f'SET LOCAL search_path TO "{schema}"'))
                await connection.run_sync(lambda conn: migrate(conn, "0010_ci_comparison_promotion"))
                await connection.run_sync(lambda conn: migrate(conn, "head"))
                tables = (await connection.execute(text(
                    "SELECT tablename FROM pg_tables WHERE schemaname=:schema"), {"schema": schema})
                    ).scalars().all()
                self.assertIn("ci_schedules", tables)
                self.assertIn("ci_notifications", tables)
                version = await connection.scalar(text("SELECT version_num FROM alembic_version"))
                self.assertEqual(version, "0015_ci_price_notification")
        finally:
            async with engine.begin() as connection:
                await connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
