"""Tests for InputEvidenceFingerprint serialization and verification."""
import unittest
from datetime import date

from nooshare_core.backtest.historical_runtime.manifest import InputEvidenceFingerprint


class TestInputEvidenceFingerprint(unittest.TestCase):
    """Verify fingerprint serialization, deserialization, and verification."""

    def test_to_dict_and_from_dict_roundtrip(self):
        """Fingerprint survives to_dict -> from_dict round-trip."""
        fp = InputEvidenceFingerprint(
            source_product="daily_bar",
            listing_id="000001.XSHE",
            date_range=(date(2024, 1, 1), date(2024, 12, 31)),
            row_count=244,
            content_hash="abc123def456",
        )
        fp_dict = fp.to_dict()
        reconstructed = InputEvidenceFingerprint.from_dict(fp_dict)
        self.assertEqual(reconstructed, fp)
        self.assertEqual(reconstructed.to_dict(), fp_dict)

    def test_from_dict_with_list_date_range(self):
        """from_dict accepts date_range as list of ISO strings."""
        fp_dict = {
            "source_product": "daily_bar",
            "listing_id": "600000.XSHG",
            "date_range": ["2024-01-01", "2024-06-30"],
            "row_count": 120,
            "content_hash": "xyz789",
        }
        fp = InputEvidenceFingerprint.from_dict(fp_dict)
        self.assertEqual(fp.source_product, "daily_bar")
        self.assertEqual(fp.listing_id, "600000.XSHG")
        self.assertEqual(fp.date_range, (date(2024, 1, 1), date(2024, 6, 30)))
        self.assertEqual(fp.row_count, 120)
        self.assertEqual(fp.content_hash, "xyz789")

    def test_from_dict_with_invalid_date_range_raises(self):
        """from_dict raises ValueError on malformed date_range."""
        fp_dict = {
            "source_product": "daily_bar",
            "listing_id": "000001.XSHE",
            "date_range": "not-a-list",
            "row_count": 100,
            "content_hash": "hash",
        }
        with self.assertRaises(ValueError):
            InputEvidenceFingerprint.from_dict(fp_dict)

    def test_from_dict_with_missing_field_raises(self):
        """from_dict raises KeyError on missing required field."""
        fp_dict = {
            "source_product": "daily_bar",
            "listing_id": "000001.XSHE",
            "date_range": ["2024-01-01", "2024-12-31"],
            "row_count": 244,
        }
        with self.assertRaises(KeyError):
            InputEvidenceFingerprint.from_dict(fp_dict)

    def test_matches_content(self):
        """matches_content verifies content_hash against actual data."""
        fp = InputEvidenceFingerprint(
            source_product="daily_bar",
            listing_id="000001.XSHE",
            date_range=(date(2024, 1, 1), date(2024, 12, 31)),
            row_count=244,
            content_hash="abc123",
        )
        self.assertTrue(fp.matches_content("abc123"))
        self.assertFalse(fp.matches_content("different_hash"))


if __name__ == "__main__":
    unittest.main()
