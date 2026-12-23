"""Core logic for Restock Radar, a restock / new-product monitor for any
Shopify store (formerly the SKYLRK restock monitor).

Shopify stores expose a public product JSON at
https://<store>/products/<handle>.js where each variant carries an
`available` boolean and a price in cents. The monitor polls that
endpoint for the targets in config.json, compares against state.json,
and notifies (Discord webhook and/or Telegram bot) when a variant flips
from sold out to available, a new product is listed, or a price drops.
No third-party packages.
"""

import base64
import hashlib
import html
import json
import os
import random
import re
import shutil
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

APP_NAME = "Restock Radar"
USER_AGENT = "restock-radar/2.0 (+https://github.com/playhere888-cat/skylrk-restock-monitor)"
ROOT = Path(__file__).resolve().parent.parent


def _user_data_dir(legacy=False):
    win, mac, nix = ("SKYLRKMonitor", "SKYLRKMonitor", "skylrk-monitor") if legacy else \
        ("RestockRadar", "RestockRadar", "restock-radar")
    if sys.platform == "win32":
        return Path(os.environ.get("APPDATA") or Path.home()) / win
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / mac
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / nix


def _migrate_user_data_dir(new):
    """First launch after the rename: carry settings/config/state/log over."""
    old = _user_data_dir(legacy=True)
    try:
        if new.exists() or not old.is_dir():
            return
        new.mkdir(parents=True, exist_ok=True)
        for f in old.iterdir():
            if f.is_file():
                shutil.copy2(f, new / f.name)
    except OSError:
        pass


def _data_dir():
    """Where config/state/settings live.

    A PyInstaller --onefile build extracts to a temp dir that is deleted on
    exit, so writing beside __file__ loses every setting on restart. Frozen
    builds (and read-only installs) use the per-user data directory; a repo
    checkout (including GitHub Actions) keeps using the project root.
    """
    env = os.environ.get("RESTOCK_RADAR_DATA_DIR") or os.environ.get("SKYLRK_DATA_DIR")
    if env:
        return Path(env)
    if getattr(sys, "frozen", False) or not os.access(ROOT, os.W_OK):
        d = _user_data_dir()
        _migrate_user_data_dir(d)
        return d
    return ROOT


DATA_DIR = _data_dir()
try:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
except OSError:
    pass
DEFAULT_CONFIG = DATA_DIR / "config.json"
DEFAULT_STATE = DATA_DIR / "state.json"
DEFAULT_EVENT_LOG = DATA_DIR / "events.log"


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

def _read_text(p):
    """UTF-8 first; fall back to the OS locale for files older builds wrote
    without an explicit encoding (e.g. cp950 on Chinese Windows)."""
    raw = Path(p).read_bytes()
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        import locale
        return raw.decode(locale.getpreferredencoding(False) or "utf-8", errors="replace")


def load_json(path, default):
    p = Path(path)
    try:
        return json.loads(_read_text(p))
    except FileNotFoundError:
        return default
    except (json.JSONDecodeError, OSError):
        # Corrupt main file: fall back to the .bak copy written by save_json.
        try:
            return json.loads(_read_text(str(p) + ".bak"))
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return default


def save_json(path, data):
    """Atomic UTF-8 write: tmp file + os.replace, keeping the previous copy as .bak."""
    p = Path(path)
    text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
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


# ---------- SKYLRK push-notification filter (notify_filter.json) ----------
# Repo-root notify_filter.json is the source of truth for which SKYLRK
# alerts get pushed (Discord/Telegram). Filtering only suppresses the
# push; monitoring state still updates, so a later flip that matches
# still alerts. Only skylrk.com is filtered: other stores, and desktop
# installs without the file, keep alerting everything.
NOTIFY_FILTER_PATH = DATA_DIR / "notify_filter.json"
NOTIFY_FILTER_DEFAULT = {
    "event_types": {"restock": True, "new_product": True, "precursor": False},
    "products": {"mode": "all", "keywords": []},
    "sizes": [],
    "max_price_usd": None,
}
# payload kind -> filter event type; price alerts ride the restock toggle
_NOTIFY_KIND = {"restock": "restock", "price": "restock",
                "new": "new_product", "upcoming": "precursor"}


def _clean_str_list(v):
    if isinstance(v, str):
        v = re.split(r"[,，\n]", v)
    return [str(x).strip() for x in (v or []) if str(x).strip()]


def clean_notify_filter(raw):
    """Any notify_filter.json shape -> clean dict (initial defaults)."""
    raw = raw if isinstance(raw, dict) else {}
    et = raw.get("event_types") if isinstance(raw.get("event_types"), dict) else {}
    prod = raw.get("products") if isinstance(raw.get("products"), dict) else {}
    mode = str(prod.get("mode") or "all").strip().lower()
    if mode not in ("all", "only", "exclude"):
        mode = "all"
    try:
        max_price = float(raw["max_price_usd"]) if raw.get("max_price_usd") is not None else None
        if max_price is not None and max_price <= 0:
            max_price = None
    except (TypeError, ValueError):
        max_price = None
    return {
        "event_types": {k: bool(et.get(k, d))
                        for k, d in NOTIFY_FILTER_DEFAULT["event_types"].items()},
        "products": {"mode": mode, "keywords": _clean_str_list(prod.get("keywords"))},
        "sizes": _clean_str_list(raw.get("sizes")),
        "max_price_usd": max_price,
    }


def load_notify_filter(path=None):
    """Clean filter dict, or None when the file is absent (alert all)."""
    p = Path(path) if path else NOTIFY_FILTER_PATH
    if not p.exists():
        return None
    return clean_notify_filter(load_json(p, {}))


def _size_match(want, label):
    """Whole-option size match with aliases, mirroring the dashboard."""
    alias = {"2xs": "xxs", "xx-small": "xxs", "x-small": "xs", "small": "s",
             "medium": "m", "large": "l", "x-large": "xl", "2xl": "xxl",
             "xx-large": "xxl", "3xl": "xxxl", "one size": "os", "o/s": "os"}
    def key(x):
        t = re.sub(r"\s+", " ", str(x or "").strip().lower())
        return alias.get(t, t)
    w = key(want)
    parts = [key(x) for x in re.split(r"[/|]", str(label or ""))]
    return w in parts or w == key(label)


def notify_filter_allows(payload, filt):
    """True if this alert payload may be pushed under filt (None = all)."""
    if not filt or not isinstance(payload, dict):
        return True
    store = str(payload.get("store") or "").lower().removeprefix("www.")
    if store != "skylrk.com":
        return True
    kind = _NOTIFY_KIND.get(payload.get("kind"))
    if kind is None:  # page/intel/status alerts are not product pushes
        return True
    if not filt["event_types"].get(kind, True):
        return False
    hay = " ".join(str(payload.get(k) or "") for k in ("title", "handle", "label")).lower()
    keywords = [k.lower() for k in filt["products"]["keywords"]]
    if keywords and filt["products"]["mode"] == "only":
        if not any(k in hay for k in keywords):
            return False
    elif keywords and filt["products"]["mode"] == "exclude":
        if any(k in hay for k in keywords):
            return False
    sizes = filt["sizes"]
    if sizes:
        labels = [payload.get("label")] + list(payload.get("labels") or [])
        labels = [x for x in labels if x]
        # Unknown size (e.g. precursor) cannot be ruled out; let it pass.
        if labels and not any(_size_match(w, lab) for w in sizes for lab in labels):
            return False
    max_price = filt["max_price_usd"]
    price = payload.get("price")
    if max_price is not None and isinstance(price, (int, float)) and price / 100 > max_price:
        return False
    return True


# ---------- multi-store config ----------
#
# config.json (v2):
# {
#   "version": 2,
#   "stores": [
#     {"id": "skylrk", "domain": "skylrk.com", "currency": "USD",
#      "watch_new": true,                 # 上新 detection on the whole catalog
#      "keywords": [], "exclude_keywords": [],  # 上新 filter (empty = all)
#      "price_alerts": "drop",            # drop | any | off
#      "size_priority": ["M", "L"],       # default checkout size order for this store
#      "interval": 60,                    # optional: check this store at most every N s
#      "targets": [{"handle": "...", "label": "...", "variants": [], "quantity": 1,
#                   "size_priority": ["M", "L", "S"]}]}   # optional, overrides the store's
#   ]
# }
# A v1 file ({"store": ..., "targets": [...]}) is migrated on load.

PRICE_MODES = ("drop", "any", "off")


