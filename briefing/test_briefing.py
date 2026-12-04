from datetime import datetime
import json
import tempfile
import unittest

import httpx

from briefing_main import BriefingError, KST, due, run


class BriefingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.calls = []
        self.env = {"BRIEF_TG_TOKEN": "1:fake", "BRIEF_TG_CHAT_ID": "fake",
                    "RAILWAY_VOLUME_MOUNT_PATH": temp.name}
        self.morning = datetime(2026, 12, 7, 8, 2, tzinfo=KST)
        self.close = self.morning.replace(hour=15, minute=46)
        self.telegram = httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})
        self.mode = "real"

        def transport(req):
            self.calls.append((req.method, req.url.host, req.url.path))
            if req.url.host == "api.telegram.org":
                self.message = json.loads(req.content)["text"]
                if self.telegram is None:
                    raise httpx.ReadTimeout("sensitive URL would not be logged")
                return self.telegram
            if req.url.path == "/health":
                return httpx.Response(200, json={"status": "ok", "mode": self.mode})
            if req.url.path == "/stock/007660":
                return httpx.Response(503)
            return httpx.Response(200, json={"status": "ok", "code": req.url.path.split("/")[-1],
                                            "price": 100000, "change_pct": -2.5})
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(transport))
        self.addAsyncCleanup(self.client.aclose)

    async def test_morning_delivery_and_duplicate_across_runs(self):
        self.assertIn(" sent", await run(self.morning, self.client, self.env))
        self.assertIn("already_sent", await run(self.morning.replace(minute=17), self.client, self.env))
        self.assertEqual(len(self.calls), 1)
        self.assertIn("Trinity Morning Brief", self.message)

    async def test_close_uses_only_read_only_quotes_and_handles_partial_results(self):
        self.assertIn("quad", await run(self.close, self.client, self.env))
        self.assertIn("-2.5%", self.message)
        self.assertIn("시세 확인 불가", self.message)
        self.assertTrue(all(call[0] == "GET" for call in self.calls[:-1]))
        self.assertEqual(sum("/stock/" in p for _, _, p in self.calls), 4)

    async def test_morning_rollover_and_weekend_no_vendor_calls(self):
        self.assertEqual("morning", due(datetime.fromisoformat("2026-12-06T23:02:00+00:00")))
        self.assertEqual("out_of_window", await run(self.morning.replace(day=6), self.client, {}))
        self.assertEqual("out_of_window", await run(self.morning.replace(hour=9), self.client, {}))
        self.assertEqual(self.calls, [])

    async def test_rejection_is_not_success(self):
        self.telegram = httpx.Response(403, json={"ok": False, "error_code": 403})
        with self.assertRaisesRegex(BriefingError, "rejected"):
            await run(self.morning, self.client, self.env)
        self.telegram = httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})
        self.assertIn(" sent", await run(self.morning, self.client, self.env))

    async def test_ambiguous_delivery_does_not_retry(self):
        self.telegram = None
        with self.assertRaisesRegex(BriefingError, "outcome unknown"):
            await run(self.morning, self.client, self.env)
        with self.assertRaisesRegex(BriefingError, "previous delivery"):
            await run(self.morning, self.client, self.env)
        self.assertEqual(len(self.calls), 1)

    async def test_missing_or_non_live_config_does_not_send(self):
        with self.assertRaisesRegex(BriefingError, "configuration"):
            await run(self.morning, self.client, {})
        self.mode = "mock"
        with self.assertRaisesRegex(BriefingError, "does not report live"):
            await run(self.close, self.client, self.env)
        self.assertEqual(len(self.calls), 1)

    async def test_api_origin_cannot_be_changed(self):
        with self.assertRaisesRegex(BriefingError, "unexpected market API origin"):
            await run(self.close, self.client, dict(self.env, FASTAPI_URL="https://wrong.example"))
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
