import copy
import base64
import json
import urllib.error
import urllib.parse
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

    def test_checkout_event_follows_size_priority(self):
        sized = {"title": "BOXER", "handle": "in-ear-wired-earbuds", "variants": [
            {"id": 1, "title": "MULTI / XS", "price": 4500, "available": False},
            {"id": 2, "title": "MULTI / M", "price": 4500, "available": False},
            {"id": 3, "title": "MULTI / L", "price": 4500, "available": True},
        ]}
        core.fetch_product_json = lambda store, handle, **k: sized
        core.fetch_catalog = lambda store, **k: []
        config = self._config(size_priority=["M", "L"])
        state = core.check_once(config, {}, HOOK, log=lambda *a: None)
        sized["variants"][0]["available"] = True   # XS restocks, L already in stock
        lines = []
        state = core.check_once(config, state, HOOK, log=lines.append)
        ev = [x for x in lines if x.startswith("CHECKOUT_EVENT ")]
        self.assertEqual(len(ev), 1, "one checkout suggestion per product")
        self.assertEqual(ev[0].split(" ")[3], "3", "XS flipped, but L is the best size by priority (M sold out)")
        sized["variants"][1]["available"] = True   # M restocks -> preferred
        lines = []
        core.check_once(config, state, HOOK, log=lines.append)
        self.assertEqual([x.split(" ")[3] for x in lines if x.startswith("CHECKOUT_EVENT ")], ["2"])

    def test_checkout_skipped_when_no_wanted_size(self):
        sized = {"title": "T", "handle": "in-ear-wired-earbuds", "variants": [
            {"id": 1, "title": "XS", "price": 1, "available": False}]}
        core.fetch_product_json = lambda store, handle, **k: sized
        core.fetch_catalog = lambda store, **k: []
        config = self._config()
        config["size_priority"] = ["XL"]            # store-level default
        state = core.check_once(config, {}, HOOK, log=lambda *a: None)
        sized["variants"][0]["available"] = True
        lines = []
        core.check_once(config, state, HOOK, log=lines.append)
        self.assertFalse([x for x in lines if x.startswith("CHECKOUT_EVENT ")])
        self.assertEqual(len([p for p in self.sent if p["kind"] == "restock"]), 1, "still notified")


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
        config = core.migrate_config({"store": "skylrk.com", "targets": []})
        self.assertTrue(core.add_target(config, "https://skylrk.com/products/domo"))
        self.assertFalse(core.add_target(config, "domo"), "duplicate add is a no-op")
        self.assertTrue(core.remove_target(config, "domo"))
        self.assertEqual(config["stores"][0]["targets"], [])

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


class NewFeatureTests(unittest.TestCase):
    """Telegram channel, price alerts, 429 health tracking, event log."""

    def setUp(self):
        self._orig = {n: getattr(core, n) for n in (
            "fetch_product_json", "fetch_catalog", "_send_payload", "_send_telegram_payload",
            "send_status_discord", "send_status_telegram")}
        self.discord, self.telegram = [], []
        self.tg_ok = True
        core._send_payload = lambda hook, p: self.discord.append(p) or True
        core._send_telegram_payload = lambda tg, p: (self.telegram.append(p) or True) if self.tg_ok else False
        core.send_status_discord = lambda *a, **k: True
        core.send_status_telegram = lambda *a, **k: True
        core.fetch_catalog = lambda store, **k: []
        self.current = {"mock": copy.deepcopy(MOCK)}
        core.fetch_product_json = lambda store, handle, **k: self.current["mock"]
        self.config = {"store": "skylrk.com", "targets": [{"handle": "in-ear-wired-earbuds", "variants": []}]}
        self.tmp = tempfile.TemporaryDirectory()
        self.log_path = Path(self.tmp.name) / "events.log"

    def tearDown(self):
        for n, fn in self._orig.items():
            setattr(core, n, fn)
        self.tmp.cleanup()

    def _run(self, state, hook=HOOK, tg=("tok", "123")):
        return core.check_once(self.config, state, hook, log=lambda *a: None, telegram=tg, event_log=self.log_path)

    def test_restock_goes_to_both_channels(self):
        state = self._run({})
        self.current["mock"]["variants"][0]["available"] = True
        state = self._run(state)
        self.assertEqual(len(self.discord), 1)
        self.assertEqual(len(self.telegram), 1)
        self.assertEqual(state["_pending"], [])

    def test_telegram_only(self):
        state = self._run({}, hook="")
        self.current["mock"]["variants"][0]["available"] = True
        self._run(state, hook="")
        self.assertEqual(len(self.discord), 0)
        self.assertEqual(len(self.telegram), 1)

    def test_failed_channel_retries_without_resending_other(self):
        state = self._run({})
        self.tg_ok = False
        self.current["mock"]["variants"][0]["available"] = True
        state = self._run(state)
        self.assertEqual(len(self.discord), 1)
        self.assertEqual(state["_pending"][0]["channels"], ["telegram"], "only Telegram left to deliver")
        self.tg_ok = True
        state["_pending"][0]["next_retry"] = 0
        state = self._run(state)
        self.assertEqual(len(self.discord), 1, "Discord not sent twice")
        self.assertEqual(len(self.telegram), 1)
        self.assertEqual(state["_pending"], [])

    def test_legacy_pending_without_channels_is_discord_only(self):
        import time as _time
        state = {"_pending": [{"kind": "restock", "handle": "h", "queued_at": _time.time(), "attempts": 0,
                               "next_retry": 0, "store": "s", "title": "T", "variant_id": 1, "quantity": 1,
                               "label": "L", "price": 100, "currency": ""}]}
        core._flush_pending(state, HOOK, lambda *a: None, ("tok", "1"))
        self.assertEqual((len(self.discord), len(self.telegram)), (1, 0))

    def test_price_drop_alert(self):
        state = self._run({})
        self.current["mock"]["variants"][1]["price"] = 2000  # PASTEL 25.00 -> 20.00
        state = self._run(state)
        price = [p for p in self.discord if p["kind"] == "price"]
        self.assertEqual(len(price), 1)
        self.assertEqual((price[0]["old_price"], price[0]["price"]), (2500, 2000))
        self.current["mock"]["variants"][1]["price"] = 2400  # rise: default mode ignores
        self._run(state)
        self.assertEqual(len([p for p in self.discord if p["kind"] == "price"]), 1)

    def test_price_mode_and_jitter(self):
        self.assertFalse(core.price_change_wanted("drop", 10000, 9950), "<1% ignored")
        self.assertTrue(core.price_change_wanted("drop", 10000, 9000))
        self.assertFalse(core.price_change_wanted("drop", 9000, 10000))
        self.assertTrue(core.price_change_wanted("any", 9000, 10000))
        self.assertFalse(core.price_change_wanted("off", 10000, 5000))
        self.config["price_alerts"] = "off"
        state = self._run({})
        self.current["mock"]["variants"][1]["price"] = 1000
        self._run(state)
        self.assertEqual([p for p in self.discord if p["kind"] == "price"], [])

    def test_rate_limit_tracked_and_backoff(self):
        import urllib.error

        def limited(store, handle, **k):
            raise urllib.error.HTTPError("u", 429, "Too Many Requests", None, None)
        core.fetch_product_json = limited
        state = self._run({})
        h = state["_health"]
        self.assertTrue(h["rate_limited"])
        self.assertEqual(h["fail_streak"], 1)
        self.assertEqual(core.backoff_factor(state), 2)
        state = self._run(state)
        self.assertEqual(core.backoff_factor(state), 4)
        core.fetch_product_json = lambda store, handle, **k: self.current["mock"]
        state = self._run(state)
        self.assertFalse(state["_health"]["rate_limited"])
        self.assertEqual(state["_health"]["fail_streak"], 0)
        self.assertEqual(core.backoff_factor(state), 1)

    def test_event_log_records_history(self):
        state = self._run({})
        self.current["mock"]["variants"][0]["available"] = True
        self._run(state)
        events = core.read_event_log(self.log_path)
        self.assertEqual(events[0]["kind"], "restock")
        self.assertEqual(events[0]["handle"], "in-ear-wired-earbuds")

    def test_telegram_text_escapes_html(self):
        p = core._restock_payload("s.com", {"title": "A<b>&", "handle": "h"}, {"id": 1, "price": 100}, "USD", "L", 2)
        text, buttons = core._telegram_text(p)
        self.assertIn("A&lt;b&gt;&amp;", text)
        self.assertEqual(buttons[0][1], "https://s.com/cart/1:2?checkout")


