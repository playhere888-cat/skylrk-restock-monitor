"""Command-line interface for the SKYLRK restock monitor program."""

import argparse
import os
import sys
import time

from . import core


def _webhook():
    return os.environ.get("DISCORD_WEBHOOK_URL", "").strip()


def main(argv=None):
    parser = argparse.ArgumentParser(prog="skylrk-monitor", description="SKYLRK (Shopify) 補貨監測程式")
    parser.add_argument("--config", default=str(core.DEFAULT_CONFIG), help="config.json 路徑")
    parser.add_argument("--state", default=str(core.DEFAULT_STATE), help="state.json 路徑")
    sub = parser.add_subparsers(dest="cmd")

    sub.add_parser("check", help="檢查一次庫存（GitHub Actions 預設動作）")
    p_watch = sub.add_parser("watch", help="本機持續監測")
    p_watch.add_argument("--interval", type=int, default=60, help="檢查間隔秒數（預設 60）")
    sub.add_parser("status", help="顯示目前監測目標的即時庫存")
    sub.add_parser("list", help="列出監測目標")
    p_add = sub.add_parser("add", help="新增監測商品（網址或 handle）")
    p_add.add_argument("target")
    p_add.add_argument("--label", default=None, help="顯示標籤，例如顏色名")
    p_rm = sub.add_parser("remove", help="移除監測商品")
    p_rm.add_argument("target")
    sub.add_parser("test-notify", help="發一則測試訊息到 Discord / Telegram")
    p_hist = sub.add_parser("history", help="顯示最近的補貨 / 上新 / 價格變動紀錄")
    p_hist.add_argument("-n", type=int, default=30, help="顯示筆數（預設 30）")
    p_tg = sub.add_parser("telegram-chat-id", help="偵測 Telegram Chat ID（先對 Bot 傳一則訊息）")
    p_tg.add_argument("--token", default=None, help="Bot Token（預設讀 TELEGRAM_BOT_TOKEN）")
    p_serve = sub.add_parser("serve", help="啟動本機網頁介面")
    p_serve.add_argument("--port", type=int, default=8765)
    sub.add_parser("gui", help="啟動桌面 GUI 程式（Shopify Monitor 視窗）")

    args = parser.parse_args(argv)
    cmd = args.cmd or "check"
    config = core.load_config(args.config)

    if cmd == "check":
        core.run_check(args.config, args.state)
    elif cmd == "watch":
        interval = max(5, args.interval)
        if interval != args.interval:
            print(f"間隔太短，改用 {interval} 秒（避免被商店限流）。")
        print(f"Watching every {interval}s. Ctrl+C to stop.")
        try:
            while True:
                factor = 1
                try:
                    state = core.run_check(args.config, args.state)
                    factor = core.backoff_factor(state)
                    if factor > 1:
                        print(f"被商店限流（429），下一輪間隔暫時放慢為 {interval * factor} 秒")
                except Exception as e:  # noqa: BLE001 - one bad round must not stop monitoring
                    print(f"檢查失敗（下一輪重試）：{e}")
                time.sleep(interval * factor)
        except KeyboardInterrupt:
            print("Stopped.")
    elif cmd == "status":
        update = core.check_for_update()
        if update:
            print(f"有新版程式 v{update['version']} 可下載（目前 v{core.APP_VERSION}）：{update['url']}")
        for r in core.status_rows(config):
            if "error" in r:
                print(f"{r['handle']}: 查詢失敗 {r['error']}")
            else:
                print(f"{r['product']} / {r['label']}: {'有貨' if r['available'] else '缺貨'}  {r['price']}  {r['url']}")
    elif cmd == "list":
        for t in config["targets"]:
            print(f"- {t['handle']}" + (f"（{t['label']}）" if t.get("label") else ""))
    elif cmd == "add":
        try:
            added = core.add_target(config, args.target, args.label)
        except ValueError as e:
            sys.exit(str(e))
        if added:
            core.save_json(args.config, config)
            print(f"已加入監測：{core.parse_handle(args.target)}")
        else:
            print("這個商品已在監測清單中")
    elif cmd == "remove":
        try:
            removed = core.remove_target(config, args.target)
        except ValueError as e:
            sys.exit(str(e))
        if removed:
            core.save_json(args.config, config)
            print(f"已移除：{core.parse_handle(args.target)}")
        else:
            print("清單中沒有這個商品")
    elif cmd == "test-notify":
        hook = _webhook()
        tg = core.telegram_from_env()
        if not hook and not tg:
            sys.exit("請設定 DISCORD_WEBHOOK_URL，或 TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID")
        text = ["這是一則測試訊息，監測程式運作正常。"]
        all_ok = True
        if hook:
            ok = core.send_status_discord(hook, config["store"], text, title="測試通知")
            print("Discord:", "sent" if ok else "failed")
            all_ok &= ok
        if tg:
            ok = core.send_status_telegram(tg, config["store"], text, title="測試通知")
            print("Telegram:", "sent" if ok else "failed")
            all_ok &= ok
        if not all_ok:
            sys.exit(1)
    elif cmd == "history":
        names = {"restock": "補貨", "new": "上新", "price": "價格"}
        events = core.read_event_log(core.DEFAULT_EVENT_LOG, limit=max(1, args.n))
        if not events:
            print("尚無紀錄")
        for ev in events:
            extra = ""
            if ev.get("kind") == "price":
                extra = f"  {core.fmt_price(ev.get('old_price'))} -> {core.fmt_price(ev.get('price'))}"
            elif ev.get("label"):
                extra = f" / {ev['label']}"
            print(f"{ev.get('time', '')[:19]}  [{names.get(ev.get('kind'), ev.get('kind'))}]  {ev.get('title') or ev.get('handle')}{extra}")
    elif cmd == "telegram-chat-id":
        token = args.token or os.environ.get("TELEGRAM_BOT_TOKEN", "")
        chat = core.telegram_detect_chat_id(token)
        if not chat:
            sys.exit("找不到：請確認 Token 正確，並先在 Telegram 對 Bot 傳一則訊息（例如 /start）")
        print(chat)
    elif cmd == "serve":
        from .web import serve
        serve(args.config, args.state, port=args.port)
    elif cmd == "gui":
        from .gui import main as gui_main
        gui_main(args.config, args.state)


if __name__ == "__main__":
    main()
