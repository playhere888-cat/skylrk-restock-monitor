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
import random
import re
import shutil
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

USER_AGENT = "skylrk-restock-monitor/2.0 (+https://github.com/playhere888-cat/skylrk-restock-monitor)"
ROOT = Path(__file__).resolve().parent.parent


def _user_data_dir():
    if sys.platform == "win32":
        return Path(os.environ.get("APPDATA") or Path.home()) / "SKYLRKMonitor"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "SKYLRKMonitor"
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "skylrk-monitor"


def _data_dir():
    """Where config/state/settings live.

    A PyInstaller --onefile build extracts to a temp dir that is deleted on
    exit, so writing beside __file__ loses every setting on restart. Frozen
    builds (and read-only installs) use the per-user data directory; a repo
    checkout (including GitHub Actions) keeps using the project root.
    """
    env = os.environ.get("SKYLRK_DATA_DIR")
    if env:
        return Path(env)
    if getattr(sys, "frozen", False):
        return _user_data_dir()
    if os.access(ROOT, os.W_OK):
        return ROOT
    return _user_data_dir()


DATA_DIR = _data_dir()
try:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
except OSError:
    pass
DEFAULT_CONFIG = DATA_DIR / "config.json"
DEFAULT_STATE = DATA_DIR / "state.json"


def migrate_legacy_file(name):
    """Copy a data file from an older location (beside the exe / repo root)."""
    dest = DATA_DIR / name
    if dest.exists():
        return
    candidates = []
    if getattr(sys, "frozen", False):
        candidates.append(Path(sys.executable).resolve().parent / name)
    candidates.append(ROOT / name)
    for cand in candidates:
        try:
            if cand.exists() and cand.resolve() != dest.resolve():
                shutil.copy2(cand, dest)
                return
        except OSError:
            continue


# ---------- config / state ----------

