"""Desktop GUI for Restock Radar (tkinter, stdlib only).

Monitors any number of Shopify stores:
  - header: name, monitoring status, last-check time, settings, start/stop
  - feed: restock / 上新 / price cards (click to open checkout or product page)
  - footer: check interval, auto-open-checkout toggle, dry run, history, test notification
  - settings: a store & product manager (paste a product URL from any Shopify
    shop; per-product size priority; presets one click away), 搶購 options
    (browser/profile for checkout, shipping pre-fill, drop countdown mode) and
    notification channels (Discord / Telegram)

The app never pays: it opens a checkout page with the cart (and, if set, the
shipping form) filled in, and the shopper reviews and pays themselves.

Run:  python3 -m skylrk_monitor gui     (or double-click the packaged app)
"""

import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from datetime import datetime, timedelta
from pathlib import Path

from . import core, presets

SETTINGS_PATH = core.DATA_DIR / "settings.json"  # per-user data dir; survives app restarts

# Neutral palette (no third-party brand look).
BG = "#F3F4F6"
HEADER = "#111827"
CARD = "#FFFFFF"
INK = "#111827"
MUTED = "#6B7280"
LINE = "#E5E7EB"
GREEN = "#10B981"
AMBER = "#F59E0B"
ORANGE = "#F97316"
RED = "#EF4444"
BLUE = "#3B82F6"
PURPLE = "#8B5CF6"
KIND_COLORS = {"restock": GREEN, "new": AMBER, "price": ORANGE, "warn": RED, "info": BLUE, "checkout": PURPLE}
KIND_TAGS = {"restock": "補貨", "new": "上新", "price": "價格", "warn": "注意", "info": "資訊", "checkout": "結帳"}
SANS = "Segoe UI" if sys.platform == "win32" else ("PingFang TC" if sys.platform == "darwin" else "Noto Sans CJK TC")

PROFILE_FIELDS = (  # (settings key, label) for the shipping pre-fill form
    ("email", "Email"), ("phone", "電話"),
    ("first_name", "名（First name）"), ("last_name", "姓（Last name）"),
    ("address1", "地址"), ("address2", "地址 2（公寓、樓層）"),
    ("city", "城市"), ("province", "州／省"),
    ("zip", "郵遞區號"), ("country", "國家（例：United States）"),
)
ZH_PROFILE_FIELDS = (  # Taiwan shops validate these in Chinese (姓名 2～5 字、地址要有鄉鎮市區)
    ("last_name", "姓（例：張）"), ("first_name", "名（例：承豪）"),
    ("city", "縣市（例：台中市）"), ("zip", "郵遞區號"),
    ("address1", "地址（要有區，例：北屯區…7樓）"), ("phone", "手機（例：0912345678）"),
)
BROWSERS = (("default", "系統預設瀏覽器"), ("chrome", "Google Chrome"), ("edge", "Microsoft Edge")) + (
    (("safari", "Safari"),) if sys.platform == "darwin" else ())
WEEKDAY_CHOICES = (("每天", -1),) + tuple((d, i) for i, d in enumerate(core.WEEKDAYS_ZH))


