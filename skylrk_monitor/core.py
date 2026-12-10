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


DEFAULT_TARGETS = [{'handle': 'in-ear-wired-earbuds', 'label': 'PAPER', 'note': 'LED IN-EAR WIRED EARBUDS', 'variants': [], 'quantity': 5}, {'handle': 'in-ear-wired-earbuds-1', 'label': 'FROG', 'note': 'LED IN-EAR WIRED EARBUDS', 'variants': [], 'quantity': 5}, {'handle': 'in-ear-wired-earbuds-2', 'label': 'PASTEL', 'note': 'LED IN-EAR WIRED EARBUDS', 'variants': [], 'quantity': 5}, {'handle': 'in-ear-wired-earbuds-3', 'label': 'LAKE', 'note': 'LED IN-EAR WIRED EARBUDS', 'variants': [], 'quantity': 5}, {'handle': 'hoodie-2', 'variants': []}, {'handle': 'boxer-brief-3-pack-3', 'variants': []}, {'handle': 'domo', 'variants': [], 'label': 'DOMO (S)'}, {'handle': 'domo-spa', 'variants': [], 'label': 'DOMO (S)'}, {'handle': 'domo-puff', 'variants': [], 'label': 'DOMO (S)'}, {'handle': 'domo-factory', 'variants': [], 'label': 'DOMO (S)'}, {'handle': 'domo-m-powder', 'variants': [], 'label': 'DOMO (M)'}, {'handle': 'domo-m-jet', 'variants': [], 'label': 'DOMO (M)'}, {'handle': 'domo-m-frog', 'variants': [], 'label': 'DOMO (M)'}, {'handle': 'juice-i', 'variants': [], 'label': 'JUICE'}, {'handle': 'juice-i-1', 'variants': [], 'label': 'JUICE'}, {'handle': 'juice-i-2', 'variants': [], 'label': 'JUICE'}, {'handle': 'usb-c-charging-cable', 'variants': [], 'label': 'USB-C'}, {'handle': 'lightning-charging-cable', 'variants': [], 'label': 'Lightning'}]


def ensure_default_config(path=DEFAULT_CONFIG):
    """First run of the packaged app: seed config.json with default targets."""
    p = Path(path)
    if p.exists():
        return False
    save_json(p, {"store": "skylrk.com", "currency": "USD", "targets": [dict(t) for t in DEFAULT_TARGETS]})
    return True

# ---------- store ----------

def fetch_product_json(store, handle, retries=3, currency=""):
    url = f"https://{store}/products/{handle}.js"
    if currency:
        url += f"?currency={currency}"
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


def fetch_catalog(store, max_pages=5, currency=""):
    """All products in the store's public catalog (/products.json)."""
    products = []
    for page in range(1, max_pages + 1):
        url = f"https://{store}/products.json?limit=250&page={page}"
        if currency:
            url += f"&currency={currency}"
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            batch = json.loads(resp.read().decode("utf-8")).get("products", [])
        if not batch:
            break
        products.extend(batch)
    return products


def catalog_price_cents(product):
    prices = []
    for v in product.get("variants", []):
        p = v.get("price")
        try:
            prices.append(int(round(float(p) * 100)))
        except (TypeError, ValueError):
            continue
    return min(prices) if prices else 0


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
            product = fetch_product_json(store, handle, currency=config.get("currency", ""))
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
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return 200 <= resp.status < 300
    except Exception:  # noqa: BLE001 - webhook failures must never crash monitoring
        return False


def product_image(product):
    img = product.get("featured_image") or ((product.get("images") or [None])[0])
    if img and img.startswith("//"):
        img = "https:" + img
    return img


DASHBOARD_URL = "https://playhere888-cat.github.io/skylrk-restock-monitor/"


