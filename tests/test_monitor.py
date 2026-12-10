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
    core.fetch_product_json = lambda store, handle: current["mock"]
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


def test_targets_and_parsing():
    assert core.parse_handle("https://skylrk.com/products/domo?variant=1") == "domo"
    assert core.parse_handle("domo-m-frog") == "domo-m-frog"
    config = {"store": "skylrk.com", "targets": []}
    assert core.add_target(config, "https://skylrk.com/products/domo") is True
    assert core.add_target(config, "domo") is False, "duplicate add is a no-op"
    assert core.remove_target(config, "domo") is True
    assert config["targets"] == []
    print("OK: baseline, flip detection, dedupe, price formatting, target management")


if __name__ == "__main__":
    test_baseline_flip_and_dedupe()
    test_targets_and_parsing()
