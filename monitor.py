#!/usr/bin/env python3
"""
SKYLRK (Shopify) restock monitor.

How it works
------------
Shopify stores expose a public product JSON at:
    https://<store>/products/<handle>.js
Each variant carries an `available` boolean and a price in cents.
This script polls that endpoint for the products in config.json,
compares against state.json, and sends a Discord webhook message
only when a variant flips from sold-out -> available (or appears
for the first time already available). No third-party packages.

Usage
-----
  python3 monitor.py                # one check (used by GitHub Actions)
  python3 monitor.py --watch        # loop locally
  python3 monitor.py --watch --interval 60
  python3 monitor.py --test-notify  # send a Discord test message

Environment
-----------
  DISCORD_WEBHOOK_URL   Discord webhook (GitHub Secret in Actions).
                        If unset, alerts are printed to the log only.
"""

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.json"
STATE_PATH = ROOT / "state.json"
USER_AGENT = "Mozilla/5.0 (compatible; skylrk-restock-monitor/1.0; personal use)"


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_state(state: dict) -> None:
    STATE_PATH.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def fetch_product_json(store: str, handle: str) -> dict:
    url = f"https://{store}/products/{handle}.js"
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code == 429:
            retry = e.headers.get("Retry-After", "?")
            raise RuntimeError(f"HTTP 429 rate-limited (Retry-After: {retry}). Back off; do not retry in a tight loop.") from e
        raise RuntimeError(f"HTTP {e.code} fetching {url}") from e
    except urllib.error.URLError as e:
        raise RuntimeError(f"Network error fetching {url}: {e.reason}") from e


def fmt_price(cents) -> str:
    try:
        return f"{int(cents) / 100:,.2f}"
    except (TypeError, ValueError):
        return str(cents)


def variant_matches(variant: dict, wanted: list) -> bool:
    """wanted: list of substrings (case-insensitive). Empty = all variants."""
    if not wanted:
        return True
    title = (variant.get("title") or "").upper()
    return any(w.upper() in title for w in wanted)


