# Scheduling Reflections & Event Maintenance

`endleaf` keeps scheduled automation strictly **read-only / proposal-only**:
- `framework/core/vault.py propose --days 2` writes review suggestions to `00_inbox/proposed_updates.md` without modifying any vault card or auto-committing.
- `framework/core/vault.py archive-events --keep-days 60` rotates older lines from `data/events.jsonl` into `data/events_archive/events-YYYY-MM.jsonl` (transparently read by `event_bus.read_events`).

Replace `/path/to/my-agent-vault` with your actual vault path below.

---

## 1. Linux & macOS (`cron`)

Open your crontab with `crontab -e` and add:

```cron
# Nightly sleep-time proposal (22:00 local time)
0 22 * * * cd /path/to/my-agent-vault && /usr/bin/env python3 -X utf8 framework/core/vault.py propose --days 2 >/dev/null 2>&1

# Monthly event log rotation (03:00 on the 1st of every month)
0 3 1 * * cd /path/to/my-agent-vault && /usr/bin/env python3 -X utf8 framework/core/vault.py archive-events --keep-days 60 >/dev/null 2>&1
```

---

## 2. macOS (`launchd`)

Save as `~/Library/LaunchAgents/com.endleaf.propose.plist` and load with `launchctl load ~/Library/LaunchAgents/com.endleaf.propose.plist`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>com.endleaf.propose</string>
  <key>WorkingDirectory</key>
  <string>/path/to/my-agent-vault</string>
  <key>ProgramArguments</key>
  <array>
    <string>/usr/bin/python3</string>
    <string>-X</string>
    <string>utf8</string>
    <string>framework/core/vault.py</string>
    <string>propose</string>
    <string>--days</string>
    <string>2</string>
  </array>
  <key>StartCalendarInterval</key>
  <dict>
    <key>Hour</key><integer>22</integer>
    <key>Minute</key><integer>0</integer>
  </dict>
</dict>
</plist>
```

---

## 3. Windows (Task Scheduler via PowerShell)

Run once in PowerShell (uses `pythonw.exe` so no console window flashes):

```powershell
$vault = "C:\path\to\my-agent-vault"
$pyw = (Get-Command pythonw.exe).Source

$act1 = New-ScheduledTaskAction -Execute $pyw -Argument "-X utf8 framework/core/vault.py propose --days 2" -WorkingDirectory $vault
$trg1 = New-ScheduledTaskTrigger -Daily -At 22:00
Register-ScheduledTask -TaskName "Endleaf_Nightly_Propose" -Action $act1 -Trigger $trg1 -Description "Generate read-only sleep-time proposals"

$act2 = New-ScheduledTaskAction -Execute $pyw -Argument "-X utf8 framework/core/vault.py archive-events --keep-days 60" -WorkingDirectory $vault
$trg2 = New-ScheduledTaskTrigger -Weekly -WeeksInterval 4 -DaysOfWeek Sunday -At 03:00
Register-ScheduledTask -TaskName "Endleaf_Event_Archive" -Action $act2 -Trigger $trg2 -Description "Rotate older events into monthly archives"
```

Remove anytime with `Unregister-ScheduledTask -TaskName "Endleaf_Nightly_Propose"`.

---

## 4. Doubao Work Scheduled Tasks

Inside your Doubao Work Project, add a Scheduled Task that runs:

```bash
python3 -X utf8 framework/core/vault.py propose --days 2
```

See [adapters.md](adapters.md) for the full Doubao Work local workspace setup.
