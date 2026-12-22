import os
import tempfile
import unittest
from unittest.mock import patch

from post2 import db


class SessionRevisionTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(db, "DB_PATH", os.path.join(folder, "sessions.json")))

    def test_same_millisecond_writes_have_distinct_revisions(self):
        with patch.object(db.time, "time", return_value=123):
            db.put("site", [], {})
            original = db.get("site")
            db.put("site", [], {})
            refreshed = db.get("site")
        self.assertEqual(original["cached_at"], refreshed["cached_at"])
        self.assertNotEqual(original["revision"], refreshed["revision"])

    def test_delayed_rejection_cannot_remove_a_newer_session(self):
        db.put("site", [], {})
        rejected = db.get("site")
        db.put("site", [], {})
        refreshed = db.get("site")
        self.assertFalse(db.remove_if_current("site", rejected))
        self.assertEqual(db.get("site"), refreshed)

    def test_matching_rejected_session_is_removed(self):
        db.put("site", [], {})
        self.assertTrue(db.remove_if_current("site", db.get("site")))
        self.assertIsNone(db.get("site"))

    def test_legacy_record_without_revision_remains_readable_and_evictable(self):
        legacy = {"cookies": [], "headers": {}, "cached_at": 1}
        db._save({"site": legacy})
        self.assertEqual(db.get("site"), legacy)
        self.assertTrue(db.remove_if_current("site", legacy))


if __name__ == "__main__":
    unittest.main()
