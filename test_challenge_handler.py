from __future__ import annotations

import asyncio
import unittest
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

from challenge_handler import (
    PydollFetchResult,
    detect_state_from_tab,
    fetch_with_pydoll,
    humanize_turnstile,
    resolve_cloudflare,
    resolve_cdp_ws_url,
)
from protection import (
    PROTECTION_CHALLENGE_VISIBLE,
    PROTECTION_NONE,
    PROTECTION_TURNSTILE_VISIBLE,
)


class FakePydollTab:
    def __init__(
        self,
        *,
        html: str = "",
        title: str = "",
        body_text: str = "",
        cookies: list | None = None,
    ):
        self._html = html
        self._title = title
        self._body_text = body_text
        self.cookies = cookies or []
        self.go_to = AsyncMock()
        self.enable_auto_solve_cloudflare_captcha = AsyncMock()
        self.get_cookies = AsyncMock(return_value=self.cookies)
        self.execute_script = AsyncMock(
            return_value={"result": {"result": {"value": self._body_text}}}
        )

    @property
    async def page_source(self) -> str:
        return self._html

    @property
    async def title(self) -> str:
        return self._title

    @asynccontextmanager
    async def expect_and_bypass_cloudflare_captcha(self, **_kwargs):
        yield


class TestChallengeHandler(unittest.IsolatedAsyncioTestCase):
    async def test_humanize_turnstile_enables_auto_solve(self):
        tab = AsyncMock()
        ok = await humanize_turnstile(tab, time_to_wait_captcha=8)
        self.assertTrue(ok)
        tab.enable_auto_solve_cloudflare_captcha.assert_awaited_once()

    async def test_humanize_turnstile_returns_false_on_error(self):
        tab = AsyncMock()
        tab.enable_auto_solve_cloudflare_captcha.side_effect = RuntimeError("boom")
        ok = await humanize_turnstile(tab)
        self.assertFalse(ok)

    async def test_detect_state_from_tab_turnstile(self):
        tab = FakePydollTab(
            html="<html><div class='cf-turnstile'></div></html>",
            title="Just a moment...",
            body_text="checking your browser",
        )
        state = await detect_state_from_tab(tab, status_code=200)
        self.assertEqual(state, PROTECTION_TURNSTILE_VISIBLE)

    async def test_detect_state_from_tab_none(self):
        tab = FakePydollTab(
            html="<html><body>ok</body></html>",
            title="TwitchTracker",
            body_text="ok",
        )
        state = await detect_state_from_tab(tab, status_code=200)
        self.assertEqual(state, PROTECTION_NONE)

    async def test_resolve_cloudflare_polls_until_clear(self):
        tab = FakePydollTab()
        states = [PROTECTION_CHALLENGE_VISIBLE, PROTECTION_NONE]

        async def _state(*_args, **_kwargs):
            return states.pop(0) if states else PROTECTION_NONE

        with patch("challenge_handler.detect_state_from_tab", side_effect=_state):
            with patch("asyncio.sleep", new=AsyncMock()):
                final = await resolve_cloudflare(tab, "https://example.com", timeout_ms=5000)
        self.assertEqual(final, PROTECTION_NONE)
        tab.go_to.assert_awaited_once()

    async def test_resolve_cdp_ws_url(self):
        class _Resp:
            def raise_for_status(self):
                return None

            def json(self):
                return {"webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/browser/abc"}

        class _Client:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return False

            async def get(self, _url):
                return _Resp()

        with patch("httpx.AsyncClient", return_value=_Client()):
            ws = await resolve_cdp_ws_url("http://127.0.0.1:9222")
        self.assertEqual(ws, "ws://127.0.0.1:9222/devtools/browser/abc")

    async def test_fetch_with_pydoll_success(self):
        tab = FakePydollTab(html='<html><meta id="ecs" content="[]"></html>', title="detail")

        chrome = MagicMock()
        chrome.start = AsyncMock(return_value=tab)
        chrome.close = AsyncMock()
        chrome.connect = AsyncMock(return_value=tab)

        with patch("pydoll.browser.chromium.Chrome", return_value=chrome):
            with patch("challenge_handler.detect_state_from_tab", return_value=PROTECTION_NONE):
                with patch("challenge_handler._wait_for_twitchtracker_content", new=AsyncMock()):
                    result = await fetch_with_pydoll(
                        "https://twitchtracker.com/x/streams/1",
                        headless=True,
                        timeout_ms=5000,
                        stream_id="1",
                    )

        self.assertIsInstance(result, PydollFetchResult)
        self.assertIn('id="ecs"', result.html)
        self.assertIsNone(result.error)
        chrome.close.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