def _browser_command(kind, profile=""):
    """argv prefix that opens a URL in the user's own Chrome / Edge (with a
    chosen profile, so saved addresses and wallets autofill), or None."""
    exe = None
    if kind == "safari":
        # Safari has no command-line profile switch: it opens in the profile in
        # use; its own AutoFill (contact card) and Apple Pay fill the checkout.
        return ["open", "-a", "Safari"] if sys.platform == "darwin" else None
    if sys.platform == "darwin":
        app = {"chrome": "Google Chrome", "edge": "Microsoft Edge"}.get(kind)
        if not app or not Path(f"/Applications/{app}.app").exists():
            return None
        cmd = ["open", "-na", app, "--args"]
    else:
        if os.name == "nt":
            rel = {"chrome": r"Google\Chrome\Application\chrome.exe",
                   "edge": r"Microsoft\Edge\Application\msedge.exe"}.get(kind)
            roots = [os.environ.get(k) for k in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")]
            exe = next((str(Path(r) / rel) for r in roots if r and rel and (Path(r) / rel).exists()), None)
        else:
            names = {"chrome": ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"),
                     "edge": ("microsoft-edge", "microsoft-edge-stable")}.get(kind, ())
            exe = next((shutil.which(n) for n in names if shutil.which(n)), None)
        if not exe:
            return None
        cmd = [exe]
    if profile:
        cmd.append(f"--profile-directory={profile}")
    return cmd


def load_settings():
    core.migrate_legacy_file("settings.json")
    data = core.load_json(SETTINGS_PATH, {})
    return data if isinstance(data, dict) else {}


def save_settings(data):
    core.save_json(SETTINGS_PATH, data)


def _rounded_rect(canvas, x1, y1, x2, y2, r, **kw):
    pts = [x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r, x2, y2 - r, x2, y2,
           x2 - r, y2, x1 + r, y2, x1, y2, x1, y2 - r, x1, y1 + r, x1, y1]
    return canvas.create_polygon(pts, smooth=True, **kw)


class RoundedButton:
    def __init__(self, parent, text, command, bg, fg, font, outline=None, padx=16, pady=7):
        import tkinter as tk

        self.command = command
        self.bg = bg
        self.fg = fg
        self.font = font
        self.outline = outline or bg
        self.text = text
        self.padx, self.pady = padx, pady
        self.canvas = tk.Canvas(parent, bg=parent.cget("bg"), highlightthickness=0, cursor="hand2")
        self._draw()
        self.canvas.bind("<Button-1>", lambda e: self.command() if self.command else None)

    def _draw(self):
        import tkinter.font as tkfont

        f = tkfont.Font(font=self.font)
        w = f.measure(self.text) + self.padx * 2
        h = f.metrics("linespace") + self.pady * 2
        self.canvas.configure(width=w, height=h)
        self.canvas.delete("all")
        _rounded_rect(self.canvas, 1, 1, w - 1, h - 1, h // 2, fill=self.bg, outline=self.outline)
        self.canvas.create_text(w // 2, h // 2, text=self.text, fill=self.fg, font=self.font)

    def pack(self, **kw):
        self.canvas.pack(**kw)

    def grid(self, **kw):
        self.canvas.grid(**kw)

    def config(self, **kw):
        if "text" in kw:
            self.text = kw["text"]
        if "bg" in kw:
            self.bg = kw["bg"]
            self.outline = kw["bg"]
        if "fg" in kw:
            self.fg = kw["fg"]
        self._draw()


def _btn(parent, text, cmd, primary=False):
    if primary:
        return RoundedButton(parent, text, cmd, bg=GREEN, fg="white", font=(SANS, 10, "bold"))
    return RoundedButton(parent, text, cmd, bg="white", fg=INK, font=(SANS, 10), outline=LINE)


class MonitorApp:
    def __init__(self, root, config_path=core.DEFAULT_CONFIG, state_path=core.DEFAULT_STATE):
        import tkinter as tk
        from tkinter import ttk

        self.tk = tk
        self.root = root
        self.config_path = Path(config_path)
        self.state_path = Path(state_path)
        self.settings = load_settings()
        self.events = queue.Queue()
        self.stop_flag = threading.Event()
        self._wake = threading.Event()
        self.thread = None
        self._cards = []
        self._limited_shown = False
        self._auto_open = bool(self.settings.get("auto_open_checkout", True))  # thread-safe mirror
        self._drop_active = False
        self._event_status = {}   # 發售日曆 entries with a product link: live stock state

        root.title(core.APP_NAME)
        root.geometry("600x760")
        root.minsize(520, 560)
        root.configure(bg=BG)
        style = ttk.Style(root)
        try:
            style.configure("TNotebook", background=BG, borderwidth=0)
            style.configure("TNotebook.Tab", padding=(14, 6), font=(SANS, 10))
        except tk.TclError:
            pass

        # ----- header -----
        header = tk.Frame(root, bg=HEADER)
        header.pack(fill="x")
        brand = tk.Frame(header, bg=HEADER)
        brand.pack(side="left", padx=16, pady=12)
        tk.Label(brand, text="◉ " + core.APP_NAME, bg=HEADER, fg="white",
                 font=(SANS, 18, "bold")).pack(anchor="w")
        self.stores_label = tk.Label(brand, text="Shopify 補貨・上新・降價監測", bg=HEADER, fg="#9CA3AF",
                                     font=(SANS, 9))
        self.stores_label.pack(anchor="w")
        self.btn_settings = RoundedButton(header, "設定", self.open_settings, bg=HEADER, fg="white",
                                          font=(SANS, 10), outline="#4B5563")
        self.btn_settings.pack(side="right", padx=(4, 16), pady=16)
        self.btn_toggle = RoundedButton(header, "開始監測", self.toggle, bg=GREEN, fg="white",
                                        font=(SANS, 11, "bold"))
        self.btn_toggle.pack(side="right", padx=4, pady=16)

        status = tk.Frame(root, bg=BG)
        status.pack(fill="x")
        self.status_label = tk.Label(status, text="● 已停止", bg=BG, fg=RED, font=(SANS, 10))
        self.status_label.pack(side="left", padx=16, pady=6)
        self.last_label = tk.Label(status, text="上次檢查 --:--:--", bg=BG, fg=MUTED, font=(SANS, 10))
        self.last_label.pack(side="left", padx=6, pady=6)
        self.drop_label = tk.Label(status, text="", bg=BG, fg=PURPLE, font=(SANS, 10, "bold"), cursor="hand2")
        self.drop_label.pack(side="right", padx=16, pady=6)
        self.drop_label.bind("<Button-1>", lambda e: self.open_settings(tab=1))
        tk.Frame(root, bg=LINE, height=1).pack(fill="x")

        # ----- feed -----
        feed_wrap = tk.Frame(root, bg=BG)
        feed_wrap.pack(fill="both", expand=True)
        self.canvas = tk.Canvas(feed_wrap, bg=BG, highlightthickness=0)
        scroll = ttk.Scrollbar(feed_wrap, orient="vertical", command=self.canvas.yview)
        self.feed = tk.Frame(self.canvas, bg=BG)
        self.feed.bind("<Configure>", lambda e: self.canvas.configure(scrollregion=self.canvas.bbox(self._feed_win)))
        self._feed_win = self.canvas.create_window((0, 0), window=self.feed, anchor="nw", width=500)
        self.canvas.configure(yscrollcommand=scroll.set)
        self.canvas.bind("<Configure>", self._on_feed_resize)
        self.canvas.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        self._wrap = 480
        self._scroll_targets = [self.canvas]
        # Smooth wheel / trackpad scrolling over the feed (Windows, macOS, Linux).
        root.bind_all("<MouseWheel>", self._on_wheel, add="+")
        root.bind_all("<Button-4>", lambda e: self._scroll_feed(e, -3), add="+")
        root.bind_all("<Button-5>", lambda e: self._scroll_feed(e, 3), add="+")

        # ----- footer -----
        tk.Frame(root, bg=LINE, height=1).pack(fill="x")
        footer = tk.Frame(root, bg=BG)
        footer.pack(fill="x")
        tk.Label(footer, text="檢查間隔", bg=BG, fg=INK).pack(side="left", padx=(16, 4), pady=10)
        try:
            self._interval = max(30, int(self.settings.get("interval", 30)))
        except (TypeError, ValueError):
            self._interval = 30
        self.interval_var = tk.StringVar(value=str(self._interval))

        def _on_interval(*_a):
            try:
                self._interval = max(30, int(self.interval_var.get()))
            except (ValueError, tk.TclError):
                pass  # keep last valid value while the field is being edited

        self.interval_var.trace_add("write", _on_interval)
        tk.Spinbox(footer, from_=30, to=3600, increment=5, width=6,
                   textvariable=self.interval_var).pack(side="left", pady=10)
        tk.Label(footer, text="秒", bg=BG, fg=INK).pack(side="left", padx=4, pady=10)
        self.auto_open_var = tk.BooleanVar(value=self._auto_open)
        tk.Checkbutton(footer, text="自動開結帳", bg=BG, fg=INK, activebackground=BG, highlightthickness=0, bd=0,
                       variable=self.auto_open_var,
                       command=self._save_auto_open).pack(side="left", padx=8, pady=10)
        _btn(footer, "測試通知", self.test_notify).pack(side="right", padx=(4, 16), pady=10)
        _btn(footer, "紀錄", self.open_history).pack(side="right", padx=4, pady=10)
        _btn(footer, "演練結帳", self.dry_run).pack(side="right", padx=4, pady=10)

        self._refresh_store_count()
        config = core.load_config(self.config_path)
        if config["stores"]:
            names = "、".join(st["domain"] for st in config["stores"][:3])
            more = f" 等 {len(config['stores'])} 家" if len(config["stores"]) > 3 else ""
            self.add_card(f"{core.APP_NAME} 已就緒",
                          f"監測商店：{names}{more}。\n按「開始監測」後，補貨、上新或降價會在此顯示並通知 Discord / Telegram。")
        else:
            self.add_card("歡迎使用 " + core.APP_NAME,
                          "第一步：按右上「設定」→「商店與商品」，貼上任何 Shopify 商店的商品網址，"
                          "或貼商店網址監測整間店的上新。\n第二步：在「通知」分頁設定 Discord 或 Telegram。",
                          kind="info")
        self.root.after(200, self._drain_events)
        self.root.after(300, self._tick_drop)
        self._update_shown = None
        self.root.after(1500, self._check_update_async)

    # ---------- helpers ----------
    def _refresh_store_count(self):
        cfg = core.load_config(self.config_path)
        n_targets = sum(len(st["targets"]) for st in cfg["stores"])
        self.stores_label.config(text=f"Shopify 補貨・上新・降價監測　｜　{len(cfg['stores'])} 家商店・{n_targets} 件商品")

    def _on_feed_resize(self, e):
        width = max(e.width - 4, 420)
        self.canvas.itemconfigure(self._feed_win, width=width)
        self._wrap = width - 80
        for card in self._cards:
            for w in getattr(card, "_wrapped", []):
                w.configure(wraplength=self._wrap)

    def _scroll_feed(self, e, units):
        """Scroll whichever registered scroll area the pointer is over."""
        w = e.widget
        while w is not None and not isinstance(w, str):
            if w in self._scroll_targets:
                try:
                    w.yview_scroll(units, "units")
                except self.tk.TclError:
                    pass
                return
            w = getattr(w, "master", None)

    def _on_wheel(self, e):
        if sys.platform == "darwin":
            step = -e.delta
        else:
            step = -int(e.delta / 120) * 3
        self._scroll_feed(e, step or (-1 if e.delta > 0 else 1))

    def profile(self):
        """Shipping pre-fill for checkout links (only what the user filled in),
        with the Chinese set for Taiwan shops and the Shop Pay (email only) mode."""
        prof = self.settings.get("profile")
        prof = dict(prof) if isinstance(prof, dict) else {}
        zh = self.settings.get("profile_zh")
        if isinstance(zh, dict) and zh:
            prof["zh"] = zh
        if self.settings.get("zh_sites"):
            prof["zh_sites"] = list(self.settings["zh_sites"])
        if self.settings.get("prefill_mode") == "email":
            prof["mode"] = "email"
        return prof

    def checkout_link(self, store, vid, qty):
        try:
            st = core.get_store(core.load_config(self.config_path), store) or {}
        except Exception:  # noqa: BLE001 - a link without the store currency is still fine
            st = {}
        return core.checkout_url(store, [(vid, qty)], self.profile(), currency=st.get("currency", ""))

    def open_url(self, url):
        """Open in the chosen browser/profile; fall back to the system default.
        Safe to call from the worker thread."""
        cmd = _browser_command(self.settings.get("browser", "default"),
                               (self.settings.get("chrome_profile") or "").strip())
        if cmd:
            try:
                subprocess.Popen(cmd + [url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return
            except OSError:
                pass
        webbrowser.open(url)

    # ---------- drop countdown ----------
    def _tick_drop(self):
        events = self.settings.get("drop_events")
        active, when = core.drop_window(datetime.now(), self.settings.get("drop"), events, self._event_status)
        sch = core.drop_schedule(self.settings.get("drop"))
        ev = core.next_drop_event(datetime.now(), events, self.settings.get("drop"))
        name = f"{ev['name']}・" if ev and when and ev["when"] == when else ""
        if active:
            self.drop_label.config(text=f"⚡ {name}發售模式中・每 {sch['fast']} 秒檢查", fg=PURPLE)
        elif when:
            left = core.fmt_countdown((when - datetime.now()).total_seconds() - sch["before"] * 60)
            day = core.WEEKDAYS_ZH[when.weekday()]
            self.drop_label.config(text=f"⏱ {name}{when:%m/%d} {day} {when:%H:%M} 發售・{left}後加速", fg=MUTED)
        else:
            self.drop_label.config(text="")
        if active != self._drop_active:
            self._drop_active = active
            if self.thread and self.thread.is_alive():
                if active:
                    self.add_card("發售模式開始", f"每 {sch['fast']} 秒檢查一次，補貨會立刻開結帳頁。", kind="checkout")
                else:
                    self.add_card("發售模式結束", f"恢復每 {self._interval} 秒檢查。")
            self.stop_flag_wake()
        self._tick_reminders()
        self.root.after(1000, self._tick_drop)

    def _tick_reminders(self):
        """Calendar reminders (drop time, raffle deadline): a card here, and a push
        to the phone through Telegram / Discord when those are set up."""
        now = time.time()
        if now - getattr(self, "_reminder_at", 0) < 15:
            return
        self._reminder_at = now
        sent = self.__dict__.setdefault("_reminders_sent", set())
        due = core.calendar_reminders(datetime.now(), self.settings.get("drop_events"), sent)
        if not due:
            return
        hook, tg = self.webhook(), self.telegram()
        for _key, title, body, url in due:
            self.add_card(title, body, url, kind="checkout", action=("打開網址", url) if url else None)

        def work():
            for _key, title, body, url in due:
                try:
                    core.push_reminder(hook, tg, title, body, url)
                except Exception:  # noqa: BLE001
                    pass
        if hook or tg:
            threading.Thread(target=work, daemon=True).start()

    def stop_flag_wake(self):
        """Cut the current wait short so a new interval applies right away."""
        wake = getattr(self, "_wake", None)
        if wake is not None:
            wake.set()

    # ---------- update reminder ----------
    def _check_update_async(self):
        def _work():
            try:
                info = core.check_for_update()
            except Exception:  # noqa: BLE001 - never disturb monitoring
                info = None
            if info:
                self.events.put(("update", info))

        threading.Thread(target=_work, daemon=True).start()
        self.root.after(6 * 3600 * 1000, self._check_update_async)

    def _show_update(self, info):
        if self._update_shown == info.get("version"):
            return
        self._update_shown = info.get("version")
        body = f"新版 v{info['version']} 已發布（目前 v{core.APP_VERSION}）。"
        if info.get("notes"):
            body += f"\n{info['notes']}"
        body += "\n點此前往下載頁，重新下載覆蓋即可更新（設定會保留）。"
        self.add_card("有新版程式可下載", body, info.get("url") or core.SHARE_URL)

    # ---------- cards ----------
    def add_card(self, title, body, url="", kind="info", action=None):
        """Feed card: colour bar + tag, title, time, body. `url` makes the body
        clickable; `action` = (button text, url) adds a pill button."""
        tk = self.tk
        accent = KIND_COLORS.get(kind, BLUE)
        card = tk.Frame(self.feed, bg=CARD, highlightbackground=LINE, highlightthickness=1)
        card.pack(fill="x", padx=14, pady=5)
        tk.Frame(card, bg=accent, width=4).pack(side="left", fill="y")
        inner = tk.Frame(card, bg=CARD)
        inner.pack(side="left", fill="both", expand=True)
        top = tk.Frame(inner, bg=CARD)
        top.pack(fill="x", padx=12, pady=(9, 0))
        tk.Label(top, text=f" {KIND_TAGS.get(kind, '資訊')} ", bg=accent, fg="white",
                 font=(SANS, 8, "bold")).pack(side="left", padx=(0, 8))
        tk.Label(top, text=title, bg=CARD, fg=INK, font=(SANS, 11, "bold"), anchor="w").pack(side="left")
        tk.Label(top, text=datetime.now().strftime("%H:%M:%S"), bg=CARD, fg=MUTED,
                 font=(SANS, 9)).pack(side="right")
        lbl = tk.Label(inner, text=body, bg=CARD, anchor="w", justify="left", wraplength=self._wrap,
                       fg=BLUE if url else "#374151", cursor="hand2" if url else "", font=(SANS, 10))
        lbl.pack(fill="x", padx=12, pady=(4, 10 if not action else 4))
        card._wrapped = [lbl]
        if url:
            lbl.bind("<Button-1>", lambda e, u=url: self.open_url(u))
        if action:
            text, act_url = action
            row = tk.Frame(inner, bg=CARD)
            row.pack(fill="x", padx=12, pady=(0, 10))
            RoundedButton(row, text, lambda u=act_url: self.open_url(u), bg=accent, fg="white",
                          font=(SANS, 9, "bold"), padx=12, pady=4).pack(side="left")
        self.canvas.update_idletasks()
        self.canvas.yview_moveto(1.0)
        self._cards.append(card)
        while len(self._cards) > 100:  # cap the feed for long sessions
            self._cards.pop(0).destroy()

    # ---------- monitoring ----------
    def webhook(self):
        return (self.settings.get("webhook_url") or os.environ.get("DISCORD_WEBHOOK_URL", "")).strip()

    def telegram(self):
        token = (self.settings.get("telegram_token") or "").strip()
        chat = (self.settings.get("telegram_chat_id") or "").strip()
        if token and chat:
            return (token, chat)
        return core.telegram_from_env()

    def toggle(self):
        if getattr(self, "_stopping", False):
            return  # wait for the worker thread to actually finish
        if self.thread and self.thread.is_alive():
            self._stopping = True
            self.stop_flag.set()
            self._wake.set()
            self.btn_toggle.config(text="停止中…", bg=AMBER)
            self.status_label.config(text="● 停止中", fg=AMBER)
        else:
            if not core.load_config(self.config_path)["stores"]:
                self.add_card("還沒有監測商店", "請先到「設定」→「商店與商品」新增商店或商品。", kind="warn")
                return
            self.stop_flag.clear()
            self._fail_streak = 0
            self.thread = threading.Thread(target=self._loop, daemon=True)
            self.thread.start()
            self.btn_toggle.config(text="停止", bg=RED)
            self.status_label.config(text="● 監測中", fg=GREEN)

    def _on_worker_log(self, lines):
        """Log sink for check_all. A CHECKOUT_EVENT opens the browser right here
        in the worker thread, so the page opens the moment the restock is seen
        instead of after every other store in the round has been checked."""
        def log(line):
            lines.append(line)
            s = str(line).strip()
            if not s.startswith("CHECKOUT_EVENT "):
                return
            parts = s.split(" ", 6)
            if len(parts) != 7:
                return
            _tag, store, handle, vid, qty, ts, title = parts
            url = self.checkout_link(store, vid, qty)
            opened = False
            if self._auto_open:
                self.open_url(url)
                opened = True
            try:
                elapsed = max(0.0, time.time() - float(ts))
            except ValueError:
                elapsed = None
            core.append_event_log(core.DEFAULT_EVENT_LOG, {
                "time": datetime.now().astimezone().isoformat(), "kind": "checkout", "store": store,
                "handle": handle, "variant_id": vid, "title": title, "opened": opened,
                "elapsed": round(elapsed, 2) if elapsed is not None else None})
            self.events.put(("checkout", (store, handle, vid, qty, title, url, opened, elapsed)))
        return log

    def _loop(self):
        while not self.stop_flag.is_set():
            lines = []
            backoff = 1
            started = time.time()
            in_drop, _ = core.drop_window(datetime.now(), self.settings.get("drop"), self.settings.get("drop_events"), self._event_status)
            try:
                config = core.load_config(self.config_path)
                state = core.load_json(self.state_path, {})
                state = core.check_all(config, state, self.webhook(), log=self._on_worker_log(lines),
                                       telegram=self.telegram(), event_log=core.DEFAULT_EVENT_LOG,
                                       honor_intervals=not in_drop)
                core.save_json(self.state_path, state)
                self._check_event_statuses()
                self._maybe_relay(config, state)
                backoff = core.backoff_factor(state)
                self.events.put(("health", dict(state.get("_health") or {}, backoff=backoff)))
            except Exception as e:  # noqa: BLE001
                lines.append(f"錯誤：{e}")
            try:
                self.events.put(("checked", (datetime.now().strftime("%H:%M:%S"), time.time() - started)))
                round_failed = False
                for line in lines:
                    s = line.strip()
                    if s.startswith("RESTOCK_EVENT "):
                        parts = s.split(" ", 5)
                        if len(parts) == 6:
                            self.events.put(("restock", tuple(parts[1:])))
                    elif s.startswith("NEW_EVENT "):
                        parts = s.split(" ", 4)
                        if len(parts) == 5:
                            self.events.put(("new", (parts[1], parts[2], parts[3], "1", parts[4])))
                    elif s.startswith("PAGE_EVENT "):
                        parts = s.split(" ", 2)
                        if len(parts) == 3:
                            self.events.put(("page", (parts[1], parts[2])))
                    elif s.startswith("PRICE_EVENT "):
                        parts = s.split(" ", 6)
                        if len(parts) == 7:
                            self.events.put(("price", tuple(parts[1:])))
                    elif s.startswith("錯誤"):
                        round_failed = True
                self.events.put(("round", not round_failed))
                if self.settings.get("interval") != self._interval:
                    self.settings["interval"] = self._interval
                    save_settings(self.settings)
            except Exception as e:  # noqa: BLE001 - never let the worker die silently
                self.events.put(("error", f"監測執行緒錯誤：{e}"))
            # Drop window: poll fast around the release time. Only when *every*
            # store is rate limited does the whole loop slow down; a single
            # limited store cools down on its own inside check_all.
            active, _ = core.drop_window(datetime.now(), self.settings.get("drop"), self.settings.get("drop_events"), self._event_status)
            base = core.drop_schedule(self.settings.get("drop"))["fast"] if active else self._interval
            self._wake.clear()
            self._wake.wait(base * backoff)

    def _check_event_statuses(self):
        """Worker thread: update the 發售日曆 entries that link a Shopify product."""
        try:
            changes = core.check_event_statuses(self.settings.get("drop_events"), self._event_status, datetime.now())
        except Exception:  # noqa: BLE001
            return
        for e, old, new, rec in changes:
            self.events.put(("evstatus", (e, old, new, dict(rec))))
        now = datetime.now()
        for e in core.drop_events(self.settings.get("drop_events"), now):
            rec = self._event_status.get(core.event_key(e))
            if core.event_late(now, e, rec) and not rec.get("late_told"):
                rec["late_told"] = True
                self.events.put(("evstatus", (e, rec.get("state"), "late", dict(rec))))
        self.events.put(("call", lambda: getattr(self, "_cal_refresh", lambda: None)()))

    RELAY_EVERY = 600  # seconds between uploads to the web page (only when something changed)

    def _maybe_relay(self, config, state, force=False):
        """Upload what this computer read to the web page (同步到網頁版). Runs in
        the worker thread; reports only the first result and changes of outcome."""
        if not (self.settings.get("relay_on") and self.settings.get("relay_token")) and not force:
            return None
        now = time.time()
        if not force and now - getattr(self, "_relay_at", 0) < self.RELAY_EVERY:
            return None
        self._relay_at = now
        try:
            self._relay_digest, msg = core.relay_sync(
                config, state, self.settings.get("relay_token", ""),
                self.settings.get("relay_repo") or core.RELAY_REPO,
                last_digest=None if force else getattr(self, "_relay_digest", None),
                drops=self.settings.get("drop_events"))
            ok = True
        except Exception as e:  # noqa: BLE001 - never stop monitoring over a sync problem
            msg, ok = f"同步到網頁版失敗：{e}", False
        if force or ok != getattr(self, "_relay_ok", None):
            self._relay_ok = ok
            self.events.put(("call", lambda: self.add_card("同步到網頁版" if ok else "同步到網頁版失敗", msg,
                                                            kind="info" if ok else "warn")))
        return ok, msg

    def _drain_events(self):
        if self.thread is not None and not self.thread.is_alive():
            if getattr(self, "_stopping", False):
                self._stopping = False
                self.thread = None
                self.btn_toggle.config(text="開始監測", bg=GREEN)
                self.status_label.config(text="● 已停止", fg=RED)
            elif not self.stop_flag.is_set():
                self.thread = None
                self.btn_toggle.config(text="開始監測", bg=GREEN)
                self.status_label.config(text="● 監測中斷", fg=RED)
                self.add_card("監測中斷", "監測執行緒意外停止，請按「開始監測」重新啟動。", kind="warn")
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "checked":
                    at, took = payload
                    self.last_label.config(text=f"上次檢查 {at}・本輪 {took:.1f} 秒")
                elif kind == "round":
                    if not payload:
                        self.add_card("檢查錯誤", "這一輪檢查發生錯誤，監測仍在重試。", kind="warn")
                elif kind == "health":
                    self._show_health(payload)
                elif kind in ("restock", "new"):
                    store, handle, vid, qty, title = payload
                    has_vid = vid not in ("-", "None", "")
                    product_url = f"https://{store}/products/{handle}"
                    label = "補貨" if kind == "restock" else "上新"
                    self.add_card(f"{label}　{store}", title, product_url, kind=kind,
                                  action=("開結帳頁", self.checkout_link(store, vid, qty)) if has_vid else None)
                    # Restocks open through CHECKOUT_EVENT (size priority applied);
                    # a brand-new product opens with its first in-stock size.
                    if kind == "new" and has_vid and self._auto_open:
                        self.open_url(self.checkout_link(store, vid, qty))
                elif kind == "checkout":
                    store, handle, vid, qty, title, url, opened, elapsed = payload
                    took = f"偵測→開啟 {elapsed:.1f} 秒" if (opened and elapsed is not None) else ""
                    body = f"{title}" + (f" ×{qty}" if str(qty) != "1" else "")
                    body += ("\n已依尺寸優先順序開啟結帳頁" + (f"（{took}）" if took else "") +
                             "，請確認資料後自己按付款。" if opened else "\n自動開結帳已關閉，按下方按鈕開啟。")
                    self.add_card(f"搶購　{store}", body, kind="checkout", action=("開結帳頁", url))
                elif kind == "price":
                    store, handle, vid, old, new, title = payload
                    try:
                        drop = int(new) < int(old)
                        change = f"{core.fmt_price(int(old))} → {core.fmt_price(int(new))}"
                    except ValueError:
                        drop, change = True, ""
                    self.add_card(f"{'降價' if drop else '漲價'}　{store}",
                                  f"{title}\n{change}\n點此開啟商品頁",
                                  f"https://{store}/products/{handle}?variant={vid}", kind="price")
                elif kind == "evstatus":
                    e, old, new, rec = payload
                    url = e.get("url", "")
                    if new == "live":
                        title, body = "真的開賣了", f"{e['name']}\n有貨 {rec.get('in', 0)}/{rec.get('total', 0)} 款式，快去結帳。"
                        if self._auto_open and url:
                            self.open_url(url)
                    elif new == "late":
                        title = "時間到了但還沒開賣"
                        body = f"{e['name']}\n店家可能延後，接下來 {core.EVENT_LATE_MINUTES} 分鐘繼續加速檢查，開賣會通知你。"
                    elif new == "soldout":
                        title, body = "已售完", f"{e['name']}"
                    else:
                        title, body = "商品頁上架了（還沒開賣）", f"{e['name']}"
                    self.add_card(f"發售日曆・{title}", body, url, kind="restock" if new == "live" else "checkout",
                                  action=("打開商品頁", url) if url else None)
                    if new in ("live", "late"):
                        hook, tg = self.webhook(), self.telegram()
                        if hook or tg:
                            threading.Thread(target=lambda t=title, b=body.replace("\n", "　"), u=url:
                                             core.push_reminder(hook, tg, f"⏰ {t}", b, u), daemon=True).start()
                elif kind == "page":
                    url, name = payload
                    self.add_card(f"網頁有貨　{core.normalize_domain(url)}",
                                  f"{name}\n非 Shopify 網頁監測：頁面看起來可以買了，請到官網確認。",
                                  url, kind="restock", action=("打開網頁", url))
                    if self._auto_open:
                        self.open_url(url)
                elif kind == "call":
                    payload()  # UI work handed over from a worker thread
                elif kind == "dry":
                    title, body, url = payload
                    self.add_card(title, body, kind="checkout" if url else "warn",
                                  action=("再開一次", url) if url else None)
                elif kind == "update":
                    self._show_update(payload)
                elif kind == "error":
                    self.add_card("監測錯誤", payload, kind="warn")
                elif kind == "info":
                    self.add_card(core.APP_NAME, payload)
        except queue.Empty:
            pass
        self.root.after(200, self._drain_events)

    def _show_health(self, h):
        if not (self.thread and self.thread.is_alive()) or getattr(self, "_stopping", False):
            return
        domains = {st["id"]: st["domain"] for st in core.load_config(self.config_path)["stores"]}
        limited = [domains.get(x, x) for x in (h.get("limited_stores") or [])]
        if limited:
            mult = h.get("backoff", 1)
            text = f"● {len(limited)} 家商店被限流（429），已自動放慢"
            if mult > 1:
                text += f"（間隔 ×{mult}）"
            self.status_label.config(text=text, fg=AMBER)
            if not self._limited_shown:
                self._limited_shown = True
                self.add_card("被商店限流中", f"{', '.join(limited)} 回應 429（請求太頻繁）。該商店會暫停幾分鐘再檢查，"
                              "其他商店照常監測。若常發生，請把檢查間隔調大或減少該店的商品。", kind="warn")
        else:
            if self._limited_shown:
                self._limited_shown = False
                self.add_card("限流解除", "所有商店都恢復正常回應。")
            failing = h.get("failing_stores") or []
            if failing:
                self.status_label.config(text=f"● {len(failing)} 家商店連線失敗，持續重試中", fg=AMBER)
            else:
                self.status_label.config(text="● 監測中", fg=GREEN)

    # ---------- history ----------
    def open_history(self):
        tk = self.tk
        existing = getattr(self, "_history_win", None)
        if existing is not None and existing.winfo_exists():
            existing.destroy()
        win = tk.Toplevel(self.root)
        self._history_win = win
        win.title("紀錄")
        win.geometry("560x480")
        win.configure(bg=BG)
        tk.Label(win, text="最近 200 筆補貨 / 上新 / 價格 / 結帳（存在本機 events.log，雙擊開商品頁）",
                 bg=BG, fg=INK).pack(anchor="w", padx=14, pady=(12, 4))
        box = tk.Listbox(win, bg="white", highlightthickness=1, highlightbackground=LINE, font=(SANS, 10))
        box.pack(fill="both", expand=True, padx=14, pady=(0, 14))
        urls = []
        names = {"restock": "補貨", "new": "上新", "price": "價格", "checkout": "結帳"}
        for ev in core.read_event_log(core.DEFAULT_EVENT_LOG, limit=200):
            try:
                t = datetime.fromisoformat(ev.get("time", "")).astimezone().strftime("%m/%d %H:%M")
            except ValueError:
                t = "--"
            kind = ev.get("kind")
            title = ev.get("title") or ev.get("handle") or ""
            extra = ""
            if kind == "checkout" and ev.get("elapsed") is not None:
                extra = f"  偵測→開啟 {ev['elapsed']} 秒" if ev.get("opened") else "  （未自動開啟）"
            elif kind == "price" and ev.get("old_price") is not None:
                extra = f"  {core.fmt_price(ev.get('old_price'))} → {core.fmt_price(ev.get('price'))}"
            elif ev.get("label"):
                extra = f" / {ev['label']}"
            store = ev.get("store") or ""
            box.insert("end", f"{t}  [{names.get(kind, kind)}]  {store}  {title}{extra}")
            urls.append(f"https://{store}/products/{ev.get('handle')}")
        if not urls:
            box.insert("end", "還沒有紀錄。開始監測後，補貨、上新與價格變動會記在這裡。")

        def _open(_e):
            sel = box.curselection()
            if sel and sel[0] < len(urls):
                webbrowser.open(urls[sel[0]])

        box.bind("<Double-Button-1>", _open)

    # ---------- actions ----------
    def _save_auto_open(self):
        self._auto_open = bool(self.auto_open_var.get())
        self.settings["auto_open_checkout"] = self._auto_open
        save_settings(self.settings)

    def dry_run(self):
        """演練：find an in-stock size among the monitored products (size
        priority applied), open its checkout with the pre-fill, and time it.
        Nothing is bought: the shopper just closes the page."""
        if getattr(self, "_dry_running", False):
            return
        cfg = core.load_config(self.config_path)
        pairs = core.all_targets(cfg)
        if not pairs:
            self.add_card("演練結帳", "還沒有監測商品，請先到「設定」→「商店與商品」新增。", kind="warn")
            return
        self._dry_running = True
        self.add_card("演練結帳", "正在找一個有貨的監測商品…")

        def work():
            started = time.time()
            try:
                for st, t in pairs[:15]:
                    try:
                        product = core.fetch_product_json(st["domain"], t["handle"], retries=1,
                                                          currency=st.get("currency", ""))
                    except Exception:  # noqa: BLE001 - try the next product
                        continue
                    prio = t.get("size_priority") or st.get("size_priority") or []
                    pick = core.pick_checkout_variant(core.target_variants(t, product), prio)
                    if pick is None:
                        continue
                    qty = core.sanitize_quantity(t.get("quantity"))
                    url = self.checkout_link(st["domain"], pick.get("id"), qty)
                    self.open_url(url)
                    took = time.time() - started
                    filled = ("，收件資料已預填" if core.profile_for_store(st["domain"], self.profile(), st.get("currency", ""))
                              else "（可在「設定 → 搶購」填收件資料預填）")
                    self.events.put(("dry", (f"{product.get('title')} / {core.variant_label(t, pick)}",
                                             f"已開啟結帳頁{filled}。從查庫存到開啟共 {took:.1f} 秒。\n"
                                             "這只是演練：確認畫面後直接關掉結帳頁即可，不會付款。", url)))
                    return
                self.events.put(("dry", ("演練結帳", "前 15 件監測商品目前都沒有符合尺寸優先順序的庫存，"
                                        "請等有貨時再試，或調整尺寸優先順序。", "")))
            finally:
                self._dry_running = False

        threading.Thread(target=work, daemon=True).start()

    def test_notify(self):
        hook = self.webhook()
        tg = self.telegram()
        if not hook and not tg:
            self.add_card("測試通知", "尚未設定通知管道，請到「設定」→「通知」填 Discord Webhook 或 Telegram Bot。", kind="warn")
            return

        def work():
            msgs = []
            try:
                text = ["測試通知：監測程式運作正常。"]
                if hook:
                    ok = core.send_status_discord(hook, core.APP_NAME, text, title="測試通知")
                    msgs.append("☑ Discord 已送出" if ok else "Discord 失敗（Webhook 回應異常）")
                if tg:
                    ok = core.send_status_telegram(tg, core.APP_NAME, text, title="測試通知")
                    msgs.append("☑ Telegram 已送出" if ok else "Telegram 失敗（請確認 Bot Token、Chat ID，並先對 Bot 傳過訊息）")
                msg = "；".join(msgs)
            except Exception as e:  # noqa: BLE001
                msg = f"測試通知失敗：{e}"
            self.events.put(("info", msg))

        threading.Thread(target=work, daemon=True).start()

    # ---------- settings ----------
    def open_settings(self, tab=0):
        tk = self.tk
        want_tab = tab
        from tkinter import messagebox, ttk

        existing = getattr(self, "_settings_win", None)
        if existing is not None and existing.winfo_exists():
            existing.lift()
            existing.focus_set()
            try:
                self._settings_nb.select(tab)
            except tk.TclError:
                pass
            return
        win = tk.Toplevel(self.root)
        self._settings_win = win
        win.title("設定")
        win.geometry("620x720")
        win.minsize(560, 600)
        win.configure(bg=BG)
        nb = ttk.Notebook(win)
        nb.pack(fill="both", expand=True, padx=10, pady=10)
        self._settings_nb = nb

        # ===== tab 1: stores & products =====
        tab = tk.Frame(nb, bg=BG)
        nb.add(tab, text="商店與商品")

        def lbl(parent, text, muted=False, **kw):
            return tk.Label(parent, text=text, bg=BG, fg=MUTED if muted else INK, anchor="w", justify="left", **kw)

        lbl(tab, "貼上任何 Shopify 商店的「商品網址」直接加入監測（新商店會自動建立）；\n"
                 "或貼「商店網址」只新增商店，監測整間店的上新。", muted=True).pack(fill="x", padx=12, pady=(10, 4))
        add_row = tk.Frame(tab, bg=BG)
        add_row.pack(fill="x", padx=12)
        add_var = tk.StringVar()
        add_entry = tk.Entry(add_row, textvariable=add_var)
        add_entry.pack(side="left", fill="x", expand=True)

        lists = tk.Frame(tab, bg=BG)
        lists.pack(fill="both", expand=True, padx=12, pady=8)
        lists.columnconfigure(0, weight=2)
        lists.columnconfigure(1, weight=3)
        lists.rowconfigure(1, weight=1)
        lbl(lists, "商店").grid(row=0, column=0, sticky="w")
        lbl(lists, "這家店的監測商品").grid(row=0, column=1, sticky="w", padx=(8, 0))
        store_box = tk.Listbox(lists, exportselection=False, bg="white", highlightthickness=1, height=7,
                               highlightbackground=LINE)
        store_box.grid(row=1, column=0, sticky="nsew")
        prod_box = tk.Listbox(lists, exportselection=False, bg="white", highlightthickness=1, height=7,
                              highlightbackground=LINE)
        prod_box.grid(row=1, column=1, sticky="nsew", padx=(8, 0))

        opts = tk.Frame(tab, bg=BG)
        opts.pack(fill="x", padx=12)
        kw_var = tk.StringVar()
        ex_var = tk.StringVar()
        watch_var = tk.BooleanVar(value=True)
        price_modes = [("只通知降價", "drop"), ("漲跌都通知", "any"), ("不通知價格", "off")]
        price_var = tk.StringVar(value=price_modes[0][0])
        tk.Checkbutton(opts, text="監測整間店的上新", variable=watch_var, bg=BG, activebackground=BG).grid(
            row=0, column=0, sticky="w")
        tk.OptionMenu(opts, price_var, *[t for t, _ in price_modes]).grid(row=0, column=1, sticky="w", padx=8)
        lbl(opts, "上新關鍵字（逗號分隔，空白＝全部）").grid(row=1, column=0, sticky="w", pady=(6, 0))
        tk.Entry(opts, textvariable=kw_var, width=30).grid(row=1, column=1, sticky="we", padx=8, pady=(6, 0))
        lbl(opts, "排除關鍵字").grid(row=2, column=0, sticky="w", pady=(4, 0))
        tk.Entry(opts, textvariable=ex_var, width=30).grid(row=2, column=1, sticky="we", padx=8, pady=(4, 0))
        store_size_var = tk.StringVar()
        lbl(opts, "這家店的預設尺寸優先（例：M, L, S）").grid(row=3, column=0, sticky="w", pady=(4, 0))
        tk.Entry(opts, textvariable=store_size_var, width=30).grid(row=3, column=1, sticky="we", padx=8, pady=(4, 0))
        store_iv_var = tk.StringVar()
        lbl(opts, "這家店檢查間隔（秒，空白＝跟主畫面）").grid(row=4, column=0, sticky="w", pady=(4, 0))
        tk.Entry(opts, textvariable=store_iv_var, width=8).grid(row=4, column=1, sticky="w", padx=8, pady=(4, 0))
        opts.columnconfigure(1, weight=1)

        # Per-product checkout options (shown for the product selected on the right).
        pbox = tk.Frame(tab, bg=CARD, highlightbackground=LINE, highlightthickness=1)
        pbox.pack(fill="x", padx=12, pady=(10, 0))
        prod_title = tk.Label(pbox, text="選右邊清單的商品，設定它的結帳尺寸與數量", bg=CARD, fg=MUTED,
                              font=(SANS, 10, "bold"), anchor="w")
        prod_title.pack(fill="x", padx=12, pady=(8, 2))
        prow = tk.Frame(pbox, bg=CARD)
        prow.pack(fill="x", padx=12, pady=(0, 10))
        size_var = tk.StringVar()
        qty_var = tk.StringVar(value="1")
        tk.Label(prow, text="尺寸優先順序", bg=CARD, fg=INK).pack(side="left")
        size_entry = tk.Entry(prow, textvariable=size_var, width=18)
        size_entry.pack(side="left", padx=(6, 12), fill="x", expand=True)
        tk.Label(prow, text="數量", bg=CARD, fg=INK).pack(side="left")
        tk.Spinbox(prow, from_=1, to=99, width=4, textvariable=qty_var).pack(side="left", padx=(6, 10))
        chip_row = tk.Frame(pbox, bg=CARD)
        chip_row.pack(fill="x", padx=12, pady=(0, 6))
        chip_state = {"sizes": [], "handle": None}

        def render_chips(*_a):
            for w in chip_row.winfo_children():
                w.destroy()
            if not chip_state["sizes"]:
                return
            tk.Label(chip_row, text="點尺寸排順序：", bg=CARD, fg=MUTED, font=(SANS, 9)).pack(side="left")
            chosen = [x.lower() for x in core.parse_size_list(size_var.get())]
            for size in chip_state["sizes"]:
                on = size.lower() in chosen
                text = f"{chosen.index(size.lower()) + 1}  {size}" if on else size
                RoundedButton(chip_row, text, lambda v=size: toggle_size(v),
                              bg=GREEN if on else "white", fg="white" if on else INK,
                              font=(SANS, 9, "bold" if on else "normal"), outline=None if on else LINE,
                              padx=10, pady=3).pack(side="left", padx=(0, 4))

        def toggle_size(size):
            cur = core.parse_size_list(size_var.get())
            low = [x.lower() for x in cur]
            if size.lower() in low:
                cur.pop(low.index(size.lower()))
            else:
                cur.append(size)
            size_var.set(", ".join(cur))

        size_var.trace_add("write", render_chips)

        def load_sizes(domain, handle, currency):
            chip_state.update(sizes=[], handle=handle)
            render_chips()

            def work():
                try:
                    sizes = core.product_sizes(core.fetch_product_json(domain, handle, retries=1, currency=currency))
                except Exception:  # noqa: BLE001 - chips are a convenience; typing still works
                    sizes = []

                def apply():
                    if chip_state["handle"] == handle and win.winfo_exists():
                        chip_state["sizes"] = sizes
                        render_chips()
                self.events.put(("call", apply))

            threading.Thread(target=work, daemon=True).start()

        tk.Label(pbox, text="補貨時依序挑第一個有貨的尺寸開結帳頁；都沒貨就只通知、不開頁。"
                            "留空＝用這家店的預設，再空＝第一個有貨的款式。",
                 bg=CARD, fg=MUTED, font=(SANS, 9), anchor="w", justify="left", wraplength=540).pack(
            fill="x", padx=12, pady=(0, 10))

        state = {"stores": [], "sel": None}

        def selected_store(cfg):
            sid = state["sel"]
            return next((s for s in cfg["stores"] if s["id"] == sid), None)

        def refresh(select_id=None):
            cfg = core.load_config(self.config_path)
            state["stores"] = [s["id"] for s in cfg["stores"]]
            if select_id:
                state["sel"] = select_id
            if state["sel"] not in state["stores"]:
                state["sel"] = state["stores"][0] if state["stores"] else None
            store_box.delete(0, "end")
            for s in cfg["stores"]:
                store_box.insert("end", f"{s['domain']}（{len(s['targets'])}）")
            prod_box.delete(0, "end")
            state["prod"] = None
            chip_state.update(sizes=[], handle=None)
            prod_title.config(text="選右邊清單的商品，設定它的結帳尺寸與數量", fg=MUTED)
            size_var.set("")
            qty_var.set("1")
            st = selected_store(cfg)
            if st:
                idx = state["stores"].index(st["id"])
                store_box.selection_clear(0, "end")
                store_box.selection_set(idx)
                for t in st["targets"]:
                    extra = [t["label"]] if t.get("label") else []
                    if t.get("size_priority"):
                        extra.append("尺寸 " + ">".join(t["size_priority"]))
                    prod_box.insert("end", t["handle"] + (f"（{'・'.join(extra)}）" if extra else ""))
                store_size_var.set(", ".join(st.get("size_priority", [])))
                store_iv_var.set(str(st["interval"]) if st.get("interval") else "")
                kw_var.set(", ".join(st.get("keywords", [])))
                ex_var.set(", ".join(st.get("exclude_keywords", [])))
                watch_var.set(bool(st.get("watch_new", True)))
                price_var.set(next((t for t, v in price_modes if v == st.get("price_alerts")), price_modes[0][0]))
            self._refresh_store_count()

        def on_select(_e=None):
            sel = store_box.curselection()
            if sel:
                save_prod_opts()
                save_store_opts(quiet=True)
                state["sel"] = state["stores"][sel[0]]
                refresh()

        store_box.bind("<<ListboxSelect>>", on_select)
        state["prod"] = None

        def selected_target(cfg):
            st = selected_store(cfg)
            return next((t for t in (st or {}).get("targets", []) if t["handle"] == state["prod"]), None)

        def on_prod_select(_e=None):
            sel = prod_box.curselection()
            if not sel:
                return
            save_prod_opts()
            state["prod"] = prod_box.get(sel[0]).split("（")[0]
            t = selected_target(core.load_config(self.config_path))
            if t:
                prod_title.config(text=f"結帳設定：{t.get('label') or t['handle']}", fg=INK)
                size_var.set(", ".join(t.get("size_priority", [])))
                qty_var.set(str(core.sanitize_quantity(t.get("quantity"))))
                st = selected_store(core.load_config(self.config_path)) or {}
                load_sizes(st.get("domain"), t["handle"], st.get("currency", ""))

        def save_prod_opts():
            if not state["prod"]:
                return
            cfg = core.load_config(self.config_path)
            t = selected_target(cfg)
            if not t:
                return
            before = json.dumps(t, sort_keys=True)
            sizes = core.parse_size_list(size_var.get())
            if sizes:
                t["size_priority"] = sizes
            else:
                t.pop("size_priority", None)
            t["quantity"] = core.sanitize_quantity(qty_var.get())
            if json.dumps(t, sort_keys=True) != before:
                core.save_json(self.config_path, cfg)

        prod_box.bind("<<ListboxSelect>>", on_prod_select)

        def save_store_opts(quiet=False):
            cfg = core.load_config(self.config_path)
            st = selected_store(cfg)
            if not st:
                return
            before = json.dumps(st, sort_keys=True)
            st["keywords"] = [x.strip() for x in re.split(r"[,，]", kw_var.get()) if x.strip()]
            st["exclude_keywords"] = [x.strip() for x in re.split(r"[,，]", ex_var.get()) if x.strip()]
            st["watch_new"] = bool(watch_var.get())
            st["price_alerts"] = dict(price_modes).get(price_var.get(), "drop")
            st["size_priority"] = core.parse_size_list(store_size_var.get())
            iv = store_iv_var.get().strip()
            if iv.isdigit() and int(iv) > 0:
                st["interval"] = max(30, min(3600, int(iv)))
            else:
                st.pop("interval", None)
            if json.dumps(st, sort_keys=True) != before:
                core.save_json(self.config_path, cfg)

        def do_add():
            text = add_var.get().strip()
            if not text:
                return
            cfg = core.load_config(self.config_path)
            try:
                if "/products/" in text:
                    sel_domain = None if re.search(r"[a-z0-9-]+\.[a-z]", text.lower().split("/products/")[0]) \
                        else (selected_store(cfg) or {}).get("domain")
                    existed = {s["id"] for s in cfg["stores"]}
                    added = core.add_target(cfg, text, store=sel_domain)
                    st = core.get_store(cfg, core.normalize_domain(text)) if sel_domain is None else core.get_store(cfg, sel_domain)
                    created = bool(st) and st["id"] not in existed
                    if not added:
                        messagebox.showinfo("已在清單中", "這個商品已經在監測清單裡了。", parent=win)
                else:
                    st, created = core.add_store(cfg, text)
                    if not created:
                        messagebox.showinfo("已在清單中", f"{st['domain']} 已經在商店清單裡了。", parent=win)
            except ValueError as e:
                messagebox.showwarning("無法新增", f"{e}\n\n可以貼：商品網址（https://商店/products/...）或商店網址。", parent=win)
                return
            core.save_json(self.config_path, cfg)
            add_var.set("")
            refresh(select_id=st["id"] if st else None)
            if st and created:
                run_probe(st["id"])

        def run_probe(store_id):
            """Check the shop in the background, then show findings + one-click suggestions."""
            cfg = core.load_config(self.config_path)
            st = core.get_store(cfg, store_id)
            if not st:
                return
            self.add_card("檢查商店中", f"{st['domain']}：確認是不是 Shopify、幣別、商品數與回應速度…")

            def work():
                report = core.probe_store(st["domain"])
                self.events.put(("call", lambda: show_probe(store_id, report)))

            threading.Thread(target=work, daemon=True).start()

        def show_probe(store_id, r):
            if not win.winfo_exists():
                return
            dlg = tk.Toplevel(win)
            dlg.title(f"商店檢查：{r['domain']}")
            dlg.configure(bg=BG)
            dlg.transient(win)
            box = tk.Frame(dlg, bg=CARD, highlightbackground=LINE, highlightthickness=1)
            box.pack(fill="both", expand=True, padx=14, pady=14)
            ok = r["ok"]
            tk.Label(box, text=("✅ 可以監測" if ok else "⚠ 可能無法監測") + f"　{r['domain']}", bg=CARD,
                     fg=GREEN if ok else RED, font=(SANS, 12, "bold"), anchor="w").pack(fill="x", padx=14, pady=(12, 4))
            facts = []
            if r["problem"]:
                facts.append(r["problem"])
            if ok:
                facts.append(f"幣別：{r['currency'] or '讀不到（價格照商店預設顯示）'}")
                facts.append(f"公開商品數：{'250 件以上' if r['products'] >= 250 else str(r['products']) + ' 件'}")
                if r.get("latency") is not None:
                    facts.append(f"回應時間：{r['latency']} 秒")
                if r.get("sizes"):
                    facts.append("常見尺寸：" + "、".join(r["sizes"]))
            facts += r["notes"]
            tk.Label(box, text="\n".join("・" + f for f in facts), bg=CARD, fg="#374151", justify="left",
                     anchor="w", wraplength=420).pack(fill="x", padx=14)
            sug = r.get("suggest") or {}
            names = {"currency": lambda v: f"幣別設為 {v}",
                     "watch_new": lambda v: "關閉整店上新監測（之後可改成填關鍵字再打開）",
                     "interval": lambda v: f"這家店每 {v} 秒檢查一次（避免被限流）"}
            picks = {}
            if ok and sug:
                tk.Label(box, text="建議設定", bg=CARD, fg=INK, font=(SANS, 10, "bold"), anchor="w").pack(
                    fill="x", padx=14, pady=(10, 2))
                for k, v in sug.items():
                    picks[k] = tk.BooleanVar(value=True)
                    tk.Checkbutton(box, text=names.get(k, lambda x: f"{k} = {x}")(v), variable=picks[k], bg=CARD,
                                   activebackground=CARD, highlightthickness=0, bd=0, anchor="w").pack(fill="x", padx=14)
            row = tk.Frame(box, bg=CARD)
            row.pack(fill="x", padx=14, pady=12)

            def apply():
                cfg = core.load_config(self.config_path)
                st = core.get_store(cfg, store_id)
                if st:
                    for k, var in picks.items():
                        if var.get():
                            st[k] = sug[k]
                    core.save_json(self.config_path, cfg)
                    refresh(select_id=store_id)
                    self.add_card("已套用建議設定", f"{st['domain']}：" + ("、".join(
                        names[k](sug[k]) for k, v in picks.items() if v.get()) or "沒有變更"))
                dlg.destroy()

            def drop_store():
                cfg = core.load_config(self.config_path)
                core.remove_store(cfg, store_id)
                core.save_json(self.config_path, cfg)
                state["sel"] = None
                refresh()
                dlg.destroy()

            if picks:
                _btn(row, "套用建議", apply, primary=True).pack(side="right")
            if not ok:
                _btn(row, "移除這家店", drop_store).pack(side="right", padx=6)
            _btn(row, "關閉" if picks or not ok else "好", dlg.destroy).pack(side="right", padx=6)

        def do_remove_product():
            sel = prod_box.curselection()
            if not sel:
                return
            handle = prod_box.get(sel[0]).split("（")[0]
            cfg = core.load_config(self.config_path)
            st = selected_store(cfg)
            if st and core.remove_target(cfg, handle, store=st["id"]):
                core.save_json(self.config_path, cfg)
            refresh()

        def do_remove_store():
            cfg = core.load_config(self.config_path)
            st = selected_store(cfg)
            if not st:
                return
            if not messagebox.askyesno("移除商店", f"移除 {st['domain']} 和它的 {len(st['targets'])} 件監測商品？", parent=win):
                return
            core.remove_store(cfg, st["id"])
            core.save_json(self.config_path, cfg)
            state["sel"] = None
            refresh()

        def do_presets():
            items = presets.load_presets(fetch=lambda u: core._fetch_json(u, retries=1))
            pick = tk.Toplevel(win)
            pick.title("加入預設清單")
            pick.configure(bg=BG)
            lbl(pick, "選一個預設清單加入（已存在的商品不會重複）").pack(anchor="w", padx=12, pady=(10, 4))
            box = tk.Listbox(pick, width=56, height=min(10, max(3, len(items))), bg="white")
            box.pack(padx=12)
            for it in items:
                box.insert("end", f"{it.get('name') or it['id']}　（{len(it.get('targets', []))} 件）")

            def apply():
                sel = box.curselection()
                if not sel:
                    return
                cfg = core.load_config(self.config_path)
                n = presets.apply_preset(core, cfg, items[sel[0]])
                core.save_json(self.config_path, cfg)
                pick.destroy()
                refresh(select_id=core.get_store(cfg, items[sel[0]]["store"]["domain"])["id"])
                messagebox.showinfo("已加入", f"新增 {n} 件商品。", parent=win)

            _btn(pick, "加入", apply, primary=True).pack(pady=10)

        _btn(add_row, "新增", do_add, primary=True).pack(side="left", padx=(6, 0))
        add_entry.bind("<Return>", lambda e: do_add())
        actions = tk.Frame(tab, bg=BG)
        actions.pack(fill="x", padx=12, pady=10)
        _btn(actions, "移除商品", do_remove_product).pack(side="left")
        _btn(actions, "移除商店", do_remove_store).pack(side="left", padx=6)
        _btn(actions, "加入預設清單", do_presets).pack(side="left")
        _btn(actions, "檢查商店", lambda: state["sel"] and run_probe(state["sel"])).pack(side="left", padx=6)
        _btn(actions, "儲存", lambda: (save_prod_opts(), save_store_opts(), refresh()), primary=True).pack(side="right")
        refresh()

        # ===== tab 2: 搶購 (checkout speed-ups; the user always pays by hand) =====
        btab_outer = tk.Frame(nb, bg=BG)
        nb.add(btab_outer, text="搶購")
        foot = tk.Frame(btab_outer, bg=BG)
        foot.pack(side="bottom", fill="x", padx=12, pady=10)
        bcanvas = tk.Canvas(btab_outer, bg=BG, highlightthickness=0)
        bscroll = ttk.Scrollbar(btab_outer, orient="vertical", command=bcanvas.yview)
        btab = tk.Frame(bcanvas, bg=BG)
        bwin = bcanvas.create_window((0, 0), window=btab, anchor="nw")
        btab.bind("<Configure>", lambda e: bcanvas.configure(scrollregion=bcanvas.bbox("all")))
        bcanvas.bind("<Configure>", lambda e: bcanvas.itemconfigure(bwin, width=e.width))
        bcanvas.configure(yscrollcommand=bscroll.set)
        bscroll.pack(side="right", fill="y")
        bcanvas.pack(side="left", fill="both", expand=True)
        self._scroll_targets.append(bcanvas)

        def section(title, note=""):
            box = tk.Frame(btab, bg=CARD, highlightbackground=LINE, highlightthickness=1)
            box.pack(fill="x", padx=12, pady=(10, 0))
            tk.Label(box, text=title, bg=CARD, fg=INK, font=(SANS, 11, "bold"), anchor="w").pack(
                fill="x", padx=12, pady=(10, 0))
            if note:
                tk.Label(box, text=note, bg=CARD, fg=MUTED, font=(SANS, 9), anchor="w", justify="left",
                         wraplength=540).pack(fill="x", padx=12)
            body = tk.Frame(box, bg=CARD)
            body.pack(fill="x", padx=12, pady=(6, 12))
            return body

        def clbl(parent, text, **grid):
            w = tk.Label(parent, text=text, bg=CARD, fg=INK, anchor="w")
            w.grid(sticky="w", **grid)
            return w

        # -- 1. how the checkout page opens --
        sec = section("結帳頁開啟方式",
                      "用你平常的瀏覽器開，存好的地址與 Google Pay／Apple Pay／Shop Pay 會自動跳出來。"
                      + ("Safari 不能指定設定檔，會用目前開著的那個。" if sys.platform == "darwin" else ""))
        tk.Checkbutton(sec, text="補貨時自動開結帳頁（依尺寸優先順序挑尺寸）", variable=self.auto_open_var,
                       command=self._save_auto_open, bg=CARD, activebackground=CARD,
                       highlightthickness=0, bd=0).grid(
            row=0, column=0, columnspan=4, sticky="w")
        browser_var = tk.StringVar(value=self.settings.get("browser", "default"))
        clbl(sec, "瀏覽器", row=1, column=0, pady=(6, 0))
        brow = tk.Frame(sec, bg=CARD)
        brow.grid(row=1, column=1, columnspan=3, sticky="w", pady=(6, 0))
        for val, text in BROWSERS:
            tk.Radiobutton(brow, text=text, value=val, variable=browser_var, bg=CARD,
                           activebackground=CARD, highlightthickness=0, bd=0).pack(side="left", padx=(0, 10))
        profile_dir_var = tk.StringVar(value=self.settings.get("chrome_profile", ""))
        clbl(sec, "瀏覽器設定檔", row=2, column=0, pady=(6, 0))
        tk.Entry(sec, textvariable=profile_dir_var, width=16).grid(row=2, column=1, sticky="w", pady=(6, 0))
        tk.Label(sec, text="留空＝預設；在網址列輸入 chrome://version，\n「設定檔路徑」最後一段（如 Profile 1）",
                 bg=CARD, fg=MUTED, font=(SANS, 9), justify="left").grid(
            row=2, column=2, columnspan=2, sticky="w", padx=8, pady=(6, 0))

        # -- 2. shipping pre-fill --
        sec = section("收件資料預填",
                      "開結帳頁時自動帶入（只存在這台電腦）。不存卡號，付款一律由你在結帳頁自己按。"
                      "部分商店的新版結帳頁可能只吃得進一部分。")
        prof = self.settings.get("profile") if isinstance(self.settings.get("profile"), dict) else {}
        mode_var = tk.StringVar(value="email" if self.settings.get("prefill_mode") == "email" else "full")
        mrow = tk.Frame(sec, bg=CARD)
        mrow.grid(row=0, column=0, columnspan=2, sticky="w")
        for val, text in (("full", "帶入全部資料"), ("email", "只帶 Email（Shop Pay：用你 Shop 帳號存的地址與付款）")):
            tk.Radiobutton(mrow, text=text, value=val, variable=mode_var, bg=CARD, activebackground=CARD,
                           highlightthickness=0, bd=0).pack(side="left", padx=(0, 10))
        prof_vars = {}
        for i, (key, text) in enumerate(PROFILE_FIELDS):
            r, c = divmod(i, 2)
            clbl(sec, text, row=r * 2 + 1, column=c, padx=(0 if c == 0 else 12, 0), pady=(4, 0))
            v = tk.StringVar(value=prof.get(key, ""))
            tk.Entry(sec, textvariable=v).grid(row=r * 2 + 2, column=c, sticky="we",
                                               padx=(0 if c == 0 else 12, 0))
            prof_vars[key] = v
        sec.columnconfigure(0, weight=1)
        sec.columnconfigure(1, weight=1)

        sec = section("台灣網站用的中文資料",
                      "台灣的商店常要求中文姓名（2～5 字）、地址要有鄉鎮市區、縣市要寫「台中市」。"
                      ".tw 網站、台幣商店和下面列的網站會改帶這組（Email 沿用上面），沒填的欄位沿用英文資料。")
        zh = self.settings.get("profile_zh") if isinstance(self.settings.get("profile_zh"), dict) else {}
        zh_vars = {}
        for i, (key, text) in enumerate(ZH_PROFILE_FIELDS):
            r, c = divmod(i, 2)
            clbl(sec, text, row=r * 2, column=c, padx=(0 if c == 0 else 12, 0), pady=(4, 0))
            v = tk.StringVar(value=zh.get(key, ""))
            tk.Entry(sec, textvariable=v).grid(row=r * 2 + 1, column=c, sticky="we",
                                               padx=(0 if c == 0 else 12, 0))
            zh_vars[key] = v
        n = len(ZH_PROFILE_FIELDS)
        clbl(sec, "也用中文資料的網站（逗號分隔，例：shop.example.com）", row=n + 1, column=0, columnspan=2, pady=(6, 0))
        sites_var = tk.StringVar(value=", ".join(self.settings.get("zh_sites") or []))
        tk.Entry(sec, textvariable=sites_var).grid(row=n + 2, column=0, columnspan=2, sticky="we")
        sec.columnconfigure(0, weight=1, uniform="zh")
        sec.columnconfigure(1, weight=1, uniform="zh")

        # -- 3. drop countdown --
        sch = core.drop_schedule(self.settings.get("drop"))
        sec = section("發售倒數模式",
                      "發售前後自動加快檢查、平常放慢，不容易被商店限流。時間用這台電腦的時區"
                      "（例：Supreme 美東週四 11:00＝台灣週五 00:00，夏令時間為週四 23:00）。")
        drop_on = tk.BooleanVar(value=sch["enabled"])
        tk.Checkbutton(sec, text="啟用", variable=drop_on, bg=CARD, activebackground=CARD,
                       highlightthickness=0, bd=0).grid(
            row=0, column=0, sticky="w")
        day_var = tk.StringVar(value=next(t for t, v in WEEKDAY_CHOICES if v == sch["weekday"]))
        tk.OptionMenu(sec, day_var, *[t for t, _ in WEEKDAY_CHOICES]).grid(row=0, column=1, sticky="w", padx=6)
        time_var = tk.StringVar(value=sch["time"])
        tk.Entry(sec, textvariable=time_var, width=6, justify="center").grid(row=0, column=2, sticky="w")
        tk.Label(sec, text="發售", bg=CARD, fg=INK).grid(row=0, column=3, sticky="w", padx=4)
        drow = tk.Frame(sec, bg=CARD)
        drow.grid(row=1, column=0, columnspan=6, sticky="w", pady=(8, 0))
        before_var = tk.StringVar(value=str(sch["before"]))
        after_var = tk.StringVar(value=str(sch["after"]))
        fast_var = tk.StringVar(value=str(sch["fast"]))
        for text, var, lo, hi in (("提前", before_var, 0, 60), ("分鐘開始，持續", after_var, 1, 120),
                                  ("分鐘，期間每", fast_var, 3, 60)):
            tk.Label(drow, text=text, bg=CARD, fg=INK).pack(side="left")
            tk.Spinbox(drow, from_=lo, to=hi, width=4, textvariable=var).pack(side="left", padx=4)
        tk.Label(drow, text="秒檢查", bg=CARD, fg=INK).pack(side="left")

        def save_buy():
            self.settings["browser"] = browser_var.get()
            self.settings["chrome_profile"] = profile_dir_var.get().strip()
            self.settings["profile"] = {k: v.get().strip() for k, v in prof_vars.items() if v.get().strip()}
            self.settings["profile_zh"] = {k: v.get().strip() for k, v in zh_vars.items() if v.get().strip()}
            self.settings["prefill_mode"] = mode_var.get()
            sites = []
            for raw in re.split(r"[,，\s]+", sites_var.get()):
                try:
                    sites.append(core.normalize_domain(raw)) if raw.strip() else None
                except ValueError:
                    messagebox.showwarning("網站格式", f"看不懂的網站：{raw}", parent=win)
                    return False
            self.settings["zh_sites"] = sorted(set(sites))
            new = core.drop_schedule({
                "enabled": drop_on.get(), "weekday": dict(WEEKDAY_CHOICES).get(day_var.get(), 3),
                "time": time_var.get(), "before": before_var.get(), "after": after_var.get(),
                "fast": fast_var.get()})
            if new["time"] != time_var.get().strip().replace("：", ":").zfill(5):
                messagebox.showwarning("時間格式", "發售時間請用 24 小時制 HH:MM，例如 11:00 或 23:00。", parent=win)
                return False
            self.settings["drop"] = new
            save_settings(self.settings)
            self.stop_flag_wake()
            return True

        tk.Frame(btab, bg=BG, height=10).pack()
        _btn(foot, "儲存搶購設定", lambda: save_buy() and self.add_card("搶購設定已儲存", "下一輪檢查起生效。"),
             primary=True).pack(side="right")
        _btn(foot, "儲存並演練", lambda: save_buy() and self.dry_run()).pack(side="right", padx=6)

        # ===== tab 3: notifications =====
        ntab = tk.Frame(nb, bg=BG)
        nb.add(ntab, text="通知")
        lbl(ntab, "Discord Webhook URL（只存在本機 settings.json）").pack(fill="x", padx=12, pady=(12, 2))
        hook_var = tk.StringVar(value=self.settings.get("webhook_url", ""))
        tk.Entry(ntab, textvariable=hook_var).pack(fill="x", padx=12)
        lbl(ntab, "Telegram Bot Token（在 Telegram 找 @BotFather 建立 Bot 取得）").pack(fill="x", padx=12, pady=(14, 2))
        tg_token_var = tk.StringVar(value=self.settings.get("telegram_token", ""))
        tk.Entry(ntab, textvariable=tg_token_var, show="•").pack(fill="x", padx=12)
        lbl(ntab, "Telegram Chat ID（先對你的 Bot 傳任一則訊息，再按「自動偵測」）").pack(fill="x", padx=12, pady=(10, 2))
        tg_row = tk.Frame(ntab, bg=BG)
        tg_row.pack(fill="x", padx=12)
        tg_chat_var = tk.StringVar(value=self.settings.get("telegram_chat_id", ""))
        tk.Entry(tg_row, textvariable=tg_chat_var, width=30).pack(side="left")

        def detect_chat():
            chat = core.telegram_detect_chat_id(tg_token_var.get())
            if chat:
                tg_chat_var.set(chat)
            else:
                messagebox.showinfo("找不到 Chat ID", "請確認 Bot Token 正確，並先在 Telegram 對你的 Bot 傳一則訊息（例如 /start），再按一次。", parent=win)

        _btn(tg_row, "自動偵測", detect_chat).pack(side="left", padx=6)

        def do_save():
            hook = hook_var.get().strip()
            if hook and not re.fullmatch(r"https://(discord\.com|discordapp\.com)/api/webhooks/\d+/[\w-]+", hook):
                messagebox.showwarning("Webhook 格式不對", "這看起來不是 Discord Webhook 網址（應為 https://discord.com/api/webhooks/數字/token）。", parent=win)
                return
            token = tg_token_var.get().strip()
            chat = tg_chat_var.get().strip()
            if token and not re.fullmatch(r"\d+:[\w-]{20,}", token):
                messagebox.showwarning("Bot Token 格式不對", "Telegram Bot Token 應該長得像 123456789:ABCdef...（從 @BotFather 複製）。", parent=win)
                return
            if bool(token) != bool(chat):
                messagebox.showwarning("Telegram 設定不完整", "Bot Token 和 Chat ID 要一起填（或都留空不使用 Telegram）。", parent=win)
                return
            self.settings["webhook_url"] = hook
            self.settings["telegram_token"] = token
            self.settings["telegram_chat_id"] = chat
            save_settings(self.settings)
            save_prod_opts()
            save_store_opts(quiet=True)
            win.destroy()

        # -- sync what this computer reads to the web page --
        lbl(ntab, "同步到網頁版（擋 GitHub 的店，用這台電腦讀到的資料顯示在手機網頁）").pack(fill="x", padx=12, pady=(16, 2))
        relay_on = tk.BooleanVar(value=bool(self.settings.get("relay_on")))
        tk.Checkbutton(ntab, text="每 10 分鐘把商品清單同步到網頁版（有變化才上傳）", variable=relay_on, bg=BG,
                       activebackground=BG, highlightthickness=0, bd=0).pack(anchor="w", padx=12)
        lbl(ntab, "GitHub 存取權杖（只給這個專案「Contents：讀寫」權限；只存在本機）").pack(fill="x", padx=12, pady=(6, 2))
        relay_token = tk.StringVar(value=self.settings.get("relay_token", ""))
        tk.Entry(ntab, textvariable=relay_token, show="•").pack(fill="x", padx=12)
        relay_repo = tk.StringVar(value=self.settings.get("relay_repo") or core.RELAY_REPO)
        rrow = tk.Frame(ntab, bg=BG)
        rrow.pack(fill="x", padx=12, pady=(6, 0))
        tk.Label(rrow, text="專案", bg=BG, fg=INK).pack(side="left")
        tk.Entry(rrow, textvariable=relay_repo, width=36).pack(side="left", padx=6)

        def save_relay():
            self.settings["relay_on"] = bool(relay_on.get())
            self.settings["relay_token"] = relay_token.get().strip()
            self.settings["relay_repo"] = relay_repo.get().strip() or core.RELAY_REPO
            save_settings(self.settings)

        def test_relay():
            save_relay()

            def run():
                config = core.load_config(self.config_path)
                state = core.load_json(self.state_path, {})
                self._maybe_relay(config, state, force=True)
            threading.Thread(target=run, daemon=True).start()

        _btn(rrow, "立即同步", test_relay).pack(side="left", padx=6)
        tk.Label(ntab, text="權杖：GitHub → Settings → Developer settings → Fine-grained tokens → 只選這個專案，"
                 "Repository permissions 的 Contents 設為 Read and write。",
                 bg=BG, fg=MUTED, font=(SANS, 9), wraplength=560, justify="left", anchor="w").pack(fill="x", padx=12, pady=(4, 0))

        _orig_save = do_save

        def do_save():  # noqa: F811 - also keep the sync settings
            save_relay()
            _orig_save()

        _btn(ntab, "儲存通知設定", do_save, primary=True).pack(pady=18)
        self._build_pages_tab(nb, win, lbl)
        win.protocol("WM_DELETE_WINDOW", lambda: (save_prod_opts(), save_store_opts(quiet=True), win.destroy()))
        try:
            nb.select(want_tab)
        except tk.TclError:
            pass


    # ---------- settings tab 4: 發售日曆 + 非 Shopify 網頁 ----------
    PAGE_STATUS = {"in": "✅ 有貨", "out": "⛔ 售完", "unknown": "❓ 看不出來"}

    def _build_pages_tab(self, nb, win, lbl):
        tk = self.tk
        from tkinter import messagebox

        ptab = tk.Frame(nb, bg=BG)
        nb.add(ptab, text="日曆・網頁")
        self._pages_tab = ptab

        # -- 發售日曆 --
        lbl(ptab, "發售日曆（到時間前後自動加快檢查；網址填 Shopify 商品頁的話，監測中會自動更新：還沒上架→即將發售→開賣中→已售完）").pack(
            fill="x", padx=12, pady=(12, 2))
        cal_list = tk.Listbox(ptab, height=5, activestyle="none")
        cal_list.pack(fill="x", padx=12)
        crow = tk.Frame(ptab, bg=BG)
        crow.pack(fill="x", padx=12, pady=(6, 0))
        tomorrow = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d")
        date_var, time_var = tk.StringVar(value=tomorrow), tk.StringVar(value="11:00")
        name_var, url_var = tk.StringVar(), tk.StringVar()
        for text, var, width in (("日期", date_var, 11), ("時間", time_var, 6), ("名稱", name_var, 16)):
            tk.Label(crow, text=text, bg=BG, fg=INK).pack(side="left")
            tk.Entry(crow, textvariable=var, width=width).pack(side="left", padx=(2, 8))
        urow = tk.Frame(ptab, bg=BG)
        urow.pack(fill="x", padx=12, pady=(4, 0))
        tk.Label(urow, text="網址（選填）", bg=BG, fg=INK).pack(side="left")
        tk.Entry(urow, textvariable=url_var).pack(side="left", fill="x", expand=True, padx=(2, 0))
        rrow = tk.Frame(ptab, bg=BG)
        rrow.pack(fill="x", padx=12, pady=(4, 0))
        raffle_var, rend_var = tk.StringVar(), tk.StringVar()
        tk.Label(rrow, text="抽籤網址", bg=BG, fg=INK).pack(side="left")
        tk.Entry(rrow, textvariable=raffle_var).pack(side="left", fill="x", expand=True, padx=(2, 8))
        tk.Label(rrow, text="截止", bg=BG, fg=INK).pack(side="left")
        tk.Entry(rrow, textvariable=rend_var, width=16).pack(side="left", padx=(2, 0))
        tk.Label(ptab, text="抽籤只記錄和提醒（截止前 1 小時、10 分鐘），報名要你自己去。截止例：2026-12-20 23:59。"
                 "設定好 Telegram 的話，開賣和截止提醒也會推到手機。",
                 bg=BG, fg=MUTED, font=(SANS, 9), wraplength=560, justify="left", anchor="w").pack(fill="x", padx=12)

        def cal_refresh():
            evs = core.drop_events(self.settings.get("drop_events"), datetime.now())
            self.settings["drop_events"] = evs
            cal_list.delete(0, "end")
            for e in evs:
                when = datetime.strptime(e["at"], "%Y-%m-%d %H:%M")
                st = core.event_status_text(self._event_status.get(core.event_key(e)))
                cal_list.insert("end", f"{when:%m/%d} {core.WEEKDAYS_ZH[when.weekday()]} {when:%H:%M}　{e['name']}"
                                + (f"　{st}" if st else "　🔗" if e.get("url") else "")
                                + (f"　🎟 抽籤截止 {e['raffle_end'][5:].replace('-', '/')}" if e.get("raffle_end")
                                   else "　🎟 抽籤" if e.get("raffle_url") else ""))
            if not evs:
                cal_list.insert("end", "（還沒有發售日。填日期、時間、名稱後按「加入日曆」）")
            return evs

        def cal_add():
            url = url_var.get().strip()
            raffle, rend = raffle_var.get().strip(), rend_var.get().strip()
            if rend and not core.drop_events([{"at": rend}]):
                messagebox.showwarning("截止時間看不懂", "抽籤截止請填 2026-12-20 23:59（這台電腦的時區），或留空。", parent=win)
                return
            if (url and core.is_ticket_site(url)) or (raffle and core.is_ticket_site(raffle)):
                messagebox.showwarning("不支援售票網站", "依台灣法規，本程式不做售票網站的監測或搶票工具。", parent=win)
                return
            entry = {"name": name_var.get().strip(), "at": f"{date_var.get().strip()} {time_var.get().strip()}", "url": url,
                     "raffle_url": raffle, "raffle_end": rend}
            if not core.drop_events([entry]):
                messagebox.showwarning("日期時間看不懂", "日期請填 2026-12-20，時間請填 11:00（這台電腦的時區）。", parent=win)
                return
            self.settings["drop_events"] = core.drop_events(
                list(self.settings.get("drop_events") or []) + [entry], datetime.now())
            save_settings(self.settings)
            for v in (name_var, url_var, raffle_var, rend_var):
                v.set("")
            cal_refresh()

        def cal_selected():
            evs = core.drop_events(self.settings.get("drop_events"), datetime.now())
            sel = cal_list.curselection()
            return (evs, sel[0]) if sel and sel[0] < len(evs) else (evs, None)

        def cal_remove():
            evs, i = cal_selected()
            if i is not None:
                self.settings["drop_events"] = evs[:i] + evs[i + 1:]
                save_settings(self.settings)
                cal_refresh()

        def cal_open(key="url"):
            evs, i = cal_selected()
            if i is not None and evs[i].get(key):
                self.open_url(evs[i][key])

        self._cal_refresh = lambda: cal_refresh() if cal_list.winfo_exists() else None
        cbtn = tk.Frame(ptab, bg=BG)
        cbtn.pack(fill="x", padx=12, pady=(6, 0))
        _btn(cbtn, "加入日曆", cal_add, primary=True).pack(side="left")
        _btn(cbtn, "刪除選取", cal_remove).pack(side="left", padx=6)
        _btn(cbtn, "打開網址", cal_open).pack(side="left")
        _btn(cbtn, "打開抽籤", lambda: cal_open("raffle_url")).pack(side="left", padx=6)
        cal_refresh()

        # -- 非 Shopify 網頁監測 --
        lbl(ptab, "非 Shopify 網頁監測（Nike、New Balance 等官網：頁面出現購買按鈕就通知）").pack(
            fill="x", padx=12, pady=(18, 2))
        page_list = tk.Listbox(ptab, height=5, activestyle="none")
        page_list.pack(fill="x", padx=12)
        prow = tk.Frame(ptab, bg=BG)
        prow.pack(fill="x", padx=12, pady=(6, 0))
        purl, pname, piv = tk.StringVar(), tk.StringVar(), tk.StringVar(value="120")
        tk.Label(prow, text="商品網址", bg=BG, fg=INK).pack(side="left")
        tk.Entry(prow, textvariable=purl).pack(side="left", fill="x", expand=True, padx=(2, 0))
        prow2 = tk.Frame(ptab, bg=BG)
        prow2.pack(fill="x", padx=12, pady=(4, 0))
        tk.Label(prow2, text="名稱", bg=BG, fg=INK).pack(side="left")
        tk.Entry(prow2, textvariable=pname, width=20).pack(side="left", padx=(2, 8))
        tk.Label(prow2, text="每", bg=BG, fg=INK).pack(side="left")
        tk.Spinbox(prow2, from_=core.PAGE_MIN_INTERVAL, to=3600, increment=30, width=5, textvariable=piv).pack(side="left", padx=2)
        tk.Label(prow2, text="秒檢查（最少 60 秒）", bg=BG, fg=INK).pack(side="left")

        def page_rows():
            cfg = core.load_config(self.config_path)
            book = core.load_json(self.state_path, {}).get("_pages") or {}
            return cfg, book

        def page_refresh():
            cfg, book = page_rows()
            page_list.delete(0, "end")
            for pg in cfg.get("pages") or []:
                rec = book.get(pg["url"]) or {}
                status = f"⚠️ {rec['error']}" if rec.get("error") else self.PAGE_STATUS.get(rec.get("status"), "⏳ 等待檢查")
                page_list.insert("end", f"{status}　{pg['name']}　（每 {pg['interval']} 秒）")
            if not cfg.get("pages"):
                page_list.insert("end", "（還沒有網頁。Shopify 商店請用「商店與商品」分頁，比較準）")

        def page_add():
            try:
                page = core.clean_page({"url": purl.get(), "name": pname.get(), "interval": piv.get()})
            except ValueError as e:
                messagebox.showwarning("無法加入", str(e), parent=win)
                return
            if "/products/" in page["url"]:
                if not messagebox.askyesno("可能是 Shopify 商店",
                                           "這個網址看起來是 Shopify 商品頁，用「商店與商品」分頁加入會更準（分得出尺寸、可直接結帳）。\n仍要用網頁監測嗎？",
                                           parent=win):
                    return
            cfg = core.load_config(self.config_path)
            cfg["pages"] = core.clean_pages([p for p in cfg.get("pages") or [] if p["url"] != page["url"]] + [page])
            core.save_json(self.config_path, cfg)
            purl.set("")
            pname.set("")
            page_refresh()
            page_check(page["url"])

        def page_selected():
            cfg = core.load_config(self.config_path)
            pages = cfg.get("pages") or []
            sel = page_list.curselection()
            return cfg, (pages[sel[0]] if sel and sel[0] < len(pages) else None)

        def page_remove():
            cfg, page = page_selected()
            if page:
                cfg["pages"] = [p for p in cfg["pages"] if p["url"] != page["url"]]
                core.save_json(self.config_path, cfg)
                page_refresh()

        def page_check(url=None):
            if url is None:
                _, page = page_selected()
                url = page and page["url"]
            if not url:
                return

            def work():
                cfg = core.load_config(self.config_path)
                one = {"pages": [p for p in cfg.get("pages") or [] if p["url"] == url]}
                state = core.load_json(self.state_path, {})
                book = state.setdefault("_pages", {})
                tmp = {"_pages": {url: book.get(url, {})}}
                core.check_pages(one, tmp, self.webhook(), log=lambda *a: None, telegram=self.telegram(),
                                 honor_intervals=False)
                rec = tmp["_pages"].get(url) or {}
                state = core.load_json(self.state_path, {})
                state.setdefault("_pages", {})[url] = rec
                core.save_json(self.state_path, state)
                msg = (f"讀取失敗：{rec['error']}（這個網站擋掉程式讀取，只能手動看）" if rec.get("error")
                       else f"{self.PAGE_STATUS.get(rec.get('status'), '')}：{rec.get('reason', '')}")
                self.events.put(("call", lambda: (page_refresh() if page_list.winfo_exists() else None,
                                                  self.add_card("網頁監測", f"{url}\n{msg}", url, kind="info"))))
            threading.Thread(target=work, daemon=True).start()

        pbtn = tk.Frame(ptab, bg=BG)
        pbtn.pack(fill="x", padx=12, pady=(6, 0))
        _btn(pbtn, "加入網頁監測", page_add, primary=True).pack(side="left")
        _btn(pbtn, "刪除選取", page_remove).pack(side="left", padx=6)
        _btn(pbtn, "立即檢查", page_check).pack(side="left")
        tk.Label(ptab, text="判斷方式：先看頁面標示的庫存（schema.org），再看有沒有「加入購物車／Sold out」等字。"
                 "有些網站要開瀏覽器才看得到按鈕、或會擋程式讀取，那就只能手動看。不支援售票網站。",
                 bg=BG, fg=MUTED, font=(SANS, 9), wraplength=560, justify="left", anchor="w").pack(fill="x", padx=12, pady=(6, 0))
        page_refresh()


def main(config_path=core.DEFAULT_CONFIG, state_path=core.DEFAULT_STATE):
    import tkinter as tk

    core.ensure_default_config(config_path)
    root = tk.Tk()
    MonitorApp(root, config_path, state_path)
    root.mainloop()


if __name__ == "__main__":
    main()
