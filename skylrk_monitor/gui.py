"""Desktop GUI for the SKYLRK restock monitor (tkinter, stdlib only).

Layout mirrors a typical Shopify Monitor desktop app:
  - header: title, monitoring status, last-check time, settings, start/stop
  - feed: restock alert cards (click product name to open the page)
  - footer: check-interval spinner (seconds), test-notification button

Run:  python3 -m skylrk_monitor gui     (or double-click the packaged app)
Package as a standalone app with PyInstaller (see README / packaging/).
"""

import json
import os
import queue
import threading
import time
import webbrowser
from datetime import datetime
from pathlib import Path

from . import core

SETTINGS_PATH = core.ROOT / "settings.json"  # local only; listed in .gitignore


def load_settings():
    try:
        return json.loads(SETTINGS_PATH.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_settings(data):
    SETTINGS_PATH.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def _rounded_rect(canvas, x1, y1, x2, y2, r, **kw):
    pts = [x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r, x2, y2 - r, x2, y2,
           x2 - r, y2, x1 + r, y2, x1, y2, x1, y2 - r, x1, y1 + r, x1, y1]
    return canvas.create_polygon(pts, smooth=True, **kw)


class RoundedButton:
    """Canvas-drawn pill button with rounded corners (tk.Button is square)."""

    def __init__(self, parent, text, command, bg, fg, font, outline=None, padx=16, pady=7):
        import tkinter as tk

        self.command = command
        self.bg = bg
        self.fg = fg
        self.font = font
        self.outline = outline or bg
        self.text = text
        self.canvas = tk.Canvas(parent, bg=parent.cget("bg"), highlightthickness=0, cursor="hand2")
        self._draw(padx, pady)
        self.canvas.bind("<Button-1>", lambda e: self.command() if self.command else None)

    def _draw(self, padx=16, pady=7):
        import tkinter.font as tkfont

        f = tkfont.Font(font=self.font)
        w = f.measure(self.text) + padx * 2
        h = f.metrics("linespace") + pady * 2
        self.canvas.configure(width=w, height=h)
        self.canvas.delete("all")
        _rounded_rect(self.canvas, 1, 1, w - 1, h - 1, h // 2, fill=self.bg, outline=self.outline)
        self.canvas.create_text(w // 2, h // 2, text=self.text, fill=self.fg, font=self.font)

    def pack(self, **kw):
        self.canvas.pack(**kw)

    def config(self, **kw):
        if "text" in kw:
            self.text = kw["text"]
        if "bg" in kw:
            self.bg = kw["bg"]
            self.outline = kw["bg"]
        self._draw()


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

        # SKYLRK-inspired palette: paper white, ink black, pastel product colors
        self.PAPER = "#B9CFF2"  # SKYLRK site periwinkle sky
        self.SKY_TOP = "#9FBCEB"
        self.SKY_BOTTOM = "#C9DAF6"
        self.INK = "#111111"
        self.MUTED = "#8A8578"
        self.LINE = "#E5E0D5"
        self.ACCENTS = ["#EF9CC2", "#4083C7", "#3BAB46", "#E8D9A8"]  # PASTEL / LAKE / FROG / PAPER
        self._accent_i = 0
        SERIF = "Times New Roman"
        SANS = "Segoe UI"

        root.title("SKYLRK Monitor")
        root.geometry("520x720")
        root.configure(bg=self.PAPER)

        # ----- header -----
        header = tk.Frame(root, bg=self.PAPER)
        header.pack(fill="x")
        brand = tk.Frame(header, bg=self.PAPER)
        brand.pack(side="left", padx=16, pady=(14, 0))
        tk.Label(brand, text="SKYLRK", bg=self.PAPER, fg="white",
                 font=(SANS, 26, "bold")).pack(anchor="w")
        tk.Label(brand, text="R E S T O C K   M O N I T O R", bg=self.PAPER, fg="white",
                 font=(SANS, 8)).pack(anchor="w", pady=(0, 2))
        dots = tk.Frame(brand, bg=self.PAPER)
        dots.pack(anchor="w", pady=(2, 10))
        for c in self.ACCENTS:
            tk.Label(dots, text="●", bg=self.PAPER, fg=c, font=(SANS, 10)).pack(side="left", padx=(0, 3))
        self.btn_settings = RoundedButton(header, "設定", self.open_settings,
                                          bg="white", fg=self.INK, font=(SANS, 10),
                                          outline="white")
        self.btn_settings.pack(side="right", padx=(4, 16), pady=16)
        self.btn_toggle = RoundedButton(header, "開始監測", self.toggle,
                                        bg="white", fg=self.INK, font=(SANS, 11, "bold"))
        self.btn_toggle.pack(side="right", padx=4, pady=16)
        tk.Frame(root, bg=self.LINE, height=1).pack(fill="x")
        status = tk.Frame(root, bg=self.PAPER)
        status.pack(fill="x")
        self.status_label = tk.Label(status, text="● 已停止", bg=self.PAPER, fg="#C0392B",
                                     font=(SANS, 10))
        self.status_label.pack(side="left", padx=16, pady=6)
        self.last_label = tk.Label(status, text="上次檢查 --:--:--", bg=self.PAPER, fg="#33507E",
                                   font=(SANS, 10))
        self.last_label.pack(side="left", padx=6, pady=6)
        tk.Frame(root, bg=self.LINE, height=1).pack(fill="x")

        # ----- feed -----
        feed_wrap = tk.Frame(root, bg=self.PAPER)
        feed_wrap.pack(fill="both", expand=True)
        self.canvas = tk.Canvas(feed_wrap, bg=self.SKY_BOTTOM, highlightthickness=0)
        scroll = ttk.Scrollbar(feed_wrap, orient="vertical", command=self.canvas.yview)
        self.feed = tk.Frame(self.canvas, bg=self.SKY_BOTTOM)
        self.feed.bind("<Configure>", lambda e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self._feed_win = self.canvas.create_window((0, 0), window=self.feed, anchor="nw", width=480)
        self.canvas.configure(yscrollcommand=scroll.set)
        self.canvas.bind("<Configure>", self._draw_sky)
        self.canvas.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")

        # ----- footer -----
        tk.Frame(root, bg=self.LINE, height=1).pack(fill="x")
        footer = tk.Frame(root, bg=self.PAPER)
        footer.pack(fill="x")
        tk.Label(footer, text="檢查間隔", bg=self.PAPER, fg=self.INK).pack(side="left", padx=(16, 4), pady=10)
        self.interval_var = tk.IntVar(value=int(self.settings.get("interval", 30)))
        tk.Spinbox(footer, from_=30, to=3600, increment=5, width=6,
                   textvariable=self.interval_var).pack(side="left", pady=10)
        tk.Label(footer, text="秒", bg=self.PAPER, fg=self.INK).pack(side="left", padx=4, pady=10)
        self.auto_open_var = tk.BooleanVar(value=bool(self.settings.get("auto_open_checkout", True)))
        tk.Checkbutton(footer, text="補貨自動開啟結帳頁", bg=self.PAPER, fg=self.INK,
                       variable=self.auto_open_var,
                       command=self._save_auto_open).pack(side="left", padx=6, pady=10)
        RoundedButton(footer, "測試通知", self.test_notify, bg="white", fg=self.INK,
                      font=(SANS, 10)).pack(side="right", padx=16, pady=10)

        self.add_card("SKYLRK Monitor 已就緒", "按「開始監測」後會依檢查間隔監測 skylrk.com，補貨或上新時在此顯示並通知 Discord。", "")
        self.root.after(200, self._drain_events)

    def _draw_sky(self, event=None):
        """Paint a soft sky gradient with clouds behind the feed (SKYLRK site vibe)."""
        c = self.canvas
        w = max(c.winfo_width(), 480)
        h = max(c.winfo_height(), 400)
        c.delete("sky")
        top = (159, 188, 235)
        bottom = (201, 218, 246)
        steps = 40
        for i in range(steps):
            r = int(top[0] + (bottom[0] - top[0]) * i / steps)
            g = int(top[1] + (bottom[1] - top[1]) * i / steps)
            b = int(top[2] + (bottom[2] - top[2]) * i / steps)
            y0 = h * i / steps
            y1 = h * (i + 1) / steps + 1
            c.create_rectangle(0, y0, w, y1, fill=f"#{r:02x}{g:02x}{b:02x}", outline="", tags="sky")
        clouds = [(0.15, 0.58, 100), (0.60, 0.50, 70), (0.85, 0.66, 120), (0.35, 0.78, 80), (0.72, 0.88, 90), (0.10, 0.92, 70)]
        for fx, fy, s in clouds:
            cx, cy = w * fx, h * fy
            for dx, dy, r in [(-0.5, 0.1, 0.55), (0, -0.15, 0.8), (0.5, 0.1, 0.6), (0.15, 0.2, 0.7)]:
                c.create_oval(cx + dx * s - r * s / 2, cy + dy * s - r * s / 3,
                              cx + dx * s + r * s / 2, cy + dy * s + r * s / 3,
                              fill="white", outline="", tags="sky")
        import random

        rng = random.Random(42)
        for _ in range(500):
            x, y = rng.uniform(0, w), rng.uniform(0, h)
            shade = rng.choice(["#FFFFFF", "#8FB0E4", "#D6E4FA"])
            c.create_oval(x, y, x + 1.5, y + 1.5, fill=shade, outline="", tags="sky")
        c.tag_lower("sky")
        c.itemconfigure(self._feed_win, width=w - 4)

    # ---------- cards ----------
    def add_card(self, title, body, url=""):
        tk = self.tk
        accent = self.ACCENTS[self._accent_i % len(self.ACCENTS)]
        self._accent_i += 1
        card = tk.Canvas(self.feed, bg=self.SKY_BOTTOM, highlightthickness=0)
        card.pack(fill="x", padx=16, pady=6)
        inner = tk.Frame(card, bg="white")
        win_id = card.create_window(14, 4, window=inner, anchor="nw", width=440)
        tk.Label(inner, text=title, bg="white", fg=self.INK,
                 font=("Times New Roman", 13, "bold"),
                 anchor="w").pack(fill="x", padx=12, pady=(10, 2))
        lbl = tk.Label(inner, text=body, bg="white", anchor="w", justify="left",
                       wraplength=420, fg="#4083C7" if url else "#444444",
                       cursor="hand2" if url else "")
        lbl.pack(fill="x", padx=12, pady=(0, 10))
        if url:
            lbl.bind("<Button-1>", lambda e, u=url: webbrowser.open(u))
        inner.update_idletasks()
        h = inner.winfo_reqheight() + 8
        card.configure(height=h)
        _rounded_rect(card, 1, 1, 463, h - 1, 14, fill="white", outline=self.LINE)
        card.create_rectangle(8, 12, 12, h - 12, fill=accent, outline="")
        card.tag_raise(win_id)
        self.canvas.yview_moveto(1.0)

    # ---------- monitoring ----------
    def webhook(self):
        return (self.settings.get("webhook_url") or os.environ.get("DISCORD_WEBHOOK_URL", "")).strip()

    def toggle(self):
        if self.thread and self.thread.is_alive():
            self.stop_flag.set()
            self.btn_toggle.config(text="開始監測", bg="white")
            self.status_label.config(text="● 已停止", fg="#C0392B")
        else:
            self.stop_flag.clear()
            self.thread = threading.Thread(target=self._loop, daemon=True)
            self.thread.start()
            self.btn_toggle.config(text="停止", bg="#C0392B")
            self.status_label.config(text="● 監測中", fg="#3BAB46")

    def _loop(self):
        while not self.stop_flag.is_set():
            lines = []
            try:
                config = core.load_config(self.config_path)
                state = core.load_json(self.state_path, {})
                state = core.check_once(config, state, self.webhook(), log=lines.append)
                core.save_json(self.state_path, state)
            except Exception as e:  # noqa: BLE001
                lines.append(f"錯誤：{e}")
            self.events.put(("checked", datetime.now().strftime("%H:%M:%S")))
            for line in lines:
                s = line.strip()
                if s.startswith("RESTOCK_EVENT "):
                    parts = s.split(" ", 4)
                    if len(parts) == 5:
                        self.events.put(("restock", (parts[1], parts[2], parts[3], parts[4])))
                elif s.startswith("NEW_EVENT "):
                    parts = s.split(" ", 3)
                    if len(parts) == 4:
                        self.events.put(("new", (parts[1], parts[2], "1", parts[3])))
            interval = max(30, int(self.interval_var.get()))
            self.settings["interval"] = interval
            save_settings(self.settings)
            self.stop_flag.wait(interval)

    def _drain_events(self):
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "checked":
                    self.last_label.config(text=f"上次檢查 {payload}")
                elif kind in ("restock", "new"):
                    handle, vid, qty, title = payload
                    store = core.load_config(self.config_path).get("store", "skylrk.com")
                    cart_url = f"https://{store}/cart/{vid}:{qty}?checkout" if vid != "-" else f"https://{store}/products/{handle}"
                    label = "補貨通知" if kind == "restock" else "上新通知"
                    body = f"{title}\n點此開啟結帳頁（已加入購物車）"
                    self.add_card(f"{label}　{store}", body, cart_url)
                    if self.auto_open_var.get():
                        webbrowser.open(cart_url)
                elif kind == "info":
                    self.add_card("Shopify Monitor", payload, "")
        except queue.Empty:
            pass
        self.root.after(200, self._drain_events)

    # ---------- actions ----------
    def _save_auto_open(self):
        self.settings["auto_open_checkout"] = bool(self.auto_open_var.get())
        save_settings(self.settings)

    def test_notify(self):
        hook = self.webhook()
        if not hook:
            self.add_card("測試通知", "尚未設定 Discord Webhook，請到「設定」貼上 Webhook URL。", "")
            return

        def work():
            try:
                ok = core.send_status_discord(hook, "skylrk.com", ["測試通知：監測程式運作正常。"], title="測試通知")
                msg = "☑ 測試通知已送到 Discord" if ok else "測試通知失敗（Webhook 回應異常）"
            except Exception as e:  # noqa: BLE001
                msg = f"測試通知失敗：{e}"
            self.events.put(("info", msg))

        threading.Thread(target=work, daemon=True).start()

    def open_settings(self):
        tk = self.tk
        win = tk.Toplevel(self.root)
        win.title("設定")
        win.geometry("460x440")
        win.configure(bg=self.PAPER)
        tk.Label(win, text="SKYLRK", bg=self.PAPER, fg="white",
                 font=("Segoe UI", 18, "bold")).pack(anchor="w", padx=14, pady=(12, 0))
        tk.Label(win, text="Discord Webhook URL（只存在本機 settings.json）", bg=self.PAPER, fg=self.INK).pack(anchor="w", padx=14, pady=(10, 2))
        hook_var = tk.StringVar(value=self.settings.get("webhook_url", ""))
        tk.Entry(win, textvariable=hook_var, width=56).pack(padx=14)

        tk.Label(win, text="監測商品（handle）", bg=self.PAPER, fg=self.INK).pack(anchor="w", padx=14, pady=(14, 2))
        listbox = tk.Listbox(win, height=8, bg="white", highlightbackground=self.LINE, highlightthickness=1)
        listbox.pack(fill="x", padx=14)

        def refresh():
            listbox.delete(0, "end")
            for t in core.load_config(self.config_path)["targets"]:
                listbox.insert("end", t["handle"] + (f"（{t['label']}）" if t.get("label") else ""))

        refresh()
        add_var = tk.StringVar()
        row = tk.Frame(win, bg=self.PAPER)
        row.pack(fill="x", padx=14, pady=6)
        tk.Entry(row, textvariable=add_var, width=38).pack(side="left")
        tk.Label(win, text="貼上商品頁網址（/products/...）或 handle", bg=self.PAPER, fg=self.MUTED).pack(anchor="w", padx=14)

        def do_add():
            from tkinter import messagebox

            config = core.load_config(self.config_path)
            try:
                added = core.add_target(config, add_var.get())
            except ValueError:
                messagebox.showwarning(
                    "無法新增",
                    "這不是商品頁網址。請貼商品頁連結（例如 https://skylrk.com/products/in-ear-wired-earbuds-2）或商品 handle，商店首頁網址不行。",
                    parent=win,
                )
                return
            if added:
                core.save_json(self.config_path, config)
            else:
                messagebox.showinfo("已在清單中", "這個商品已經在監測清單裡了。", parent=win)
            add_var.set("")
            refresh()

        def do_remove():
            sel = listbox.curselection()
            if not sel:
                return
            handle = listbox.get(sel[0]).split("（")[0]
            config = core.load_config(self.config_path)
            if core.remove_target(config, handle):
                core.save_json(self.config_path, config)
            refresh()

        def do_save():
            self.settings["webhook_url"] = hook_var.get().strip()
            save_settings(self.settings)
            win.destroy()

        RoundedButton(row, "新增", do_add, bg="white", fg=self.INK, font=("Segoe UI", 10)).pack(side="left", padx=4)
        RoundedButton(row, "移除選取", do_remove, bg=self.PAPER, fg=self.INK, font=("Segoe UI", 10), outline=self.INK).pack(side="left", padx=4)
        RoundedButton(win, "儲存設定", do_save, bg="white", fg=self.INK, font=("Segoe UI", 10)).pack(pady=14)


def main(config_path=core.DEFAULT_CONFIG, state_path=core.DEFAULT_STATE):
    import tkinter as tk

    core.ensure_default_config(config_path)
    root = tk.Tk()
    MonitorApp(root, config_path, state_path)
    root.mainloop()


if __name__ == "__main__":
    main()
