"""Core logic for the SKYLRK restock monitor program.

Shopify stores expose a public product JSON at
https://<store>/products/<handle>.js where each variant carries an
`available` boolean and a price in cents. The monitor polls that
endpoint for the targets in config.json, compares against state.json,
and sends a Discord webhook message only when a variant flips from
sold out to available. No third-party packages.
"""

import json
import os
import re
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

USER_AGENT = "skylrk-restock-monitor/2.0 (+https://github.com/playhere888-cat/skylrk-restock-monitor)"
ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = ROOT / "config.json"
DEFAULT_STATE = ROOT / "state.json"


# ---------- config / state ----------

def load_json(path, default):
    try:
        return json.loads(Path(path).read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(path, data):
    Path(path).write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def load_config(path=DEFAULT_CONFIG):
    config = load_json(path, {})
    config.setdefault("store", "skylrk.com")
    config.setdefault("currency", "")
    config.setdefault("targets", [])
    return config


def parse_handle(text):
    """Accept a product URL or a bare handle and return the handle."""
    text = (text or "").strip()
    m = re.search(r"/products/([A-Za-z0-9\-_]+)", text)
    if m:
        return m.group(1)
    if re.fullmatch(r"[A-Za-z0-9\-_]+", text):
        return text
    raise ValueError(f"無法解析商品 handle：{text!r}")


def add_target(config, handle, label=None):
    handle = parse_handle(handle)
    for t in config["targets"]:
        if t.get("handle") == handle:
            return False
    entry = {"handle": handle, "variants": []}
    if label:
        entry["label"] = label
    config["targets"].append(entry)
    return True


def remove_target(config, handle):
    handle = parse_handle(handle)
    before = len(config["targets"])
    config["targets"] = [t for t in config["targets"] if t.get("handle") != handle]
    return len(config["targets"]) < before


# ---------- store ----------

def fetch_product_json(store, handle, retries=3):
    url = f"https://{store}/products/{handle}.js"
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    delay = 5
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < retries - 1:
                time.sleep(delay)
                delay *= 2
                continue
            raise
    raise RuntimeError("unreachable")


def fmt_price(cents):
    return f"{(cents or 0) / 100:,.2f}"


def variant_label(target, variant):
    label = target.get("label")
    vtitle = variant.get("title") or "Default"
    return f"{label} / {vtitle}" if label and vtitle not in ("Default Title", label) else (label or vtitle)


def target_variants(target, product):
    """Variants of `product` selected by target (empty variants list = all)."""
    wanted = target.get("variants") or []
    out = []
    for v in product.get("variants", []):
        if wanted and v.get("id") not in wanted and v.get("title") not in wanted:
            continue
        out.append(v)
    return out


def status_rows(config):
    """Live stock snapshot: one row per monitored variant."""
    store = config["store"]
    rows = []
    for target in config["targets"]:
        handle = target["handle"]
        try:
            product = fetch_product_json(store, handle)
        except Exception as e:  # noqa: BLE001 - report per-target failure
            rows.append({"handle": handle, "error": str(e)})
            continue
        for v in target_variants(target, product):
            rows.append({
                "handle": handle,
                "product": product.get("title"),
                "label": variant_label(target, v),
                "variant_id": v.get("id"),
                "price": fmt_price(v.get("price")),
                "available": bool(v.get("available")),
                "url": f"https://{store}/products/{handle}?variant={v.get('id')}",
                "cart_url": f"https://{store}/cart/{v.get('id')}:1",
            })
    return rows


# ---------- Discord ----------

def _post_webhook(webhook_url, payload):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        webhook_url, data=data,
        headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        return 200 <= resp.status < 300


def send_discord(webhook_url, store, product, variant, currency="", label=None):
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
    return _post_webhook(webhook_url, {"username": "Shopify Bot", "embeds": [embed]})


def send_status_discord(webhook_url, store, lines, title="監測啟動"):
    """Startup / newly-added-targets summary so the user can confirm Discord delivery works."""
    embed = {
        "title": f"{title}　{store}",
        "description": "\n".join(lines) if lines else "（尚無監測目標）",
        "color": 0x3498DB,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    return _post_webhook(webhook_url, {"username": "Shopify Bot", "embeds": [embed]})


# ---------- check loop ----------

def check_once(config, state, webhook_url, log=print):
    store = config["store"]
    currency = config.get("currency", "")
    now = datetime.now(timezone.utc).isoformat()
    summary_lines, new_lines = [], []
    for target in config["targets"]:
        handle = target["handle"]
        log(f"[{now}] Checking {store}/products/{handle} ...")
        try:
            product = fetch_product_json(store, handle)
        except Exception as e:  # noqa: BLE001
            log(f"  ! fetch failed: {e}")
            continue
        for variant in target_variants(target, product):
            key = f"{handle}:{variant.get('id')}"
            available = bool(variant.get("available"))
            was = state.get(key, {}).get("available") if key in state else None
            label = variant_label(target, variant)
            log(f"  - {product.get('title')} / {label}: {'有貨' if available else '缺貨'}  價格 {fmt_price(variant.get('price'))}")
            # Alert only on a real restock flip (sold out -> available).
            # A variant seen for the first time is baselined silently, so
            # adding an in-stock product does not spam "restock" alerts.
            flipped = available and was is False
            if flipped:
                log(f"    -> 補貨! {product.get('title')} / {label}")
                if webhook_url:
                    try:
                        ok = send_discord(webhook_url, store, product, variant, currency, label)
                        log(f"    -> Discord: {'sent' if ok else 'failed'}")
                    except Exception as e:  # noqa: BLE001
                        log(f"    -> Discord error: {e}")
            state[key] = {"available": available, "price": variant.get("price"), "checked_at": now}
            product_url = f"https://{store}/products/{handle}?variant={variant.get('id')}"
            line = f"[{label}]({product_url})：{'有貨' if available else '缺貨'}（{fmt_price(variant.get('price'))}）"
            summary_lines.append(line)
            if was is None:
                new_lines.append(line)
    if webhook_url and not state.get("_status_sent"):
        if send_status_discord(webhook_url, store, summary_lines):
            state["_status_sent"] = {"sent_at": now}
            log("  -> Discord startup summary sent")
    elif webhook_url and new_lines:
        if send_status_discord(webhook_url, store, new_lines, title="新增監測"):
            log("  -> Discord new-targets summary sent")
    return state


def run_check(config_path=DEFAULT_CONFIG, state_path=DEFAULT_STATE, log=print):
    config = load_config(config_path)
    state = load_json(state_path, {})
    webhook_url = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    state = check_once(config, state, webhook_url, log=log)
    save_json(state_path, state)
    return state
