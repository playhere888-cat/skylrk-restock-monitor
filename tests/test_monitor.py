import copy
import sys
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


def test_baseline_flip_and_dedupe():
    current = {"mock": copy.deepcopy(MOCK)}
    core.fetch_product_json = lambda store, handle, **k: current["mock"]
    core.fetch_catalog = lambda store, **k: [{"handle": "in-ear-wired-earbuds", "title": "LED", "variants": []}]
    sent, status_sent = [], []
    core.send_discord = lambda *a, **k: sent.append(a) or True
    core.send_status_discord = lambda *a, **k: status_sent.append(a) or True
    config = {"store": "skylrk.com", "targets": [{"handle": "in-ear-wired-earbuds", "variants": []}]}
    hook = "https://example.invalid/hook"

    state = core.check_once(config, {}, hook, log=lambda *a: None)
    assert len(sent) == 0, "first sight of an in-stock variant is a baseline, not a restock alert"
    assert len(status_sent) == 1, "first run -> 1 startup summary"

    current["mock"]["variants"][0]["available"] = True  # PAPER restocks
    state = core.check_once(config, state, hook, log=lambda *a: None)
    assert len(sent) == 1, "sold out -> available flip -> 1 restock alert"

    state = core.check_once(config, state, hook, log=lambda *a: None)
    assert len(sent) == 1, "still available -> no duplicate alert"
    assert len(status_sent) == 1, "startup summary only once"
    assert core.fmt_price(87900) == "879.00"


def test_new_product_detection():
    catalog = {"items": [{"handle": "in-ear-wired-earbuds", "title": "LED", "variants": [{"id": 1, "price": "25.00", "available": False}]}]}
    core.fetch_catalog = lambda store, **k: catalog["items"]
    core.fetch_product_json = lambda store, handle, **k: {"title": handle, "handle": handle, "variants": [{"id": 9, "title": "X", "price": 1000, "available": False}]}
    new_sent = []
    core.send_new_product_discord = lambda *a, **k: new_sent.append(a) or True
    core.send_discord = lambda *a, **k: True
    core.send_status_discord = lambda *a, **k: True
    config = {"store": "skylrk.com", "targets": [{"handle": "in-ear-wired-earbuds", "variants": []}]}
    hook = "https://example.invalid/hook"

    state = core.check_once(config, {}, hook, log=lambda *a: None)
    assert len(new_sent) == 0, "first catalog sighting is a silent baseline"

    catalog["items"].append({"handle": "brand-new", "title": "NEW THING", "variants": [{"id": 2, "price": "50.00", "available": True}]})
    state = core.check_once(config, state, hook, log=lambda *a: None)
    assert len(new_sent) == 1, "new handle -> 1 上新通知"
    assert "brand-new" in state.get("_auto_handles", []), "new product auto-added to restock monitoring"
    assert "brand-new:9" in state, "auto-added product is stock-checked in the same run"

    state = core.check_once(config, state, hook, log=lambda *a: None)
    assert len(new_sent) == 1, "known product does not re-alert"


def test_targets_and_parsing():
    assert core.parse_handle("https://skylrk.com/products/domo?variant=1") == "domo"
    assert core.parse_handle("domo-m-frog") == "domo-m-frog"
    config = {"store": "skylrk.com", "targets": []}
    assert core.add_target(config, "https://skylrk.com/products/domo") is True
    assert core.add_target(config, "domo") is False, "duplicate add is a no-op"
    assert core.remove_target(config, "domo") is True
    assert config["targets"] == []
    print("OK: baseline, flip detection, dedupe, price formatting, target management, new-product alerts")


if __name__ == "__main__":
    test_baseline_flip_and_dedupe()
    test_new_product_detection()
    test_targets_and_parsing()
