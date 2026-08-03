"""Daily-usage alerting for Claude Monitor.

The tray/overlay show live usage, but nothing pings you when a day's burn runs
away unattended. This watches the weekly ("7-day") utilization % and sends a
Telegram alert when *today's* usage crosses a budget — the first time it passes
``daily_alert_pct`` (default 20%), then again at each ``daily_alert_step`` above
that (25, 30, 35 …). Each threshold fires once per local day.

"Today's usage" is a delta, because ``weekly_pct`` is cumulative over the week:
    today = weekly_pct_now − weekly_pct_at_local_midnight
The midnight baseline is captured on the first sample of each local day and
persisted, so a restart mid-day neither re-baselines nor re-fires. If the 7-day
window resets mid-day (weekly_pct drops sharply), the baseline re-arms so the
rest of the day is measured from the new floor.

Delivery is a plain POST to the local instar server's ``/attention`` endpoint
using stdlib urllib — no extra dependency, matching fetcher.py. /attention is
used rather than a direct Telegram send because the servers run --no-telegram
(the lifeline forwards), which leaves /telegram/reply hanging. Every failure is
swallowed and logged; an alert must never crash the fetch loop it rides on.
"""

import json
import threading
import urllib.error
import urllib.request
from datetime import date

# A drop this many points below the baseline means the weekly window reset
# (utilization fell back toward 0), not intra-day polling noise → re-baseline.
_RESET_DROP = 10.0


class DailyUsageAlerter:
    def __init__(self, config, state_path):
        self.config = config
        self.state_path = state_path
        self.label = (config.get("label") or "").strip() or "Claude"
        self.first_pct = float(config.get("daily_alert_pct", 20))
        self.step = max(1.0, float(config.get("daily_alert_step", 5)))
        self.server = (config.get("instar_server") or "http://localhost:4040").rstrip("/")
        self.token = config.get("instar_token") or ""
        self._safe_label = "".join(c if c.isalnum() else "_" for c in self.label) or "default"
        self._state = self._load_state()

    # ── State ────────────────────────────────────────────────────────────────

    def _load_state(self):
        try:
            with open(self.state_path) as f:
                s = json.load(f)
            # fired thresholds persist as a list; normalise to a set of floats
            s["fired"] = set(float(t) for t in s.get("fired", []))
            return s
        except (OSError, ValueError):
            return {"date": None, "baseline": None, "fired": set()}

    def _save_state(self):
        try:
            with open(self.state_path, "w") as f:
                json.dump(
                    {
                        "date": self._state["date"],
                        "baseline": self._state["baseline"],
                        "fired": sorted(self._state["fired"]),
                    },
                    f,
                    indent=2,
                )
        except OSError:
            pass

    # ── Thresholds ───────────────────────────────────────────────────────────

    def _thresholds(self):
        t = self.first_pct
        out = []
        while t <= 100:
            out.append(t)
            t += self.step
        return out

    # ── Callback (registered with the fetcher) ───────────────────────────────

    def on_data(self, data):
        try:
            self._handle(data)
        except Exception as e:  # never let an alert break the fetch loop
            self._log(f"alert error: {e}")

    def _handle(self, data):
        wk = data.get("weekly_pct")
        if wk is None:
            return
        wk = float(wk)
        today = date.today().isoformat()
        st = self._state

        # New local day → reset baseline + fired thresholds.
        if st["date"] != today:
            st["date"] = today
            st["baseline"] = wk
            st["fired"] = set()
            self._save_state()
            return

        # First valid sample of the day (baseline was never set).
        if st["baseline"] is None:
            st["baseline"] = wk
            self._save_state()
            return

        # Weekly window reset mid-day → re-arm from the new floor.
        if wk < st["baseline"] - _RESET_DROP:
            st["baseline"] = wk
            st["fired"] = set()
            self._save_state()
            return

        delta = wk - st["baseline"]
        crossed = [t for t in self._thresholds() if delta >= t and t not in st["fired"]]
        if not crossed:
            return

        # Fire once for the highest newly-crossed threshold; mark all crossed as
        # fired so a jump (18% → 33% in one poll) sends one message, not three.
        for t in crossed:
            st["fired"].add(t)
        self._save_state()
        self._alert(max(crossed), wk, delta)

    # ── Delivery ─────────────────────────────────────────────────────────────

    def _alert(self, threshold, wk, delta):
        title = f"⚠️ {self.label} quota: {delta:.0f}% used today"
        summary = (
            f"{self.label} has used {delta:.0f}% of the weekly quota so far today "
            f"(crossed the {threshold:.0f}% mark); weekly total is now {wk:.0f}%. "
            f"Check what's running if this wasn't expected."
        )
        if not self.token:
            self._log(f"[no token, not sent] {summary}")
            return
        # Deterministic id → a retry after a transient failure dedupes instead of
        # double-posting the same threshold.
        item_id = f"daily-quota-{self._safe_label}-{self._state['date']}-{int(threshold)}"
        payload = {
            "id": item_id,
            "title": title,
            "summary": summary,
            # Uppercase: the current server normalises aliases, but newer instar
            # builds validate against URGENT/HIGH/NORMAL/LOW strictly and 400 on
            # "high". HIGH is accepted by both. Never coalesced; buzzes the phone.
            "priority": "HIGH",
            "source": "claude-monitor",
            "category": "quota",
        }
        # Send off the fetcher thread — the /attention tone gate can take ~20s and
        # must never stall the poll loop this callback rides on.
        threading.Thread(target=self._post_attention, args=(payload,), daemon=True).start()

    def _post_attention(self, payload):
        url = f"{self.server}/attention"
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.token}",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=40) as resp:
                code = resp.getcode()
                resp.read()
            self._log(f"[sent {code}] {payload['id']}: {payload['summary']}")
        except (urllib.error.URLError, OSError) as e:
            self._log(f"[send failed: {e}] {payload['id']}")

    def _log(self, line):
        try:
            logp = self.state_path.parent / "alerts.log"
            with open(logp, "a") as f:
                f.write(f"{date.today().isoformat()} {line}\n")
        except OSError:
            pass