class MultiStoreTests(unittest.TestCase):
    """Generic Shopify version: v2 config, state migration, per-store isolation."""

    V1 = {"currency": "USD", "store": "skylrk.com",
          "targets": [{"handle": "domo", "variants": [], "label": "DOMO (S)", "quantity": "7"}]}

    def setUp(self):
        self._orig = {n: getattr(core, n) for n in (
            "fetch_product_json", "fetch_catalog", "_send_payload", "send_status_discord")}
        self.sent = []
        core._send_payload = lambda hook, p: self.sent.append(p) or True
        core.send_status_discord = lambda *a, **k: True
        self.catalogs = {}
        self.products = {}
        core.fetch_catalog = lambda store, **k: self.catalogs.get(store, [])
        core.fetch_product_json = lambda store, handle, **k: copy.deepcopy(self.products[(store, handle)])

    def tearDown(self):
        for n, fn in self._orig.items():
            setattr(core, n, fn)

    def test_migrate_v1_config(self):
        cfg = core.migrate_config(copy.deepcopy(self.V1))
        self.assertEqual(cfg["version"], 2)
        st = cfg["stores"][0]
        self.assertEqual((st["id"], st["domain"], st["currency"]), ("skylrk", "skylrk.com", "USD"))
        self.assertEqual(st["targets"][0]["quantity"], 7)
        self.assertEqual(st["price_alerts"], "drop")
        self.assertEqual(core.migrate_config(cfg), cfg, "migration is idempotent")
        self.assertEqual(core.migrate_config(None)["stores"], [])

    def test_repo_config_and_presets_are_valid(self):
        root = Path(__file__).resolve().parents[1]
        cfg = core.migrate_config(json.loads((root / "config.json").read_text(encoding="utf-8")))
        self.assertEqual(cfg["stores"][0]["domain"], "skylrk.com")
        self.assertEqual(len(cfg["stores"][0]["targets"]), 18)
        presets = json.loads((root / "presets.json").read_text(encoding="utf-8"))["presets"]
        self.assertTrue(presets and presets[0]["store"]["domain"])

    def test_domains_and_ids(self):
        self.assertEqual(core.normalize_domain("https://WWW.Shop.com/products/x?y=1"), "www.shop.com")
        self.assertEqual(core.normalize_domain("abc.myshopify.com"), "abc.myshopify.com")
        with self.assertRaises(ValueError):
            core.normalize_domain("not a shop")
        self.assertEqual(core.store_id_for("www.kith.com"), "kith")
        self.assertEqual(core.store_id_for("kith.com", {"kith"}), "kith-2")
        self.assertEqual(core.store_id_for("abc.myshopify.com"), "abc")

    def test_add_product_url_adds_store(self):
        cfg = core.migrate_config(copy.deepcopy(self.V1))
        self.assertTrue(core.add_target(cfg, "https://shop.example.com/products/Cool-Thing?variant=3"))
        st = core.get_store(cfg, "shop.example.com")
        self.assertEqual(st["targets"][0]["handle"], "cool-thing")
        with self.assertRaises(ValueError):
            core.add_target(cfg, "bare-handle")  # ambiguous with 2 stores
        self.assertTrue(core.add_target(cfg, "bare-handle", store="skylrk"))
        self.assertTrue(core.remove_target(cfg, "https://shop.example.com/products/cool-thing"))
        self.assertTrue(core.remove_store(cfg, "shop.example.com"))
        self.assertEqual(len(cfg["stores"]), 1)

    def test_v1_state_migrates_to_first_store(self):
        cfg = core.migrate_config(copy.deepcopy(self.V1))
        old = {"domo:1": {"available": False, "price": 100}, "_known_products": ["domo"]}
        st = core.migrate_state(old, cfg)
        self.assertEqual(st["_stores"]["skylrk"]["domo:1"]["available"], False)
        # flip after migration still alerts (state really carried over)
        self.products[("skylrk.com", "domo")] = {"title": "DOMO", "handle": "domo",
                                                  "variants": [{"id": 1, "title": "S", "price": 100, "available": True}]}
        self.catalogs["skylrk.com"] = [{"handle": "domo", "title": "DOMO"}]
        st = core.check_all(cfg, old, HOOK, log=lambda *a: None)
        self.assertEqual([p["kind"] for p in self.sent], ["restock"])
        self.assertEqual(self.sent[0]["quantity"], 7)

    def test_same_handle_in_two_stores_is_isolated(self):
        cfg = core.migrate_config({"stores": [
            {"domain": "a.com", "targets": [{"handle": "tee"}]},
            {"domain": "b.com", "targets": [{"handle": "tee"}]}]})
        for d in ("a.com", "b.com"):
            self.products[(d, "tee")] = {"title": d, "handle": "tee",
                                         "variants": [{"id": 9, "title": "M", "price": 100, "available": False}]}
        state = core.check_all(cfg, {}, HOOK, log=lambda *a: None)
        self.products[("b.com", "tee")]["variants"][0]["available"] = True
        state = core.check_all(cfg, state, HOOK, log=lambda *a: None)
        self.assertEqual([(p["store"], p["kind"]) for p in self.sent], [("b.com", "restock")])
        self.assertFalse(state["_stores"]["a"]["tee:9"]["available"])

    def test_keyword_filter_for_new_products(self):
        cfg = core.migrate_config({"stores": [{"domain": "a.com", "targets": [],
                                                "keywords": "collab, LIMITED", "exclude_keywords": ["kids"]}]})
        self.catalogs["a.com"] = [{"handle": "old", "title": "Old"}]
        state = core.check_all(cfg, {}, HOOK, log=lambda *a: None)
        self.catalogs["a.com"] += [
            {"handle": "x1", "title": "Plain Tee"},
            {"handle": "x2", "title": "Hoodie", "tags": ["Limited"]},
            {"handle": "x3", "title": "Collab Kids Tee"},
        ]
        for h in ("x1", "x2", "x3"):
            self.products[("a.com", h)] = {"title": h, "handle": h, "variants": []}
        state = core.check_all(cfg, state, HOOK, log=lambda *a: None)
        self.assertEqual([p["handle"] for p in self.sent if p["kind"] == "new"], ["x2"])
        self.assertEqual(state["_stores"]["a"]["_auto_handles"], ["x2"])
        self.assertIn("x1", state["_stores"]["a"]["_known_products"], "non-matching product never re-alerts")

    def test_rate_limited_store_cools_down_alone(self):
        import urllib.error
        cfg = core.migrate_config({"stores": [
            {"domain": "a.com", "targets": [{"handle": "t"}], "watch_new": False},
            {"domain": "b.com", "targets": [{"handle": "t"}], "watch_new": False}]})
        calls = []

        def fetch(store, handle, **k):
            calls.append(store)
            if store == "a.com":
                raise urllib.error.HTTPError("u", 429, "Too Many", None, None)
            return {"title": "T", "handle": handle, "variants": []}
        core.fetch_product_json = fetch
        state = core.check_all(cfg, {}, HOOK, log=lambda *a: None)
        self.assertGreater(state["_stores"]["a"]["_health"]["cooldown_until"], 0)
        self.assertEqual(state["_health"]["limited_stores"], ["a"])
        self.assertEqual(core.backoff_factor(state), 1, "b is fine: global interval unchanged")
        calls.clear()
        state = core.check_all(cfg, state, HOOK, log=lambda *a: None)
        self.assertEqual(calls, ["b.com"], "a.com skipped while cooling down")

    def test_removed_store_state_pruned(self):
        cfg = core.migrate_config({"stores": [{"domain": "a.com", "targets": [], "watch_new": False}]})
        state = core.check_all(cfg, {"_version": 2, "_stores": {"gone": {"x:1": {}}}}, HOOK, log=lambda *a: None)
        self.assertNotIn("gone", state["_stores"])

    def test_presets_apply(self):
        from skylrk_monitor import presets
        cfg = core.migrate_config({})
        n = presets.apply_preset(core, cfg, presets.load_presets()[0])
        self.assertEqual(n, 18)
        self.assertEqual(presets.apply_preset(core, cfg, presets.load_presets()[0]), 0, "re-apply adds nothing")
        self.assertEqual(cfg["stores"][0]["currency"], "USD")
        bad = presets.load_presets(fetch=lambda url: {"oops": 1})
        self.assertEqual(bad[0]["id"], "skylrk", "malformed remote list falls back to built-in")



class CheckoutHelperTests(unittest.TestCase):
    def test_size_matching(self):
        v = {"title": "MULTI / M", "option1": "MULTI", "option2": "M"}
        self.assertTrue(core.variant_matches_size(v, "m"))
        self.assertTrue(core.variant_matches_size(v, "Medium"))
        self.assertFalse(core.variant_matches_size({"title": "MULTI / XS"}, "M"), "M never matches MULTI")
        self.assertTrue(core.variant_matches_size({"title": "2XL"}, "XXL"))
        self.assertEqual(core.parse_size_list("M, L、s, m"), ["M", "L", "s"])
        vs = [{"id": 1, "title": "S", "available": True}, {"id": 2, "title": "L", "available": True}]
        self.assertEqual(core.pick_checkout_variant(vs, ["XL", "L"])["id"], 2)
        self.assertEqual(core.pick_checkout_variant(vs)["id"], 1)
        self.assertIsNone(core.pick_checkout_variant(vs, ["XL"]))

    def test_checkout_url_prefill(self):
        self.assertEqual(core.checkout_url("a.com", [(1, 2), (3, 0)]), "https://a.com/cart/1:2,3:1?checkout")
        url = core.checkout_url("a.com", [(1, 1)], {"email": "x@y.z", "city": "台北", "zip": " "})
        self.assertIn("checkout%5Bemail%5D=x%40y.z", url)
        self.assertIn("checkout%5Bshipping_address%5D%5Bcity%5D=%E5%8F%B0%E5%8C%97", url)
        self.assertNotIn("zip", url, "blank fields are not sent")

    def test_drop_window(self):
        from datetime import datetime
        sch = {"enabled": True, "weekday": 3, "time": "11:00", "before": 2, "after": 10, "fast": 1}
        self.assertEqual(core.drop_schedule(sch)["fast"], 3, "fast interval has a floor")
        thu = datetime(2026, 12, 17, 10, 59)          # Thursday
        self.assertEqual(core.drop_window(thu, sch), (True, datetime(2026, 12, 17, 11, 0)))
        active, nxt = core.drop_window(datetime(2026, 12, 17, 11, 11), sch)
        self.assertFalse(active)
        self.assertEqual(nxt, datetime(2026, 12, 24, 11, 0), "after the window -> next week")
        self.assertEqual(core.drop_window(thu, dict(sch, enabled=False)), (False, None))
        daily = dict(sch, weekday=-1, time="00:00", before=5)
        self.assertTrue(core.drop_window(datetime(2026, 12, 14, 23, 57), daily)[0], "window crosses midnight")
        self.assertEqual(core.fmt_countdown(90061), "1 天 1 小時")



