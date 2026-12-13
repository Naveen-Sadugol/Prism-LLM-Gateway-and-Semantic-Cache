import os
import tempfile
import unittest

from prism_gateway import RateLimiter, Store, classify_prompt, cost_for, semantic_similarity


class GatewayLogicTests(unittest.TestCase):
    def test_cost_math(self):
        self.assertAlmostEqual(cost_for("alpha-small", 10, 20), (10 * 0.15 + 20 * 0.60) / 1_000_000)

    def test_rate_limiter_is_atomic(self):
        limiter = RateLimiter()
        self.assertTrue(limiter.admit("k", 2))
        self.assertTrue(limiter.admit("k", 2))
        self.assertFalse(limiter.admit("k", 2))

    def test_router_handles_short_hard_and_long_easy(self):
        self.assertEqual(classify_prompt("Prove that the square root of 2 is irrational.")[0], "smart")
        self.assertEqual(classify_prompt("Here is a long on-call roster. Who is on call this Thursday?")[0], "fast")

    def test_cache_similarity_and_negative(self):
        self.assertGreaterEqual(semantic_similarity("How do I reset my password on the dashboard?", "What are the steps to reset my dashboard password?"), 0.92)
        self.assertGreaterEqual(semantic_similarity("What is the refund policy for annual plans?", "If I bought an annual plan, can I get my money back?"), 0.92)
        self.assertLess(semantic_similarity("How do I reset my password on the dashboard?", "How do I reset my two-factor authentication on the dashboard?"), 0.92)

    def test_store_persists_usage_and_logs(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(os.path.join(directory, "prism.db"))
            key = "prism-sk-search-1a2b3c"
            store.record_usage(key, 2, 3, 0.000001, False)
            store.record_log({"request_id": "r1", "virtual_key": key, "requested_model": "fast", "status": "ok", "created_at": "2026-12-13T00:00:00+00:00"})
            self.assertGreater(store.spend(key), 0)
            self.assertEqual(store.logs(key, 1)[0]["request_id"], "r1")
            store.close()


if __name__ == "__main__":
    unittest.main()
