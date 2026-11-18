import unittest

from app.community_campaign import _campaign_code_from_start_text


class CampaignDeepLinkTests(unittest.TestCase):
    def test_standard_campaign_start_payload(self):
        self.assertEqual(
            _campaign_code_from_start_text("/start camp_5946KGrNxA"),
            "5946KGrNxA",
        )

    def test_bot_addressed_start_payload(self):
        self.assertEqual(
            _campaign_code_from_start_text("/start@NOYRAAIBot camp_5946KGrNxA"),
            "5946KGrNxA",
        )

    def test_regular_start_has_no_campaign_code(self):
        self.assertIsNone(_campaign_code_from_start_text("/start"))

    def test_non_campaign_payload_has_no_campaign_code(self):
        self.assertIsNone(_campaign_code_from_start_text("/start ref_123456"))

    def test_invalid_campaign_code_is_rejected(self):
        self.assertIsNone(_campaign_code_from_start_text("/start camp_bad!"))


if __name__ == "__main__":
    unittest.main()