class StoreProbeTests(unittest.TestCase):
    @staticmethod
    def _http(code):
        import urllib.error
        return urllib.error.HTTPError("u", code, "x", {}, None)

    def test_probe_shopify_store(self):
        prods = [{"handle": f"p{i}", "options": [{"name": "Color"}, {"name": "Size"}],
                  "variants": [{"option1": "Black", "option2": s} for s in ("S", "M", "L")]} for i in range(3)]
        def fetch(url):
            if "products.json" in url:
                return {"products": prods}
            return {"currency": "jpy"}
        ticks = iter([0.0, 0.4])
        rep = core.probe_store("a.com", fetch=fetch, clock=lambda: next(ticks))
        self.assertTrue(rep["ok"])
        self.assertEqual(rep["currency"], "JPY")
        self.assertEqual(rep["suggest"], {"currency": "JPY"})
        self.assertEqual(rep["sizes"], ["S", "M", "L"])
        self.assertEqual(rep["latency"], 0.4)

    def test_probe_problems_and_big_slow_store(self):
        for code, word in ((404, "不是 Shopify"), (403, "擋住")):
            def fetch(url, c=code):
                raise self._http(c)
            rep = core.probe_store("a.com", fetch=fetch)
            self.assertFalse(rep["ok"])
            self.assertIn(word, rep["problem"])
        rep = core.probe_store("a.com", fetch=lambda u: (_ for _ in ()).throw(self._http(429)))
        self.assertTrue(rep["ok"])
        self.assertEqual(rep["suggest"]["interval"], 120)
        self.assertFalse(core.probe_store("a.com", fetch=lambda u: "<html>")["ok"], "non-JSON shop")
        big = {"products": [{"handle": str(i), "variants": []} for i in range(250)]}
        ticks = iter([0.0, 5.0])
        rep = core.probe_store("a.com", fetch=lambda u: big if "products" in u else {}, clock=lambda: next(ticks))
        self.assertEqual(rep["suggest"], {"watch_new": False, "interval": 60})

    def test_product_sizes(self):
        self.assertEqual(core.product_sizes({"options": ["Size"], "variants": [
            {"option1": "XS"}, {"option1": "S"}, {"option1": "XS"}]}), ["XS", "S"])
        self.assertEqual(core.product_sizes({"options": [{"name": "Color"}], "variants": [
            {"option1": "Red"}, {"option1": "Blue"}]}), ["Red", "Blue"], "only option -> use it")
        self.assertEqual(core.product_sizes({"options": ["Title"], "variants": [
            {"option1": "Default Title"}]}), [], "one-size product")
        self.assertEqual(core.product_sizes({"options": [{"name": "Color"}, {"name": "Fit"}], "variants": [
            {"option1": "Red", "option2": "A"}, {"option1": "Blue", "option2": "B"}]}), [], "ambiguous -> none")

    def test_store_interval_skips_rounds(self):
        calls = []
        orig = core.check_once
        core.check_once = lambda cfg, bucket, *a, **k: calls.append(cfg["store"]) or bucket
        try:
            cfg = core.migrate_config({"stores": [{"domain": "a.com", "interval": 120}, {"domain": "b.com"}]})
            self.assertEqual(cfg["stores"][0]["interval"], 120)
            self.assertNotIn("interval", cfg["stores"][1])
            state = core.check_all(cfg, {}, "", log=lambda *a: None)
            state = core.check_all(cfg, state, "", log=lambda *a: None)
            self.assertEqual(calls, ["a.com", "b.com", "b.com"], "a.com waits for its own interval")
            core.check_all(cfg, state, "", log=lambda *a: None, honor_intervals=False)
            self.assertEqual(calls[-2:], ["a.com", "b.com"], "drop window checks every store")
        finally:
            core.check_once = orig
        self.assertEqual(core.migrate_config({"stores": [{"domain": "a.com", "interval": 5}]})["stores"][0]["interval"], 30)



class CatalogSnapshotTests(unittest.TestCase):
    def test_soon_flags_and_ever_in_stock(self):
        now = "2026-12-14T00:00:00+00:00"
        cat = [
            {"handle": "new-tee", "title": "TEE", "published_at": "2026-12-12T10:00:00-05:00",
             "images": [{"src": "//cdn/x.jpg"}], "variants": [{"id": 1, "title": "M", "available": False, "price": "45.00"}]},
            {"handle": "old-cap", "title": "CAP", "published_at": "2025-01-01T00:00:00Z",
             "variants": [{"id": 2, "title": "OS", "available": False, "price": "30"}]},
            {"handle": "tagged", "title": "BAG", "tags": ["Coming Soon"], "published_at": "2024-01-01T00:00:00Z",
             "variants": [{"id": 3, "title": "OS", "available": False, "price": "10"}]},
            {"handle": "live", "title": "HOODIE", "published_at": "2026-12-12T00:00:00Z",
             "variants": [{"id": 4, "title": "L", "available": True, "price": "140.00"}]},
        ]
        state = {}
        snap = core.catalog_snapshot(cat[1:], state, now)    # monitoring starts: baseline
        self.assertEqual({e["h"] for e in snap if e.get("soon")}, {"tagged"},
                         "sold-out products already listed are not guessed as upcoming")
        snap = core.catalog_snapshot(cat, state, now)        # new-tee appears later
        soon = {e["h"] for e in snap if e.get("soon")}
        self.assertEqual(soon, {"new-tee", "tagged"}, "new listing never in stock, or labelled by the shop")
        later = core.catalog_snapshot(cat, state, "2026-12-16T00:00:00+00:00")
        self.assertNotIn("new-tee", {e["h"] for e in later if e.get("soon")}, "stale after recent_days")
        self.assertEqual(snap[0]["v"], [[1, "M", False, 4500]])
        self.assertEqual(snap[0]["img"], "//cdn/x.jpg")
        self.assertEqual(state["_ever_avail"], ["live"])
        cat[3]["variants"][0]["available"] = False      # sold out after being on sale
        snap = core.catalog_snapshot(cat, state, now)
        self.assertNotIn("live", {e["h"] for e in snap if e.get("soon")}, "a sold-out release is not 'upcoming'")

    def test_old_page_never_in_stock_is_not_upcoming(self):
        # Kith-style drop: page published 12/8, sold out within minutes, first
        # read on 12/14 -> it is sold out, not "upcoming".
        state = {}
        core.catalog_snapshot([], state, "2026-12-01T00:00:00+00:00")
        jacket = {"handle": "bomber", "title": "Bomber Jacket", "published_at": "2026-12-08T11:00:00-05:00",
                  "variants": [{"id": 1, "title": "M", "available": False, "price": "400"}]}
        snap = core.catalog_snapshot([jacket], state, "2026-12-14T00:00:00+00:00")
        self.assertFalse(snap[0].get("soon"))
        jacket["published_at"] = "2026-12-13T11:00:00-05:00"
        snap = core.catalog_snapshot([jacket], state, "2026-12-14T00:00:00+00:00")
        self.assertTrue(snap[0].get("soon"), "just published, never in stock -> upcoming")
        self.assertEqual(snap[0]["why"], "new")
        snap = core.catalog_snapshot([jacket], state, "2026-12-14T00:00:00+00:00", soon_handles={"bomber"})
        self.assertEqual(snap[0]["why"], "col")

    def test_check_once_stores_snapshot(self):
        orig = (core.fetch_catalog, core.fetch_product_json)
        core.fetch_catalog = lambda store, **k: [{"handle": "a", "title": "A", "variants": []}]
        core.fetch_product_json = lambda *a, **k: {"title": "A", "variants": []}
        try:
            state = core.check_once({"store": "s.com", "targets": []}, {}, "", log=lambda *a: None)
        finally:
            core.fetch_catalog, core.fetch_product_json = orig
        self.assertEqual([e["h"] for e in state["_catalog"]], ["a"])


