"""Unit tests for site profile resolution, proxy attempts, and Cloudflare detection."""

from __future__ import annotations

import os
import tempfile
import unittest

from proxy_pool import build_proxy_config, load_proxy_pool, resolve_pool_path
from site_profiles import (
    ScrapeContext,
    detect_site_profile,
    get_site_profile,
    has_twitchtracker_viewer_chart,
    looks_like_cloudflare_page,
    proxy_attempts,
    resolve_profile,
    validate_html,
)


class TestProfileResolution(unittest.TestCase):
    def test_auto_detect_twitchtracker(self):
        self.assertEqual(
            detect_site_profile("https://twitchtracker.com/xqc/streams"),
            "twitchtracker",
        )

    def test_auto_detect_reddit(self):
        self.assertEqual(
            detect_site_profile("https://www.reddit.com/r/LivestreamFail/search.json?q=x"),
            "reddit_search",
        )

    def test_explicit_override(self):
        profile = resolve_profile("https://example.com", "social_public")
        self.assertEqual(profile.name, "social_public")

    def test_unknown_profile_raises(self):
        with self.assertRaises(ValueError):
            detect_site_profile("https://example.com", "not-a-profile")


class TestProxyAttempts(unittest.TestCase):
    class _Req:
        siteProfile = None

    def test_twitchtracker_defaults_direct(self):
        attempts = proxy_attempts(
            "https://twitchtracker.com/xqc/streams",
            None,
            self._Req(),
            scraper_browser="camoufox",
            cdp_url=None,
            cdp_ephemeral=False,
        )
        self.assertEqual(attempts, [False])

    def test_reddit_defaults_proxy_on(self):
        attempts = proxy_attempts(
            "https://reddit.com/r/test",
            None,
            self._Req(),
            scraper_browser="chromium",
            cdp_url=None,
            cdp_ephemeral=False,
        )
        self.assertEqual(attempts, [True])

    def test_explicit_use_proxy_false(self):
        attempts = proxy_attempts(
            "https://reddit.com/r/test",
            False,
            self._Req(),
            scraper_browser="chromium",
            cdp_url=None,
            cdp_ephemeral=False,
        )
        self.assertEqual(attempts, [False])


class TestCloudflareDetection(unittest.TestCase):
    def test_detects_challenge_page(self):
        html = "<html><title>Just a moment...</title><script>cf_chl_opt</script></html>"
        self.assertTrue(looks_like_cloudflare_page(html))

    def test_normal_page_not_cf(self):
        html = "<html><body><table id='streams'></table></body></html>"
        self.assertFalse(looks_like_cloudflare_page(html))


class TestTwitchTrackerValidation(unittest.TestCase):
    def test_stream_list_valid(self):
        profile = get_site_profile("twitchtracker")
        ctx = ScrapeContext(url="https://twitchtracker.com/xqc/streams", timeout_ms=30000)
        html = '<table id="streams" class="streams-table"><tbody></tbody></table>'
        self.assertIsNone(validate_html(html, profile, ctx))

    def test_stream_detail_missing_chart(self):
        profile = get_site_profile("twitchtracker")
        ctx = ScrapeContext(
            url="https://twitchtracker.com/xqc/streams/319600000000",
            timeout_ms=30000,
            stream_id="319600000000",
        )
        html = '<div class="stream-timestamp-dt">2024-01-01</div>'
        err = validate_html(html, profile, ctx)
        self.assertIsNotNone(err)
        self.assertIn("viewer chart", err.lower())

    def test_has_viewer_chart_with_ecs(self):
        html = '<meta id="ecs" content="[]"><div class="stream-timestamp-dt"></div>'
        self.assertTrue(has_twitchtracker_viewer_chart(html, "319600000000"))


class TestProxyPool(unittest.TestCase):
    def test_resolve_file_prefix(self):
        self.assertEqual(resolve_pool_path("file:/etc/proxies.json"), "/etc/proxies.json")

    def test_build_proxy_config_fallback_env(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
            fh.write("[]")
            pool_path = fh.name
        try:
            os.environ["PROXY_POOL"] = f"file:{pool_path}"
            os.environ["PROXY_SERVER"] = "http://proxy.example:8080"
            load_proxy_pool(force_reload=True)
            cfg = build_proxy_config(True, "reddit.com")
            self.assertIsNotNone(cfg)
            self.assertEqual(cfg["server"], "http://proxy.example:8080")
        finally:
            os.environ.pop("PROXY_POOL", None)
            os.environ.pop("PROXY_SERVER", None)
            load_proxy_pool(force_reload=True)
            os.unlink(pool_path)


class TestSessionVault(unittest.TestCase):
    def test_encrypt_decrypt_roundtrip(self):
        from sessions import decrypt_storage_state, encrypt_storage_state

        state = {"cookies": [{"name": "session", "value": "abc", "domain": ".example.com"}]}
        token = encrypt_storage_state(state, key="test-secret-key-for-unit-tests")
        restored = decrypt_storage_state(token, key="test-secret-key-for-unit-tests")
        self.assertEqual(restored, state)

    def test_save_and_load_session(self):
        import tempfile
        from sessions import load_session_for_scrape, save_session

        with tempfile.TemporaryDirectory() as tmp:
            record = save_session(
                label="test",
                site="reddit",
                storage_state={"cookies": []},
                base_dir=tmp,
                key="test-secret-key-for-unit-tests",
            )
            loaded_record, loaded_state = load_session_for_scrape(
                record.id,
                base_dir=tmp,
                key="test-secret-key-for-unit-tests",
            )
            self.assertEqual(loaded_record.id, record.id)
            self.assertEqual(loaded_state, {"cookies": []})


if __name__ == "__main__":
    unittest.main()
