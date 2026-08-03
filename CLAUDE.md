# claude-monitor — deployment notes (Brian's fork)

Operational notes for **this fork's** live deployment. Not upstream-facing: the
upstream repo is `talyn-dev/claude-monitor` and knows nothing about any of this.
Keep it off the branch behind PR #1.

## Where it actually runs

The app runs on **Windows**, not in WSL. WSL holds the git clone; Windows holds
the copy that executes.

| | Path |
|---|---|
| Git clone (edit here) | `~/agents/neo/workspace/claude-monitor` (WSL) |
| Live app (deploy here) | `C:\Users\bjones\claude-monitor\` → `/mnt/c/Users/bjones/claude-monitor/` from WSL |
| Interpreter | `C:\Users\bjones\AppData\Local\Programs\Python\Python312\pythonw.exe` |

Two instances run, one per Claude **subscription** (quota is per-subscription,
not per-directory): `config-neo.json` (Brian's personal account) and
`config-sam.json` (the SkySwitch account). They are otherwise the same code.

Deploying = copying changed `.py` files into the Windows folder. There is no
build step and no git checkout on the Windows side, so **the Windows copy can
silently drift from the repo** — diff before you copy:

```bash
cd ~/agents/neo/workspace/claude-monitor
for f in *.py; do diff -q "$f" "/mnt/c/Users/bjones/claude-monitor/$f"; done
cp alerts.py config.py main.py /mnt/c/Users/bjones/claude-monitor/
```

`config-*.json` live **only** on Windows and are gitignored — they hold real
session keys and the instar auth token. Never copy one into the repo.

## Starting, stopping, autostart

Launch is `pythonw main.py --config config-<agent>.json`; `run-neo.bat` /
`run-sam.bat` wrap that. Autostart at login is **two `.vbs` in the Startup
folder**:

```
C:\Users\bjones\AppData\Roaming\Microsoft\Windows\Start Menu\Programs\Startup\ClaudeMon-{neo,sam}.vbs
```

Each `WScript.Shell.Run`s the absolute `pythonw.exe` + absolute `main.py` with
window style `0` (hidden, no console flash).

`setup-tasks.bat` in the repo is a **dead end** — its `schtasks /sc onlogon`
needs elevation and fails with "Access is denied". Neither `ClaudeMon-Neo` nor
`ClaudeMon-Sam` exists as a scheduled task. The Startup folder is the working
no-admin autostart. Don't re-litigate this.

Restart both from WSL via PowerShell:

```bash
/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe -NoProfile -Command "
Get-CimInstance Win32_Process -Filter \"Name like 'python%'\" |
  Where-Object { \$_.CommandLine -like '*claude-monitor*' } |
  ForEach-Object { Stop-Process -Id \$_.ProcessId -Force }
