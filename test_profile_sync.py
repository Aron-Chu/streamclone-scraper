import os
import tempfile
import unittest

from profile_sync import (
    reset_pooled_profile_dir,
    should_reset_profile_on_recycle,
    should_use_isolated_camoufox_for_profile,
)


class ProfileSyncTests(unittest.TestCase):
    def test_should_reset_profile_on_window_null(self):
        self.assertTrue(should_reset_profile_on_recycle("window_null"))
        self.assertTrue(should_reset_profile_on_recycle("window is null"))

    def test_should_not_reset_profile_on_blank_reason(self):
        self.assertFalse(should_reset_profile_on_recycle(""))

    def test_reset_pooled_profile_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            marker = os.path.join(tmp, "sessionstore.json")
            with open(marker, "w", encoding="utf-8") as handle:
                handle.write("{}")
            self.assertTrue(reset_pooled_profile_dir(tmp, reason="window_null"))
            self.assertTrue(os.path.isdir(tmp))
            self.assertFalse(os.path.exists(marker))

    def test_should_use_isolated_for_twitchtracker(self):
        self.assertTrue(should_use_isolated_camoufox_for_profile("twitchtracker"))

    def test_should_not_use_isolated_for_generic(self):
        self.assertFalse(should_use_isolated_camoufox_for_profile("generic"))


if __name__ == "__main__":
    unittest.main()