class PrefillProfileTests(unittest.TestCase):
    PROF = {"email": "a@b.com", "first_name": "CHENG HAO", "last_name": "CHANG", "address1": "7F., No. 107",
            "city": "Taichung City", "country": "Taiwan", "province": "X",
            "zh": {"first_name": "承豪", "last_name": "張", "city": "台中市", "address1": "北屯區太原路三段107號7樓", "bogus": "x"},
            "zh_sites": ["https://www.example-shop.com/collections/all"]}

    def _q(self, url):
        return dict(urllib.parse.parse_qsl(url.split("?", 1)[1]))

    def test_english_profile_elsewhere(self):
        q = self._q(core.checkout_url("skylrk.com", [(1, 1)], self.PROF))
        self.assertEqual(q["checkout[shipping_address][first_name]"], "CHENG HAO")
        self.assertEqual(q["checkout[shipping_address][province]"], "X")

    def test_chinese_profile_for_taiwan_shops(self):
        for store, cur in (("shop.foo.com.tw", ""), ("bar.com", "twd"), ("example-shop.com", ""), ("tw.example-shop.com", "")):
            q = self._q(core.checkout_url(store, [(1, 1)], self.PROF, currency=cur))
            self.assertEqual(q["checkout[shipping_address][first_name]"], "承豪", store)
            self.assertEqual(q["checkout[shipping_address][city]"], "台中市")
            self.assertEqual(q["checkout[shipping_address][country]"], "Taiwan")
            self.assertNotIn("checkout[shipping_address][province]", q)
            self.assertEqual(q["checkout[email]"], "a@b.com", "email kept from the main profile")
        self.assertFalse(core.uses_zh_profile("notexample-shop.com", ["example-shop.com"]))

    def test_shop_pay_mode_sends_email_only(self):
        url = core.checkout_url("shop.foo.com.tw", [(1, 2)], dict(self.PROF, mode="email"))
        self.assertEqual(self._q(url), {"checkout[email]": "a@b.com"})
        self.assertTrue(url.startswith("https://shop.foo.com.tw/cart/1:2?checkout&"))


class SitemapAndRelayTests(unittest.TestCase):
    INDEX = "<sitemapindex><sitemap><loc>https://s.com/sitemap_products_1.xml?from=1&amp;to=9</loc></sitemap></sitemapindex>"
    PRODUCTS = ("<urlset><url><loc>https://s.com/</loc></url>"
                "<url><loc>https://s.com/products/old</loc><lastmod>2026-01-01</lastmod></url>"
                "<url><loc>https://s.com/products/new-tee</loc><lastmod>2026-12-01</lastmod></url>"
                "<url><loc>https://s.com/products/mid</loc><lastmod>2026-06-01</lastmod></url></urlset>")

    def setUp(self):
        core.SITEMAP_CACHE.clear()
        self.texts = []
        self.jsons = []

    def _text(self, url):
        self.texts.append(url)
        return self.INDEX if url.endswith("sitemap.xml") else self.PRODUCTS

    def _json(self, url):
        self.jsons.append(url)
        h = url.split("/products/")[1].split(".js")[0]
        return {"id": 1, "handle": h, "title": h.upper(), "images": ["//cdn.shopify.com/x.jpg"],
                "variants": [{"id": 9, "title": "M", "available": h == "mid", "price": 4500}]}

    def test_new_product_image_from_products_json(self):
        p = core._new_product_payload("s.com", {"handle": "a", "images": [{"src": "//cdn/a.jpg"}], "variants": []})
        self.assertEqual(p["image"], "https:" + "//cdn/a.jpg")
        self.assertIsNone(core.product_image({"images": [{}]}))

    def test_sitemap_catalog_newest_first_with_budget_and_cache(self):
        t = [1000.0]
        cat = core.fetch_catalog_via_sitemap("s.com", max_fetch=2, fetch_text=self._text, fetch_json=self._json, clock=lambda: t[0])
        self.assertEqual([p["handle"] for p in cat], ["new-tee", "mid", "old"])
        self.assertTrue(cat[2]["_stub"], "over budget -> stub, not dropped")
        self.assertEqual(cat[1]["variants"][0], {"id": 9, "title": "M", "available": True, "price": "45.00"})
        self.assertEqual(cat[0]["images"], [{"src": "//cdn.shopify.com/x.jpg"}])
        self.assertIn("sitemap_products_1.xml?from=1&to=9", self.texts[1], "entities decoded")
        self.jsons.clear()
        cat = core.fetch_catalog_via_sitemap("s.com", max_fetch=2, fetch_text=self._text, fetch_json=self._json, clock=lambda: t[0])
        self.assertEqual(len(self.jsons), 1, "only the stub is read; cached ones are reused")
        self.assertFalse(any(p.get("_stub") for p in cat))

    def test_fetch_catalog_falls_back_only_when_blocked(self):
        orig = (core._fetch_products_json, core.fetch_catalog_via_sitemap)
        def blocked(code):
            def f(*a, **k):
                raise urllib.error.HTTPError("u", code, "x", {}, None)
            return f
        try:
            core.fetch_catalog_via_sitemap = lambda store, **k: [{"handle": "a"}]
            core._fetch_products_json = blocked(403)
            self.assertEqual(core.fetch_catalog("s.com"), [{"handle": "a"}])
            core._fetch_products_json = blocked(404)
            with self.assertRaises(urllib.error.HTTPError):
                core.fetch_catalog("s.com")
            core._fetch_products_json = blocked(403)
            core.fetch_catalog_via_sitemap = lambda store, **k: []
            with self.assertRaises(urllib.error.HTTPError):
                core.fetch_catalog("s.com")
        finally:
            core._fetch_products_json, core.fetch_catalog_via_sitemap = orig

    def test_stubs_do_not_show_but_do_not_look_new(self):
        state = {}
        core.catalog_snapshot([{"handle": "a", "variants": []}, {"handle": "b", "_stub": True}], state, "2026-12-01T00:00:00+00:00")
        self.assertEqual([e["h"] for e in state["_catalog"]], ["a"])
        self.assertEqual(state["_seen_at"]["b"], "baseline")
        core.catalog_snapshot([{"handle": "a", "variants": []}, {"handle": "b", "title": "B", "variants": []}], state, "2026-12-05T00:00:00+00:00")
        self.assertNotIn("soon", state["_catalog"][1], "b was in the first list: not new")

    def test_relay_sync(self):
        cfg = core.migrate_config({"version": 2, "stores": [{"id": "skylrk", "domain": "skylrk.com"}, {"id": "hm", "domain": "humanmade.jp", "currency": "JPY"}]})
        state = {"_stores": {"skylrk": {"_catalog": [{"h": "x"}]}, "hm": {"_catalog": [{"h": "tee"}], "_last_check": 0}}}
        calls = []

        class Resp:
            def __init__(self, body): self.body = body
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return json.dumps(self.body).encode()

        def opener(req, timeout=0):
            calls.append((req.get_method(), req.full_url, req.headers.get("Authorization"), req.data))
            if req.get_method() == "GET":
                return Resp({"sha": "abc"})
            return Resp({})
        tok = "github_pat_" + "a" * 30
        digest, msg = core.relay_sync(cfg, state, tok, opener=opener)
        self.assertIn("1 家", msg)
        put = json.loads(calls[1][3])
        self.assertEqual(put["sha"], "abc")
        body = json.loads(base64.b64decode(put["content"]))
        self.assertEqual(list(body["stores"]), ["humanmade.jp"], "skylrk is read by GitHub itself")
        self.assertEqual(calls[0][2], "Bearer " + tok)
        calls.clear()
        self.assertEqual(core.relay_sync(cfg, state, tok, last_digest=digest, opener=opener)[1], "沒有變化，略過同步。")
        self.assertEqual(calls, [])
        with self.assertRaises(ValueError):
            core.relay_sync(cfg, state, "nope", opener=opener)


REAL_UPCOMING = core.upcoming_collection_handles
REAL_FETCH_COLLECTIONS = core.fetch_collections
REAL_FETCH_SITEMAP = core.fetch_sitemap_handles


def setUpModule():
    # check_once looks up the shop's "coming soon" collections and runs the
    # upcoming precursor scan (collections + sitemap) over the network;
    # tests that are not about it get "none" (offline and fast). Without
    # this, fake test stores hit the real network and precursor events
    # leak into unrelated assertions (desktop build test step, 2026-12-18).
    core.upcoming_collection_handles = lambda store, state, **k: set()
    core.fetch_collections = lambda store: []
    core.fetch_sitemap_handles = lambda store: set()


def tearDownModule():
    core.upcoming_collection_handles = REAL_UPCOMING
    core.fetch_collections = REAL_FETCH_COLLECTIONS
    core.fetch_sitemap_handles = REAL_FETCH_SITEMAP


class UpcomingCollectionTests(unittest.TestCase):
    def _fetch(self, calls):
        def f(url):
            calls.append(url)
            if url.endswith("/collections.json?limit=250"):
                return {"collections": [{"handle": "all", "title": "All"}, {"handle": "coming-soon", "title": "Coming Soon"},
                                        {"handle": "fw26", "title": "近日発売予定"}, {"handle": "tees", "title": "Tees"}]}
            return {"products": [{"handle": "jacket" if "coming-soon" in url else "boot"}]}
        return f

    def test_finds_upcoming_collections_and_their_products(self):
        calls, state = [], {}
        hs = REAL_UPCOMING("s.com", state, now=1000, fetch=self._fetch(calls))
        self.assertEqual(hs, {"jacket", "boot"})
        self.assertEqual(state["_soon_cols"]["cols"], ["coming-soon", "fw26"])
        calls.clear()
        REAL_UPCOMING("s.com", state, now=2000, fetch=self._fetch(calls))
        self.assertFalse(any(u.endswith("collections.json?limit=250") for u in calls), "collection list cached for a day")

    def test_missing_collections_json_is_fine(self):
        def boom(url):
            raise urllib.error.HTTPError(url, 404, "x", {}, None)
        state = {}
        self.assertEqual(REAL_UPCOMING("s.com", state, now=1, fetch=boom), set())
        self.assertEqual(state["_soon_cols"]["cols"], [])

    def test_product_in_upcoming_collection_is_soon_even_if_old(self):
        state = {}
        cat = [{"handle": "jacket", "title": "Jacket", "variants": [{"id": 1, "available": False}]},
               {"handle": "tee", "title": "Tee", "variants": [{"id": 2, "available": False}]}]
        core.catalog_snapshot(cat, state, "2026-12-01T00:00:00+00:00", soon_handles={"jacket"})
        self.assertEqual([e.get("soon", False) for e in state["_catalog"]], [True, False])


