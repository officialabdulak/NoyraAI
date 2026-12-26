from __future__ import annotations

import unittest
from unittest.mock import AsyncMock

from app import x_comments
from app.rss import RssClient


class XCommentConfigurationTests(unittest.TestCase):
    def test_service_ids_prices_and_limits(self):
        self.assertEqual(x_comments.service_id("random"), 6880)
        self.assertEqual(x_comments.service_id("custom"), 6881)
        self.assertEqual(x_comments.unit_price("random"), 25)
        self.assertEqual(x_comments.unit_price("custom"), 30)
        self.assertEqual(x_comments.minimum("random"), 20)
        self.assertEqual(x_comments.minimum("custom"), 10)
        self.assertEqual(x_comments.COMMENTS_MAX, 1000)


class RssCustomCommentsPayloadTests(unittest.IsolatedAsyncioTestCase):
    async def test_custom_comments_are_sent_newline_separated(self):
        client = RssClient()
        client.request = AsyncMock(return_value={"order": 12345})

        result = await client.add_comment_order(
            6881, "https://x.com/example/status/123", 2,
            ["First comment", "Second comment"],
        )

        self.assertEqual(result, {"order": 12345})
        client.request.assert_awaited_once_with(
            "add", service=6881, link="https://x.com/example/status/123",
            quantity=2, comments="First comment\nSecond comment",
        )

    async def test_random_order_omits_custom_comments_field(self):
        client = RssClient()
        client.request = AsyncMock(return_value={"order": 12346})

        await client.add_comment_order(
            6880, "https://x.com/example/status/123", 20,
        )

        client.request.assert_awaited_once_with(
            "add", service=6880, link="https://x.com/example/status/123",
            quantity=20,
        )

    async def test_custom_count_must_match_quantity(self):
        client = RssClient()
        with self.assertRaises(ValueError):
            await client.add_comment_order(
                6881, "https://x.com/example/status/123", 2, ["Only one"],
            )


if __name__ == "__main__":
    unittest.main()
