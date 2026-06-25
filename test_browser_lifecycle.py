import unittest
from unittest.mock import AsyncMock, MagicMock

from browser_lifecycle import (
    classify_browser_error,
    close_orphan_pages,
    close_page_safely,
    is_browser_dead_error,
    is_browser_retire_error,
    should_retire_after_failures,
)
from browser_pool import CamoufoxPoolEntry


class BrowserLifecycleTests(unittest.TestCase):
    def test_retire_error_window_null(self):
        err = "BrowserContext.new_page: Protocol error (Browser.newPage): window is null"
        self.assertTrue(is_browser_retire_error(err))
        self.assertTrue(is_browser_dead_error(err))

    def test_retire_error_browser_closed(self):
        err = "BrowserContext.new_page: Target page, context or browser has been closed"
        self.assertTrue(is_browser_retire_error(err))

    def test_retire_error_launch_timeout(self):
        self.assertTrue(is_browser_retire_error("Camoufox launch timeout after 30s"))

    def test_retire_error_benign_not_matched(self):
        self.assertFalse(is_browser_retire_error("cloudflare_challenge_or_block"))

    def test_classify_window_null_new_page(self):
        err = "BrowserContext.new_page: Protocol error (Browser.newPage): window is null"
        self.assertEqual(classify_browser_error(err), "window_null_new_page")

    def test_classify_browser_closed(self):
        err = "BrowserContext.new_page: Target page, context or browser has been closed"
        self.assertEqual(classify_browser_error(err), "browser_closed")

    def test_should_retire_after_failures(self):
        self.assertFalse(should_retire_after_failures(2, max_failures=3))
        self.assertTrue(should_retire_after_failures(3, max_failures=3))

    def test_pool_entry_failure_tracking(self):
        entry = CamoufoxPoolEntry(index=0, cm=object(), browser=object(), created_at=0.0)
        self.assertFalse(entry.record_failure("browser_crash", max_failures=3))
        self.assertFalse(entry.record_failure("browser_crash", max_failures=3))
        self.assertTrue(entry.record_failure("browser_crash", max_failures=3))
        self.assertEqual(entry.consecutive_failures, 3)
        self.assertEqual(entry.last_failure_reason, "browser_crash")
        entry.record_success()
        self.assertEqual(entry.consecutive_failures, 0)
        self.assertIsNone(entry.last_failure_reason)


class BrowserLifecycleAsyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_close_orphan_pages(self):
        keep = AsyncMock()
        orphan = AsyncMock()
        context = MagicMock()
        context.pages = [keep, orphan]
        closed = await close_orphan_pages(context, exclude=keep)
        self.assertEqual(closed, 1)
        orphan.close.assert_awaited_once()
        keep.close.assert_not_awaited()

    async def test_close_page_safely_swallows_errors(self):
        page = AsyncMock()
        page.close.side_effect = RuntimeError("already closed")
        await close_page_safely(page)


if __name__ == "__main__":
    unittest.main()