class UpcomingPrecursorTests(unittest.TestCase):
    def test_new_collection_and_sitemap_handle_alert_once(self):
        orig = (core.fetch_catalog, core.fetch_product_json, core._queue_alert,
                core.fetch_collections, core.fetch_sitemap_handles)
        sent = []
        cols = [{"handle": "all", "title": "All"}]
        core.fetch_catalog = lambda store, **k: [{"handle": "a", "title": "A", "variants": []}]
        core.fetch_product_json = lambda *a, **k: {"title": "A", "variants": []}
        core._queue_alert = lambda state, payload, *a, **k: sent.append(payload)
        core.fetch_collections = lambda store: cols
        core.fetch_sitemap_handles = lambda store: {"a", "secret-drop"}
        try:
            cfg = {"store": "s.com", "targets": []}
            state = core.check_once(cfg, {}, "", log=lambda *a: None)
            # sitemap-only handle alerts on first sight; collections baseline silently
            self.assertEqual([x["handle"] for x in sent], ["secret-drop"])
            cols.append({"handle": "fw26", "title": "FW26"})
            state = core.check_once(cfg, state, "", log=lambda *a: None)
            self.assertEqual([x["handle"] for x in sent], ["secret-drop", "fw26"])
            core.check_once(cfg, state, "", log=lambda *a: None)
            self.assertEqual(len(sent), 2, "precursors dedupe, no repeat alerts")
        finally:
            (core.fetch_catalog, core.fetch_product_json, core._queue_alert,
             core.fetch_collections, core.fetch_sitemap_handles) = orig


class WebWatchTests(unittest.TestCase):
    def _cfg(self):
        return core.migrate_config({"version": 2, "stores": [{"id": "skylrk", "domain": "skylrk.com", "targets": []}]})

    def test_watch_adds_catalog_only_store(self):
        cfg = self._cfg()
        action, dom, _ = core.web_watch_request(cfg, "watch: https://shop.Supreme.com/collections/all")
        self.assertEqual((action, dom), ("watch", "shop.supreme.com"))
        st = core.get_store(cfg, dom)
        self.assertIs(st["alert_new"], False)
        self.assertEqual(st["price_alerts"], "off")
        # survives a config reload, and a normal store gets no alert_new key
        again = core.migrate_config(json.loads(json.dumps(cfg)))
        self.assertIs(core.get_store(again, dom)["alert_new"], False)
        self.assertNotIn("alert_new", core.get_store(again, "skylrk.com"))
        self.assertIn("已經", core.web_watch_request(cfg, "watch：shop.supreme.com")[2])

    def test_unwatch_only_removes_web_added_store(self):
        cfg = self._cfg()
        core.web_watch_request(cfg, "watch: kith.com")
        core.web_watch_request(cfg, "UNWATCH: kith.com")
        self.assertIsNone(core.get_store(cfg, "kith.com"))
        with self.assertRaises(ValueError):
            core.web_watch_request(cfg, "unwatch: skylrk.com")
        for bad in ("hello", "watch: ", "watch: not a domain", "watch: a.com; rm -rf /"):
            with self.assertRaises(ValueError):
                core.web_watch_request(cfg, bad)

    def test_catalog_only_store_sends_no_new_product_alerts(self):
        orig = (core.fetch_catalog, core.fetch_product_json, core._queue_alert)
        sent = []
        cat = [{"handle": "a", "title": "A", "variants": []}]
        core.fetch_catalog = lambda store, **k: cat
        core.fetch_product_json = lambda *a, **k: {"title": "B", "variants": []}
        core._queue_alert = lambda *a, **k: sent.append(a)
        try:
            cfg = {"store": "s.com", "targets": [], "alert_new": False}
            state = core.check_once(cfg, {}, "", log=lambda *a: None)
            cat = cat + [{"handle": "b", "title": "B", "variants": []}]
            state = core.check_once(cfg, state, "", log=lambda *a: None)
        finally:
            core.fetch_catalog, core.fetch_product_json, core._queue_alert = orig
        self.assertEqual(sent, [])
        self.assertEqual(state.get("_auto_handles"), [])
        self.assertEqual([e["h"] for e in state["_catalog"]], ["a", "b"])
        self.assertTrue(state["_catalog"][1].get("soon"), "new, never in stock -> upcoming")

    def test_report(self):
        cfg = self._cfg()
        core.web_watch_request(cfg, "watch: kith.com")
        sid = core.get_store(cfg, "kith.com")["id"]
        blocked = {"_stores": {sid: {"_health": {"last_error": "catalog: HTTP Error 403"}}}}
        self.assertIn("擋住", core.web_watch_report(cfg, blocked, "kith.com"))
        ok = {"_stores": {sid: {"_catalog": [{"h": "a"}, {"h": "b", "soon": True}]}}}
        self.assertIn("2 件商品", core.web_watch_report(cfg, ok, "kith.com"))
        nf = {"_stores": {sid: {"_health": {"last_error": "catalog: HTTP Error 404: Not Found"}}}}
        self.assertIn("不是 Shopify", core.web_watch_report(cfg, nf, "kith.com"))

    def test_finish_removes_unreadable_shop_and_remembers_it(self):
        cfg = self._cfg()
        core.web_watch_request(cfg, "watch: kith.com")
        sid = core.get_store(cfg, "kith.com")["id"]
        state = {"_stores": {sid: {"_health": {"last_error": "catalog: HTTP Error 403: Forbidden"}}}}
        self.assertIn("移除", core.web_watch_finish(cfg, state, "kith.com"))
        self.assertIsNone(core.get_store(cfg, "kith.com"))
        self.assertNotIn(sid, state["_stores"])
        self.assertFalse(state["_web_blocked"]["kith.com"]["not_shopify"])
        # a later successful request clears the record
        core.web_watch_request(cfg, "watch: kith.com")
        state["_stores"][sid] = {"_catalog": [{"h": "a"}]}
        core.web_watch_finish(cfg, state, "kith.com")
        self.assertEqual(state["_web_blocked"], {})
        self.assertIsNotNone(core.get_store(cfg, "kith.com"))