def send_discord(webhook_url: str, product: dict, variant: dict, store: str,
                 label: str | None = None, currency: str = "") -> bool:
    product_url = f"https://{store}/products/{product.get('handle')}?variant={variant.get('id')}"
    cart_url = f"https://{store}/cart/{variant.get('id')}:1"
    price_text = fmt_price(variant.get("price")) + (f" {currency}" if currency else "")
    embed = {
        "title": f"補貨通知　{store}",
        "url": product_url,
        "description": f"[{product.get('title', 'Product')}]({product_url})\n[加入購物車]({cart_url})",
        "color": 0x2ECC71,
        "fields": [
            {"name": "價格", "value": price_text, "inline": True},
            {"name": "有貨", "value": label or variant.get("title") or "Default", "inline": True},
            {"name": "網站", "value": product_url, "inline": False},
        ],
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    if product.get("featured_image"):
        img = product["featured_image"]
        embed["thumbnail"] = {"url": img if img.startswith("http") else f"https:{img}"}
    payload = json.dumps({"username": "Shopify Bot", "embeds": [embed]}).encode("utf-8")
    req = urllib.request.Request(webhook_url, data=payload,
                                 headers={"Content-Type": "application/json", "User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return 200 <= resp.status < 300
    except Exception as e:  # noqa: BLE001 - report, don't crash the monitor
        print(f"  ! Discord webhook failed: {e}", file=sys.stderr)
        return False


def send_status_discord(webhook_url: str, store: str, lines: list, title: str = "監測啟動") -> bool:
    """Startup / newly-added-targets summary so the user can confirm Discord delivery works."""
    embed = {
        "title": f"{title}　{store}",
        "description": "\n".join(lines) or "（無監測目標）",
        "color": 0x3498DB,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    payload = json.dumps({"username": "Shopify Bot", "embeds": [embed]}).encode("utf-8")
    req = urllib.request.Request(webhook_url, data=payload,
                                 headers={"Content-Type": "application/json", "User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return 200 <= resp.status < 300
    except Exception as e:  # noqa: BLE001
        print(f"  ! Discord status webhook failed: {e}", file=sys.stderr)
        return False


def check_once(config: dict, state: dict, webhook_url: str | None) -> dict:
    store = config.get("store", "skylrk.com")
    now = datetime.now(timezone.utc).isoformat()
    summary_lines = []
    new_lines = []
    for target in config.get("targets", []):
        handle = target["handle"]
        wanted = target.get("variants", [])
        print(f"[{now}] Checking {store}/products/{handle} ...")
        product = fetch_product_json(store, handle)
        key_prefix = f"{store}:{handle}:"
        for variant in product.get("variants", []):
            if not variant_matches(variant, wanted):
                continue
            vid = str(variant.get("id"))
            key = key_prefix + vid
            available = bool(variant.get("available"))
            was = state.get(key, {}).get("available")
            color = target.get("label") or variant.get("title")
            label = f"{product.get('title')} / {color}"
            print(f"  - {label}: {'有貨' if available else '缺貨'}  價格 {fmt_price(variant.get('price'))}")
            # Alert only on a real restock flip (sold out -> available).
            # A variant seen for the first time is baselined silently, so
            # adding an in-stock product does not spam "restock" alerts.
            flipped = available and was is False
            if flipped:
                print(f"    -> 補貨! {label}")
                if webhook_url:
                    ok = send_discord(webhook_url, product, variant, store,
                                      label=color, currency=config.get("currency", ""))
                    print(f"    -> Discord: {'sent' if ok else 'FAILED'}")
                else:
                    print("    -> (no DISCORD_WEBHOOK_URL set; log only)")
            state[key] = {"available": available, "title": variant.get("title"),
                          "price": variant.get("price"), "checked_at": now}
            product_url = f"https://{store}/products/{product.get('handle')}?variant={variant.get('id')}"
            line = f"[{label}]({product_url})：{'有貨' if available else '缺貨'}（{fmt_price(variant.get('price'))}）"
            summary_lines.append(line)
            if was is None:
                new_lines.append(line)
    if webhook_url and not state.get("_status_sent"):
        if send_status_discord(webhook_url, store, summary_lines):
            state["_status_sent"] = {"sent_at": now}
            print("  -> Discord startup summary sent")
    elif webhook_url and new_lines:
        if send_status_discord(webhook_url, store, new_lines, title="新增監測"):
            print("  -> Discord new-targets summary sent")
    return state


def main() -> int:
    ap = argparse.ArgumentParser(description="SKYLRK restock monitor")
    ap.add_argument("--watch", action="store_true", help="loop forever (local use)")
    ap.add_argument("--interval", type=int, default=60, help="seconds between checks in --watch (min 30)")
    ap.add_argument("--test-notify", action="store_true", help="send one Discord test message and exit")
    args = ap.parse_args()

    config = load_json(CONFIG_PATH, {})
    webhook_url = os.environ.get("DISCORD_WEBHOOK_URL") or config.get("discord_webhook_url")

    if args.test_notify:
        if not webhook_url:
            print("Set DISCORD_WEBHOOK_URL first.", file=sys.stderr)
            return 2
        fake_product = {"title": "測試商品 TEST ITEM", "handle": "in-ear-wired-earbuds"}
        fake_variant = {"id": 0, "title": "TEST", "price": 9900}
        ok = send_discord(webhook_url, fake_product, fake_variant, config.get("store", "skylrk.com"))
        print("Test notification sent." if ok else "Test notification FAILED.")
        return 0 if ok else 1

    interval = max(30, args.interval)
    while True:
        state = load_json(STATE_PATH, {})
        try:
            state = check_once(config, state, webhook_url)
            save_state(state)
        except RuntimeError as e:
            print(f"! {e}", file=sys.stderr)
            if not args.watch:
                return 1
        if not args.watch:
            return 0
        time.sleep(interval)


if __name__ == "__main__":
    raise SystemExit(main())