def load_json(path, default):
    p = Path(path)
    try:
        return json.loads(p.read_text())
    except FileNotFoundError:
        return default
    except json.JSONDecodeError:
        # Corrupt main file: fall back to the .bak copy written by save_json.
        try:
            return json.loads(Path(str(p) + ".bak").read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            return default


def save_json(path, data):
    """Atomic write: tmp file + os.replace, keeping the previous copy as .bak."""
    p = Path(path)
    text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(text)
    if p.exists():
        try:
            shutil.copy2(p, str(p) + ".bak")
        except OSError:
            pass
    os.replace(tmp, p)


def sanitize_quantity(value):
    try:
        return max(1, min(99, int(value)))
    except (TypeError, ValueError):
        return 1


def load_config(path=DEFAULT_CONFIG):
    migrate_legacy_file(Path(path).name)
    config = load_json(path, {})
    if not isinstance(config, dict):
        config = {}
    config.setdefault("store", "skylrk.com")
    config.setdefault("currency", "")
    targets = config.get("targets")
    config["targets"] = targets if isinstance(targets, list) else []
    for t in config["targets"]:
        if isinstance(t, dict) and "quantity" in t:
            t["quantity"] = sanitize_quantity(t.get("quantity"))
    return config


def parse_handle(text):
    """Accept a product URL or a bare handle and return the handle (lowercase)."""
    text = (text or "").strip()
    m = re.search(r"/products/([A-Za-z0-9\-_]+)", text)
    if m:
        return m.group(1).lower()
    if re.fullmatch(r"[A-Za-z0-9\-_]+", text):
        return text.lower()
    raise ValueError(f"無法解析商品 handle：{text!r}（請貼商品頁網址 /products/... 或 handle）")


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
    migrate_legacy_file(Path(path).name)
    p = Path(path)
    if p.exists():
        return False
    save_json(p, {"store": "skylrk.com", "currency": "USD", "targets": [dict(t) for t in DEFAULT_TARGETS]})
    return True

# ---------- store ----------

def _fetch_json(url, retries=3):
    """GET JSON with retries on transient failures (429/5xx/timeout/conn)."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    delay = 3
    last_err = None
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            last_err = e
            if e.code != 429 and e.code < 500:
                raise
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            last_err = e
        if attempt < retries - 1:
            time.sleep(delay + random.uniform(0, 2))
            delay *= 2
    raise last_err


def fetch_product_json(store, handle, retries=3, currency=""):
    url = f"https://{store}/products/{handle}.js"
    if currency:
        url += f"?currency={currency}"
    return _fetch_json(url, retries=retries)


def fmt_price(cents):
    return f"{(cents or 0) / 100:,.2f}"


def fetch_catalog(store, max_pages=5, currency=""):
    """All products in the store's public catalog (/products.json)."""
    products = []
    for page in range(1, max_pages + 1):
        url = f"https://{store}/products.json?limit=250&page={page}"
        if currency:
            url += f"&currency={currency}"
        batch = _fetch_json(url, retries=2).get("products", [])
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
    wanted_ids = {str(w) for w in wanted}
    out = []
    for v in product.get("variants", []):
        if wanted and str(v.get("id")) not in wanted_ids and v.get("title") not in wanted:
            continue
        out.append(v)
    return out


def status_rows(config):
    """Live stock snapshot: one row per monitored variant (fetched in parallel)."""
    from concurrent.futures import ThreadPoolExecutor

    store = config["store"]

    def _fetch(t):
        try:
            return t, fetch_product_json(store, t["handle"], currency=config.get("currency", "")), None
        except Exception as e:  # noqa: BLE001 - report per-target failure
            return t, None, e

    rows = []
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_fetch, config["targets"]))
    for target, product, err in results:
        handle = target["handle"]
        if err is not None or product is None:
            rows.append({"handle": handle, "error": str(err)})
            continue
        qty = sanitize_quantity(target.get("quantity"))
        for v in target_variants(target, product):
            rows.append({
                "handle": handle,
                "product": product.get("title"),
                "label": variant_label(target, v),
                "variant_id": v.get("id"),
                "price": fmt_price(v.get("price")),
                "available": bool(v.get("available")),
                "url": f"https://{store}/products/{handle}?variant={v.get('id')}",
                "cart_url": f"https://{store}/cart/{v.get('id')}:{qty}?checkout",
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
SHARE_URL = "https://playhere888-cat.github.io/skylrk-restock-monitor/share.html"

# Desktop app version. Bump together with version.json in the repo root on
# every desktop release; installed apps compare against version.json and
# remind the user in-app when a newer build is published.
APP_VERSION = "1.1.0"
VERSION_URL = "https://raw.githubusercontent.com/playhere888-cat/skylrk-restock-monitor/main/version.json"


def _version_tuple(v):
    parts = []
    for piece in str(v).strip().lstrip("v").split("."):
        digits = "".join(ch for ch in piece if ch.isdigit())
        parts.append(int(digits) if digits else 0)
    return tuple(parts) or (0,)


def check_for_update(current=APP_VERSION):
    """Return {version, notes, url} if a newer desktop build exists, else None.

    Reads version.json from the repo (raw.githubusercontent, no auth).
    Any failure (offline, bad JSON) returns None: update checks must
    never disturb monitoring.
    """
    try:
        data = _fetch_json(VERSION_URL, retries=1)
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(data, dict):
        return None
    latest = str(data.get("version") or "")
    if latest and _version_tuple(latest) > _version_tuple(current):
        return {"version": latest, "notes": str(data.get("notes") or ""),
                "url": str(data.get("url") or SHARE_URL)}
    return None


def _restock_payload(store, product, variant, currency="", label=None, quantity=1):
    return {
        "kind": "restock", "store": store, "handle": product.get("handle"),
        "title": product.get("title") or "Product", "variant_id": variant.get("id"),
        "label": label or variant.get("title") or "Default",
        "price": variant.get("price"), "currency": currency,
        "quantity": sanitize_quantity(quantity), "image": product_image(product),
        "attempts": 0, "next_retry": 0, "queued_at": time.time(),
    }


def _new_product_payload(store, product, currency=""):
    variants = product.get("variants", [])
    avail = [v for v in variants if v.get("available")]
    return {
        "kind": "new", "store": store, "handle": product.get("handle"),
        "title": product.get("title") or "Product",
        "price": catalog_price_cents(product), "currency": currency,
        "avail": len(avail), "total": len(variants),
        "first_vid": avail[0].get("id") if avail else None,
        "image": product_image(product), "attempts": 0, "next_retry": 0, "queued_at": time.time(),
    }


def _send_payload(webhook_url, p):
    store = p["store"]
    price_text = fmt_price(p.get("price")) + (f" {p['currency']}" if p.get("currency") else "")
    if p["kind"] == "restock":
        product_url = f"https://{store}/products/{p['handle']}?variant={p['variant_id']}"
        cart_url = f"https://{store}/cart/{p['variant_id']}:{p['quantity']}?checkout"
        embed = {
            "title": f"補貨通知　{store}",
            "url": product_url,
            "description": f"[{p['title']}]({product_url})\n[直接結帳]({cart_url})",
            "color": 0x2ECC71,
            "fields": [
                {"name": "價格", "value": price_text, "inline": True},
                {"name": "有貨", "value": p["label"], "inline": True},
                {"name": "網站", "value": product_url, "inline": False},
                {"name": "手機監測網頁", "value": DASHBOARD_URL, "inline": False},
            ],
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
    else:
        product_url = f"https://{store}/products/{p['handle']}"
        desc = f"[{p['title']}]({product_url})"
        if p.get("first_vid"):
            desc += f"\n[直接結帳](https://{store}/cart/{p['first_vid']}:1?checkout)"
        stock = f"有貨 {p['avail']}/{p['total']} 款式" if p.get("total") else "尚無款式資訊"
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
    if p.get("image"):
        embed["thumbnail"] = {"url": p["image"]}
    return _post_webhook(webhook_url, {"username": "Shopify Bot", "embeds": [embed]})


def send_discord(webhook_url, store, product, variant, currency="", label=None, quantity=1):
    return _send_payload(webhook_url, _restock_payload(store, product, variant, currency, label, quantity))


def send_new_product_discord(webhook_url, store, product, currency=""):
    return _send_payload(webhook_url, _new_product_payload(store, product, currency))


def _flush_pending(state, webhook_url, log):
    """Send queued alerts whose retry time has come; keep failures queued.

    A restock alert must never be lost because Discord was briefly down:
    failed sends stay in state["_pending"] and retry with backoff.
    """
    if not webhook_url:
        return
    pending = state.get("_pending") or []
    if not pending:
        return
    now_ts = time.time()
    remaining = []
    for p in pending:
        if not isinstance(p, dict) or "kind" not in p:
            continue  # corrupt entry: drop instead of retrying forever
        queued_at = p.get("queued_at")
        if not isinstance(queued_at, (int, float)):
            p["queued_at"] = now_ts
            queued_at = now_ts
        if now_ts - queued_at > 7 * 86400:
            log(f"    -> Discord: dropped stale queued alert ({p['kind']} {p.get('handle')})")
            continue
        if p.get("next_retry", 0) > now_ts:
            remaining.append(p)
            continue
        ok = False
        try:
            ok = _send_payload(webhook_url, p)
        except Exception:  # noqa: BLE001
            ok = False
        if ok:
            log(f"    -> Discord: sent ({p['kind']} {p.get('handle')})")
        else:
            p["attempts"] = int(p.get("attempts", 0)) + 1
            p["next_retry"] = now_ts + min(60 * (2 ** p["attempts"]), 1800)
            remaining.append(p)
            log(f"    -> Discord: failed, queued for retry #{p['attempts']} ({p['kind']} {p.get('handle')})")
    state["_pending"] = remaining[-100:]  # cap: drop oldest beyond 100


def send_status_discord(webhook_url, store, lines, title="監測啟動"):
    """Startup / newly-added-targets summary so the user can confirm Discord delivery works."""
    desc = "\n".join(lines) if lines else "（尚無監測目標）"
    footer = f"\n\n手機監測網頁：{DASHBOARD_URL}"
    limit = 4000  # Discord embed description limit is 4096
    if len(desc) + len(footer) > limit:
        kept, used = [], 0
        for line in lines:
            if used + len(line) + 1 > limit - len(footer) - 40:
                break
            kept.append(line)
            used += len(line) + 1
        desc = "\n".join(kept) + f"\n…還有 {len(lines) - len(kept)} 款未列出"
    embed = {
        "title": f"{title}　{store}",
        "description": desc + footer,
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

    # Retry alerts that failed to send in earlier rounds.
    _flush_pending(state, webhook_url, log)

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
                        state.setdefault("_pending", []).append(
                            _new_product_payload(store, product, currency))
                    known.append(h)
                    if h not in auto:
                        auto.append(h)
            # Prune handles that left the catalog so a product that is
            # removed and later re-listed alerts as 上新 again instead of
            # being remembered forever. Config targets are untouched.
            current = set(handles)
            state["_known_products"] = sorted(current)
            state["_auto_handles"] = [h for h in auto if h in current]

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
            if isinstance(err, urllib.error.HTTPError) and err.code == 404:
                # Product removed from the store: drop its stale state so
                # the dashboard does not keep showing a delisted product.
                # If it ever returns, it baselines silently like a new add.
                for key in [k for k in state if k.startswith(handle + ":")]:
                    del state[key]
                for meta_key in ("_images", "_titles"):
                    if isinstance(state.get(meta_key), dict):
                        state[meta_key].pop(handle, None)
                if handle in state.get("_auto_handles", []):
                    state["_auto_handles"].remove(handle)
                log(f"  ! {handle}: 商品已下架（404），已清除舊狀態")
            else:
                log(f"  ! fetch failed: {err}")
            continue
        img = product_image(product)
        if img:
            state.setdefault("_images", {})[handle] = img
        if product.get("title"):
            state.setdefault("_titles", {})[handle] = product["title"]
        handle_seen_before = any(k.startswith(handle + ":") for k in state)
        # Prune variant keys the store no longer lists for this product
        # (variant removed/replaced), so phantom variants cannot linger
        # in state or on the dashboard.
        live_vids = {str(v.get("id")) for v in product.get("variants", [])}
        for key in [k for k in state if k.startswith(handle + ":")]:
            if key.split(":", 1)[1] not in live_vids:
                del state[key]
        for variant in target_variants(target, product):
            key = f"{handle}:{variant.get('id')}"
            available = bool(variant.get("available"))
            prev = state.get(key)
            was = prev.get("available") if isinstance(prev, dict) else None
            label = variant_label(target, variant)
            log(f"  - {product.get('title')} / {label}: {'有貨' if available else '缺貨'}  價格 {fmt_price(variant.get('price'))}")
            # Alert on a real restock flip (sold out -> available), and on a
            # brand-new variant of an already-monitored product that arrives
            # in stock. A wholly new product baselines silently so adding an
            # in-stock target does not spam "restock" alerts.
            flipped = available and (was is False or (was is None and handle_seen_before))
            if flipped:
                qty = sanitize_quantity(target.get("quantity"))
                log(f"    -> 補貨! {product.get('title')} / {label}")
                log(f"RESTOCK_EVENT {handle} {variant.get('id')} {qty} {product.get('title')} / {label}")
                if webhook_url:
                    state.setdefault("_pending", []).append(
                        _restock_payload(store, product, variant, currency, label, qty))
            state[key] = {"available": available, "price": variant.get("price"),
                          "title": variant.get("title") or label, "checked_at": now}
            product_url = f"https://{store}/products/{handle}?variant={variant.get('id')}"
            line = f"[{label}]({product_url})：{'有貨' if available else '缺貨'}（{fmt_price(variant.get('price'))}）"
            summary_lines.append(line)
            if was is None:
                new_lines.append(line)
    # Send alerts queued during this round (failures stay queued for retry).
    _flush_pending(state, webhook_url, log)
    # Prune state keys for handles no longer monitored (legacy key formats
    # like "skylrk.com:..." included) so stale entries cannot confuse checks.
    valid_handles = {t["handle"] for t in effective_targets}
    for key in list(state.keys()):
        if ":" in key and not key.startswith("_") and key.split(":", 1)[0] not in valid_handles:
            del state[key]
    for meta_key in ("_images", "_titles"):
        meta = state.get(meta_key)
        if isinstance(meta, dict):
            for h in list(meta.keys()):
                if h not in valid_handles:
                    del meta[h]
    if webhook_url and not state.get("_status_sent"):
        if send_status_discord(webhook_url, store, summary_lines):
            state["_status_sent"] = {"sent_at": now}
            log("  -> Discord startup summary sent")
    elif webhook_url and new_lines:
        if send_status_discord(webhook_url, store, new_lines, title="新增監測"):
            log("  -> Discord new-targets summary sent")
    return state


def run_check(config_path=DEFAULT_CONFIG, state_path=DEFAULT_STATE, log=print):
    migrate_legacy_file(Path(state_path).name)
    config = load_config(config_path)
    state = load_json(state_path, {})
    webhook_url = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    state = check_once(config, state, webhook_url, log=log)
    save_json(state_path, state)
    return state
