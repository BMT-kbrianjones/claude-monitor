import argparse
from pathlib import Path

import config as cfg_module
from fetcher import UsageFetcher
from overlay import Overlay
from tray import TrayIcon


def main():
    parser = argparse.ArgumentParser(description="Claude usage overlay")
    parser.add_argument("--config", metavar="PATH",
                        help="path to a config.json (run multiple instances, one per account)")
    args = parser.parse_args()

    config = cfg_module.load(args.config)
    fetcher = UsageFetcher(config)

    # Daily-usage Telegram alerting (opt-in). State lives next to the config so
    # each instance's baseline/fired thresholds are isolated and survive restarts.
    if config.get("daily_alert_enabled") and config.get("instar_token"):
        from alerts import DailyUsageAlerter
        cfg_path = Path(args.config) if args.config else (Path(__file__).parent / "config.json")
        label = (config.get("label") or "default").strip() or "default"
        safe = "".join(c if c.isalnum() else "_" for c in label)
        state_path = cfg_path.parent / f"alert_state_{safe}.json"
        fetcher.add_callback(DailyUsageAlerter(config, state_path).on_data)
    overlay = Overlay(fetcher, config)   # starts hidden unless overlay_visible
    tray = TrayIcon(fetcher, config, overlay)
    overlay.on_quit = tray.icon.stop     # overlay's own Quit also removes the tray icon
    tray.start()
    overlay.run()


if __name__ == "__main__":
    main()
