import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from skylrk_monitor import core  # noqa: E402

MOCK = {
    "title": "LED IN-EAR WIRED EARBUDS",
    "handle": "in-ear-wired-earbuds",
    "variants": [
        {"id": 46444586926259, "title": "PAPER", "price": 2500, "available": False},
        {"id": 111, "title": "PASTEL", "price": 2500, "available": True},
    ],
}
HOOK = "https://example.invalid/hook"


class MonitorTests(unittest.TestCase):
    def setUp(self):
        self._orig = {
            name: getattr(core, name)
            for name in ("fetch_product_json", "fetch_catalog", "_send_payload", "send_status_discord", "_post_webhook")
        }
        self.sent = []          # payloads successfully "sent"
        self.status_sent = []
        self.send_ok = True     # flip to False to simulate Discord outage
        core._send_payload = lambda hook, p: (self.sent.append(p) or True) if self.send_ok else False
        core.send_status_discord = lambda *a, **k: self.status_sent.append(a) or True

    def tearDown(self):
        for name, fn in self._orig.items():
            setattr(core, name, fn)

    def _config(self, **target_kw):
        t = {"handle": "in-ear-wired-earbuds", "variants": []}
        t.update(target_kw)
        return {"store": "skylrk.com", "targets": [t]}

    def test_baseline_flip_and_dedupe(self):
        current = {"mock": copy.deepcopy(MOCK)}
        core.fetch_product_json = lambda store, handle, **k: current["mock"]
        core.fetch_catalog = lambda store, **k: [{"handle": "in-ear-wired-earbuds", "title": "LED", "variants": []}]
        config = self._config()

        state = core.check_once(config, {}, HOOK, log=lambda *a: None)
        self.assertEqual(len(self.sent), 0, "first sight of an in-stock variant is a baseline")
        self.assertEqual(len(self.status_sent), 1, "first run -> 1 startup summary")

        current["mock"]["variants"][0]["available"] = True  # PAPER restocks
        state = core.check_once(config, state, HOOK, log=lambda *a: None)
        self.assertEqual(len(self.sent), 1, "sold out -> available flip -> 1 restock alert")
        self.assertEqual(self.sent[0]["kind"], "restock")

        state = core.check_once(config, state, HOOK, log=lambda *a: None)
        self.assertEqual(len(self.sent), 1, "still available -> no duplicate alert")
        self.assertEqual(len(self.status_sent), 1, "startup summary only once")
        self.assertEqual(core.fmt_price(87900), "879.00")

    def test_new_product_detection(self):
        catalog = {"items": [{"handle": "in-ear-wired-earbuds", "title": "LED", "variants": [{"id": 1, "price": "25.00", "available": False}]}]}
        core.fetch_catalog = lambda store, **k: catalog["items"]
        core.fetch_product_json = lambda store, handle, **k: {"title": handle, "handle": handle, "variants": [{"id": 9, "title": "X", "price": 1000, "available": False}]}
        config = self._config()

        state = core.check_once(config, {}, HOOK, log=lambda *a: None)
        self.assertEqual(len(self.sent), 0, "first catalog sighting is a silent baseline")

        catalog["items"].append({"handle": "brand-new", "title": "NEW THING", "variants": [{"id": 2, "price": "50.00", "available": True}]})
        state = core.check_once(config, state, HOOK, log=lambda *a: None)
        new_alerts = [p for p in self.sent if p["kind"] == "new"]
        self.assertEqual(len(new_alerts), 1, "new handle -> 1 上新通知")
        self.assertIn("brand-new", state.get("_auto_handles", []), "new product auto-added")
        self.assertIn("brand-new:9", state, "auto-added product checked in the same run")

        state = core.check_once(config, state, HOOK, log=lambda *a: None)
        self.assertEqual(len([p for p in self.sent if p["kind"] == "new"]), 1, "known product does not re-alert")

    def test_failed_alert_is_queued_and_retried(self):
        current = {"mock": copy.deepcopy(MOCK)}
        core.fetch_product_json = lambda store, handle, **k: current["mock"]
        core.fetch_catalog = lambda store, **k: [{"handle": "in-ear-wired-earbuds", "title": "LED", "variants": []}]
        config = self._config()

        state = core.check_once(config, {}, HOOK, log=lambda *a: None)
        self.send_ok = False  # Discord down
        current["mock"]["variants"][0]["available"] = True
        state = core.check_once(config, state, HOOK, log=lambda *a: None)
        self.assertEqual(len(self.sent), 0)
        self.assertEqual(len(state.get("_pending", [])), 1, "failed alert stays queued")

        # Next round while still down: backoff not yet due, still queued once.
        state = core.check_once(config, state, HOOK, log=lambda *a: None)
        self.assertEqual(len(state.get("_pending", [])), 1, "no duplicate queue entries")

        # Discord back; force retry time due.
        state["_pending"][0]["next_retry"] = 0
        self.send_ok = True
        state = core.check_once(config, state, HOOK, log=lambda *a: None)
        self.assertEqual(len(self.sent), 1, "queued alert delivered on retry")
        self.assertEqual(state.get("_pending"), [], "queue drained after success")

    def test_new_variant_of_known_product_alerts(self):
        current = {"mock": copy.deepcopy(MOCK)}
        core.fetch_product_json = lambda store, handle, **k: current["mock"]
        core.fetch_catalog = lambda store, **k: [{"handle": "in-ear-wired-earbuds", "title": "LED", "variants": []}]
        config = self._config()

        state = core.check_once(config, {}, HOOK, log=lambda *a: None)
        current["mock"]["variants"].append({"id": 222, "title": "LAKE", "price": 2500, "available": True})
        state = core.check_once(config, state, HOOK, log=lambda *a: None)
        self.assertEqual(len(self.sent), 1, "new in-stock variant of a monitored product alerts")
        self.assertEqual(self.sent[0]["variant_id"], 222)

    def test_bad_quantity_does_not_crash(self):
        current = {"mock": copy.deepcopy(MOCK)}
        core.fetch_product_json = lambda store, handle, **k: current["mock"]
        core.fetch_catalog = lambda store, **k: []
        config = self._config(quantity="abc")
        state = core.check_once(config, {}, HOOK, log=lambda *a: None)
        current["mock"]["variants"][0]["available"] = True
        state = core.check_once(config, state, HOOK, log=lambda *a: None)
        self.assertEqual(self.sent[0]["quantity"], 1, "invalid quantity falls back to 1")
        self.assertEqual(core.sanitize_quantity(500), 99)
        self.assertEqual(core.sanitize_quantity(None), 1)

    def test_targets_and_parsing(self):
        self.assertEqual(core.parse_handle("https://skylrk.com/products/domo?variant=1"), "domo")
        self.assertEqual(core.parse_handle("DOMO"), "domo", "handles are lowercased")
        self.assertEqual(core.parse_handle("domo-m-frog"), "domo-m-frog")
        config = {"store": "skylrk.com", "targets": []}
        self.assertTrue(core.add_target(config, "https://skylrk.com/products/domo"))
        self.assertFalse(core.add_target(config, "domo"), "duplicate add is a no-op")
        self.assertTrue(core.remove_target(config, "domo"))
        self.assertEqual(config["targets"], [])

    def test_atomic_save_and_backup_recovery(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "state.json"
            core.save_json(p, {"a": 1})
            core.save_json(p, {"a": 2})
            self.assertEqual(core.load_json(p, {}), {"a": 2})
            p.write_text("{corrupt")
            self.assertEqual(core.load_json(p, {}), {"a": 1}, "corrupt file recovers from .bak")

    def test_status_rows_cart_url(self):
        core.fetch_product_json = lambda store, handle, **k: copy.deepcopy(MOCK)
        rows = core.status_rows(self._config(quantity=5))
        self.assertTrue(all(r["cart_url"].endswith(":5?checkout") for r in rows))

    def test_summary_truncation(self):
        captured = {}
        core._post_webhook = lambda url, payload: captured.update(payload) or True
        lines = [f"[商品{i}](https://skylrk.com/products/x{i})：有貨（25.00）" for i in range(300)]
        self.assertTrue(self._orig["send_status_discord"](HOOK, "skylrk.com", lines))
        desc = captured["embeds"][0]["description"]
        self.assertLessEqual(len(desc), 4096)
        self.assertIn("未列出", desc)


if __name__ == "__main__":
    unittest.main()


class DelistedAndPendingTests(unittest.TestCase):
    def setUp(self):
        self._orig = {name: getattr(core, name) for name in ("fetch_product_json", "fetch_catalog", "_send_payload", "send_status_discord")}
        self.sent = []
        core._send_payload = lambda hook, p: self.sent.append(p) or True
        core.send_status_discord = lambda *a, **k: True

    def tearDown(self):
        for name, fn in self._orig.items():
            setattr(core, name, fn)

    def test_delisted_product_state_pruned(self):
        import urllib.error
        def gone(store, handle, **k):
            raise urllib.error.HTTPError("u", 404, "Not Found", None, None)
        core.fetch_product_json = gone
        core.fetch_catalog = lambda store, **k: []
        config = {"store": "skylrk.com", "targets": [{"handle": "gone-handle", "variants": []}]}
        state = {
            "gone-handle:1": {"available": True, "price": 100, "checked_at": "x"},
            "_titles": {"gone-handle": "GONE"}, "_images": {"gone-handle": "i"},
            "_auto_handles": ["gone-handle"],
        }
        state = core.check_once(config, state, "hook", log=lambda *a: None)
        self.assertNotIn("gone-handle:1", state)
        self.assertNotIn("gone-handle", state.get("_titles", {}))
        self.assertNotIn("gone-handle", state.get("_auto_handles", []))

    def test_relisted_product_alerts_again(self):
        catalog = {"items": [{"handle": "a", "title": "A", "variants": []}, {"handle": "b", "title": "B", "variants": [{"id": 1, "price": "1.00", "available": True}]}]}
        core.fetch_catalog = lambda store, **k: catalog["items"]
        core.fetch_product_json = lambda store, handle, **k: {"title": handle, "handle": handle, "variants": []}
        config = {"store": "skylrk.com", "targets": []}
        state = core.check_once(config, {}, "hook", log=lambda *a: None)  # baseline
        catalog["items"] = [catalog["items"][0]]  # b delisted
        state = core.check_once(config, state, "hook", log=lambda *a: None)
        self.assertEqual(state["_known_products"], ["a"])
        catalog["items"].append({"handle": "b", "title": "B", "variants": [{"id": 1, "price": "1.00", "available": True}]})
        state = core.check_once(config, state, "hook", log=lambda *a: None)
        self.assertEqual(len([p for p in self.sent if p["kind"] == "new"]), 1, "re-listed product alerts 上新 again")

    def test_pending_expiry_and_corrupt_drop(self):
        import time as _time
        state = {"_pending": [
            {"kind": "restock", "handle": "old", "queued_at": _time.time() - 8 * 86400, "attempts": 3, "next_retry": 0},
            "garbage",
            {"kind": "restock", "handle": "fresh", "queued_at": _time.time(), "attempts": 0, "next_retry": 0,
             "store": "s", "title": "T", "variant_id": 1, "quantity": 1, "label": "L", "price": 100, "currency": "USD"},
        ]}
        core._flush_pending(state, "hook", lambda *a: None)
        self.assertEqual(state["_pending"], [], "stale + corrupt dropped, fresh sent")
        self.assertEqual(len(self.sent), 1)

    def test_vanished_variant_pruned(self):
        core.fetch_catalog = lambda store, **k: []
        core.fetch_product_json = lambda store, handle, **k: {"title": "T", "handle": handle, "variants": [{"id": 5, "title": "A", "price": 100, "available": False}]}
        config = {"store": "skylrk.com", "targets": [{"handle": "h", "variants": []}]}
        state = {"h:999": {"available": True, "price": 100, "checked_at": "x"}, "h:5": {"available": False, "price": 100, "checked_at": "x"}}
        state = core.check_once(config, state, "hook", log=lambda *a: None)
        self.assertNotIn("h:999", state, "variant no longer listed by the store is pruned")
        self.assertIn("h:5", state)


class UpdateCheckTests(unittest.TestCase):
    def setUp(self):
        self._orig_fetch = core._fetch_json

    def tearDown(self):
        core._fetch_json = self._orig_fetch

    def test_newer_version_detected(self):
        core._fetch_json = lambda url, retries=3: {"version": "1.2.0", "notes": "n", "url": "https://x"}
        info = core.check_for_update(current="1.1.0")
        self.assertEqual(info["version"], "1.2.0")
        self.assertEqual(info["url"], "https://x")

    def test_same_or_older_no_update(self):
        core._fetch_json = lambda url, retries=3: {"version": "1.1.0"}
        self.assertIsNone(core.check_for_update(current="1.1.0"))
        core._fetch_json = lambda url, retries=3: {"version": "1.0.9"}
        self.assertIsNone(core.check_for_update(current="1.1.0"))

    def test_fetch_failure_is_silent(self):
        def boom(url, retries=3):
            raise OSError("offline")
        core._fetch_json = boom
        self.assertIsNone(core.check_for_update(current="1.1.0"))

    def test_version_tuple_parsing(self):
        self.assertGreater(core._version_tuple("1.10.0"), core._version_tuple("1.9.9"))
        self.assertEqual(core._version_tuple("v2.0"), (2, 0))