Start-Sleep -Seconds 2
Start-Process -FilePath 'C:\Users\bjones\claude-monitor\run-neo.bat' -WindowStyle Hidden
Start-Process -FilePath 'C:\Users\bjones\claude-monitor\run-sam.bat' -WindowStyle Hidden
"
```

### The Windows session boundary

A WSL-spawned process **cannot join Brian's interactive desktop session**, so
anything that must paint a tray icon has to be launched in-session. `cmd.exe /c
start` and `wscript` from WSL fail with "Access is denied" or attach to nothing.
`Start-Process` from PowerShell (above) does work. The tray/Tkinter render is the
one layer that cannot be verified from WSL — verify the *data* path instead
(logs, state files, HTTP status codes) and let Brian confirm pixels.

## Daily-usage alerting

`alerts.py` — fires when one day burns too much of the weekly quota. Tracks
`weekly_pct` minus its value at local midnight; alerts at `daily_alert_pct`
(20%), then each `daily_alert_step` (+5%). Once per threshold per local day; a
day under the first threshold is silent. Baseline + fired thresholds persist to
`alert_state_<Label>.json` next to the config, so a mid-day restart neither
re-baselines nor re-fires.

Enable per instance in `config-<agent>.json`:

```json
"daily_alert_enabled": true,
"instar_server": "http://localhost:4040",
"instar_token": "<samwise server authToken>"
```

The token is `authToken` from `/home/bjones/claude/instar/.instar/config.json`.
Read it file-to-file. Never echo it into a chat, a log, or Telegram.

### Delivery constraints — do not "simplify" these

- **Delivery is `POST /attention`, never a direct Telegram send.** Both instar
  servers run `--no-telegram` (the lifeline forwards), which leaves
  `/telegram/reply` and `/telegram/post-update` **hanging**, not erroring.
  `/attention` is the one working pipe. The obvious-looking fix is the broken one.
- **Both agents report through samwise's server on 4040.** Neo's server (4041)
  has no Telegram and no `authToken`, so it cannot reach Brian at all; its
  `/attention` returns `503 Telegram not configured`. Neo's alerts are just
  labeled `"neo"` and sent to 4040.
- **`priority` must be uppercase `HIGH`.** The build currently on 4040 (Jul 3
  shadow-install) normalizes lowercase aliases, but newer instar builds validate
  strictly against `URGENT/HIGH/NORMAL/LOW` and `400` on `"high"`. Uppercase
  works on both; lowercase is a time bomb that fails the day 4040 is updated.
- **Sends run on a daemon thread.** The `/attention` tone gate can take ~20s and
  must never stall the fetcher poll loop the callback rides on.
- Every failure is swallowed and appended to `alerts.log`. An alert must never
  crash the fetch loop.

### Verified 2026-08-03

Windows python reaches WSL `localhost:4040` — WSL2 localhost-forwarding works
even though instar binds `127.0.0.1`. **No WSL IP is needed.** A forced alert
from the deployed code under Windows Python312 returned `201` and created
Telegram topic 5115.

To re-verify end to end, don't set `daily_alert_pct: 1` and wait — the baseline
is captured at first sample, so the delta starts at 0 and the threshold is only
crossed once 1% of real quota actually burns. Drive a crossing directly instead:

```python
# run with the WINDOWS python, from C:\Users\bjones\claude-monitor
import threading, config as cfg_module
from alerts import DailyUsageAlerter
from pathlib import Path
cfg = cfg_module.load(r"C:\Users\bjones\claude-monitor\config-neo.json")
cfg["label"] += " SELF-TEST"                      # so Brian sees it's a test
a = DailyUsageAlerter(cfg, Path("_selftest_state.json"))
a.on_data({"weekly_pct": 10.0})                   # baseline
a.on_data({"weekly_pct": 31.0})                   # +21 -> crosses 20, fires
for t in threading.enumerate():
    if t is not threading.current_thread(): t.join(60)
print(Path("alerts.log").read_text())
```

Expect `[sent 201]`. Delete the script and `_selftest_state.json` afterward, and
resolve the resulting attention item.

## Branches

`feat/multi-instance-label-skip-scan` is behind **open upstream PR
talyn-dev#1** (`--config`, `label`, `skip_local_scan`). Do not commit fork-local
work onto it — cut a new branch off it instead, as `feat/daily-usage-alerts`
did. Push fork work to the `fork` remote (`BMT-kbrianjones/claude-monitor`),
never `origin`.

Commit author for this repo is `BMT-kbrianjones
<294577539+BMT-kbrianjones@users.noreply.github.com>` (already set as local git
config — don't override it with env vars).

## Gotchas

- Session keys expire on claude.ai logout. Bars show `—` or go stale → re-paste
  `claude_session` into `config-{neo,sam}.json`.
- `config.save()` writes the **merged** config back, so defaults (including
  `instar_token`) get materialized into the file after any overlay toggle. Same
  file, so harmless — but it means the token ends up written out verbatim.
- A fresh deploy baselines at whatever the current weekly % is, so usage already
  spent earlier that day is not counted. Expected; only the first day is affected.
- If an account is already at 100% weekly, its alerter cannot fire until the
  weekly window resets (delta can't grow from 100). The re-baseline on a >10pt
  drop handles the rollover.