def send_discord(webhook_url, store, product, variant, currency="", label=None, quantity=1):
    product_url = f"https://{store}/products/{product.get('handle')}?variant={variant.get('id')}"
    cart_url = f"https://{store}/cart/{variant.get('id')}:{quantity}?checkout"
    price_text = fmt_price(variant.get("price")) + (f" {currency}" if currency else "")
    embed = {
        "title": f"補貨通知　{store}",
        "url": product_url,
        "description": f"[{product.get('title', 'Product')}]({product_url})\n[直接結帳]({cart_url})",
        "color": 0x2ECC71,
        "fields": [
            {"name": "價格", "value": price_text, "inline": True},
            {"name": "有貨", "value": label or variant.get("title") or "Default", "inline": True},
            {"name": "網站", "value": product_url, "inline": False},
            {"name": "手機監測網頁", "value": DASHBOARD_URL, "inline": False},
        ],
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    img = product_image(product)
    if img:
        embed["thumbnail"] = {"url": img}
    return _post_webhook(webhook_url, {"username": "Shopify Bot", "embeds": [embed]})


def send_new_product_discord(webhook_url, store, product, currency=""):
    handle = product.get("handle")
    product_url = f"https://{store}/products/{handle}"
    variants = product.get("variants", [])
    avail = [v for v in variants if v.get("available")]
    price_text = fmt_price(catalog_price_cents(product)) + (f" {currency}" if currency else "")
    desc = f"[{product.get('title', 'Product')}]({product_url})"
    if avail:
        desc += f"\n[直接結帳](https://{store}/cart/{avail[0].get('id')}:1?checkout)"
    stock = f"有貨 {len(avail)}/{len(variants)} 款式" if variants else "尚無款式資訊"
    embed = {
        "title": f"上新通知　{store}",
        "url": product_url,
        "description": desc,
        "color": 0xF1C40F,
        "fields": [
            {"name": "價格", "value": price_text, "inline": True},
            {"name": "庫存", "value": stock, "inline": True},
            {"name": "網站", "value": product_url, "inline": False},
            {"name": "手機監測網頁", "value": DASHBOARD_URL, "inline": False},
        ],
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    img = product_image(product)
    if img:
        embed["thumbnail"] = {"url": img}
    return _post_webhook(webhook_url, {"username": "Shopify Bot", "embeds": [embed]})


def send_status_discord(webhook_url, store, lines, title="監測啟動"):
    """Startup / newly-added-targets summary so the user can confirm Discord delivery works."""
    embed = {
        "title": f"{title}　{store}",
        "description": ("\n".join(lines) if lines else "（尚無監測目標）") + f"\n\n手機監測網頁：{DASHBOARD_URL}",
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

    # --- new-product (上新) detection ---
    # Baseline the catalog silently the first time; afterwards any handle
    # not seen before triggers an 上新通知 and is auto-added to restock
    # monitoring via state["_auto_handles"].
    try:
        catalog = fetch_catalog(store, currency=currency)
    except Exception as e:  # noqa: BLE001
        log(f"  ! catalog fetch failed: {e}")
        catalog = []
    if catalog:
        handles = [p.get("handle") for p in catalog if p.get("handle")]
        known = state.get("_known_products")
        if known is None:
            state["_known_products"] = sorted(set(handles))
            log(f"  -> catalog baseline recorded ({len(handles)} products)")
        else:
            auto = state.setdefault("_auto_handles", [])
            for product in catalog:
                h = product.get("handle")
                if h and h not in known:
                    log(f"  -> 上新! {product.get('title')} ({h})")
                    avail = [v for v in product.get("variants", []) if v.get("available")]
                    first_vid = avail[0].get("id") if avail else "-"
                    log(f"NEW_EVENT {h} {first_vid} {product.get('title')}")
                    if webhook_url:
                        try:
                            ok = send_new_product_discord(webhook_url, store, product, currency)
                            log(f"    -> Discord: {'sent' if ok else 'failed'}")
                        except Exception as e:  # noqa: BLE001
                            log(f"    -> Discord error: {e}")
                    known.append(h)
                    if h not in auto:
                        auto.append(h)
            state["_known_products"] = sorted(set(known))

    config_handles = {t["handle"] for t in config["targets"]}
    effective_targets = list(config["targets"]) + [
        {"handle": h, "variants": []}
        for h in state.get("_auto_handles", [])
        if h not in config_handles
    ]
    # Fetch all products concurrently; process sequentially for deterministic state.
    from concurrent.futures import ThreadPoolExecutor

    def _fetch(t):
        try:
            return t["handle"], fetch_product_json(store, t["handle"], currency=currency), None
        except Exception as e:  # noqa: BLE001
            return t["handle"], None, e

    fetched = {}
    with ThreadPoolExecutor(max_workers=8) as pool:
        for handle, product, err in pool.map(_fetch, effective_targets):
            fetched[handle] = (product, err)
    for target in effective_targets:
        handle = target["handle"]
        log(f"[{now}] Checking {store}/products/{handle} ...")
        product, err = fetched.get(handle, (None, None))
        if err is not None or product is None:
            log(f"  ! fetch failed: {err}")
            continue
        img = product_image(product)
        if img:
            state.setdefault("_images", {})[handle] = img
        if product.get("title"):
            state.setdefault("_titles", {})[handle] = product["title"]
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
                qty = int(target.get("quantity") or 1)
                log(f"    -> 補貨! {product.get('title')} / {label}")
                log(f"RESTOCK_EVENT {handle} {variant.get('id')} {qty} {product.get('title')} / {label}")
                if webhook_url:
                    try:
                        ok = send_discord(webhook_url, store, product, variant, currency, label, qty)
                        log(f"    -> Discord: {'sent' if ok else 'failed'}")
                    except Exception as e:  # noqa: BLE001
                        log(f"    -> Discord error: {e}")
            state[key] = {"available": available, "price": variant.get("price"),
                          "title": variant.get("title") or label, "checked_at": now}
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