class EncodingTests(unittest.TestCase):
    def test_utf8_roundtrip_and_legacy_locale_file(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "c.json"
            core.save_json(p, {"label": "耳機 DOMO"})
            self.assertEqual(p.read_bytes().decode("utf-8").count("耳機"), 1, "always written as UTF-8")
            self.assertEqual(core.load_json(p, {})["label"], "耳機 DOMO")
            # A file an older Windows build wrote in cp950 still loads.
            p.write_bytes(json.dumps({"label": "耳機"}, ensure_ascii=False).encode("cp950"))
            import locale
            orig = locale.getpreferredencoding
            locale.getpreferredencoding = lambda do_setlocale=True: "cp950"
            try:
                self.assertEqual(core.load_json(p, {})["label"], "耳機")
            finally:
                locale.getpreferredencoding = orig


class PageWatchTests(unittest.TestCase):
    def test_status_from_schema_and_words(self):
        st = core.page_stock_status
        self.assertEqual(st('<script type="application/ld+json">{"offers":{"availability":"https://schema.org/InStock"}}</script>')[0], "in")
        self.assertEqual(st('{"availability": "http://schema.org/OutOfStock"}')[0], "out")
        self.assertEqual(st("<button>加入購物車</button>")[0], "in")
        self.assertEqual(st("<button>Add to Cart</button><span>Sold Out</span>")[0], "out", "sold-out wins")
        self.assertEqual(st("<script>var t='add to cart'</script><p>hello</p>")[0], "unknown", "scripts ignored")

    def test_clean_page_and_ticket_refusal(self):
        p = core.clean_page({"url": "www.nike.com/tw/t/abc", "interval": 5})
        self.assertEqual(p["url"], "https://www.nike.com/tw/t/abc")
        self.assertEqual(p["interval"], core.PAGE_MIN_INTERVAL)
        self.assertEqual(p["name"], "www.nike.com")
        with self.assertRaises(ValueError):
            core.clean_page({"url": "https://tixcraft.com/activity/detail/x"})
        cfg = core.migrate_config({"stores": [], "pages": [{"url": "https://kktix.com/x"}, {"url": "a.com/p"}, {"url": "a.com/p"}]})
        self.assertEqual([p["url"] for p in cfg["pages"]], ["https://a.com/p"])

    def test_alert_only_on_change_to_in_stock(self):
        cfg = {"pages": [core.clean_page({"url": "https://shop.example.com/p", "name": "Shoe"})]}
        state, html = {}, {"v": "<b>Sold out</b>"}
        queued = []
        orig = core._queue_alert
        core._queue_alert = lambda st, p, w, t: queued.append(p)
        try:
            core.check_pages(cfg, state, "", log=lambda *a: None, fetch=lambda u: html["v"], now_ts=1000)
            html["v"] = "<button>Add to cart</button>"
            core.check_pages(cfg, state, "", log=lambda *a: None, fetch=lambda u: html["v"], now_ts=1030)
            self.assertEqual(queued, [], "interval respected")
            core.check_pages(cfg, state, "", log=lambda *a: None, fetch=lambda u: html["v"], now_ts=1200)
            self.assertEqual([p["kind"] for p in queued], ["page"])
            core.check_pages(cfg, state, "", log=lambda *a: None, fetch=lambda u: html["v"], now_ts=1400)
            self.assertEqual(len(queued), 1, "no repeat while still in stock")
            def boom(u):
                raise urllib.error.HTTPError(u, 403, "Forbidden", {}, None)
            core.check_pages(cfg, state, "", log=lambda *a: None, fetch=boom, now_ts=1600)
            self.assertIn("403", state["_pages"]["https://shop.example.com/p"]["error"])
        finally:
            core._queue_alert = orig
        self.assertIn("網頁有貨", core._telegram_text(queued[0])[0])


class DropCalendarTests(unittest.TestCase):
    def test_events_and_window(self):
        from datetime import datetime
        now = datetime(2026, 12, 19, 21, 59)
        ev = [{"name": "Kith x M&M", "at": "2026-12-19 22:00", "url": "https://kith.com/x"},
              {"name": "old", "at": "2026-12-01 10:00"}, {"name": "bad", "at": "soon"},
              {"name": "ticket", "at": "2026-12-20 12:00", "url": "https://tixcraft.com/x"}]
        self.assertEqual([e["name"] for e in core.drop_events(ev, now)], ["Kith x M&M"])
        self.assertEqual(core.drop_window(now, {"enabled": False}, ev)[0], True, "calendar works without weekly mode")
        later = datetime(2026, 12, 19, 22, 30)
        active, nxt = core.drop_window(later, {}, ev)
        self.assertFalse(active)
        self.assertIsNone(nxt)
        self.assertEqual(core.next_drop_event(datetime(2026, 12, 19, 20, 0), ev)["name"], "Kith x M&M")

    def test_relay_carries_pages_and_drops(self):
        cfg = core.migrate_config({"stores": [], "pages": [{"url": "https://a.com/p", "name": "P"}]})
        state = {"_pages": {"https://a.com/p": {"status": "out", "reason": "x", "checked": "t"}}}
        pay = core.relay_payload(cfg, state, drops=[{"name": "D", "at": "2099-01-01 10:00"}])
        self.assertEqual(pay["pages"][0]["status"], "out")
        self.assertEqual(pay["drops"][0]["name"], "D")
        d1 = core._relay_digest(pay)
        state["_pages"]["https://a.com/p"]["checked"] = "t2"
        self.assertEqual(d1, core._relay_digest(core.relay_payload(cfg, state, drops=[{"name": "D", "at": "2099-01-01 10:00"}])))


class CalendarReminderTests(unittest.TestCase):
    def test_raffle_fields_and_reminders(self):
        from datetime import datetime
        ev = [{"name": "Kith x M&M", "at": "2026-12-20 11:00", "url": "https://kith.com/x",
               "raffle_url": "https://raffle.example.com/k", "raffle_end": "2026-12-19 23:59"},
              {"name": "t", "at": "2026-12-20 11:00", "raffle_url": "https://kktix.com/x"}]
        clean = core.drop_events(ev)
        self.assertEqual(len(clean), 1, "ticket raffle link refused")
        self.assertEqual(clean[0]["raffle_end"], "2026-12-19 23:59")
        sent = set()
        due = core.calendar_reminders(datetime(2026, 12, 19, 23, 0), ev, sent)
        self.assertEqual([d[1] for d in due], ["⏰ 抽籤 1 小時後截止"])
        self.assertEqual(due[0][3], "https://raffle.example.com/k")
        self.assertEqual(core.calendar_reminders(datetime(2026, 12, 19, 23, 2), ev, sent), [], "fires once")
        self.assertEqual([d[1] for d in core.calendar_reminders(datetime(2026, 12, 19, 23, 50), ev, sent)],
                         ["⏰ 抽籤 10 分鐘後截止"])
        self.assertEqual(core.calendar_reminders(datetime(2026, 12, 20, 10, 30), ev, sent), [], "nothing due yet")
        self.assertEqual([d[1] for d in core.calendar_reminders(datetime(2026, 12, 20, 10, 51), ev, sent)], ["⏰ 10 分鐘後開賣"])
        self.assertEqual([d[1] for d in core.calendar_reminders(datetime(2026, 12, 20, 11, 0), ev, sent)], ["⏰ 開賣了"])
        self.assertEqual(core.calendar_reminders(datetime(2026, 12, 20, 12, 0), ev, set()), [], "old reminders not replayed")

    def test_push_reminder_channels(self):
        orig = (core.send_status_telegram, core.send_status_discord)
        got = []
        core.send_status_telegram = lambda tg, store, lines, title="": got.append(("tg", title, lines)) or True
        core.send_status_discord = lambda hook, store, lines, title="": got.append(("dc", title, lines)) or True
        try:
            self.assertEqual(core.push_reminder("https://discord/hook", ("1:x", "2"), "⏰ 開賣了", "Kith", "https://k"), ["Telegram", "Discord"])
            self.assertEqual(core.push_reminder("", None, "t", "b"), [])
        finally:
            core.send_status_telegram, core.send_status_discord = orig
        self.assertEqual(got[0], ("tg", "⏰ 開賣了", ["Kith", "https://k"]))


RSS = """<?xml version="1.0"?><rss version="2.0"><channel><title>News</title>
<item><title>Kith x M&amp;M's Collection Release Date: December 20, 11AM ET</title><link>https://news.example.com/kith-mm</link>
<pubDate>Mon, 14 Dec 2026 15:00:00 +0000</pubDate><description>&lt;p&gt;Drops Saturday on kith.com&lt;/p&gt;</description></item>
<item><title>Best Coffee Tables</title><link>https://news.example.com/tables</link><pubDate>Mon, 14 Dec 2026 10:00:00 +0000</pubDate></item>
</channel></rss>"""
ATOM = """<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>Supreme 12月24日 發售</title>
<link rel="alternate" href="https://atom.example.com/sup"/><updated>2026-12-15T01:00:00Z</updated><summary>Week 17</summary></entry></feed>"""


class IntelTests(unittest.TestCase):
    def test_parse_rss_and_atom(self):
        items = core.parse_feed(RSS)
        self.assertEqual(items[0]["title"], "Kith x M&M's Collection Release Date: December 20, 11AM ET")
        self.assertEqual(items[0]["published"], "2026-12-14T15:00:00+00:00")
        self.assertEqual(items[0]["summary"], "Drops Saturday on kith.com")
        self.assertEqual(core.parse_feed(ATOM)[0]["link"], "https://atom.example.com/sup")
        with self.assertRaises(ValueError):
            core.parse_feed('<!DOCTYPE x [<!ENTITY a "b">]><rss/>')

    def test_guess_release(self):
        from datetime import datetime
        now = datetime(2026, 12, 15, 12, 0)
        self.assertEqual(core.guess_release("Release Date: December 20", now), (datetime(2026, 12, 20), False))
        self.assertEqual(core.guess_release("Supreme 12月24日 發售", now)[0].date().isoformat(), "2026-12-24")
        self.assertEqual(core.guess_release("Drops Jan 3rd", now)[0].year, 2027, "early next year")
        self.assertIsNone(core.guess_release("Best Coffee Tables", now))
        self.assertEqual(core.guess_release("Dec 20 at 11:00", now), (datetime(2026, 12, 20), False), "no zone: date only")
        when, has_time = core.guess_release("Dec 20, 11AM ET", now)
        self.assertTrue(has_time)
        local_off = datetime.now().astimezone().utcoffset().total_seconds() / 3600
        self.assertEqual(when, datetime(2026, 12, 20, 11) + core.timedelta(hours=local_off + 5))

    def test_check_intel_baseline_then_alert(self):
        cfg = core.migrate_config({"stores": [], "intel": {"feeds": [{"name": "N", "url": "https://news.example.com/feed"}],
                                                           "keywords": ["kith", "supreme"]}})
        state, queued, feed = {}, [], {"v": RSS}
        orig = core._queue_alert
        core._queue_alert = lambda st, p, w, t: queued.append(p)
        try:
            core.check_intel(cfg, state, "", log=lambda *a: None, fetch=lambda u: feed["v"], now_ts=1_797_000_000)
            self.assertEqual(queued, [], "first read is a silent baseline")
            self.assertEqual(len(state["_intel"]["items"]), 2)
            feed["v"] = RSS.replace("</channel>", "<item><title>Supreme Week 17 Droplist</title><link>https://news.example.com/sup17</link></item></channel>") \
                .replace("<item><title>Best", "<item><title>Nike Air Max Day</title><link>https://news.example.com/nike</link></item><item><title>Best")
            core.check_intel(cfg, state, "", log=lambda *a: None, fetch=lambda u: feed["v"], now_ts=1_797_000_100)
            self.assertEqual(queued, [], "interval respected")
            core.check_intel(cfg, state, "", log=lambda *a: None, fetch=lambda u: feed["v"], now_ts=1_797_002_000)
            self.assertEqual([p["title"] for p in queued], ["Supreme Week 17 Droplist"], "only keyword matches alert")
        finally:
            core._queue_alert = orig
        kith = next(i for i in state["_intel"]["items"] if "kith" in i["link"])
        self.assertTrue(kith["match"])
        self.assertEqual(kith["release"], "2026-12-20T16:00Z", "11AM ET in UTC")
        self.assertIn("情報", core._telegram_text(queued[0])[0])


class IntelRequestTests(unittest.TestCase):
    def test_keyword_and_feed_requests(self):
        cfg = core.migrate_config({"stores": []})
        _, _, msg = core.web_watch_request(cfg, "intel: add Kith, supreme")
        self.assertEqual(cfg["intel"]["keywords"], ["kith", "supreme"])
        self.assertEqual(len(cfg["intel"]["feeds"]), len(core.INTEL_FEEDS), "default feeds")
        core.web_watch_request(cfg, "intel: remove kith")
        self.assertEqual(cfg["intel"]["keywords"], ["supreme"])
        core.web_watch_request(cfg, "intel: feed news.example.com/rss")
        self.assertIn("https://news.example.com/rss", [f["url"] for f in cfg["intel"]["feeds"]])
        core.web_watch_request(cfg, "intel: unfeed https://news.example.com/rss")
        self.assertNotIn("https://news.example.com/rss", [f["url"] for f in cfg["intel"]["feeds"]])
        with self.assertRaises(ValueError):
            core.web_watch_request(cfg, "intel: feed https://tixcraft.com/rss")
        self.assertEqual(core.migrate_config(cfg)["intel"]["keywords"], ["supreme"], "survives reload")


class BudgetBreakerTests(unittest.TestCase):
    def setUp(self):
        self._orig = {n: getattr(core, n) for n in
                      ("fetch_product_json", "fetch_catalog", "_send_payload", "send_status_discord")}
        self.sent = []
        core._send_payload = lambda hook, p: (self.sent.append(p) or True)
        core.send_status_discord = lambda *a, **k: True

    def tearDown(self):
        for n, fn in self._orig.items():
            setattr(core, n, fn)

    def test_cooldown_consecutive_429_five_to_fifteen_minutes(self):
        self.assertEqual(core._cooldown_seconds(1), 60)
        self.assertEqual(core._cooldown_seconds(2), 300)
        self.assertEqual(core._cooldown_seconds(3), 600)
        self.assertEqual(core._cooldown_seconds(4), 900)
        self.assertEqual(core._cooldown_seconds(9), 900)
        self.assertEqual(core._cooldown_seconds(1, retry_after=420), 420, "Retry-After is a floor")
        self.assertEqual(core._cooldown_seconds(1, retry_after=99999), 900, "capped at 15 min")

    def test_retry_after_parsing_and_wait(self):
        import email.message
        hdrs = email.message.Message()
        hdrs["Retry-After"] = "45"
        err = urllib.error.HTTPError("u", 429, "Too Many", hdrs, None)
        self.assertEqual(core._retry_after_seconds(err), 45)
        self.assertEqual(core._retry_wait(err, 3), 45)
        hdrs.replace_header("Retry-After", "3600")
        self.assertIsNone(core._retry_wait(err, 3), "long Retry-After hands over to cooldown")
        self.assertIsNone(core._retry_after_seconds(urllib.error.HTTPError("u", 500, "x", None, None)))

    def test_fetch_json_stops_retrying_on_long_retry_after(self):
        import email.message
        hdrs = email.message.Message()
        hdrs["Retry-After"] = "3600"
        calls = []

        def boom(req, timeout=20):
            calls.append(1)
            raise urllib.error.HTTPError(req.full_url, 429, "Too Many", hdrs, None)
        orig = core.urllib.request.urlopen
        core.urllib.request.urlopen = boom
        try:
            with self.assertRaises(urllib.error.HTTPError):
                core._fetch_json("https://example.invalid/x.json", retries=3)
        finally:
            core.urllib.request.urlopen = orig
        self.assertEqual(len(calls), 1, "no hammering during a long Retry-After")

    def test_budget_gate_caps_per_minute(self):
        saved = dict(core._BUDGET)
        try:
            core._BUDGET.update(count=core.REQUESTS_PER_MINUTE, window_start=1000.0, total=0)
            slept = []
            total = core._budget_gate(clock=lambda: 1061.0, sleep=slept.append)
            self.assertEqual(total, 1, "window resets after 60s")
            snap = core.request_budget_snapshot()
            self.assertEqual(snap["concurrency"], 4)
            self.assertEqual(snap["per_minute"], core.REQUESTS_PER_MINUTE)
        finally:
            core._BUDGET.update(saved)

    def test_scan_lock_file_single_runner_and_stale_takeover(self):
        with tempfile.TemporaryDirectory() as d:
            state = Path(d) / "state.json"
            lock = core._acquire_scan_lock(state)
            self.assertIsNotNone(lock)
            self.assertIsNone(core._acquire_scan_lock(state), "second scan is turned away")
            import os as _os
            old = core.time.time() - 1000
            _os.utime(lock, (old, old))
            lock2 = core._acquire_scan_lock(state)
            self.assertIsNotNone(lock2, "stale lock from a crashed scan is taken over")
            lock2.unlink()

    def test_unlisted_rotation_alerts_when_direct_link_purchasable(self):
        cfg = {"store": "skylrk.com", "targets": [{"handle": "tee", "variants": []}]}
        core.fetch_catalog = lambda store, **k: [{"handle": "tee", "title": "Tee", "variants": []}]
        products = {
            "tee": {"title": "Tee", "handle": "tee",
                    "variants": [{"id": 1, "title": "M", "price": 1000, "available": False}]},
            "gone-a": {"title": "Gone A", "handle": "gone-a",
                       "variants": [{"id": 2, "title": "M", "price": 6000, "available": True}]},
            "gone-b": {"title": "Gone B", "handle": "gone-b",
                       "variants": [{"id": 3, "title": "M", "price": 6000, "available": False}]},
        }
        fetched = []
        core.fetch_product_json = lambda store, h, **k: (fetched.append(h) or products[h])
        state = {"_known_products": ["tee"], "_auto_handles": [],
                 "_unlisted": ["gone-a", "gone-b", "gone-c"], "_status_sent": {"sent_at": "x"}}
        products["gone-c"] = {"title": "Gone C", "handle": "gone-c", "variants": []}
        state = core.check_once(cfg, state, HOOK, log=lambda *a: None)
        self.assertEqual([h for h in fetched if h.startswith("gone")], ["gone-a", "gone-b"],
                         "only 2 unlisted handles per round, inside the budget")
        self.assertEqual([(p["kind"], p["handle"]) for p in self.sent], [("restock", "gone-a")])
        self.assertNotIn("gone-a", state["_unlisted"])
        self.assertIn("gone-a", state["_auto_handles"], "back under normal monitoring")
        self.assertIn("round_requests", state["_budget"])


class EventStatusTests(unittest.TestCase):
    def test_status_changes_and_late_window(self):
        from datetime import datetime
        ev = [{"name": "Kith Bomber", "at": "2026-12-20 11:00", "url": "https://kith.com/products/kith-bomber?variant=1"},
              {"name": "no link", "at": "2026-12-20 11:00"}]
        self.assertEqual(core.event_product(ev[0]), ("kith.com", "kith-bomber"))
        self.assertIsNone(core.event_product(ev[1]))
        self.assertEqual(core.event_product({"url": "https://www.nike.com/tw/t/x"}), None)
        stock = {"v": None}

        def fetch(d, h):
            if stock["v"] is None:
                raise urllib.error.HTTPError("u", 404, "nf", {}, None)
            return {"variants": [{"available": a} for a in stock["v"]]}
        book = {}
        t = 1_797_000_000
        ch = core.check_event_statuses(ev, book, datetime(2026, 12, 19, 9, 0), fetch, now_ts=t)
        key = core.event_key(core.drop_events(ev)[0])
        self.assertEqual((ch, book[key]["state"]), ([], "unlisted"))
        stock["v"] = [False, False]
        self.assertEqual(core.check_event_statuses(ev, book, datetime(2026, 12, 19, 9, 5), fetch, now_ts=t + 300), [], "idle interval")
        ch = core.check_event_statuses(ev, book, datetime(2026, 12, 19, 9, 11), fetch, now_ts=t + 660)
        self.assertEqual([(c[1], c[2]) for c in ch], [("unlisted", "soon")])
        # 11:10, not on sale yet -> late: drop window stays active
        now = datetime(2026, 12, 20, 11, 30)
        core.check_event_statuses(ev, book, now, fetch, now_ts=t + 90000)
        self.assertTrue(core.event_late(now, ev[0], book[key]))
        self.assertTrue(core.drop_window(now, {"after": 10}, ev, book)[0])
        self.assertFalse(core.drop_window(now, {"after": 10}, ev)[0], "without statuses the window has ended")
        stock["v"] = [False, True]
        ch = core.check_event_statuses(ev, book, datetime(2026, 12, 20, 11, 31), fetch, now_ts=t + 90060)
        self.assertEqual([(c[1], c[2]) for c in ch], [("soon", "live")])
        self.assertEqual(core.event_status_text(book[key]), "🟢 開賣中・有貨 1/2")
        stock["v"] = [False, False]
        ch = core.check_event_statuses(ev, book, datetime(2026, 12, 20, 11, 40), fetch, now_ts=t + 90600)
        self.assertEqual([(c[1], c[2]) for c in ch], [("live", "soldout")])
        def boom(d, h):
            raise OSError("down")
        core.check_event_statuses(ev, book, datetime(2026, 12, 20, 11, 41), boom, now_ts=t + 90700)
        self.assertEqual(book[key]["state"], "soldout", "a network blip keeps the last state")


class HeartbeatTests(unittest.TestCase):
    def test_round_recorded_and_capped(self):
        import time as _time
        state = {}
        for i in range(25):
            core._heartbeat_round(state, _time.time() - 1, 20, 0, False, 1)
        hb = state["_heartbeat"]
        self.assertTrue(hb["last_round_ok"])
        self.assertTrue(hb["last_ok_at"])
        self.assertEqual(len(hb["rounds"]), 20)
        self.assertEqual(hb["rounds"][-1]["events"], 1)

    def test_failed_round_keeps_last_ok(self):
        import time as _time
        state = {}
        core._heartbeat_round(state, _time.time(), 20, 0, False, 0)
        ok_at = state["_heartbeat"]["last_ok_at"]
        core._heartbeat_round(state, _time.time(), 20, 15, True, 0)
        self.assertFalse(state["_heartbeat"]["last_round_ok"])
        self.assertEqual(state["_heartbeat"]["last_ok_at"], ok_at)

    def _stall_state(self, gap_minutes, alerted_hours_ago=None):
        from datetime import datetime, timedelta, timezone
        last_ok = datetime(2026, 12, 21, 15, 56, 9, tzinfo=timezone.utc)  # 23:56 Taipei
        hb = {"last_ok_at": last_ok.isoformat()}
        now_ts = (last_ok + timedelta(minutes=gap_minutes)).timestamp()
        if alerted_hours_ago is not None:
            hb["stall_alerted_at"] = datetime.fromtimestamp(
                now_ts - alerted_hours_ago * 3600, timezone.utc).isoformat()
        return {"_heartbeat": hb}, now_ts

    def test_routine_github_delay_no_stall_alert(self):
        # 36/46-minute gaps are routine Actions delay, not an outage.
        for gap in (25, 36, 46, 89):
            state, now_ts = self._stall_state(gap)
            self.assertFalse(
                core._maybe_stall_alert(state, "skylrk.com", "https://hook", None,
                                        lambda *a: None, now_ts=now_ts),
                f"{gap} min gap must not alert")

    def test_stall_alert_once_per_gap_at_90_min(self):
        state, now_ts = self._stall_state(90)
        sent = []
        orig = core.send_status_discord
        core.send_status_discord = lambda url, store, lines, title="": sent.append((title, lines)) or True
        try:
            self.assertTrue(core._maybe_stall_alert(state, "skylrk.com", "https://hook", None,
                                                    lambda *a: None, now_ts=now_ts))
            self.assertFalse(core._maybe_stall_alert(state, "skylrk.com", "https://hook", None,
                                                     lambda *a: None, now_ts=now_ts),
                             "same gap must not alert twice")
        finally:
            core.send_status_discord = orig
        self.assertEqual(sent[0][0], "監測停擺")
        self.assertIn("90 分鐘", sent[0][1][0])
        # Taipei human-readable time, no raw ISO UTC string.
        self.assertIn("12/21 23:56 台北時間", sent[0][1][0])
        self.assertNotIn("+00:00", " ".join(sent[0][1]))
        self.assertNotIn("可能漏掉", " ".join(sent[0][1]))
        self.assertIn("備援層", sent[0][1][1])
        self.assertTrue(state["_heartbeat"]["stall_alerted_at"])

    def test_stall_alert_cooldown(self):
        orig = core.send_status_discord
        core.send_status_discord = lambda url, store, lines, title="": True
        try:
            state, now_ts = self._stall_state(120, alerted_hours_ago=1)
            self.assertFalse(core._maybe_stall_alert(state, "skylrk.com", "https://hook", None,
                                                     lambda *a: None, now_ts=now_ts),
                             "within 6h cooldown must not re-alert")
            state, now_ts = self._stall_state(120, alerted_hours_ago=7)
            self.assertTrue(core._maybe_stall_alert(state, "skylrk.com", "https://hook", None,
                                                    lambda *a: None, now_ts=now_ts),
                            "after cooldown a new long gap alerts again")
        finally:
            core.send_status_discord = orig

    def test_no_stall_alert_when_fresh_or_unknown(self):
        from datetime import datetime, timezone
        fresh = {"_heartbeat": {"last_ok_at": datetime.now(timezone.utc).isoformat()}}
        self.assertFalse(core._maybe_stall_alert(fresh, "s", "https://hook", None, lambda *a: None))
        self.assertFalse(core._maybe_stall_alert({}, "s", "https://hook", None, lambda *a: None))

    def test_notify_delay_recorded(self):
        import time as _time
        state = {}
        core._queue_alert(state, {"kind": "restock", "handle": "x"}, "https://hook", None)
        state["_pending"][0]["queued_at"] = _time.time() - 42
        orig = core._send_payload
        core._send_payload = lambda url, p: True
        try:
            core._flush_pending(state, "https://hook", lambda *a: None)
        finally:
            core._send_payload = orig
        hb = state["_heartbeat"]
        self.assertGreaterEqual(hb["last_notify_delay_secs"], 41)
        self.assertEqual(hb["last_notify_kind"], "restock")

    def test_aggregate_heartbeat_stalled_flag(self):
        from datetime import datetime, timedelta, timezone
        old = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat()
        agg = core.aggregate_heartbeat({"_stores": {"a": {"_heartbeat": {"last_ok_at": old}}}})
        self.assertTrue(agg["stalled"])
        self.assertGreaterEqual(agg["age_secs"], 1790)


class NotifyFilterTests(unittest.TestCase):
    def _payload(self, **kw):
        p = {"kind": "restock", "store": "skylrk.com", "handle": "hoodie-2",
             "title": "HOODIE - SUPER BLUE", "label": "SUPER BLUE / M",
             "price": 14000, "variant_id": 1, "quantity": 1}
        p.update(kw)
        return p

    def test_precursor_default_off_restock_new_on(self):
        f = core.clean_notify_filter({})
        self.assertTrue(core.notify_filter_allows(self._payload(), f))
        self.assertTrue(core.notify_filter_allows(
            self._payload(kind="new", label=None, labels=["M"]), f))
        self.assertFalse(core.notify_filter_allows(
            self._payload(kind="upcoming", label=None, price=None), f),
            "precursor defaults off (2026-12-23 user choice)")

    def test_event_type_off_and_other_store_unaffected(self):
        f = core.clean_notify_filter({"event_types": {"restock": False}})
        self.assertFalse(core.notify_filter_allows(self._payload(), f))
        self.assertFalse(core.notify_filter_allows(self._payload(kind="price"), f),
                         "price alerts ride the restock toggle")
        self.assertTrue(core.notify_filter_allows(
            self._payload(store="other.com"), f), "filter is SKYLRK-only")
        self.assertTrue(core.notify_filter_allows(self._payload(), None),
                        "no filter file = alert all (desktop installs)")

    def test_product_only_exclude_keywords(self):
        only = core.clean_notify_filter(
            {"products": {"mode": "only", "keywords": ["earbuds"]}})
        self.assertFalse(core.notify_filter_allows(self._payload(), only))
        self.assertTrue(core.notify_filter_allows(self._payload(
            handle="in-ear-wired-earbuds", title="LED EARBUDS", label="PAPER"), only))
        excl = core.clean_notify_filter(
            {"products": {"mode": "exclude", "keywords": ["HOODIE"]}})
        self.assertFalse(core.notify_filter_allows(self._payload(), excl))

    def test_sizes_and_price_cap(self):
        f = core.clean_notify_filter({"sizes": ["L", "XL"], "max_price_usd": 100})
        self.assertFalse(core.notify_filter_allows(self._payload(), f),
                         "M not in sizes and $140 over cap")
        self.assertTrue(core.notify_filter_allows(
            self._payload(label="SUPER BLUE / Large", price=9000), f),
            "size alias Large=L, price under cap")
        self.assertTrue(core.notify_filter_allows(
            self._payload(kind="new", label=None, labels=["S", "L"], price=9000), f),
            "new product matches via any available variant label")

    def test_filtered_alert_not_queued_but_state_updates(self):
        orig = (core.fetch_product_json, core.fetch_catalog,
                core._send_payload, core.send_status_discord, core.NOTIFY_FILTER_PATH)
        sent = []
        product = {"title": "HOODIE", "handle": "hoodie-2", "variants": [
            {"id": 1, "title": "M", "price": 14000, "available": False}]}
        core.fetch_product_json = lambda store, handle, **k: product
        core.fetch_catalog = lambda store, **k: []
        core._send_payload = lambda hook, p: sent.append(p) or True
        core.send_status_discord = lambda *a, **k: True
        try:
            with tempfile.TemporaryDirectory() as d:
                fp = Path(d) / "notify_filter.json"
                fp.write_text(json.dumps({"event_types": {"restock": False}}))
                core.NOTIFY_FILTER_PATH = fp
                cfg = {"store": "skylrk.com",
                       "targets": [{"handle": "hoodie-2", "variants": []}]}
                state = core.check_once(cfg, {}, HOOK, log=lambda *a: None)
                product["variants"][0]["available"] = True
                state = core.check_once(cfg, state, HOOK, log=lambda *a: None)
                self.assertEqual(sent, [], "filtered restock is not pushed")
                self.assertTrue(state["hoodie-2:1"]["available"],
                                "state still updates under the filter")
        finally:
            (core.fetch_product_json, core.fetch_catalog, core._send_payload,
             core.send_status_discord, core.NOTIFY_FILTER_PATH) = orig
