from __future__ import annotations

import unittest

from protection import (
    CloudflareSignals,
    PROTECTION_BLOCKED_1020,
    PROTECTION_BLOCKED_403,
    PROTECTION_CHALLENGE_VISIBLE,
    PROTECTION_NONE,
    PROTECTION_RATE_LIMITED,
    PROTECTION_RESOLVED,
    PROTECTION_TURNSTILE_VISIBLE,
    classify_cloudflare_state,
    is_access_protected_state,
)


class TestProtectionClassification(unittest.TestCase):
    def test_detect_turnstile(self):
        state = classify_cloudflare_state(
            CloudflareSignals(status_code=200, has_turnstile=True)
        )
        self.assertEqual(state, PROTECTION_TURNSTILE_VISIBLE)

    def test_detect_challenge(self):
        state = classify_cloudflare_state(
            CloudflareSignals(status_code=200, title="Just a moment...")
        )
        self.assertEqual(state, PROTECTION_CHALLENGE_VISIBLE)

    def test_detect_blocked_403(self):
        state = classify_cloudflare_state(
            CloudflareSignals(status_code=403, body_text="Cloudflare protection active")
        )
        self.assertEqual(state, PROTECTION_BLOCKED_403)

    def test_detect_blocked_1020(self):
        state = classify_cloudflare_state(
            CloudflareSignals(status_code=403, body_text="Error 1020 Access denied")
        )
        self.assertEqual(state, PROTECTION_BLOCKED_1020)

    def test_detect_rate_limited(self):
        state = classify_cloudflare_state(
            CloudflareSignals(status_code=429, body_text="Too many requests")
        )
        self.assertEqual(state, PROTECTION_RATE_LIMITED)

    def test_detect_resolved(self):
        state = classify_cloudflare_state(
            CloudflareSignals(status_code=200, has_clearance_cookie=True)
        )
        self.assertEqual(state, PROTECTION_RESOLVED)

    def test_detect_none(self):
        state = classify_cloudflare_state(
            CloudflareSignals(status_code=200, body_text="normal content")
        )
        self.assertEqual(state, PROTECTION_NONE)

    def test_access_protected_gate(self):
        self.assertTrue(is_access_protected_state(PROTECTION_CHALLENGE_VISIBLE))
        self.assertFalse(is_access_protected_state(PROTECTION_NONE))


if __name__ == "__main__":
    unittest.main()
