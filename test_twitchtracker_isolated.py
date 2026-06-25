import os
import shutil
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from profile_sync import should_use_isolated_camoufox_for_profile


class TwitchTrackerIsolatedPolicyTests(unittest.TestCase):
    def test_twitchtracker_uses_isolated_by_default(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SCRAPER_TWITCHTRACKER_ISOLATED_BROWSER", None)
            self.assertTrue(should_use_isolated_camoufox_for_profile("twitchtracker"))

    def test_generic_does_not_use_isolated(self):
        self.assertFalse(should_use_isolated_camoufox_for_profile("generic"))

    def test_isolated_disabled_by_env(self):
        with patch.dict(os.environ, {"SCRAPER_TWITCHTRACKER_ISOLATED_BROWSER": "false"}):
            self.assertFalse(should_use_isolated_camoufox_for_profile("twitchtracker"))


class TwitchTrackerIsolatedRoutingTests(unittest.IsolatedAsyncioTestCase):
    async def test_open_scrape_session_routes_twitchtracker_to_isolated(self):
        import main as scraper_main

        isolated_session = MagicMock()
        with patch.object(scraper_main, "SCRAPER_BROWSER", "camoufox"):
            with patch.object(
                scraper_main,
                "open_camoufox_isolated_session",
                new=AsyncMock(return_value=isolated_session),
            ) as isolated:
                with patch.object(
                    scraper_main, "open_camoufox_session", new=AsyncMock()
                ) as pooled:
                    result = await scraper_main.open_scrape_session(
                        site_profile_name="twitchtracker"
                    )
                    isolated.assert_awaited_once()
                    pooled.assert_not_awaited()
                    self.assertIs(result, isolated_session)

    async def test_open_scrape_session_routes_generic_to_pooled(self):
        import main as scraper_main

        pooled_session = MagicMock()
        with patch.object(scraper_main, "SCRAPER_BROWSER", "camoufox"):
            with patch.object(
                scraper_main,
                "open_camoufox_isolated_session",
                new=AsyncMock(),
            ) as isolated:
                with patch.object(
                    scraper_main,
                    "open_camoufox_session",
                    new=AsyncMock(return_value=pooled_session),
                ) as pooled:
                    result = await scraper_main.open_scrape_session(
                        site_profile_name="generic"
                    )
                    pooled.assert_awaited_once()
                    isolated.assert_not_awaited()
                    self.assertIs(result, pooled_session)


class ScrapeSessionCleanupTests(unittest.IsolatedAsyncioTestCase):
    async def test_cleanup_runs_on_success(self):
        import main as scraper_main

        camoufox_cm = AsyncMock()
        session = scraper_main.ScrapeSession(
            MagicMock(),
            ephemeral=True,
            uses_cdp=False,
            uses_camoufox=True,
            camoufox_cm=camoufox_cm,
            owned_context=False,
            profile_dir=None,
        )
        session.scrape_mode = "ephemeral"
        session._camoufox_slot_held = True

        with patch.object(scraper_main, "_camoufox_semaphore") as sem:
            await session.close()
            camoufox_cm.__aexit__.assert_awaited_once()
            sem.release.assert_called_once()

    async def test_temp_profile_cleanup_runs_on_close(self):
        import main as scraper_main

        tmp = tempfile.mkdtemp(prefix="camoufox-tmp-test-")
        marker = os.path.join(tmp, "sessionstore.json")
        with open(marker, "w", encoding="utf-8") as handle:
            handle.write("{}")
        try:
            session = scraper_main.ScrapeSession(
                MagicMock(),
                ephemeral=True,
                uses_cdp=False,
                uses_camoufox=False,
                profile_dir=tmp,
            )
            session.scrape_mode = "temp_profile"
            await session.close()
            self.assertFalse(os.path.exists(marker))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    async def test_isolated_session_does_not_use_production_profile(self):
        import main as scraper_main

        fake_browser = MagicMock()
        fake_browser.new_page = AsyncMock()
        fake_cm = MagicMock()
        fake_cm.__aenter__ = AsyncMock(return_value=fake_browser)
        fake_cm.__aexit__ = AsyncMock(return_value=None)

        with patch.object(scraper_main, "_camoufox_semaphore") as sem:
            sem.acquire = AsyncMock()
            with patch("camoufox.async_api.AsyncCamoufox", return_value=fake_cm):
                session = await scraper_main.open_camoufox_isolated_session(
                    site_profile_name="twitchtracker"
                )
        self.assertEqual(session.scrape_mode, "ephemeral")
        self.assertIsNone(session.profile_dir)
        self.assertNotEqual(session.profile_dir, scraper_main.CAMOUFOX_PROFILE_DIR)


if __name__ == "__main__":
    unittest.main()
