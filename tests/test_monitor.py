import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import monitor  # noqa: E402

MOCK = {
    "title": "LED IN-EAR WIRED EARBUDS",
    "handle": "in-ear-wired-earbuds",
    "variants": [
        {"id": 46444586926259, "title": "PAPER", "price": 2500, "available": False},
        {"id": 111, "title": "PASTEL", "price": 2500, "available": True},
    ],
}


def test_flip_detection_and_dedupe():
    monitor.fetch_product_json = lambda store, handle: MOCK
    sent = []
    status_sent = []
    monitor.send_discord = lambda *a, **k: sent.append(a) or True
    monitor.send_status_discord = lambda *a, **k: status_sent.append(a) or True
    config = {"store": "skylrk.com", "targets": [{"handle": "in-ear-wired-earbuds", "variants": []}]}
    state = monitor.check_once(config, {}, "https://example.invalid/hook")
    assert len(sent) == 1, "PASTEL available on first run -> 1 alert"
    assert len(status_sent) == 1, "first run -> 1 startup summary"
    state = monitor.check_once(config, state, "https://example.invalid/hook")
    assert len(sent) == 1, "still available -> no duplicate alert"
    assert len(status_sent) == 1, "startup summary only once"
    assert monitor.fmt_price(87900) == "879.00"
    print("OK: flip detection, dedupe, price formatting")


if __name__ == "__main__":
    test_flip_detection_and_dedupe()
