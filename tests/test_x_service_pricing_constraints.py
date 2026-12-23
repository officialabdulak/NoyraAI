import unittest
from unittest.mock import AsyncMock, patch

from app import bookmarks, likes, repost


class LegacyXServicePricingConstraintMigrationTests(unittest.IsolatedAsyncioTestCase):
    async def _assert_legacy_constraint_removed(self, module, table):
        fake_db = type("FakeDB", (), {"execute": AsyncMock()})()
        with patch.object(module, "pool", return_value=fake_db):
            await module.ensure_schema()

        statements = [call.args[0] for call in fake_db.execute.await_args_list]
        self.assertTrue(
            any(
                f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {table}_check" in sql
                for sql in statements
            ),
            f"{table} must remove its legacy fixed-price CHECK constraint",
        )
        self.assertTrue(
            any(
                f"ADD CONSTRAINT {table}_credits_check CHECK (credits > 0)" in sql
                for sql in statements
            ),
            f"{table} must retain positive-credit validation",
        )

    async def test_likes_schema_removes_fixed_regular_rate_constraint(self):
        await self._assert_legacy_constraint_removed(likes, "x_likes_orders")

    async def test_bookmarks_schema_removes_fixed_regular_rate_constraint(self):
        await self._assert_legacy_constraint_removed(bookmarks, "x_bookmarks_orders")

    async def test_reposts_schema_removes_fixed_regular_rate_constraint(self):
        await self._assert_legacy_constraint_removed(repost, "x_repost_orders")


if __name__ == "__main__":
    unittest.main()
