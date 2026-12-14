"""Desktop GUI for Restock Radar (tkinter, stdlib only).

Monitors any number of Shopify stores:
  - header: name, monitoring status, last-check time, settings, start/stop
  - feed: restock / 上新 / price cards (click to open checkout or product page)
  - footer: check interval, auto-open-checkout toggle, history, test notification
  - settings: notification channels (Discord / Telegram) and a store & product
    manager (paste a product URL from any Shopify shop; presets one click away)

Run:  python3 -m skylrk_monitor gui     (or double-click the packaged app)
"""

import json
import os
import queue
import re
import threading
import webbrowser
from datetime import datetime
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
KIND_COLORS = {"restock": GREEN, "new": AMBER, "price": ORANGE, "warn": RED, "info": BLUE}
SANS = "Segoe UI"


def load_settings():
    core.migrate_legacy_file("settings.json")
    try:
        return json.loads(SETTINGS_PATH.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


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
        self.thread = None
        self._cards = []
        self._limited_shown = False

        root.title(core.APP_NAME)
        root.geometry("540x740")
        root.configure(bg=BG)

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
        self.canvas.bind("<Configure>", lambda e: self.canvas.itemconfigure(
            self._feed_win, width=max(e.width - 4, 480)))
        self.canvas.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")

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
        self.auto_open_var = tk.BooleanVar(value=bool(self.settings.get("auto_open_checkout", True)))
        tk.Checkbutton(footer, text="補貨自動開結帳頁", bg=BG, fg=INK, activebackground=BG,
                       variable=self.auto_open_var,
                       command=self._save_auto_open).pack(side="left", padx=6, pady=10)
        _btn(footer, "測試通知", self.test_notify).pack(side="right", padx=(4, 16), pady=10)
        _btn(footer, "紀錄", self.open_history).pack(side="right", padx=4, pady=10)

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
        self._update_shown = None
        self.root.after(1500, self._check_update_async)

    # ---------- helpers ----------
    def _refresh_store_count(self):
        cfg = core.load_config(self.config_path)
        n_targets = sum(len(st["targets"]) for st in cfg["stores"])
        self.stores_label.config(text=f"Shopify 補貨・上新・降價監測　｜　{len(cfg['stores'])} 家商店・{n_targets} 件商品")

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
    def add_card(self, title, body, url="", kind="info"):
        tk = self.tk
        accent = KIND_COLORS.get(kind, BLUE)
        card = tk.Frame(self.feed, bg=CARD, highlightbackground=LINE, highlightthickness=1)
        card.pack(fill="x", padx=14, pady=5)
        tk.Frame(card, bg=accent, width=4).pack(side="left", fill="y")
        inner = tk.Frame(card, bg=CARD)
        inner.pack(side="left", fill="both", expand=True)
        top = tk.Frame(inner, bg=CARD)
        top.pack(fill="x", padx=12, pady=(8, 0))
        tk.Label(top, text=title, bg=CARD, fg=INK, font=(SANS, 11, "bold"), anchor="w").pack(side="left")
        tk.Label(top, text=datetime.now().strftime("%H:%M:%S"), bg=CARD, fg=MUTED,
                 font=(SANS, 9)).pack(side="right")
        lbl = tk.Label(inner, text=body, bg=CARD, anchor="w", justify="left", wraplength=440,
                       fg=BLUE if url else "#374151", cursor="hand2" if url else "")
        lbl.pack(fill="x", padx=12, pady=(2, 10))
        if url:
            lbl.bind("<Button-1>", lambda e, u=url: webbrowser.open(u))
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

    def _loop(self):
        while not self.stop_flag.is_set():
            lines = []
            backoff = 1
            try:
                config = core.load_config(self.config_path)
                state = core.load_json(self.state_path, {})
                state = core.check_all(config, state, self.webhook(), log=lines.append,
                                       telegram=self.telegram(), event_log=core.DEFAULT_EVENT_LOG)
                core.save_json(self.state_path, state)
                backoff = core.backoff_factor(state)
                self.events.put(("health", dict(state.get("_health") or {}, backoff=backoff)))
            except Exception as e:  # noqa: BLE001
                lines.append(f"錯誤：{e}")
            try:
                self.events.put(("checked", datetime.now().strftime("%H:%M:%S")))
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
                    elif s.startswith("PRICE_EVENT "):
                        parts = s.split(" ", 6)
                        if len(parts) == 7:
                            self.events.put(("price", tuple(parts[1:])))
                    elif s.startswith("錯誤"):
                        round_failed = True
                self.events.put(("round", not round_failed))
                interval = self._interval  # plain attr: tk vars are not thread-safe
                if self.settings.get("interval") != interval:
                    self.settings["interval"] = interval
                    save_settings(self.settings)
            except Exception as e:  # noqa: BLE001 - never let the worker die silently
                self.events.put(("error", f"監測執行緒錯誤：{e}"))
            # Only when *every* store is rate limited does the whole loop slow down;
            # a single limited store cools down on its own inside check_all.
            self.stop_flag.wait(self._interval * backoff)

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
                    self.last_label.config(text=f"上次檢查 {payload}")
                elif kind == "round":
                    if not payload:
                        self.add_card("檢查錯誤", "這一輪檢查發生錯誤，監測仍在重試。", kind="warn")
                elif kind == "health":
                    self._show_health(payload)
                elif kind in ("restock", "new"):
                    store, handle, vid, qty, title = payload
                    has_vid = vid not in ("-", "None", "")
                    url = f"https://{store}/cart/{vid}:{qty}?checkout" if has_vid else f"https://{store}/products/{handle}"
                    label = "補貨通知" if kind == "restock" else "上新通知"
                    body = f"{title}\n" + ("點此開啟結帳頁（已加入購物車）" if has_vid else "點此開啟商品頁")
                    self.add_card(f"{label}　{store}", body, url, kind=kind)
                    if self.auto_open_var.get() and has_vid:
                        webbrowser.open(url)
                elif kind == "price":
                    store, handle, vid, old, new, title = payload
                    try:
                        drop = int(new) < int(old)
                        change = f"{core.fmt_price(int(old))} → {core.fmt_price(int(new))}"
                    except ValueError:
                        drop, change = True, ""
                    self.add_card(f"{'降價' if drop else '漲價'}通知　{store}",
                                  f"{title}\n{change}\n點此開啟商品頁",
                                  f"https://{store}/products/{handle}?variant={vid}", kind="price")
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
        tk.Label(win, text="最近 200 筆補貨 / 上新 / 價格變動（存在本機 events.log，雙擊開商品頁）",
                 bg=BG, fg=INK).pack(anchor="w", padx=14, pady=(12, 4))
        box = tk.Listbox(win, bg="white", highlightthickness=1, highlightbackground=LINE, font=(SANS, 10))
        box.pack(fill="both", expand=True, padx=14, pady=(0, 14))
        urls = []
        names = {"restock": "補貨", "new": "上新", "price": "價格"}
        for ev in core.read_event_log(core.DEFAULT_EVENT_LOG, limit=200):
            try:
                t = datetime.fromisoformat(ev.get("time", "")).astimezone().strftime("%m/%d %H:%M")
            except ValueError:
                t = "--"
            kind = ev.get("kind")
            title = ev.get("title") or ev.get("handle") or ""
            extra = ""
            if kind == "price" and ev.get("old_price") is not None:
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
        self.settings["auto_open_checkout"] = bool(self.auto_open_var.get())
        save_settings(self.settings)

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
    def open_settings(self):
        tk = self.tk
        from tkinter import messagebox, ttk

        existing = getattr(self, "_settings_win", None)
        if existing is not None and existing.winfo_exists():
            existing.lift()
            existing.focus_set()
            return
        win = tk.Toplevel(self.root)
        self._settings_win = win
        win.title("設定")
        win.geometry("560x620")
        win.configure(bg=BG)
        nb = ttk.Notebook(win)
        nb.pack(fill="both", expand=True, padx=10, pady=10)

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
        store_box = tk.Listbox(lists, exportselection=False, bg="white", highlightthickness=1,
                               highlightbackground=LINE)
        store_box.grid(row=1, column=0, sticky="nsew")
        prod_box = tk.Listbox(lists, exportselection=False, bg="white", highlightthickness=1,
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
            st = selected_store(cfg)
            if st:
                idx = state["stores"].index(st["id"])
                store_box.selection_clear(0, "end")
                store_box.selection_set(idx)
                for t in st["targets"]:
                    prod_box.insert("end", t["handle"] + (f"（{t['label']}）" if t.get("label") else ""))
                kw_var.set(", ".join(st.get("keywords", [])))
                ex_var.set(", ".join(st.get("exclude_keywords", [])))
                watch_var.set(bool(st.get("watch_new", True)))
                price_var.set(next((t for t, v in price_modes if v == st.get("price_alerts")), price_modes[0][0]))
            self._refresh_store_count()

        def on_select(_e=None):
            sel = store_box.curselection()
            if sel:
                save_store_opts(quiet=True)
                state["sel"] = state["stores"][sel[0]]
                refresh()

        store_box.bind("<<ListboxSelect>>", on_select)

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
                    added = core.add_target(cfg, text, store=sel_domain)
                    st = core.get_store(cfg, core.normalize_domain(text)) if sel_domain is None else core.get_store(cfg, sel_domain)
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
            if st:
                self._probe_store_async(st["domain"], win)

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
        _btn(actions, "儲存商店設定", lambda: (save_store_opts(), refresh()), primary=True).pack(side="right")
        refresh()

        # ===== tab 2: notifications =====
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
            save_store_opts(quiet=True)
            win.destroy()

        _btn(ntab, "儲存通知設定", do_save, primary=True).pack(pady=18)
        win.protocol("WM_DELETE_WINDOW", lambda: (save_store_opts(quiet=True), win.destroy()))

    def _probe_store_async(self, domain, parent):
        """Tell the user right away if a newly added shop is not a reachable Shopify store."""
        def work():
            try:
                core._fetch_json(f"https://{domain}/products.json?limit=1", retries=1)
                return
            except Exception as e:  # noqa: BLE001
                code = getattr(e, "code", None)
                if code == 404:
                    msg = f"{domain} 看起來不是 Shopify 商店（找不到 /products.json），可能無法監測。"
                elif code in (401, 403, 430):
                    msg = f"{domain} 擋住了自動查詢（{code}），這家店可能無法監測。"
                elif code == 429:
                    msg = f"{domain} 暫時限流（429），稍後會自動重試。"
                else:
                    msg = f"暫時連不到 {domain}：{e}"
            self.events.put(("error", msg))

        threading.Thread(target=work, daemon=True).start()


def main(config_path=core.DEFAULT_CONFIG, state_path=core.DEFAULT_STATE):
    import tkinter as tk

    core.ensure_default_config(config_path)
    root = tk.Tk()
    MonitorApp(root, config_path, state_path)
    root.mainloop()


if __name__ == "__main__":
    main()