def normalize_domain(text):
    """'https://www.Shop.com/products/x?y' -> 'www.shop.com'."""
    text = (text or "").strip().lower()
    text = re.sub(r"^[a-z]+://", "", text)
    text = text.split("/")[0].split("?")[0].split("#")[0]
    text = text.split("@")[-1].split(":")[0].strip(".")
    if not re.fullmatch(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+", text):
        raise ValueError(f"看不懂的商店網址：{text!r}（例如 shop.example.com 或 xxx.myshopify.com）")
    return text


def store_id_for(domain, existing=()):
    base = domain[4:] if domain.startswith("www.") else domain
    base = re.sub(r"\.(myshopify\.)?(com|net|org|co|shop|store|tw|jp|io)(\.[a-z]{2})?$", "", base)
    base = re.sub(r"[^a-z0-9]+", "-", base).strip("-") or "store"
    sid, n = base, 2
    while sid in existing:
        sid, n = f"{base}-{n}", n + 1
    return sid


def _clean_store(st, existing_ids):
    st = dict(st) if isinstance(st, dict) else {}
    try:
        st["domain"] = normalize_domain(st.get("domain") or st.get("store") or "")
    except ValueError:
        return None
    st.pop("store", None)
    sid = str(st.get("id") or "").strip()
    if not sid or sid in existing_ids:
        sid = store_id_for(st["domain"], existing_ids)
    st["id"] = sid
    st.setdefault("currency", "")
    st.setdefault("watch_new", True)
    for k in ("keywords", "exclude_keywords"):
        v = st.get(k)
        if isinstance(v, str):
            v = [x.strip() for x in re.split(r"[,，\n]", v)]
        st[k] = [str(x).strip() for x in (v or []) if str(x).strip()]
    if st.get("price_alerts") not in PRICE_MODES:
        st["price_alerts"] = "drop"
    targets = st.get("targets")
    st["targets"] = [t for t in (targets if isinstance(targets, list) else [])
                     if isinstance(t, dict) and t.get("handle")]
    for t in st["targets"]:
        if "quantity" in t:
            t["quantity"] = sanitize_quantity(t.get("quantity"))
        if "size_priority" in t:
            t["size_priority"] = parse_size_list(t.get("size_priority"))
    st["size_priority"] = parse_size_list(st.get("size_priority"))
    try:  # optional per-store check interval (seconds); 0/absent = every round
        iv = int(st.get("interval") or 0)
        st["interval"] = max(30, min(3600, iv)) if iv > 0 else 0
    except (TypeError, ValueError):
        st["interval"] = 0
    if not st["interval"]:
        st.pop("interval", None)
    # alert_new: false = a shop the web page asked GitHub to read (catalog only):
    # no 上新 Discord/Telegram alerts and no auto restock targets.
    if st.get("alert_new", True) is False:
        st["alert_new"] = False
    else:
        st.pop("alert_new", None)
    return st


def migrate_config(raw):
    """Any config shape (v1 single-store, v2, garbage) -> clean v2 dict."""
    raw = raw if isinstance(raw, dict) else {}
    if isinstance(raw.get("stores"), list):
        stores_in = raw["stores"]
    elif raw.get("store") or raw.get("targets"):
        stores_in = [{"id": "skylrk" if "skylrk" in str(raw.get("store", "skylrk.com")) else None,
                      "domain": raw.get("store") or "skylrk.com",
                      "currency": raw.get("currency", ""),
                      "price_alerts": raw.get("price_alerts", "drop"),
                      "targets": raw.get("targets") or []}]
    else:
        stores_in = []
    out, ids = [], set()
    for st in stores_in:
        c = _clean_store(st, ids)
        if c:
            ids.add(c["id"])
            out.append(c)
    cfg = {k: v for k, v in raw.items() if k not in ("store", "targets", "currency", "stores", "price_alerts", "pages", "intel")}
    cfg["version"] = 2
    cfg["stores"] = out
    pages = clean_pages(raw.get("pages"))
    if pages:
        cfg["pages"] = pages
    if isinstance(raw.get("intel"), dict):
        cfg["intel"] = clean_intel(raw["intel"])
    return cfg


def load_config(path=DEFAULT_CONFIG):
    migrate_legacy_file(Path(path).name)
    return migrate_config(load_json(path, {}))


def get_store(config, key):
    """Find a store by id or domain (None if absent)."""
    if not key:
        return None
    k = str(key).strip().lower()
    try:
        dom = normalize_domain(k)
    except ValueError:
        dom = None
    for st in config["stores"]:
        if st["id"] == k or st["domain"] == k or (dom and st["domain"] == dom):
            return st
    return None


def add_store(config, domain, currency="", store_id=None):
    """Add a store (idempotent). Returns (store, created)."""
    dom = normalize_domain(domain)
    existing = get_store(config, dom)
    if existing:
        return existing, False
    st = _clean_store({"id": store_id, "domain": dom, "currency": currency},
                      {s["id"] for s in config["stores"]})
    config["stores"].append(st)
    return st, True


def remove_store(config, key):
    st = get_store(config, key)
    if not st:
        return False
    config["stores"] = [s for s in config["stores"] if s is not st]
    return True


def store_view(store):
    """The single-store dict check_once / status_rows work on."""
    return {"store": store["domain"], "currency": store.get("currency", ""), "targets": store["targets"],
            "price_alerts": store.get("price_alerts", "drop"), "watch_new": store.get("watch_new", True),
            "keywords": store.get("keywords", []), "exclude_keywords": store.get("exclude_keywords", []),
            "size_priority": store.get("size_priority", []), "alert_new": store.get("alert_new", True)}


def parse_handle(text):
    """Accept a product URL or a bare handle and return the handle (lowercase)."""
    text = (text or "").strip()
    m = re.search(r"/products/([A-Za-z0-9\-_]+)", text)
    if m:
        return m.group(1).lower()
    if re.fullmatch(r"[A-Za-z0-9\-_]+", text):
        return text.lower()
    raise ValueError(f"無法解析商品 handle：{text!r}（請貼商品頁網址 /products/... 或 handle）")


def _resolve_store(config, text, store=None, create=False):
    """Store for a product: explicit --store, else the URL's domain, else the only store."""
    if store:
        st = get_store(config, store)
        if st is None and create:
            st, _ = add_store(config, store)
        if st is None:
            raise ValueError(f"找不到商店：{store}")
        return st
    if "/products/" in (text or "") and re.search(r"[a-z0-9-]+\.[a-z]", text.lower().split("/products/")[0]):
        dom = normalize_domain(text)
        st = get_store(config, dom)
        if st is None and create:
            st, _ = add_store(config, dom)
        if st is None:
            raise ValueError(f"清單裡沒有商店 {dom}")
        return st
    if len(config["stores"]) == 1:
        return config["stores"][0]
    if not config["stores"]:
        raise ValueError("還沒有任何商店：請貼完整商品網址（https://商店網域/products/...），或先新增商店")
    raise ValueError("有多家商店：請貼完整商品網址，或指定商店")


def add_target(config, text, label=None, store=None):
    """Add a product (URL or handle). A URL from a new shop adds the shop too."""
    handle = parse_handle(text)
    st = _resolve_store(config, text, store, create=True)
    for t in st["targets"]:
        if t.get("handle") == handle:
            return False
    entry = {"handle": handle, "variants": []}
    if label:
        entry["label"] = label
    st["targets"].append(entry)
    return True


def remove_target(config, text, store=None):
    handle = parse_handle(text)
    stores = [_resolve_store(config, text, store)] if (store or "/products/" in (text or "")) else config["stores"]
    removed = False
    for st in stores:
        before = len(st["targets"])
        st["targets"] = [t for t in st["targets"] if t.get("handle") != handle]
        removed |= len(st["targets"]) < before
    return removed


def all_targets(config):
    """[(store, target), ...] across every store."""
    return [(st, t) for st in config["stores"] for t in st["targets"]]


def ensure_default_config(path=DEFAULT_CONFIG):
    """First run of the packaged app: start with an empty store list (no hard-coded shop)."""
    migrate_legacy_file(Path(path).name)
    p = Path(path)
    if p.exists():
        return False
    save_json(p, {"version": 2, "stores": []})
    return True


def keyword_match(product, keywords, exclude=()):
    """上新 filter on title / vendor / type / tags (case-insensitive). Empty keywords = everything."""
    tags = product.get("tags") or []
    if isinstance(tags, str):
        tags = [tags]
    hay = " ".join([str(product.get("title") or ""), str(product.get("vendor") or ""),
                    str(product.get("product_type") or ""), " ".join(map(str, tags)),
                    str(product.get("handle") or "")]).lower()
    if any(x.lower() in hay for x in exclude if x):
        return False
    kws = [k for k in keywords if k]
    return not kws or any(k.lower() in hay for k in kws)


# ---------- store ----------

# ---------- global request budget + 429 circuit breaker ----------
# All store requests in this process (catalog, collections, sitemap, product
# pages, unlisted rotation, every store) share one budget: at most
# REQUEST_CONCURRENCY in flight and REQUESTS_PER_MINUTE started per rolling
# minute. Shopify rate-limits unsigned bots hard, so the budget protects the
# source first; a 429 additionally trips the per-store cooldown in check_all
# (see _cooldown_seconds) and Retry-After is honoured before any retry.
REQUEST_CONCURRENCY = 4
REQUESTS_PER_MINUTE = 120
RETRY_AFTER_MAX_WAIT = 120   # longer than this: stop retrying, let cooldown handle it
COOLDOWN_CAP = 900           # 15 minutes

_BUDGET_LOCK = threading.Lock()
_BUDGET_SEM = threading.BoundedSemaphore(REQUEST_CONCURRENCY)
_BUDGET = {"count": 0, "window_start": 0.0, "total": 0, "last_429": 0.0}
_SCAN_LOCK = threading.Lock()  # one scan round at a time in this process


def _retry_after_seconds(err):
    """Retry-After header of an HTTPError in seconds (int or HTTP-date), or None."""
    headers = getattr(err, "headers", None) or getattr(err, "hdrs", None)
    raw = headers.get("Retry-After") if headers is not None else None
    if not raw:
        return None
    raw = str(raw).strip()
    if raw.isdigit():
        return int(raw)
    try:
        from email.utils import parsedate_to_datetime
        dt = parsedate_to_datetime(raw)
        if dt is not None:
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return max(0, int((dt - datetime.now(timezone.utc)).total_seconds()))
    except (TypeError, ValueError):
        pass
    return None


def _budget_gate(clock=time.time, sleep=time.sleep):
    """Wait for a budget slot; returns total requests started in this process."""
    while True:
        with _BUDGET_LOCK:
            now = clock()
            if now - _BUDGET["window_start"] >= 60:
                _BUDGET["window_start"] = now
                _BUDGET["count"] = 0
            if _BUDGET["count"] < REQUESTS_PER_MINUTE:
                _BUDGET["count"] += 1
                _BUDGET["total"] += 1
                return _BUDGET["total"]
            wait = 60 - (now - _BUDGET["window_start"])
        sleep(max(0.05, min(wait, 5)))


def request_budget_snapshot():
    with _BUDGET_LOCK:
        return {"concurrency": REQUEST_CONCURRENCY,
                "per_minute": REQUESTS_PER_MINUTE,
                "window_count": _BUDGET["count"],
                "total": _BUDGET["total"],
                "last_429": _BUDGET["last_429"] or None}


def _note_429():
    with _BUDGET_LOCK:
        _BUDGET["last_429"] = time.time()


def _budgeted_urlopen(req, timeout=20):
    _budget_gate()
    with _BUDGET_SEM:
        return urllib.request.urlopen(req, timeout=timeout)


def _retry_wait(err, delay):
    """Seconds to wait before retrying, or None to stop retrying now.
    Honours Retry-After; a long one hands over to the store cooldown."""
    ra = _retry_after_seconds(err) if isinstance(err, urllib.error.HTTPError) else None
    if ra is not None:
        if ra > RETRY_AFTER_MAX_WAIT:
            return None
        return max(delay, ra)
    return delay



def _fetch_json(url, retries=3):
    """GET JSON with retries on transient failures (429/5xx/timeout/conn)."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    delay = 3
    last_err = None
    for attempt in range(retries):
        try:
            with _budgeted_urlopen(req, timeout=20) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            last_err = e
            if e.code == 429:
                _note_429()
            if e.code != 429 and e.code < 500:
                raise
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            last_err = e
        if attempt < retries - 1:
            wait = _retry_wait(last_err, delay)
            if wait is None:
                break  # long Retry-After: cooldown in check_all takes over
            time.sleep(wait + random.uniform(0, 2))
            delay *= 2
    raise last_err


def fetch_product_json(store, handle, retries=3, currency=""):
    url = f"https://{store}/products/{handle}.js"
    if currency:
        url += f"?currency={currency}"
    return _fetch_json(url, retries=retries)


def fmt_price(cents):
    return f"{(cents or 0) / 100:,.2f}"


def fetch_catalog(store, max_pages=5, currency="", fallback=True):
    """All products in the store's public catalog (/products.json). When the
    shop blocks that list (401/403/430) but publishes its sitemap (the feed it
    offers search engines), the catalog is rebuilt from the sitemap instead."""
    try:
        return _fetch_products_json(store, max_pages, currency)
    except urllib.error.HTTPError as e:
        if not fallback or e.code not in (401, 403, 430):
            raise
        try:
            products = fetch_catalog_via_sitemap(store, currency=currency)
        except Exception:  # noqa: BLE001 - report the original block
            raise e from None
        if not products:
            raise
        return products


def _fetch_text(url, retries=2):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/xml,text/xml,*/*"})
    last = None
    for attempt in range(retries):
        try:
            with _budgeted_urlopen(req, timeout=20) as resp:
                return resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            last = e
            if e.code == 429:
                _note_429()
            if e.code != 429 and e.code < 500:
                raise
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            last = e
        if attempt < retries - 1:
            wait = _retry_wait(last, 3)
            if wait is None:
                break
            time.sleep(wait + random.uniform(0, 2))
    raise last


def _js_to_catalog(p):
    """/products/<handle>.js (prices in cents) -> the /products.json shape."""
    def price(v):
        try:
            return f"{int(v) / 100:.2f}"
        except (TypeError, ValueError):
            return "0"
    imgs = [x if isinstance(x, str) else (x or {}).get("src", "") for x in (p.get("images") or [])]
    return {"id": p.get("id"), "handle": p.get("handle"), "title": p.get("title") or p.get("handle"),
            "tags": p.get("tags") or [], "published_at": p.get("published_at") or p.get("created_at") or "",
            "images": [{"src": x} for x in imgs if x],
            "variants": [{"id": v.get("id"), "title": v.get("title") or "", "available": bool(v.get("available")),
                          "price": price(v.get("price"))} for v in (p.get("variants") or [])]}


SITEMAP_CACHE = {}  # store -> {handle: (lastmod, product, fetched_at)}: few requests per round


def fetch_catalog_via_sitemap(store, currency="", max_fetch=25, ttl=1800,
                              fetch_text=None, fetch_json=None, clock=time.time):
    """Rebuild the catalog from the shop's public sitemap: handles (newest
    first) from sitemap_products_*.xml, details from /products/<h>.js. Only
    `max_fetch` product pages are read per call; the rest come from the cache
    (re-read when the sitemap says they changed, or after `ttl` seconds) or
    are listed as handle-only stubs ("_stub": True) so new-product detection
    never mistakes a not-yet-read product for a new one."""
    fetch_text = fetch_text or _fetch_text
    fetch_json = fetch_json or (lambda u: _fetch_json(u, retries=1))
    index = fetch_text(f"https://{store}/sitemap.xml")
    maps = [html.unescape(u.strip()) for u in re.findall(r"<loc>\s*([^<]+?)\s*</loc>", index)
            if "sitemap_products" in u][:4]
    entries = []
    for m in maps:
        xml = fetch_text(m)
        for block in re.findall(r"<url>(.*?)</url>", xml, re.S):
            loc = re.search(r"<loc>\s*([^<]+?)\s*</loc>", block)
            h = re.search(r"/products/([^/?#<\s]+)", loc.group(1)) if loc else None
            if not h:
                continue
            lm = re.search(r"<lastmod>\s*([^<]+?)\s*</lastmod>", block)
            entries.append((urllib.parse.unquote(h.group(1)), lm.group(1) if lm else ""))
    if not entries:
        return []
    seen, uniq = set(), []
    for h, lm in sorted(entries, key=lambda e: e[1], reverse=True):
        if h not in seen:
            seen.add(h)
            uniq.append((h, lm))
    cache = SITEMAP_CACHE.setdefault(store, {})
    now, fetched, out = clock(), 0, []
    suffix = f"?currency={currency}" if currency else ""
    for h, lm in uniq[:1250]:
        hit = cache.get(h)
        fresh = hit and hit[0] == lm and now - hit[2] < ttl
        if not fresh and fetched < max_fetch:
            fetched += 1
            try:
                prod = _js_to_catalog(fetch_json(f"https://{store}/products/{urllib.parse.quote(h)}.js{suffix}"))
                cache[h] = hit = (lm, prod, now)
            except Exception:  # noqa: BLE001 - one unreadable product page
                pass
        out.append(hit[1] if hit else {"handle": h, "title": h, "variants": [], "_stub": True})
    for h in [k for k in cache if k not in seen]:
        del cache[h]
    return out


def _fetch_products_json(store, max_pages=5, currency=""):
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


UPCOMING_HINTS = ("coming soon", "upcoming", "pre-order", "preorder", "pre order", "launching",
                  "即將", "預購", "近日發售", "近日発売", "近日販売", "予約", "発売予定")


def _cents(value):
    try:
        return int(round(float(value) * 100))
    except (TypeError, ValueError):
        return 0


def upcoming_hint(product):
    """The shop itself labels the product as not yet released."""
    tags = product.get("tags") or []
    if isinstance(tags, str):
        tags = tags.split(",")
    text = " ".join([str(product.get("title") or "")] + [str(t) for t in tags]).lower()
    return any(h in text for h in UPCOMING_HINTS)


# Collections a shop uses for not-yet-released products (title or handle).
UPCOMING_COLLECTION_RE = re.compile(
    r"coming[\s_-]*soon|upcoming|pre[\s_-]*order|launch|release|next[\s_-]*drop|drops?\b|即將|預購|預告|近日|予約|発売予定|新作予定",
    re.I)


def find_upcoming_collections(store, fetch=None):
    """Handles of the shop's own "coming soon / pre-order / launch" collections."""
    fetch = fetch or (lambda u: _fetch_json(u, retries=1))
    cols = fetch(f"https://{store}/collections.json?limit=250").get("collections") or []
    return [c["handle"] for c in cols if c.get("handle") and
            UPCOMING_COLLECTION_RE.search(f"{c.get('title') or ''} {c['handle']}")][:5]


def upcoming_collection_handles(store, state, now=None, fetch=None, refresh=86400):
    """Product handles listed in the shop's upcoming collections. The list of
    collections is looked up once a day (state["_soon_cols"]); their products
    every round. Errors just mean "none": most shops have no such collection."""
    fetch = fetch or (lambda u: _fetch_json(u, retries=1))
    now = time.time() if now is None else now
    info = state.get("_soon_cols") if isinstance(state.get("_soon_cols"), dict) else {}
    if "at" not in info or now - float(info["at"]) > refresh:
        try:
            info = {"at": now, "cols": find_upcoming_collections(store, fetch)}
        except Exception:  # noqa: BLE001 - /collections.json blocked or missing
            info = {"at": now, "cols": []}
        state["_soon_cols"] = info
    handles = set()
    for col in info.get("cols") or []:
        try:
            data = fetch(f"https://{store}/collections/{col}/products.json?limit=250")
        except Exception:  # noqa: BLE001
            continue
        handles.update(p.get("handle") for p in data.get("products") or [] if p.get("handle"))
    return handles


def fetch_collections(store):
    """All store collections (/collections.json): [{handle, title, ...}].

    Raises on non-Shopify / blocked stores; callers log and skip."""
    data = _fetch_json(f"https://{store}/collections.json?limit=250", retries=2)
    cols = data.get("collections") if isinstance(data, dict) else None
    if not isinstance(cols, list):
        raise ValueError("collections.json: unexpected shape (not Shopify?)")
    return cols


def fetch_sitemap_handles(store):
    """Product handles listed in the sitemap (often before the catalog)."""
    index = _fetch_text(f"https://{store}/sitemap.xml")
    handles = set()
    for url in re.findall(r"<loc>\s*([^<]+?)\s*</loc>", index):
        if "sitemap_products" not in url:
            continue
        body = _fetch_text(html.unescape(url.strip()))
        for loc in re.findall(r"<loc>\s*([^<]+?)\s*</loc>", body):
            m = re.search(r"/products/([^/?#<\s]+)", loc)
            if m:
                handles.add(urllib.parse.unquote(m.group(1)))
    return handles


# A sold-out product with no "coming soon" label is only guessed as upcoming
# for this many days after it was published (and first seen). Shops such as
# Kith publish the page on release day and sell out in minutes, so an older
# page that was never seen in stock is far more likely sold out than upcoming.
SOON_GUESS_DAYS = 3


def _iso_age_days(now, value):
    try:
        t = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return (now - t).total_seconds() / 86400


def catalog_snapshot(catalog, state, now_iso, recent_days=SOON_GUESS_DAYS, limit=300, soon_handles=()):
    """Compact copy of the public catalog for the web page (quick picks by
    pasted link, 即將發售 tab). A sold-out product is flagged "soon" when the
    shop labels it (coming soon / pre-order / 即將…) or lists it in an upcoming
    collection, or when it appeared in the catalog after monitoring started,
    was published within `recent_days`, and has never been seen in stock. Products already listed when monitoring started are
    never guessed as upcoming: they may simply be sold out."""
    try:
        now = datetime.fromisoformat(now_iso)
    except (TypeError, ValueError):
        now = datetime.now(timezone.utc)
    ever = set(state.get("_ever_avail") or [])
    seen = state.get("_seen_at")
    if not isinstance(seen, dict):  # first snapshot: everything listed now is the baseline
        seen = {p.get("handle"): "baseline" for p in catalog if p.get("handle")}
    snap = []
    for p in [p for p in catalog if not p.get("_stub")][:limit]:
        h = p.get("handle")
        if not h:
            continue
        vs = p.get("variants") or []
        avail = any(v.get("available") for v in vs)
        if avail:
            ever.add(h)
        img = ""
        if p.get("images"):
            first = p["images"][0]
            img = first.get("src", "") if isinstance(first, dict) else str(first)
        pub = str(p.get("published_at") or p.get("created_at") or "")
        first = seen.setdefault(h, now.isoformat())
        entry = {"h": h, "t": p.get("title") or h, "img": img, "pub": pub,
                 "v": [[v.get("id"), v.get("title") or "", bool(v.get("available")), _cents(v.get("price"))]
                       for v in vs[:40]]}
        recent = False
        if first != "baseline":
            seen_age = _iso_age_days(now, first)
            pub_age = _iso_age_days(now, pub) if pub else None
            recent = (seen_age is not None and seen_age <= recent_days
                      and (pub_age is None or pub_age <= recent_days))
        if not avail:
            # why: col = shop's upcoming collection, tag = labelled in title/tags,
            # new = just published and never seen in stock (a guess)
            why = ("col" if h in soon_handles else "tag" if upcoming_hint(p)
                   else "new" if recent and h not in ever else "")
            if why:
                entry["soon"] = True
                entry["why"] = why
        snap.append(entry)
    handles = {e["h"] for e in snap} | {p.get("handle") for p in catalog if p.get("_stub") and p.get("handle")}
    state["_ever_avail"] = sorted(ever & handles)
    state["_seen_at"] = {h: v for h, v in seen.items() if h in handles}
    state["_catalog"] = snap
    return snap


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
    """Live stock snapshot: one row per monitored variant, every store (fetched in parallel)."""
    from concurrent.futures import ThreadPoolExecutor

    pairs = all_targets(config) if "stores" in config else [({"domain": config["store"], "currency": config.get("currency", "")}, t) for t in config["targets"]]

    def _fetch(pair):
        st, t = pair
        try:
            return st, t, fetch_product_json(st["domain"], t["handle"], currency=st.get("currency", "")), None
        except Exception as e:  # noqa: BLE001 - report per-target failure
            return st, t, None, e

    rows = []
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_fetch, pairs))
    for st, target, product, err in results:
        store = st["domain"]
        handle = target["handle"]
        if err is not None or product is None:
            rows.append({"store": store, "handle": handle, "error": str(err)})
            continue
        qty = sanitize_quantity(target.get("quantity"))
        for v in target_variants(target, product):
            rows.append({
                "store": store,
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
    if isinstance(img, dict):  # /products.json lists images as {"src": ...}
        img = img.get("src")
    if not isinstance(img, str):
        return None
    if img.startswith("//"):
        img = "https:" + img
    return img


DASHBOARD_URL = "https://playhere888-cat.github.io/skylrk-restock-monitor/"
SHARE_URL = "https://playhere888-cat.github.io/skylrk-restock-monitor/share.html"

# Desktop app version. Bump together with version.json in the repo root on
# every desktop release; installed apps compare against version.json and
# remind the user in-app when a newer build is published.
APP_VERSION = "2.2.2"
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
        "labels": [v.get("title") for v in avail if v.get("title")],
        "first_vid": avail[0].get("id") if avail else None,
        "image": product_image(product), "attempts": 0, "next_retry": 0, "queued_at": time.time(),
    }


def _price_payload(store, product, variant, old_price, currency="", label=None, quantity=1):
    p = _restock_payload(store, product, variant, currency, label, quantity)
    p.update(kind="price", old_price=old_price, available=bool(variant.get("available")))
    return p


def _upcoming_payload(store, title, handle, url, reason):
    """即將上新前兆推播 payload (kind="upcoming"); not a restock alert."""
    return {
        "kind": "upcoming", "store": store, "handle": handle,
        "title": title or handle, "url": url, "reason": reason,
        "attempts": 0, "next_retry": 0, "queued_at": time.time(),
    }


def price_change_wanted(mode, old, new):
    """mode: 'drop' (default) | 'any' | 'off'. Ignores sub-1% jitter."""
    if mode == "off" or not isinstance(old, int) or not isinstance(new, int) or old <= 0 or old == new:
        return False
    if abs(new - old) * 100 < old:  # < 1% (currency rounding noise)
        return False
    return new < old if mode != "any" else True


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
    elif p["kind"] == "price":
        product_url = f"https://{store}/products/{p['handle']}?variant={p['variant_id']}"
        old_text = fmt_price(p.get("old_price")) + (f" {p['currency']}" if p.get("currency") else "")
        drop = (p.get("price") or 0) < (p.get("old_price") or 0)
        desc = f"[{p['title']}]({product_url})"
        if p.get("available"):
            desc += f"\n[直接結帳](https://{store}/cart/{p['variant_id']}:{p.get('quantity', 1)}?checkout)"
        embed = {
            "title": f"{'降價' if drop else '漲價'}通知　{store}",
            "url": product_url,
            "description": desc,
            "color": 0xE67E22 if drop else 0x95A5A6,
            "fields": [
                {"name": "價格", "value": f"{old_text} → {price_text}", "inline": True},
                {"name": "款式", "value": p["label"], "inline": True},
                {"name": "庫存", "value": "有貨" if p.get("available") else "缺貨", "inline": True},
                {"name": "網站", "value": product_url, "inline": False},
            ],
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
    elif p["kind"] == "intel":
        embed = {
            "title": f"情報　{store}",
            "url": p["url"],
            "description": f"[{p['title']}]({p['url']})",
            "color": 0x3498DB,
            "fields": [{"name": "摘要", "value": p["reason"] or "—", "inline": False},
                       {"name": "加入發售日曆", "value": DASHBOARD_URL, "inline": False}],
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
    elif p["kind"] == "page":
        embed = {
            "title": f"網頁有貨　{store}",
            "url": p["url"],
            "description": f"[{p['title']}]({p['url']})\n非 Shopify 網頁監測：頁面看起來可以買了，請到官網確認。",
            "color": 0x2ECC71,
            "fields": [{"name": "判斷依據", "value": p["reason"], "inline": False},
                       {"name": "連結", "value": p["url"], "inline": False}],
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
    elif p["kind"] == "upcoming":
        embed = {
            "title": f"即將上新前兆　{store}",
            "url": p["url"],
            "description": (f"[{p['title']}]({p['url']})\n"
                            "這是上新前兆，還不是補貨、也還不能買；"
                            "正式上架後會再發上新通知。"),
            "color": 0x9B59B6,
            "fields": [
                {"name": "訊號", "value": p["reason"], "inline": False},
                {"name": "連結", "value": p["url"], "inline": False},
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
    return _post_webhook(webhook_url, {"username": APP_NAME, "embeds": [embed]})


def send_discord(webhook_url, store, product, variant, currency="", label=None, quantity=1):
    return _send_payload(webhook_url, _restock_payload(store, product, variant, currency, label, quantity))


def send_new_product_discord(webhook_url, store, product, currency=""):
    return _send_payload(webhook_url, _new_product_payload(store, product, currency))


# ---------- Telegram ----------

TELEGRAM_API = "https://api.telegram.org"


def telegram_from_env():
    """(bot_token, chat_id) from TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID, or None."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    return (token, chat) if token and chat else None


def _normalize_telegram(telegram):
    if not telegram:
        return None
    if isinstance(telegram, dict):
        telegram = (telegram.get("token") or telegram.get("bot_token"), telegram.get("chat_id"))
    try:
        token, chat = telegram
    except (TypeError, ValueError):
        return None
    token, chat = str(token or "").strip(), str(chat or "").strip()
    return (token, chat) if token and chat else None


def _telegram_call(token, method, payload):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        f"{TELEGRAM_API}/bot{token}/{method}", data=data,
        headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = json.loads(resp.read().decode("utf-8"))
            return bool(body.get("ok"))
    except Exception:  # noqa: BLE001 - notification failures must never crash monitoring
        return False


def _esc(text):
    return (str(text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def _telegram_text(p):
    """(html_text, buttons) for a queued alert payload."""
    store = p["store"]
    price_text = fmt_price(p.get("price")) + (f" {p['currency']}" if p.get("currency") else "")
    if p["kind"] == "restock":
        product_url = f"https://{store}/products/{p['handle']}?variant={p['variant_id']}"
        cart_url = f"https://{store}/cart/{p['variant_id']}:{p['quantity']}?checkout"
        lines = [f"🟢 <b>補貨通知</b>　{_esc(store)}", f"<b>{_esc(p['title'])}</b>",
                 f"款式：{_esc(p['label'])}", f"價格：{_esc(price_text)}"]
        buttons = [("直接結帳", cart_url), ("商品頁", product_url)]
    elif p["kind"] == "price":
        product_url = f"https://{store}/products/{p['handle']}?variant={p['variant_id']}"
        cart_url = f"https://{store}/cart/{p['variant_id']}:{p.get('quantity', 1)}?checkout"
        old_text = fmt_price(p.get("old_price")) + (f" {p['currency']}" if p.get("currency") else "")
        arrow = "📉 降價" if (p.get("price") or 0) < (p.get("old_price") or 0) else "📈 漲價"
        lines = [f"{arrow}通知　{_esc(store)}", f"<b>{_esc(p['title'])}</b>",
                 f"款式：{_esc(p['label'])}", f"價格：{_esc(old_text)} → <b>{_esc(price_text)}</b>",
                 "目前" + ("有貨" if p.get("available") else "缺貨")]
        buttons = [("商品頁", product_url)] + ([("直接結帳", cart_url)] if p.get("available") else [])
    elif p["kind"] == "intel":
        lines = [f"📰 <b>情報</b>　{_esc(store)}", f"<b>{_esc(p['title'])}</b>"] + ([_esc(p["reason"])] if p.get("reason") else [])
        buttons = [("看文章", p["url"]), ("發售日曆", DASHBOARD_URL)]
    elif p["kind"] == "page":
        lines = [f"🟢 <b>網頁有貨</b>　{_esc(store)}", f"<b>{_esc(p['title'])}</b>",
                 f"判斷依據：{_esc(p['reason'])}", "非 Shopify 網頁監測，請到官網確認。"]
        buttons = [("打開網頁", p["url"])]
    elif p["kind"] == "upcoming":
        lines = [f"🟣 <b>即將上新前兆</b>　{_esc(store)}", f"<b>{_esc(p['title'])}</b>",
                 f"訊號：{_esc(p['reason'])}",
                 "這是上新前兆，還不是補貨、也還不能買；正式上架後會再發上新通知。"]
        buttons = [("看連結", p["url"])]
    else:
        product_url = f"https://{store}/products/{p['handle']}"
        stock = f"有貨 {p['avail']}/{p['total']} 款式" if p.get("total") else "尚無款式資訊"
        lines = [f"🟡 <b>上新通知</b>　{_esc(store)}", f"<b>{_esc(p['title'])}</b>",
                 f"價格：{_esc(price_text)}", f"庫存：{_esc(stock)}"]
        buttons = [("商品頁", product_url)]
        if p.get("first_vid"):
            buttons.insert(0, ("直接結帳", f"https://{store}/cart/{p['first_vid']}:1?checkout"))
    return "\n".join(lines), buttons


def _send_telegram_payload(telegram, p):
    tg = _normalize_telegram(telegram)
    if not tg:
        return False
    token, chat = tg
    text, buttons = _telegram_text(p)
    markup = {"inline_keyboard": [[{"text": t, "url": u} for t, u in buttons]]}
    if p.get("image"):
        if _telegram_call(token, "sendPhoto", {"chat_id": chat, "photo": p["image"], "caption": text[:1024],
                                               "parse_mode": "HTML", "reply_markup": markup}):
            return True
    return _telegram_call(token, "sendMessage", {"chat_id": chat, "text": text, "parse_mode": "HTML",
                                                 "disable_web_page_preview": True, "reply_markup": markup})


def send_status_telegram(telegram, store, lines, title="監測啟動"):
    tg = _normalize_telegram(telegram)
    if not tg:
        return False
    token, chat = tg
    # Discord-style [text](url) links -> plain text for Telegram.
    plain = [re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", ln) for ln in (lines or ["（尚無監測目標）"])]
    body = "\n".join(_esc(x) for x in plain)
    if len(body) > 3500:
        body = body[:3500] + "\n…"
    text = f"<b>{_esc(title)}</b>　{_esc(store)}\n{body}\n\n手機監測網頁：{DASHBOARD_URL}"
    return _telegram_call(token, "sendMessage", {"chat_id": chat, "text": text, "parse_mode": "HTML",
                                                 "disable_web_page_preview": True})


def telegram_detect_chat_id(token):
    """After the user sends any message to their bot, return that chat's id (or None)."""
    token = (token or "").strip()
    if not token:
        return None
    try:
        data = _fetch_json(f"{TELEGRAM_API}/bot{token}/getUpdates", retries=1)
    except Exception:  # noqa: BLE001
        return None
    for upd in reversed(data.get("result") or []):
        msg = upd.get("message") or upd.get("channel_post") or upd.get("my_chat_member") or {}
        chat = msg.get("chat") or {}
        if chat.get("id") is not None:
            return str(chat["id"])
    return None


# ---------- delivery queue (all channels) ----------

def _channels(webhook_url, telegram):
    out = []
    if webhook_url:
        out.append("discord")
    if _normalize_telegram(telegram):
        out.append("telegram")
    return out


def _queue_alert(state, payload, webhook_url, telegram, log=None):
    if not notify_filter_allows(payload, load_notify_filter()):
        if log:
            log(f"    -> notify filter: skipped {payload.get('kind')} {payload.get('handle')}")
        return
    chans = _channels(webhook_url, telegram)
    if chans:
        payload["channels"] = chans
        # Detection time, so _flush_pending can measure detect->notify delay.
        payload.setdefault("queued_at", time.time())
        state.setdefault("_pending", []).append(payload)


def _flush_pending(state, webhook_url, log, telegram=None):
    """Send queued alerts whose retry time has come; keep failures queued.

    A restock alert must never be lost because Discord/Telegram was briefly
    down: each payload remembers which channels still need it
    (p["channels"]) and retries with backoff until every channel got it.
    """
    configured = set(_channels(webhook_url, telegram))
    if not configured:
        return
    pending = state.get("_pending") or []
    if not pending:
        return
    filt = load_notify_filter()
    if filt:
        kept = [p for p in pending if not isinstance(p, dict)
                or notify_filter_allows(p, filt)]
        if len(kept) != len(pending):
            log(f"    -> notify filter: dropped {len(pending) - len(kept)} queued alert(s)")
            pending = kept
            state["_pending"] = pending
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
            log(f"    -> notify: dropped stale queued alert ({p['kind']} {p.get('handle')})")
            continue
        if p.get("next_retry", 0) > now_ts:
            remaining.append(p)
            continue
        # Payloads from older versions carry no channel list: they were Discord-only.
        todo = [c for c in (p.get("channels") or ["discord"]) if c in configured]
        failed = []
        for chan in todo:
            try:
                ok = _send_payload(webhook_url, p) if chan == "discord" else _send_telegram_payload(telegram, p)
            except Exception:  # noqa: BLE001
                ok = False
            name = "Discord" if chan == "discord" else "Telegram"
            if ok:
                log(f"    -> {name}: sent ({p['kind']} {p.get('handle')})")
                hb = state.get("_heartbeat") if isinstance(state.get("_heartbeat"), dict) else {}
                hb["last_notify_at"] = datetime.now(timezone.utc).isoformat()
                hb["last_notify_delay_secs"] = round(max(0.0, time.time() - queued_at), 1)
                hb["last_notify_kind"] = p["kind"]
                state["_heartbeat"] = hb
            else:
                failed.append(chan)
                log(f"    -> {name}: failed ({p['kind']} {p.get('handle')})")
        if failed:
            p["channels"] = failed
            p["attempts"] = int(p.get("attempts", 0)) + 1
            p["next_retry"] = now_ts + min(60 * (2 ** p["attempts"]), 1800)
            remaining.append(p)
            log(f"    -> queued for retry #{p['attempts']} ({', '.join(failed)})")
    state["_pending"] = remaining[-100:]  # cap: drop oldest beyond 100


# ---------- event log (補貨紀錄) ----------

def append_event_log(path, event, max_bytes=1_000_000):
    """Append one JSON line to the local history log; trims itself when large."""
    if not path:
        return
    p = Path(path)
    try:
        if p.exists() and p.stat().st_size > max_bytes:
            lines = p.read_text(encoding="utf-8").splitlines()
            p.write_text("\n".join(lines[len(lines) // 2:]) + "\n", encoding="utf-8")
        with p.open("a", encoding="utf-8") as f:
            f.write(json.dumps(event, ensure_ascii=False) + "\n")
    except OSError:
        pass  # history is a convenience; never break monitoring


def read_event_log(path=DEFAULT_EVENT_LOG, limit=200):
    """Newest-first list of logged events."""
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except (FileNotFoundError, OSError):
        return []
    out = []
    for line in reversed(lines):
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
        if len(out) >= limit:
            break
    return out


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
    return _post_webhook(webhook_url, {"username": APP_NAME, "embeds": [embed]})


# ---------- check loop ----------

def _is_rate_limit(err):
    return isinstance(err, urllib.error.HTTPError) and err.code == 429


def _update_health(state, attempts, failures, rate_limited, last_error, now, retry_after=None):
    """Track consecutive failed rounds and 429s in state["_health"] for the UIs."""
    h = state.get("_health") if isinstance(state.get("_health"), dict) else {}
    # A round "fails" when at least half of its requests failed (network down / blocked).
    round_failed = failures > 0 and failures * 2 >= attempts
    h["fail_streak"] = int(h.get("fail_streak", 0)) + 1 if round_failed else 0
    h["rate_limited"] = bool(rate_limited)
    h["rate_limit_streak"] = int(h.get("rate_limit_streak", 0)) + 1 if rate_limited else 0
    h["failures"] = failures
    h["attempts"] = attempts
    if rate_limited:
        h["last_429"] = now
        if retry_after:
            h["retry_after"] = int(retry_after)
    else:
        h.pop("retry_after", None)
    if last_error:
        h["last_error"] = last_error[:300]
    if not round_failed:
        h["last_ok"] = now
    state["_health"] = h


def backoff_factor(state):
    """How much to stretch the polling interval after repeated 429s (1, 2, 4, max 8)."""
    h = state.get("_health") or {}
    streak = int(h.get("rate_limit_streak", 0)) if isinstance(h, dict) else 0
    return min(8, 2 ** streak) if streak else 1


STALL_AFTER_SECS = 600  # 10 minutes without a successful scan = dashboard stalled flag
# Discord stall *alerts* use a much higher bar: GitHub Actions */5 is
# best-effort and 36-46 minute gaps are routine, and the Muse backup layer
# (30s fast lane + 5-min gate) keeps watching meanwhile, so a long GitHub
# gap alone is not a monitoring outage. Alert only on a genuinely long gap,
# at most once per cooldown window.
STALL_ALERT_AFTER_SECS = 90 * 60
STALL_ALERT_COOLDOWN_SECS = 6 * 3600


def _parse_iso_ts(value):
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        return None


def _heartbeat_round(state, started_ts, attempts, failures, rate_limited, events_queued):
    """Record this round in state["_heartbeat"] (last 20 rounds kept).

    Observability only: last successful scan, round duration/result and
    detect->notify delay (filled by _flush_pending) so the dashboard and
    the stall alert can prove the monitor is alive instead of assuming."""
    now_ts = time.time()
    ok = not (failures > 0 and failures * 2 >= attempts)
    hb = state.get("_heartbeat") if isinstance(state.get("_heartbeat"), dict) else {}
    hb["last_round_at"] = datetime.fromtimestamp(now_ts, timezone.utc).isoformat()
    hb["last_round_secs"] = round(now_ts - started_ts, 1)
    hb["last_round_ok"] = ok
    if ok:
        hb["last_ok_at"] = hb["last_round_at"]
    if events_queued:
        hb["last_event_at"] = hb["last_round_at"]
    rounds = hb.get("rounds") if isinstance(hb.get("rounds"), list) else []
    rounds.append({"t": hb["last_round_at"], "ok": ok, "attempts": attempts,
                   "failures": failures, "rate_limited": bool(rate_limited),
                   "secs": hb["last_round_secs"], "events": events_queued})
    hb["rounds"] = rounds[-20:]
    state["_heartbeat"] = hb
    return hb


def _stall_gap_secs(state, now_ts=None):
    """Seconds since the last successful scan, or None if never recorded."""
    hb = state.get("_heartbeat") if isinstance(state.get("_heartbeat"), dict) else {}
    last_ok = _parse_iso_ts(hb.get("last_ok_at")) or _parse_iso_ts((state.get("_health") or {}).get("last_ok"))
    if last_ok is None:
        return None
    return (now_ts or time.time()) - last_ok


def _fmt_taipei(ts):
    """Epoch seconds -> '12/21 23:56' in Asia/Taipei (UTC+8, no DST)."""
    return datetime.fromtimestamp(ts, timezone(timedelta(hours=8))).strftime("%m/%d %H:%M")


def _maybe_stall_alert(state, store, webhook_url, telegram, log, now_ts=None):
    """One stall alert per genuinely long GitHub-layer gap (>=90 min without
    a successful scan), at most once per 6h cooldown. Routine Actions
    delays (tens of minutes) stay silent: the Muse backup layer keeps
    monitoring, so they are not an outage. Deduped by the last_ok timestamp
    the alert was sent for, plus the persisted last-alert time."""
    now_ts = now_ts or time.time()
    gap = _stall_gap_secs(state, now_ts)
    if gap is None or gap < STALL_ALERT_AFTER_SECS:
        return False
    hb = state.get("_heartbeat") if isinstance(state.get("_heartbeat"), dict) else {}
    marker = hb.get("last_ok_at") or (state.get("_health") or {}).get("last_ok")
    if hb.get("stall_alerted_for") == marker:
        return False
    last_alert_ts = _parse_iso_ts(hb.get("stall_alerted_at"))
    if last_alert_ts is not None and now_ts - last_alert_ts < STALL_ALERT_COOLDOWN_SECS:
        return False
    mins = int(gap // 60)
    last_ok_txt = _fmt_taipei(now_ts - gap)
    lines = [f"⚠️ GitHub 機器人掃描間隔過長：{store} 已 {mins} 分鐘沒有成功掃描"
             f"（上一輪成功 {last_ok_txt} 台北時間）。",
             "本輪已恢復檢查。Muse 備援層（30 秒快速通道＋5 分鐘備援）仍在監測，"
             "這則只是 GitHub 層延遲提醒，不代表監測全停。"]
    sent = False
    if webhook_url and send_status_discord(webhook_url, store, lines, title="監測停擺"):
        sent = True
    tg = _normalize_telegram(telegram)
    if tg and send_status_telegram(tg, store, lines, title="監測停擺"):
        sent = True
    log(f"STALL_EVENT {store} gap_secs={int(gap)} alerted={sent}")
    if sent:
        hb["stall_alerted_for"] = marker
        hb["stall_alerted_at"] = datetime.fromtimestamp(now_ts, timezone.utc).isoformat()
        hb["last_stall_gap_secs"] = int(gap)
        state["_heartbeat"] = hb
    return sent


def check_once(config, state, webhook_url, log=print, telegram=None, event_log=None):
    store = config["store"]
    currency = config.get("currency", "")
    price_mode = str(config.get("price_alerts", "drop")).lower()
    now = datetime.now(timezone.utc).isoformat()
    summary_lines, new_lines = [], []
    attempts = failures = 0
    rate_limited = False
    retry_after = None
    budget_start = request_budget_snapshot()["total"]
    last_error = ""
    round_started = time.time()
    _maybe_stall_alert(state, store, webhook_url, telegram, log)

    round_events = [0]

    def _event(kind, **data):
        round_events[0] += 1
        append_event_log(event_log, {"time": now, "kind": kind, "store": store, **data})

    # Retry alerts that failed to send in earlier rounds.
    _flush_pending(state, webhook_url, log, telegram)

    # --- new-product (上新) detection ---
    # Baseline the catalog silently the first time; afterwards any handle
    # not seen before triggers an 上新通知 and is auto-added to restock
    # monitoring via state["_auto_handles"].
    watch_new = config.get("watch_new", True)
    keywords = config.get("keywords") or []
    exclude = config.get("exclude_keywords") or []
    if watch_new:
        attempts += 1
    try:
        catalog = fetch_catalog(store, currency=currency) if watch_new else []
    except Exception as e:  # noqa: BLE001
        failures += 1
        rate_limited = rate_limited or _is_rate_limit(e)
        retry_after = retry_after or _retry_after_seconds(e)
        last_error = f"catalog: {e}"
        log(f"  ! catalog fetch failed{' (429 限流)' if _is_rate_limit(e) else ''}: {e}")
        catalog = []
    if catalog:
        handles = [p.get("handle") for p in catalog if p.get("handle")]
        known = state.get("_known_products")
        if known is None:
            state["_known_products"] = sorted(set(handles))
            log(f"  -> catalog baseline recorded ({len(handles)} products)")
        else:
            auto = state.setdefault("_auto_handles", [])
            alert_new = config.get("alert_new", True) is not False
            for product in catalog:
                h = product.get("handle")
                if h and h not in known:
                    known.append(h)
                    if not alert_new:
                        log(f"  -> 上新（僅記錄給網頁）: {product.get('title')} ({h})")
                        continue
                    if not keyword_match(product, keywords, exclude):
                        log(f"  -> 上新（不符關鍵字，略過）: {product.get('title')} ({h})")
                        continue
                    log(f"  -> 上新! {product.get('title')} ({h})")
                    avail = [v for v in product.get("variants", []) if v.get("available")]
                    first_vid = avail[0].get("id") if avail else "-"
                    log(f"NEW_EVENT {store} {h} {first_vid} {product.get('title')}")
                    _queue_alert(state, _new_product_payload(store, product, currency), webhook_url, telegram, log=log)
                    _event("new", handle=h, title=product.get("title"),
                           price=catalog_price_cents(product), currency=currency)
                    if h not in auto:
                        auto.append(h)
            # Prune handles that left the catalog so a product that is
            # removed and later re-listed alerts as 上新 again instead of
            # being remembered forever. Config targets are untouched.
            current = set(handles)
            state["_known_products"] = sorted(current)
            departed = [h for h in auto if h not in current]
            state["_auto_handles"] = [h for h in auto if h in current]
            # Left the catalog != gone: Shopify "unlisted" products vanish
            # from catalog/sitemap yet stay purchasable by direct handle.
            # Keep departed auto handles in a slow rotation (1-2 per round,
            # inside the request budget) instead of forgetting them.
            unlisted = [h for h in state.get("_unlisted", []) if h not in current]
            for h in departed:
                if h not in unlisted:
                    unlisted.append(h)
            state["_unlisted"] = unlisted
        catalog_snapshot(catalog, state, now, soon_handles=upcoming_collection_handles(store, state))

    # --- upcoming （即將上新） precursor scan ---
    # New collections (a new drop usually gets one first) and sitemap-only
    # product handles (listed before they reach the catalog) are pushed as
    # precursors, deduped in this store's state bucket. First collections
    # sighting baselines silently, mirroring the catalog baseline above.
    # Non-Shopify / blocked stores just log and skip; never crash or alert.
    if watch_new:
        alert_upcoming = config.get("alert_new", True) is not False
        try:
            collections = fetch_collections(store)
        except Exception as e:  # noqa: BLE001
            log(f"  ! collections fetch failed: {e}")
            collections = None
        if collections is not None:
            col_handles = [c.get("handle") for c in collections if c.get("handle")]
            known_cols = state.get("_known_collections")
            if known_cols is None:
                state["_known_collections"] = sorted(set(col_handles))
                log(f"  -> collections baseline recorded ({len(col_handles)} collections)")
            else:
                for c in collections:
                    h = c.get("handle")
                    if not h or h in known_cols:
                        continue
                    title = c.get("title") or h
                    keyword = bool(UPCOMING_COLLECTION_RE.search(f"{title} {h}")) or \
                        any(hint in f"{title} {h}".lower() for hint in UPCOMING_HINTS)
                    reason = (f"出現即將上新關鍵字的 collection「{title}」" if keyword
                              else f"商店新增 collection「{title}」，可能是新一波上新的前兆")
                    log(f"  -> 即將上新前兆! collection {title} ({h})")
                    log(f"UPCOMING_EVENT {store} collection {h} {title}")
                    _event("upcoming", handle=h, title=title, signal="collection")
                    if alert_upcoming:
                        _queue_alert(state, _upcoming_payload(
                            store, title, h, f"https://{store}/collections/{h}", reason),
                            webhook_url, telegram, log=log)
                # Prune vanished collections so a removed-then-recreated
                # one alerts again instead of being remembered forever.
                state["_known_collections"] = sorted(set(col_handles))
        if catalog:
            try:
                sitemap_handles = fetch_sitemap_handles(store)
            except Exception as e:  # noqa: BLE001
                log(f"  ! sitemap fetch failed: {e}")
                sitemap_handles = None
            if sitemap_handles is not None:
                catalog_handles = {p.get("handle") for p in catalog}
                alerted = set(state.get("_sitemap_alerted", []))
                for h in sorted(sitemap_handles - catalog_handles - alerted):
                    log(f"  -> 即將上新前兆! sitemap 已有、目錄未上架：{h}")
                    log(f"UPCOMING_EVENT {store} sitemap {h}")
                    _event("upcoming", handle=h, title=h, signal="sitemap")
                    if alert_upcoming:
                        _queue_alert(state, _upcoming_payload(
                            store, h, h, f"https://{store}/products/{h}",
                            "商品已出現在 sitemap、但還沒進商店目錄，通常是即將上架"),
                            webhook_url, telegram, log=log)
                    alerted.add(h)
                # Once in the catalog the 上新 flow takes over; forget the
                # precursor so a later delist/relist cycle can alert again.
                state["_sitemap_alerted"] = sorted(alerted - catalog_handles)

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
        detected_at = time.time()
        attempts += 1
        if err is not None or product is None:
            if isinstance(err, urllib.error.HTTPError) and err.code == 404:
                attempts -= 1  # delisted, not a connectivity problem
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
                    unlisted = state.setdefault("_unlisted", [])
                    if handle not in unlisted:
                        unlisted.append(handle)
                log(f"  ! {handle}: 商品已下架（404），已清除舊狀態")
            else:
                failures += 1
                rate_limited = rate_limited or _is_rate_limit(err)
                retry_after = retry_after or _retry_after_seconds(err)
                last_error = f"{handle}: {err}"
                log(f"  ! fetch failed{' (429 限流)' if _is_rate_limit(err) else ''}: {err}")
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
        restocked = False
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
                restocked = True
                qty = sanitize_quantity(target.get("quantity"))
                log(f"    -> 補貨! {product.get('title')} / {label}")
                log(f"RESTOCK_EVENT {store} {handle} {variant.get('id')} {qty} {product.get('title')} / {label}")
                _queue_alert(state, _restock_payload(store, product, variant, currency, label, qty),
                             webhook_url, telegram, log=log)
                _event("restock", handle=handle, variant_id=variant.get("id"), title=product.get("title"),
                       label=label, price=variant.get("price"), currency=currency)
            old_price = prev.get("price") if isinstance(prev, dict) else None
            new_price = variant.get("price")
            if old_price != new_price and isinstance(old_price, int) and isinstance(new_price, int):
                _event("price", handle=handle, variant_id=variant.get("id"), title=product.get("title"),
                       label=label, old_price=old_price, price=new_price, currency=currency)
                if price_change_wanted(price_mode, old_price, new_price):
                    qty = sanitize_quantity(target.get("quantity"))
                    log(f"    -> 價格變動! {product.get('title')} / {label}: {fmt_price(old_price)} -> {fmt_price(new_price)}")
                    log(f"PRICE_EVENT {store} {handle} {variant.get('id')} {old_price} {new_price} {product.get('title')} / {label}")
                    _queue_alert(state, _price_payload(store, product, variant, old_price, currency, label, qty),
                                 webhook_url, telegram, log=log)
            state[key] = {"available": available, "price": variant.get("price"),
                          "title": variant.get("title") or label, "checked_at": now}
            product_url = f"https://{store}/products/{handle}?variant={variant.get('id')}"
            line = f"[{label}]({product_url})：{'有貨' if available else '缺貨'}（{fmt_price(variant.get('price'))}）"
            summary_lines.append(line)
            if was is None:
                new_lines.append(line)
        if restocked:
            # One checkout suggestion per product: the best available size by
            # the user's priority list (not necessarily the variant that flipped).
            prio = target.get("size_priority") or config.get("size_priority") or []
            pick = pick_checkout_variant(target_variants(target, product), prio)
            if pick is not None:
                qty = sanitize_quantity(target.get("quantity"))
                log(f"CHECKOUT_EVENT {store} {handle} {pick.get('id')} {qty} {detected_at:.3f} "
                    f"{product.get('title')} / {variant_label(target, pick)}")
            else:
                log(f"    -> 補貨的尺寸不在優先清單（{', '.join(prio)}），不自動開結帳頁")
    valid_handles = {t["handle"] for t in effective_targets}
    # Unlisted rotation: 1-2 departed handles per round by direct .js link
    # (inside the same request budget). Purchasable again -> restock alert
    # through the normal queue and back into auto monitoring.
    unlisted = [h for h in state.get("_unlisted", []) if h not in valid_handles]
    if unlisted and not rate_limited:
        idx = int(state.get("_unlisted_idx", 0)) % len(unlisted)
        picks = [unlisted[(idx + i) % len(unlisted)] for i in range(min(2, len(unlisted)))]
        state["_unlisted_idx"] = idx + len(picks)
        for h in picks:
            attempts += 1
            try:
                product = fetch_product_json(store, h, retries=1, currency=currency)
            except Exception as e:  # noqa: BLE001 - still gone / blocked: keep rotating
                if _is_rate_limit(e):
                    rate_limited = True
                    retry_after = retry_after or _retry_after_seconds(e)
                    failures += 1
                    last_error = f"unlisted {h}: {e}"
                continue
            avail = [v for v in product.get("variants", []) if v.get("available")]
            if avail:
                v = avail[0]
                log(f"    -> 下架商品直連可買（unlisted）! {product.get('title')} / {v.get('title')}")
                log(f"RESTOCK_EVENT {store} {h} {v.get('id')} 1 {product.get('title')} / {v.get('title')}")
                _queue_alert(state, _restock_payload(store, product, v, currency), webhook_url, telegram, log=log)
                _event("restock", handle=h, variant_id=v.get("id"), title=product.get("title"),
                       label=v.get("title"), price=v.get("price"), currency=currency, unlisted=True)
                unlisted.remove(h)
                auto = state.setdefault("_auto_handles", [])
                if h not in auto:
                    auto.append(h)
        state["_unlisted"] = unlisted
    # Send alerts queued during this round (failures stay queued for retry).
    _flush_pending(state, webhook_url, log, telegram)
    _update_health(state, attempts, failures, rate_limited, last_error, now, retry_after=retry_after)
    _heartbeat_round(state, round_started, attempts, failures, rate_limited, round_events[0])
    snap = request_budget_snapshot()
    state["_budget"] = {**snap, "round_requests": snap["total"] - budget_start,
                        "unlisted_pending": len(state.get("_unlisted", []))}
    if rate_limited:
        log("RATE_LIMITED 商店回應 429（限流），下一輪會自動放慢檢查")
    # Prune state keys for handles no longer monitored (legacy key formats
    # like "skylrk.com:..." included) so stale entries cannot confuse checks.
    for key in list(state.keys()):
        if ":" in key and not key.startswith("_") and key.split(":", 1)[0] not in valid_handles:
            del state[key]
    for meta_key in ("_images", "_titles"):
        meta = state.get(meta_key)
        if isinstance(meta, dict):
            for h in list(meta.keys()):
                if h not in valid_handles:
                    del meta[h]
    tg = _normalize_telegram(telegram)
    if (webhook_url or tg) and not state.get("_status_sent"):
        ok = False
        if webhook_url and send_status_discord(webhook_url, store, summary_lines):
            ok = True
            log("  -> Discord startup summary sent")
        if tg and send_status_telegram(tg, store, summary_lines):
            ok = True
            log("  -> Telegram startup summary sent")
        if ok:
            state["_status_sent"] = {"sent_at": now}
    elif (webhook_url or tg) and new_lines:
        if webhook_url and send_status_discord(webhook_url, store, new_lines, title="新增監測"):
            log("  -> Discord new-targets summary sent")
        if tg and send_status_telegram(tg, store, new_lines, title="新增監測"):
            log("  -> Telegram new-targets summary sent")
    return state


# ---------- store probe (自動檢查商店並建議設定) ----------

SIZE_OPTION_NAMES = ("size", "sizes", "尺寸", "尺碼", "サイズ", "taille", "größe", "talla", "taglia")


def product_sizes(product):
    """Distinct values of the product's size option, in store order. Falls back
    to the only option when there is exactly one with several values. Empty
    for one-size products."""
    variants = product.get("variants") or []
    names = []
    for i, o in enumerate(product.get("options") or []):
        names.append(str(o.get("name") if isinstance(o, dict) else o or f"option{i + 1}"))
    idx = next((i for i, n in enumerate(names) if n.strip().lower() in SIZE_OPTION_NAMES), None)
    if idx is None:
        multi = [i for i in range(len(names) or 1)
                 if len({v.get(f"option{i + 1}") for v in variants if v.get(f"option{i + 1}")}) > 1]
        idx = multi[0] if len(multi) == 1 else None
    if idx is None:
        return []
    out = []
    for v in variants:
        val = v.get(f"option{idx + 1}")
        if val and val not in out and val != "Default Title":
            out.append(val)
    return out if len(out) > 1 else []


def probe_store(domain, fetch=None, clock=time.monotonic):
    """Check a shop once and suggest settings. Returns
    {"domain", "ok", "problem", "notes": [...], "currency", "products",
     "latency", "suggest": {field: value}}. Never raises."""
    fetch = fetch or (lambda url: _fetch_json(url, retries=1))
    rep = {"domain": domain, "ok": False, "problem": "", "notes": [], "currency": "",
           "products": 0, "latency": None, "suggest": {}}
    t0 = clock()
    try:
        data = fetch(f"https://{domain}/products.json?limit=250")
    except Exception as e:  # noqa: BLE001
        code = getattr(e, "code", None)
        if code == 404:
            rep["problem"] = "這看起來不是 Shopify 商店（找不到商品清單），無法監測。"
        elif code in (401, 403, 430):
            rep["problem"] = f"商店擋住了自動查詢（{code}），這家店可能監測不了。"
        elif code == 429:
            rep["ok"] = True
            rep["notes"].append("商店現在回應「太頻繁」（429），建議放慢這家店的檢查。")
            rep["suggest"]["interval"] = 120
        else:
            rep["problem"] = f"連不到這家商店：{e}"
        return rep
    rep["latency"] = round(clock() - t0, 2)
    products = data.get("products") if isinstance(data, dict) else None
    if not isinstance(products, list):
        rep["problem"] = "這看起來不是 Shopify 商店（商品清單格式不對），無法監測。"
        return rep
    rep["ok"] = True
    rep["products"] = len(products)
    try:
        cart = fetch(f"https://{domain}/cart.js")
        cur = str(cart.get("currency") or "").upper() if isinstance(cart, dict) else ""
        if re.fullmatch(r"[A-Z]{3}", cur):
            rep["currency"] = cur
            rep["suggest"]["currency"] = cur
    except Exception:  # noqa: BLE001 - currency is optional
        pass
    if rep["products"] >= 250:
        rep["notes"].append("商品很多（250 件以上），上新通知可能會很多：建議填上新關鍵字，或關閉整店上新監測。")
        rep["suggest"]["watch_new"] = False
    elif rep["products"] == 0:
        rep["notes"].append("商店的公開商品清單是空的，上新監測可能抓不到東西（單一商品補貨監測仍可用）。")
    if rep["latency"] is not None and rep["latency"] > 3:
        rep["notes"].append(f"商店回應較慢（{rep['latency']} 秒），建議這家店每 60 秒檢查一次。")
        rep["suggest"].setdefault("interval", 60)
    sizes = []
    for p in products[:30]:
        for v in product_sizes(p):
            if v not in sizes:
                sizes.append(v)
    if sizes:
        rep["sizes"] = sizes[:12]
    return rep


# ---------- checkout helpers (尺寸優先・結帳預填・發售倒數) ----------

SIZE_ALIASES = {
    "xxs": "xxs", "2xs": "xxs", "xx-small": "xxs",
    "xs": "xs", "x-small": "xs", "extra small": "xs", "xsmall": "xs",
    "s": "s", "small": "s", "sm": "s",
    "m": "m", "medium": "m", "med": "m",
    "l": "l", "large": "l", "lg": "l",
    "xl": "xl", "x-large": "xl", "extra large": "xl", "xlarge": "xl",
    "xxl": "xxl", "2xl": "xxl", "xx-large": "xxl", "xxlarge": "xxl",
    "xxxl": "xxxl", "3xl": "xxxl", "xxx-large": "xxxl",
    "os": "os", "o/s": "os", "one size": "os", "onesize": "os",
}


def parse_size_list(value):
    """'M, L / S' or ['M', 'L'] -> ['M', 'L', 'S'] (order kept, blanks/dupes dropped)."""
    if isinstance(value, str):
        value = re.split(r"[,，、>＞→\n]+", value)
    out = []
    for x in value if isinstance(value, (list, tuple)) else []:
        x = str(x).strip()
        if x and x.lower() not in {o.lower() for o in out}:
            out.append(x)
    return out


def _size_key(text):
    t = re.sub(r"\s+", " ", str(text or "").strip().lower())
    return SIZE_ALIASES.get(t, t)


def variant_matches_size(variant, wanted):
    """True when one of the variant's options (or ' / ' parts of its title) is `wanted`.
    Whole-option match with size aliases: 'M' matches 'Medium' but never 'MULTI'."""
    want = _size_key(wanted)
    if not want:
        return False
    parts = [variant.get(k) for k in ("option1", "option2", "option3") if variant.get(k)]
    parts += str(variant.get("title") or "").split("/")
    return any(_size_key(p) == want for p in parts)


def pick_checkout_variant(variants, priority=()):
    """Best in-stock variant for checkout: the first size in `priority` that is
    available; without a priority list, the first available variant. None when
    the priority list is set but none of those sizes is in stock."""
    avail = [v for v in variants if v.get("available")]
    if not avail:
        return None
    prio = parse_size_list(priority)
    if not prio:
        return avail[0]
    for want in prio:
        for v in avail:
            if variant_matches_size(v, want):
                return v
    return None


# Shopify cart permalinks accept checkout[...] query fields to pre-fill the
# contact / shipping form. Newer checkouts may ignore some of them; the
# shopper still reviews everything and presses pay themselves.
PREFILL_FIELDS = (
    ("email", "checkout[email]"),
    ("first_name", "checkout[shipping_address][first_name]"),
    ("last_name", "checkout[shipping_address][last_name]"),
    ("address1", "checkout[shipping_address][address1]"),
    ("address2", "checkout[shipping_address][address2]"),
    ("city", "checkout[shipping_address][city]"),
    ("province", "checkout[shipping_address][province]"),
    ("zip", "checkout[shipping_address][zip]"),
    ("country", "checkout[shipping_address][country]"),
    ("phone", "checkout[shipping_address][phone]"),
)


ZH_FIELDS = ("last_name", "first_name", "city", "address1", "address2", "zip", "phone")


def uses_zh_profile(store, zh_sites=(), currency=""):
    """Taiwan shops validate names/addresses in Chinese (姓名 2～5 字、地址要有鄉鎮市區):
    .tw domains, TWD stores and the user's own list get the Chinese profile."""
    dom = str(store or "").lower()
    dom = dom[4:] if dom.startswith("www.") else dom
    if dom.endswith(".tw") or str(currency or "").upper() == "TWD":
        return True
    for site in zh_sites or ():
        try:
            site = normalize_domain(site)
        except ValueError:
            continue
        site = site[4:] if site.startswith("www.") else site
        if dom == site or dom.endswith("." + site):
            return True
    return False


def profile_for_store(store, profile, currency=""):
    """The pre-fill fields for one shop. `profile` holds the English fields plus
    optional "zh" (Chinese fields for Taiwan shops), "zh_sites" (extra shops that
    get them) and "mode" ("email" = Shop Pay: only the email, so the shop uses
    the address and payment saved in your Shop account)."""
    if not isinstance(profile, dict):
        return {}
    names = {n for n, _ in PREFILL_FIELDS}
    base = {k: str(v).strip() for k, v in profile.items() if k in names and str(v or "").strip()}
    if profile.get("mode") == "email":
        return {"email": base["email"]} if base.get("email") else {}
    zh = profile.get("zh") if isinstance(profile.get("zh"), dict) else {}
    zh = {k: str(v).strip() for k, v in zh.items() if k in ZH_FIELDS and str(v or "").strip()}
    if zh and uses_zh_profile(store, profile.get("zh_sites") or (), currency):
        base.update(zh)
        base["country"] = "Taiwan"
        base.pop("province", None)
    return base


def checkout_url(store, items, profile=None, currency=""):
    """Cart permalink that lands on checkout with `items` [(variant_id, qty)]
    in the cart, optionally pre-filling contact/shipping fields from `profile`."""
    path = ",".join(f"{vid}:{sanitize_quantity(q)}" for vid, q in items)
    profile = profile_for_store(store, profile, currency)
    params = [(key, profile[name]) for name, key in PREFILL_FIELDS if profile.get(name)]
    query = "checkout" + ("&" + urllib.parse.urlencode(params) if params else "")
    return f"https://{store}/cart/{path}?{query}"


WEEKDAYS_ZH = ("週一", "週二", "週三", "週四", "週五", "週六", "週日")


def drop_schedule(raw):
    """Normalise the 發售倒數 settings dict (defaults: off, Thu 11:00, -2/+10 min, every 5 s)."""
    raw = raw if isinstance(raw, dict) else {}

    def _int(v, default, lo, hi):
        try:
            return max(lo, min(hi, int(v)))
        except (TypeError, ValueError):
            return default

    t = str(raw.get("time") or "11:00").strip()
    m = re.fullmatch(r"(\d{1,2})[:：](\d{2})", t)
    hh, mm = (int(m.group(1)), int(m.group(2))) if m else (11, 0)
    if hh > 23 or mm > 59:
        hh, mm = 11, 0
    return {
        "enabled": bool(raw.get("enabled")),
        "weekday": _int(raw.get("weekday"), 3, -1, 6),   # -1 = every day, 0 = Monday
        "time": f"{hh:02d}:{mm:02d}",
        "before": _int(raw.get("before"), 2, 0, 60),
        "after": _int(raw.get("after"), 10, 1, 120),
        "fast": _int(raw.get("fast"), 5, 3, 60),
    }


_LOCAL_DT_RE = re.compile(r"\s*(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})[ T]+(\d{1,2})[:：](\d{2})\s*")


def _parse_local_dt(text):
    m = _LOCAL_DT_RE.fullmatch(str(text or ""))
    if not m:
        return None
    try:
        return datetime(*map(int, m.groups()))
    except ValueError:
        return None


def drop_events(raw, now=None, keep_days=1):
    """Normalise the 發售日曆 list: [{"name", "at": "YYYY-MM-DD HH:MM" (local), "url",
    "raffle_url", "raffle_end": "YYYY-MM-DD HH:MM"}], sorted, dropping malformed
    entries, ticketing sites, and ones whose times are all more than `keep_days` old.
    Raffle fields are only remembered and reminded: nothing enters a raffle for you."""
    out = []
    for e in raw if isinstance(raw, list) else []:
        if not isinstance(e, dict):
            continue
        at = _parse_local_dt(e.get("at"))
        if not at:
            continue
        end = _parse_local_dt(e.get("raffle_end"))
        url = str(e.get("url") or "").strip()
        raffle = str(e.get("raffle_url") or "").strip()
        if (url and is_ticket_site(url)) or (raffle and is_ticket_site(raffle)):
            continue
        if now is not None and max(at, end or at) < now.replace(tzinfo=None) - timedelta(days=keep_days):
            continue
        item = {"name": str(e.get("name") or "").strip() or "發售", "at": at.strftime("%Y-%m-%d %H:%M")}
        if url:
            item["url"] = url
        if raffle:
            item["raffle_url"] = raffle
        if end:
            item["raffle_end"] = end.strftime("%Y-%m-%d %H:%M")
        out.append(item)
    return sorted(out, key=lambda e: e["at"])


# (minutes before, text) for calendar reminders pushed to the phone (Telegram / Discord).
DROP_REMINDERS = ((10, "10 分鐘後開賣"), (0, "開賣了"))
RAFFLE_REMINDERS = ((60, "抽籤 1 小時後截止"), (10, "抽籤 10 分鐘後截止"))


def calendar_reminders(now, events, sent, grace_minutes=5):
    """Reminders that are due at local datetime `now` and not yet in `sent`
    (a set of keys, updated in place): [(key, title, body, url)]. A reminder
    fires once, within `grace_minutes` after its time (so an app opened long
    after does not replay old ones)."""
    due = []
    naive = now.replace(tzinfo=None)
    for e in drop_events(events, now):
        plans = [("drop", datetime.strptime(e["at"], "%Y-%m-%d %H:%M"), DROP_REMINDERS, e.get("url") or "")]
        if e.get("raffle_end"):
            plans.append(("raffle", datetime.strptime(e["raffle_end"], "%Y-%m-%d %H:%M"), RAFFLE_REMINDERS,
                          e.get("raffle_url") or e.get("url") or ""))
        for kind, when, steps, url in plans:
            for lead, text in steps:
                fire = when - timedelta(minutes=lead)
                key = f"{kind}|{e['name']}|{when:%Y-%m-%d %H:%M}|{lead}"
                if key in sent or not (fire <= naive < fire + timedelta(minutes=grace_minutes)):
                    continue
                sent.add(key)
                body = f"{e['name']}　{when:%m/%d %H:%M}" + ("（抽籤要你自己去報名）" if kind == "raffle" else "")
                due.append((key, f"⏰ {text}", body, url))
    return due


# ----- 發售狀態自動更新：日曆裡填了 Shopify 商品網址的那幾筆 -----
EVENT_STATES = {"unlisted": "還沒上架", "soon": "即將發售", "live": "開賣中", "soldout": "已售完", "error": "讀不到"}
EVENT_LATE_MINUTES = 60    # keep the fast checks this long after the time if it has not gone on sale


def event_product(e):
    """(domain, handle) when the calendar entry links a product page, else None."""
    m = re.match(r"^https?://([^/]+)/(?:[a-z]{2}(?:-[a-z]{2})?/)?products/([A-Za-z0-9_-]+)", str((e or {}).get("url") or ""), re.I)
    if not m:
        return None
    try:
        return normalize_domain(m.group(1)), m.group(2).lower()
    except ValueError:
        return None


def event_key(e):
    return f"{e.get('at')}|{e.get('name')}"


def check_event_statuses(events, book, now, fetch=None, now_ts=None, window_every=0, idle_every=600):
    """Read the stock of every calendar entry that links a Shopify product and
    keep it in `book` ({key: {state, in, total, ever, checked_ts}}). Around the
    drop (1 hour before to 2 hours after) it reads every call; otherwise at most
    every `idle_every` seconds. Returns [(entry, old_state, new_state, rec)] for
    changes worth a notification (went on sale / sold out / page appeared)."""
    now_ts = time.time() if now_ts is None else now_ts
    naive = now.replace(tzinfo=None)
    changes, keep = [], set()
    for e in drop_events(events, now):
        prod = event_product(e)
        if not prod:
            continue
        key = event_key(e)
        keep.add(key)
        rec = book.setdefault(key, {})
        at = datetime.strptime(e["at"], "%Y-%m-%d %H:%M")
        near = at - timedelta(hours=1) <= naive <= at + timedelta(hours=2)
        last = rec.get("checked_ts")
        if isinstance(last, (int, float)) and now_ts - last < (window_every if near else idle_every) - 1:
            continue
        rec["checked_ts"] = round(now_ts, 1)
        old = rec.get("state")
        try:
            product = (fetch or (lambda d, h: fetch_product_json(d, h, retries=1)))(*prod)
        except urllib.error.HTTPError as err:
            new = "unlisted" if err.code == 404 else "error"
            rec["error"] = "" if err.code == 404 else f"HTTP {err.code}"
            product = None
        except Exception as err:  # noqa: BLE001
            new, rec["error"], product = "error", str(err)[:80], None
        if product is not None:
            rec.pop("error", None)
            vs = product.get("variants") or []
            rec["in"] = sum(1 for v in vs if v.get("available"))
            rec["total"] = len(vs)
            if rec["in"]:
                rec["ever"] = True
            new = "live" if rec["in"] else ("soldout" if rec.get("ever") else "soon")
        if new == "error" and old:
            continue  # keep the last good state; a blip is not news
        rec["state"] = new
        if old and old != new and new in ("live", "soldout", "soon"):
            changes.append((e, old, new, rec))
    for k in [k for k in book if k not in keep]:
        del book[k]
    return changes


def event_late(now, e, rec):
    """True while the drop time has passed but the product is not on sale yet
    (shop running late): the caller keeps checking fast for a while."""
    at = datetime.strptime(e["at"], "%Y-%m-%d %H:%M")
    naive = now.replace(tzinfo=None)
    return bool(rec) and rec.get("state") in ("soon", "unlisted") and at < naive <= at + timedelta(minutes=EVENT_LATE_MINUTES)


def event_status_text(rec):
    if not rec or not rec.get("state"):
        return ""
    st = rec["state"]
    if st == "live":
        return f"🟢 開賣中・有貨 {rec.get('in', 0)}/{rec.get('total', 0)}"
    return {"unlisted": "⚪ 還沒上架", "soon": "🟣 即將發售（還沒開賣）", "soldout": "⛔ 已售完",
            "error": f"⚠️ 讀不到（{rec.get('error', '')}）"}.get(st, st)


def push_reminder(webhook_url, telegram, title, body, url=""):
    """Send a calendar reminder to Discord and/or Telegram (the phone push).
    Returns the list of channels it reached."""
    lines = [body] + ([url] if url else [])
    ok = []
    if telegram and send_status_telegram(telegram, APP_NAME, lines, title=title):
        ok.append("Telegram")
    if webhook_url and send_status_discord(webhook_url, APP_NAME, lines, title=title):
        ok.append("Discord")
    return ok


def next_drop_event(now, events, raw=None):
    """The calendar entry that is running now or comes next (None if none)."""
    sch = drop_schedule(raw)
    for e in drop_events(events, now):
        at = datetime.strptime(e["at"], "%Y-%m-%d %H:%M").replace(tzinfo=now.tzinfo)
        if now <= at + timedelta(minutes=sch["after"]):
            return {**e, "when": at}
    return None


def drop_window(now, raw, events=None, statuses=None):
    """(active, drop_time) for local datetime `now`: active while inside
    [drop - before, drop + after] of the weekly drop time or of any 發售日曆
    entry; otherwise drop_time is the next drop (None when there is none)."""
    sch = drop_schedule(raw)
    nxt = None
    for e in drop_events(events, now):
        at = datetime.strptime(e["at"], "%Y-%m-%d %H:%M").replace(tzinfo=now.tzinfo)
        if at - timedelta(minutes=sch["before"]) <= now <= at + timedelta(minutes=sch["after"]):
            return True, at
        if statuses and event_late(now, e, statuses.get(event_key(e))):
            return True, at
        if at - timedelta(minutes=sch["before"]) > now and (nxt is None or at < nxt):
            nxt = at
    if not sch["enabled"]:
        return False, nxt
    hh, mm = map(int, sch["time"].split(":"))
    for offset in range(-1, 9):
        day = (now + timedelta(days=offset)).date()
        if sch["weekday"] != -1 and day.weekday() != sch["weekday"]:
            continue
        drop = datetime(day.year, day.month, day.day, hh, mm, tzinfo=now.tzinfo)
        start, end = drop - timedelta(minutes=sch["before"]), drop + timedelta(minutes=sch["after"])
        if start <= now <= end:
            return True, drop
        if start > now and (nxt is None or drop < nxt):
            nxt = drop
    return False, nxt


def fmt_countdown(seconds):
    seconds = max(0, int(seconds))
    d, rem = divmod(seconds, 86400)
    h, rem = divmod(rem, 3600)
    m, s = divmod(rem, 60)
    if d:
        return f"{d} 天 {h} 小時"
    if h:
        return f"{h} 小時 {m} 分"
    if m:
        return f"{m} 分 {s:02d} 秒"
    return f"{s} 秒"


# ---------- multi-store round ----------

def migrate_state(state, config):
    """v1 state (one store's keys at top level) -> {"_version": 2, "_stores": {id: bucket}}."""
    state = state if isinstance(state, dict) else {}
    if isinstance(state.get("_stores"), dict):
        return state
    legacy = {k: v for k, v in state.items()}
    new = {"_version": 2, "_stores": {}}
    if legacy and config["stores"]:
        # v1 only ever had one store: hand its state to the first (migrated) store.
        new["_stores"][config["stores"][0]["id"]] = legacy
    return new


# ---------- non-Shopify page watch ----------
#
# config.json "pages": [{"url": "https://...", "name": "...", "interval": 120,
#                         "in_words": [...], "out_words": [...]}]
# For shops that are not Shopify (Nike, New Balance TW, ...): the page is
# read like a normal browser visit (honest User-Agent, at most every 60 s),
# and its stock is judged from the schema.org availability the page
# publishes, or else from words such as "Add to cart" / "Sold out".
# Alerts only on a change to in stock; the first read is a silent baseline.
# Ticketing sites are refused (Taiwan law on ticket scalping tools).

PAGE_IN_WORDS = ("add to cart", "add to bag", "buy now", "加入購物車", "加入購物袋", "立即購買", "放入購物車")
PAGE_OUT_WORDS = ("sold out", "out of stock", "notify me", "currently unavailable", "售完", "已售完", "缺貨",
                  "補貨中", "暫無庫存", "銷售一空", "到貨通知")
PAGE_MIN_INTERVAL = 60
TICKET_SITES = ("tixcraft.com", "kktix.com", "kktix.cc", "ibon.com.tw", "kham.com.tw", "ticketplus.com.tw",
                "opentix.life", "udnfunlife.com", "famiticket.com.tw", "indievox.com", "ticketmaster.",
                "livenation.", "eplus.jp", "pia.jp", "interpark.com", "yes24.com", "melon.com")


def is_ticket_site(url_or_domain):
    host = re.sub(r"^[a-z]+://", "", str(url_or_domain or "").strip().lower()).split("/")[0]
    return any(host == t or host.endswith("." + t) or (t.endswith(".") and t in host) for t in TICKET_SITES)


def _word_list(v, default):
    if isinstance(v, str):
        v = re.split(r"[,，\n]", v)
    words = [str(x).strip().lower() for x in (v or []) if str(x).strip()]
    return words or list(default)


def clean_page(raw):
    """Normalise one page-watch entry; raises ValueError with a message for the user."""
    raw = raw if isinstance(raw, dict) else {"url": raw}
    url = str(raw.get("url") or "").strip()
    if not re.match(r"^https?://", url, re.I):
        url = "https://" + url
    try:
        host = normalize_domain(url)
    except ValueError:
        raise ValueError(f"看不懂的網址：{raw.get('url')!r}") from None
    if is_ticket_site(host):
        raise ValueError(f"{host} 是售票網站：依台灣法規，本程式不做售票網站的監測或搶票工具。")
    try:
        iv = int(raw.get("interval") or 120)
    except (TypeError, ValueError):
        iv = 120
    page = {"url": url, "name": str(raw.get("name") or "").strip() or host,
            "interval": max(PAGE_MIN_INTERVAL, min(3600, iv))}
    for key, default in (("in_words", PAGE_IN_WORDS), ("out_words", PAGE_OUT_WORDS)):
        words = _word_list(raw.get(key), default)
        if words != list(default):
            page[key] = words
    return page


def clean_pages(raw):
    out, seen = [], set()
    for item in raw if isinstance(raw, list) else []:
        try:
            page = clean_page(item)
        except ValueError:
            continue
        if page["url"] not in seen:
            seen.add(page["url"])
            out.append(page)
    return out


_SCHEMA_AVAIL_RE = re.compile(r'"availability"\s*:\s*"(?:https?://schema\.org/)?(\w+)"', re.I)


def page_stock_status(html_text, in_words=PAGE_IN_WORDS, out_words=PAGE_OUT_WORDS):
    """('in'|'out'|'unknown', reason) from a product page's HTML."""
    found = [m.group(1).lower() for m in _SCHEMA_AVAIL_RE.finditer(html_text or "")]
    if found:
        if any(a in ("instock", "limitedavailability", "onlinesonly", "onlineonly") for a in found):
            return "in", "頁面標示有貨（schema.org InStock）"
        if any(a in ("outofstock", "soldout", "discontinued") for a in found):
            return "out", "頁面標示缺貨（schema.org OutOfStock）"
        if any(a in ("preorder", "presale") for a in found):
            return "out", "頁面標示預購／尚未開賣"
    text = re.sub(r"(?is)<(script|style|noscript|template)\b.*?</\1>", " ", html_text or "")
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", html.unescape(text)).lower()
    out_hit = next((w for w in out_words if w in text), None)
    if out_hit:
        return "out", f"頁面上有「{out_hit}」"
    in_hit = next((w for w in in_words if w in text), None)
    if in_hit:
        return "in", f"頁面上有「{in_hit}」"
    return "unknown", "頁面上找不到購買按鈕或售完字樣（可能要用瀏覽器才看得到）"


def fetch_page_html(url, max_bytes=3_000_000):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT,
                                               "Accept": "text/html,application/xhtml+xml",
                                               "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        raw = resp.read(max_bytes)
        charset = resp.headers.get_content_charset() or "utf-8"
    return raw.decode(charset, errors="replace")


def _page_payload(page, reason):
    return {"kind": "page", "store": normalize_domain(page["url"]), "handle": page["url"],
            "title": page["name"], "url": page["url"], "reason": reason,
            "attempts": 0, "next_retry": 0, "queued_at": time.time()}


def check_pages(config, state, webhook_url, log=print, telegram=None, fetch=None, now_ts=None, honor_intervals=True):
    """Check every page in config["pages"] that is due; state["_pages"][url] keeps
    {status, reason, checked, changed, error}. Alerts when a page turns 'in'."""
    pages = config.get("pages") or []
    book = state.setdefault("_pages", {})
    now_ts = time.time() if now_ts is None else now_ts
    for page in pages:
        url = page["url"]
        rec = book.setdefault(url, {})
        last = rec.get("checked_ts")
        if honor_intervals and isinstance(last, (int, float)) and now_ts - last < page["interval"] - 1:
            continue
        rec["checked_ts"] = round(now_ts, 1)
        rec["checked"] = datetime.fromtimestamp(now_ts, timezone.utc).isoformat(timespec="seconds")
        try:
            html_text = (fetch or fetch_page_html)(url)
        except Exception as e:  # noqa: BLE001
            code = getattr(e, "code", None)
            rec["error"] = (f"HTTP {code}：網站擋掉程式讀取" if code in (401, 403, 429, 430)
                            else f"HTTP {code}" if code else str(e)[:120])
            log(f"[頁面] {page['name']}: 讀取失敗 {rec['error']}")
            continue
        rec.pop("error", None)
        status, reason = page_stock_status(html_text, page.get("in_words") or PAGE_IN_WORDS,
                                           page.get("out_words") or PAGE_OUT_WORDS)
        prev = rec.get("status")
        rec["reason"] = reason
        if status != prev:
            rec["changed"] = rec["checked"]
        rec["status"] = status
        log(f"[頁面] {page['name']}: {status}（{reason}）")
        if status == "in" and prev in ("out", "unknown"):
            log(f"  -> 網頁有貨! {page['name']} {url}")
            log(f"PAGE_EVENT {url} {page['name']}")
            _queue_alert(state, _page_payload(page, reason), webhook_url, telegram)
    for url in [u for u in book if u not in {p["url"] for p in pages}]:
        del book[url]
    _flush_pending(state, webhook_url, log, telegram)
    return state


# ---------- 情報站 (release news feeds) ----------
#
# config.json "intel": {"feeds": [{"name", "url"}], "keywords": [...], "interval": 1800}
# Reads the RSS / Atom feeds that news sites publish for feed readers (the
# same thing a feed-reader app does: no page scraping), keeps the recent
# items, alerts on new ones that match the keywords, and guesses a release
# date from the headline so it can be added to the 發售日曆 with one click.

INTEL_FEEDS = (
    {"name": "Hypebeast", "url": "https://hypebeast.com/feed"},
    {"name": "Sneaker News", "url": "https://sneakernews.com/feed/"},
    {"name": "Highsnobiety", "url": "https://www.highsnobiety.com/feed/"},
)
INTEL_MIN_INTERVAL = 900
INTEL_KEEP = 120


def clean_intel(raw):
    raw = raw if isinstance(raw, dict) else {}
    feeds, seen = [], set()
    for f in raw.get("feeds") if isinstance(raw.get("feeds"), list) else [dict(x) for x in INTEL_FEEDS]:
        f = f if isinstance(f, dict) else {"url": f}
        url = str(f.get("url") or "").strip()
        if not re.match(r"^https?://", url, re.I):
            url = "https://" + url if url else ""
        try:
            host = normalize_domain(url)
        except ValueError:
            continue
        if url in seen or is_ticket_site(host):
            continue
        seen.add(url)
        feeds.append({"name": str(f.get("name") or "").strip() or host, "url": url})
    try:
        iv = int(raw.get("interval") or 1800)
    except (TypeError, ValueError):
        iv = 1800
    return {"enabled": raw.get("enabled", True) is not False, "feeds": feeds,
            "keywords": _word_list(raw.get("keywords"), ()), "interval": max(INTEL_MIN_INTERVAL, min(86400, iv))}


def _xml_text(el, *names):
    for n in names:
        for child in el:
            tag = child.tag.rsplit("}", 1)[-1].lower()
            if tag == n:
                if n == "link" and child.get("href"):
                    if child.get("rel") in (None, "alternate"):
                        return child.get("href").strip()
                    continue
                return (child.text or "").strip()
    return ""


def parse_feed(xml_text):
    """RSS 2.0 / Atom -> [{"title", "link", "published" (ISO, UTC), "summary"}]."""
    import xml.etree.ElementTree as ET
    from email.utils import parsedate_to_datetime

    if "<!ENTITY" in (xml_text or "")[:4000]:
        raise ValueError("feed declares entities; refused")
    root = ET.fromstring(xml_text.encode("utf-8") if isinstance(xml_text, str) else xml_text)
    out = []
    for el in root.iter():
        tag = el.tag.rsplit("}", 1)[-1].lower()
        if tag not in ("item", "entry"):
            continue
        title = html.unescape(re.sub(r"<[^>]+>", "", _xml_text(el, "title")))
        link = _xml_text(el, "link") or _xml_text(el, "guid", "id")
        when = _xml_text(el, "pubdate", "published", "updated", "date")
        published = ""
        if when:
            try:
                dt = parsedate_to_datetime(when)
            except (TypeError, ValueError):
                try:
                    dt = datetime.fromisoformat(when.replace("Z", "+00:00"))
                except ValueError:
                    dt = None
            if dt is not None:
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                published = dt.astimezone(timezone.utc).isoformat(timespec="seconds")
        summary = _xml_text(el, "description", "summary")
        summary = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", summary))).strip()[:300]
        if title and link.startswith("http"):
            out.append({"title": title[:200], "link": link, "published": published, "summary": summary})
    return out


_MONTHS = {m: i for i, ms in enumerate((("jan", "january"), ("feb", "february"), ("mar", "march"), ("apr", "april"),
                                        ("may",), ("jun", "june"), ("jul", "july"), ("aug", "august"),
                                        ("sep", "sept", "september"), ("oct", "october"), ("nov", "november"),
                                        ("dec", "december")), 1) for m in ms}
_MONTH_RE = "|".join(sorted(_MONTHS, key=len, reverse=True))


def _nth_sunday(year, month, n):
    d = datetime(year, month, 1)
    d += timedelta(days=(6 - d.weekday()) % 7)
    return d + timedelta(weeks=n - 1)


def _last_sunday(year, month):
    d = datetime(year + (month == 12), month % 12 + 1, 1) - timedelta(days=1)
    return d - timedelta(days=(d.weekday() + 1) % 7)


def _zone_offset(zone, day):
    """Hours from UTC for a few zones release news uses (no tz database needed)."""
    zone = zone.upper()
    us_dst = _nth_sunday(day.year, 3, 2) <= day < _nth_sunday(day.year, 11, 1)
    eu_dst = _last_sunday(day.year, 3) <= day < _last_sunday(day.year, 10)
    return {"ET": -4 if us_dst else -5, "EST": -5, "EDT": -4, "PT": -7 if us_dst else -8, "PST": -8, "PDT": -7,
            "CT": -5 if us_dst else -6, "UK": 1 if eu_dst else 0, "BST": 1, "GMT": 0, "UTC": 0,
            "CET": 2 if eu_dst else 1, "JST": 9, "KST": 9, "HKT": 8}.get(zone)


def _find_date(low):
    """Earliest (month, day) written in `low` (lower-case text), or None."""
    pats = ((rf"\b({_MONTH_RE})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?\b", "md"),
            (rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+({_MONTH_RE})\b", "dm"),
            (r"(\d{1,2})\s*月\s*(\d{1,2})\s*[日號]", "nn"),
            (r"(?<![\d/])(\d{1,2})/(\d{1,2})(?![\d/])", "nn"))
    best = None
    for pat, kind in pats:
        m = re.search(pat, low)
        if m and (best is None or m.start() < best[0]):
            a, b = m.groups()
            md = (_MONTHS[a], int(b)) if kind == "md" else (_MONTHS[b], int(a)) if kind == "dm" else (int(a), int(b))
            best = (m.start(), md)
    return best[1] if best else None


def guess_release(text, now):
    """Release date (and time, if given) mentioned in a headline/summary, as a
    local naive datetime -> (datetime, has_time), or None. `now` is local naive."""
    t = " " + re.sub(r"\s+", " ", text or "") + " "
    low = t.lower()
    # Prefer the date right after "Release Date:", "drops", "發售" ... when there is one.
    cue = re.search(r"(release date|releas(?:es|ing)|drops?|arrives?|launch(?:es|ing)?|available|發售|開賣|上市)", low)
    found = _find_date(low[cue.end():cue.end() + 80]) if cue else None
    month, day = found or _find_date(low) or (None, None)
    if not month or not (1 <= month <= 12 and 1 <= day <= 31):
        return None
    year = now.year
    try:
        when = datetime(year, month, day)
        if when < now - timedelta(days=60):
            when = datetime(year + 1, month, day)
    except ValueError:
        return None
    if when > now + timedelta(days=300):
        return None
    tm = re.search(r"\b(\d{1,2})(?::(\d{2}))?\s*(a\.?m\.?|p\.?m\.?)\s*(e[sd]?t|p[sd]?t|ct|bst|gmt|utc|uk|cet|jst|kst|hkt)?\b", low) \
        or re.search(r"\b(\d{1,2}):(\d{2})\b()\s*(e[sd]?t|p[sd]?t|ct|bst|gmt|utc|uk|cet|jst|kst|hkt)?", low)
    if not tm:
        return when, False
    hh, mm = int(tm.group(1)), int(tm.group(2) or 0)
    ampm = (tm.group(3) or "").replace(".", "")
    if ampm == "pm" and hh < 12:
        hh += 12
    if ampm == "am" and hh == 12:
        hh = 0
    if hh > 23 or mm > 59:
        return when, False
    off = _zone_offset(tm.group(4) or "", when) if tm.group(4) else None
    if off is None:  # a time without a zone is ambiguous: keep the date only
        return when, False
    when = when.replace(hour=hh, minute=mm)
    local_off = datetime.now().astimezone().utcoffset().total_seconds() / 3600
    return when + timedelta(hours=round(local_off - off, 2)), True


def intel_matches(item, keywords):
    if not keywords:
        return True
    text = f"{item.get('title', '')} {item.get('summary', '')}".lower()
    return any(k.lower() in text for k in keywords)


def fetch_feed_text(url, max_bytes=2_000_000):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT,
                                               "Accept": "application/rss+xml,application/atom+xml,application/xml,text/xml"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        raw = resp.read(max_bytes)
        charset = resp.headers.get_content_charset() or "utf-8"
    return raw.decode(charset, errors="replace")


def _release_text(release):
    """'2026-12-27T16:00Z' -> '12/28 00:00（台灣時間）' style text in this machine's zone."""
    if "T" in release:
        try:
            t = datetime.fromisoformat(release.replace("Z", "+00:00")).astimezone()
            return t.strftime("%m/%d %H:%M") + "（本地時間）"
        except ValueError:
            return release
    return release[5:].replace("-", "/") + "（時間未寫）"


def _intel_payload(item):
    return {"kind": "intel", "store": item.get("source") or normalize_domain(item["link"]),
            "handle": item["link"], "title": item["title"], "url": item["link"],
            "reason": (f"可能的發售時間：{_release_text(item['release'])}" if item.get("release") else item.get("summary", "")[:150]),
            "attempts": 0, "next_retry": 0, "queued_at": time.time()}


def check_intel(config, state, webhook_url, log=print, telegram=None, fetch=None, now_ts=None, honor_intervals=True):
    """Read the 情報站 feeds when due; state["_intel"] = {"items": [...newest first],
    "feeds": {url: {checked, error, count}}, "baseline": [urls done]}. New items
    that match the keywords are alerted (a feed's first read is silent)."""
    intel = clean_intel(config.get("intel"))
    book = state.setdefault("_intel", {})
    now_ts = time.time() if now_ts is None else now_ts
    if not intel["enabled"] or not intel["feeds"]:
        return state
    last = book.get("checked_ts")
    if honor_intervals and isinstance(last, (int, float)) and now_ts - last < intel["interval"] - 1:
        return state
    book["checked_ts"] = round(now_ts, 1)
    items = {i["link"]: i for i in book.get("items") or [] if isinstance(i, dict) and i.get("link")}
    feeds = book.setdefault("feeds", {})
    baseline = set(book.get("baseline") or [])
    local_now = datetime.fromtimestamp(now_ts)
    for f in intel["feeds"]:
        rec = feeds.setdefault(f["url"], {})
        rec["checked"] = datetime.fromtimestamp(now_ts, timezone.utc).isoformat(timespec="seconds")
        try:
            got = parse_feed((fetch or fetch_feed_text)(f["url"]))
        except Exception as e:  # noqa: BLE001
            code = getattr(e, "code", None)
            rec["error"] = (f"HTTP {code}" if code else str(e)[:120])
            log(f"[情報] {f['name']}: 讀取失敗 {rec['error']}")
            continue
        rec.pop("error", None)
        rec["count"] = len(got)
        first = f["url"] not in baseline
        for it in got:
            if it["link"] in items:
                continue
            it["source"] = f["name"]
            it["seen"] = rec["checked"]
            guess = guess_release(f"{it['title']} {it['summary']}", local_now)
            if guess:  # with a time: UTC ISO (the web page shows it in the viewer's zone); else the date
                it["release"] = (guess[0].astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%MZ") if guess[1]
                                 else guess[0].strftime("%Y-%m-%d"))
            it["match"] = intel_matches(it, intel["keywords"])
            items[it["link"]] = it
            if it["match"] and not first:
                log(f"  -> 情報! {f['name']}: {it['title']}")
                log(f"INTEL_EVENT {it['link']} {it['title']}")
                _queue_alert(state, _intel_payload(it), webhook_url, telegram)
        baseline.add(f["url"])
    book["baseline"] = sorted(baseline & {f["url"] for f in intel["feeds"]})
    for url in [u for u in feeds if u not in {f["url"] for f in intel["feeds"]}]:
        del feeds[url]
    book["items"] = sorted(items.values(), key=lambda i: i.get("published") or i.get("seen") or "", reverse=True)[:INTEL_KEEP]
    book["keywords"] = intel["keywords"]
    return state


def _cooldown_seconds(streak, retry_after=None):
    """429 circuit breaker: 1st hit 60s, consecutive hits 5/10/15 minutes.
    A Retry-After from the store is a floor (capped at 15 minutes)."""
    base = (60, 300, 600, 900)[min(max(int(streak), 1), 4) - 1]
    if retry_after:
        base = max(base, min(int(retry_after), COOLDOWN_CAP))
    return min(base, COOLDOWN_CAP)


def check_all(config, state, webhook_url, log=print, telegram=None, event_log=None, honor_intervals=True):
    """One scan round at a time per process: overlapping callers (desktop
    timer + manual refresh, Actions + local run) share the request budget
    instead of doubling it. A concurrent call returns state unchanged."""
    if not _SCAN_LOCK.acquire(blocking=False):
        log("上一輪掃描還在跑，本輪略過（全域請求預算保護）")
        return state
    try:
        return _check_all(config, state, webhook_url, log=log, telegram=telegram,
                          event_log=event_log, honor_intervals=honor_intervals)
    finally:
        _SCAN_LOCK.release()


def _check_all(config, state, webhook_url, log=print, telegram=None, event_log=None, honor_intervals=True):
    """One round over every store. Each store keeps its own state bucket
    (variants, catalog baseline, pending alerts, 429 health), so stores
    never collide on handles and one store being rate limited only pauses
    that store. A store with its own `interval` is skipped until that many
    seconds have passed since its last check (unless honor_intervals is
    False, e.g. during a drop window)."""
    state = migrate_state(state, config)
    buckets = state["_stores"]
    now_ts = time.time()
    for st in config["stores"]:
        bucket = buckets.setdefault(st["id"], {})
        h = bucket.get("_health") if isinstance(bucket.get("_health"), dict) else {}
        until = h.get("cooldown_until", 0)
        if isinstance(until, (int, float)) and until > now_ts:
            log(f"[{st['domain']}] 限流冷卻中，{int(until - now_ts)} 秒後再檢查")
            _flush_pending(bucket, webhook_url, log, telegram)  # alerts still go out
            continue
        last = bucket.get("_last_check")
        if (honor_intervals and st.get("interval") and isinstance(last, (int, float))
                and now_ts - last < st["interval"] - 1):
            continue
        bucket["_last_check"] = round(now_ts, 1)
        try:
            check_once(store_view(st), bucket, webhook_url, log=log, telegram=telegram, event_log=event_log)
        except Exception as e:  # noqa: BLE001 - one broken store must not stop the others
            log(f"  ! {st['domain']}: 檢查失敗 {e}")
            continue
        h = bucket.get("_health") or {}
        if h.get("rate_limited"):
            h["cooldown_until"] = now_ts + _cooldown_seconds(int(h.get("rate_limit_streak", 1)), h.get("retry_after"))
        else:
            h.pop("cooldown_until", None)
    if config.get("pages"):
        try:
            check_pages(config, state, webhook_url, log=log, telegram=telegram, honor_intervals=honor_intervals)
        except Exception as e:  # noqa: BLE001
            log(f"  ! 頁面監測失敗 {e}")
    elif state.get("_pages"):
        state.pop("_pages", None)
    if config.get("intel"):
        try:
            check_intel(config, state, webhook_url, log=log, telegram=telegram, honor_intervals=honor_intervals)
        except Exception as e:  # noqa: BLE001
            log(f"  ! 情報站讀取失敗 {e}")
    # Forget stores that were removed from the config.
    ids = {st["id"] for st in config["stores"]}
    for sid in [k for k in buckets if k not in ids]:
        del buckets[sid]
    state["_health"] = aggregate_health(state)
    state["_heartbeat"] = aggregate_heartbeat(state)
    return state


def aggregate_heartbeat(state):
    """Latest successful scan across stores + stall flag for the dashboard."""
    oks = []
    for b in (state.get("_stores") or {}).values():
        if not isinstance(b, dict):
            continue
        hb = b.get("_heartbeat") if isinstance(b.get("_heartbeat"), dict) else {}
        ts = _parse_iso_ts(hb.get("last_ok_at")) or _parse_iso_ts((b.get("_health") or {}).get("last_ok"))
        if ts:
            oks.append(ts)
    if not oks:
        return {"last_ok_at": None, "stalled": False}
    latest = max(oks)
    return {"last_ok_at": datetime.fromtimestamp(latest, timezone.utc).isoformat(),
            "age_secs": int(time.time() - latest),
            "stalled": time.time() - latest > STALL_AFTER_SECS}


def aggregate_health(state):
    """Summary across stores for the UIs. rate_limit_streak is the *minimum*,
    so the global interval only stretches when every store is limited."""
    hs = [(sid, b.get("_health") or {}) for sid, b in (state.get("_stores") or {}).items()
          if isinstance(b, dict)]
    limited = [sid for sid, h in hs if h.get("rate_limited")]
    failing = [sid for sid, h in hs if h.get("fail_streak")]
    streaks = [int(h.get("rate_limit_streak", 0)) for _, h in hs]
    return {"rate_limited": bool(limited), "limited_stores": limited, "failing_stores": failing,
            "rate_limit_streak": min(streaks) if streaks and len(limited) == len(hs) else 0,
            "fail_streak": max([int(h.get("fail_streak", 0)) for _, h in hs] or [0])}


def _acquire_scan_lock(state_path, stale_after=900):
    """Cross-process single-scan lock beside the state file. Returns the
    lock path, or None when another scan is already running (a lock older
    than stale_after seconds is treated as crashed and taken over)."""
    lock = Path(str(state_path) + ".lock")
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        try:
            if time.time() - lock.stat().st_mtime <= stale_after:
                return None
            lock.unlink()
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except OSError:
            return None
    except OSError:
        return lock  # cannot lock (read-only fs): proceed rather than stall
    with os.fdopen(fd, "w") as f:
        f.write(str(os.getpid()))
    return lock


def run_check(config_path=DEFAULT_CONFIG, state_path=DEFAULT_STATE, log=print, event_log=DEFAULT_EVENT_LOG):
    migrate_legacy_file(Path(state_path).name)
    config = load_config(config_path)
    state = load_json(state_path, {})
    lock = _acquire_scan_lock(state_path)
    if lock is None:
        log("另一條掃描正在跑（lock 檔存在），本輪略過，避免重複請求商店")
        return state
    try:
        webhook_url = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
        state = check_all(config, state, webhook_url, log=log, telegram=telegram_from_env(), event_log=event_log)
        save_json(state_path, state)
        return state
    finally:
        try:
            lock.unlink()
        except OSError:
            pass


WEB_REQUEST_RE = re.compile(r"^\s*(watch|unwatch)\s*[:：]\s*(\S+)\s*$", re.I)


INTEL_REQUEST_RE = re.compile(r"^\s*intel\s*[:：]\s*(add|remove|feed|unfeed)\s+(.+?)\s*$", re.I)


def intel_request(config, action, arg):
    """'intel: add kith, supreme' / 'remove kith' / 'feed https://...' / 'unfeed https://...'.
    Returns (action, arg, message)."""
    intel = clean_intel(config.get("intel"))
    if action in ("add", "remove"):
        words = _word_list(arg, ())
        if not words:
            raise ValueError("請給關鍵字，例：intel: add kith, supreme")
        if action == "add":
            intel["keywords"] = intel["keywords"] + [w for w in words if w not in intel["keywords"]]
        else:
            intel["keywords"] = [w for w in intel["keywords"] if w not in words]
        msg = f"情報關鍵字：{'、'.join(intel['keywords']) or '（沒有，全部都通知）'}"
    else:
        url = arg.split()[0]
        if not re.match(r"^https?://", url, re.I):
            url = "https://" + url
        host = normalize_domain(url)
        if action == "feed":
            if is_ticket_site(host):
                raise ValueError(f"{host} 是售票網站，不支援。")
            if url not in {f["url"] for f in intel["feeds"]}:
                intel["feeds"].append({"name": host, "url": url})
            msg = f"已加入情報來源：{url}（第一次只記錄，之後有新文章才通知）"
        else:
            intel["feeds"] = [f for f in intel["feeds"] if f["url"] != url]
            msg = f"已移除情報來源：{url}"
    config["intel"] = intel
    return action, arg, msg


def web_watch_request(config, title):
    """Apply a request the web page sends as a GitHub issue title:
    'watch: shop.example.com' adds the shop as a catalog-only store
    (the monitor reads it server-side, so the page can show shops that
    block browser reads); 'unwatch: shop.example.com' removes a store the
    web page added. Returns (action, domain, message); raises ValueError."""
    im = INTEL_REQUEST_RE.match(title or "")
    if im:
        return intel_request(config, im.group(1).lower(), im.group(2))
    m = WEB_REQUEST_RE.match(title or "")
    if not m:
        raise ValueError("看不懂的請求，標題要是 watch: 網域、unwatch: 網域 或 intel: add 關鍵字")
    action, dom = m.group(1).lower(), normalize_domain(m.group(2))
    if action == "watch":
        st, created = add_store(config, dom)
        if not created:
            return action, st["domain"], f"{st['domain']} 已經在 GitHub 監測清單裡了。"
        st["alert_new"] = False
        st["price_alerts"] = "off"
        return action, st["domain"], f"已交給 GitHub 監測：{st['domain']}（只讀商品清單給網頁，不另外發上新通知）。"
    st = get_store(config, dom)
    if not st:
        return action, dom, f"{dom} 不在監測清單裡。"
    if st.get("alert_new", True) is not False:
        raise ValueError(f"{st['domain']} 是你自己設定的監測商店，請用桌面程式或 config.json 移除。")
    remove_store(config, st["id"])
    return action, st["domain"], f"已停止 GitHub 監測：{st['domain']}。"


def web_watch_report(config, state, domain):
    """One-line result of the first check of a store the web page added."""
    st = get_store(config, domain)
    if not st:
        return f"{domain} 不在監測清單裡。"
    bucket = (state.get("_stores") or {}).get(st["id"]) or {}
    n = len(bucket.get("_catalog") or [])
    if n:
        soon = sum(1 for p in bucket["_catalog"] if p.get("soon"))
        return f"GitHub 讀得到 {st['domain']}：{n} 件商品" + (f"，其中 {soon} 件即將發售" if soon else "") + "。網頁重新整理就會看到。"
    err = ((bucket.get("_health") or {}).get("last_error") or "").strip()
    if "404" in err or not err:
        return f"{st['domain']} 沒有公開的 Shopify 商品清單（多半不是 Shopify 商店），GitHub 和網頁版都讀不到。"
    return f"GitHub 的伺服器也被 {st['domain']} 擋住了（{err[:120]}），這家店只能用桌面程式監測。"


def web_watch_finish(config, state, domain):
    """After the first check of a shop the web page asked for: report, and if
    GitHub could not read it, take it back out of the config (it would only
    fail every round) and remember why in state["_web_blocked"], so the page
    says so instead of offering the button again. Returns the message."""
    msg = web_watch_report(config, state, domain)
    st = get_store(config, domain)
    blocked = state.get("_web_blocked") if isinstance(state.get("_web_blocked"), dict) else {}
    if not st:
        return msg
    bucket = (state.get("_stores") or {}).get(st["id"]) or {}
    if bucket.get("_catalog"):
        blocked.pop(st["domain"], None)
    elif st.get("alert_new", True) is False:
        err = ((bucket.get("_health") or {}).get("last_error") or "").strip()
        blocked[st["domain"]] = {"error": err[:200] or "no products", "not_shopify": "404" in err or not err,
                                 "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        remove_store(config, st["id"])
        (state.get("_stores") or {}).pop(st["id"], None)
        msg += "（已自動從監測清單移除）"
    state["_web_blocked"] = blocked
    return msg


# ----- 桌面程式同步到網頁版 -----
# Shops that block GitHub's servers usually still answer a home connection.
# The desktop app can upload what it read (catalog snapshots) to relay.json in
# the repo; the web page merges it with what the GitHub monitor reads.
RELAY_REPO = "playhere888-cat/skylrk-restock-monitor"
RELAY_PATH = "relay.json"


def relay_payload(config, state, skip_domains=("skylrk.com",), drops=None):
    """{"v": 1, "stores": {domain: {"currency", "checked", "catalog"}}} for the
    stores the desktop app has a catalog for (GitHub already reads skylrk)."""
    out = {}
    buckets = (state or {}).get("_stores") or {}
    for st in config.get("stores", []):
        if st["domain"] in skip_domains:
            continue
        b = buckets.get(st["id"]) or {}
        if not b.get("_catalog"):
            continue
        checked = b.get("_last_check")
        out[st["domain"]] = {"currency": st.get("currency", ""), "catalog": b["_catalog"],
                             "checked": datetime.fromtimestamp(checked, timezone.utc).isoformat(timespec="seconds")
                             if isinstance(checked, (int, float)) else ""}
    payload = {"v": 1, "stores": out}
    book = (state or {}).get("_pages") or {}
    pages = [{"url": pg["url"], "name": pg["name"], **{k: book.get(pg["url"], {}).get(k)
             for k in ("status", "reason", "checked", "changed", "error") if book.get(pg["url"], {}).get(k)}}
             for pg in config.get("pages") or []]
    if pages:
        payload["pages"] = pages
    events = drop_events(drops, datetime.now())
    if events:
        payload["drops"] = events
    return payload


def _relay_digest(payload):
    """Hash of what matters (not the check times), to skip uploads that change nothing."""
    core_part = {d: s["catalog"] for d, s in payload.get("stores", {}).items()}
    core_part["\0pages"] = [{k: v for k, v in pg.items() if k != "checked"} for pg in payload.get("pages", [])]
    core_part["\0drops"] = payload.get("drops", [])
    return hashlib.sha256(json.dumps(core_part, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def _github_api(method, url, token, body=None, opener=None):
    req = urllib.request.Request(url, method=method, data=json.dumps(body).encode("utf-8") if body is not None else None,
                                 headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                                          "User-Agent": USER_AGENT, "X-GitHub-Api-Version": "2022-11-28",
                                          **({"Content-Type": "application/json"} if body is not None else {})})
    with (opener or urllib.request.urlopen)(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8") or "{}")


def relay_sync(config, state, token, repo=RELAY_REPO, last_digest=None, opener=None, drops=None):
    """Upload relay.json when its content changed. Returns (digest, message).
    Raises ValueError with a readable message on a bad token / repo."""
    token = (token or "").strip()
    if not re.fullmatch(r"(github_pat_|ghp_)[A-Za-z0-9_]{20,}", token):
        raise ValueError("GitHub 存取權杖格式不對（應該是 github_pat_… 或 ghp_… 開頭）。")
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo or ""):
        raise ValueError(f"專案名稱不對：{repo!r}（例：{RELAY_REPO}）")
    payload = relay_payload(config, state, drops=drops)
    digest = _relay_digest(payload)
    if digest == last_digest:
        return digest, "沒有變化，略過同步。"
    payload["updated"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    url = f"https://api.github.com/repos/{repo}/contents/{RELAY_PATH}"
    sha = None
    try:
        sha = _github_api("GET", url + "?ref=main", token, opener=opener).get("sha")
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise ValueError("GitHub 拒絕這個權杖：請確認它對這個專案有「Contents：讀寫」權限，而且沒有過期。") from None
        if e.code != 404:
            raise
    body = {"message": f"Desktop sync: {len(payload['stores'])} store(s)", "branch": "main",
            "content": base64.b64encode(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).decode("ascii")}
    if sha:
        body["sha"] = sha
    try:
        _github_api("PUT", url, token, body, opener=opener)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403, 404):
            raise ValueError("GitHub 拒絕寫入：權杖要對這個專案有「Contents：讀寫」權限。") from None
        raise
    n = len(payload["stores"])
    extra = "".join(f"、{len(payload[k])} {u}" for k, u in (("pages", "個網頁"), ("drops", "筆發售日曆")) if payload.get(k))
    return digest, (f"已同步 {n} 家商店{extra}到網頁版。" if n or extra else "已同步（目前沒有其他商店的商品清單）。")
