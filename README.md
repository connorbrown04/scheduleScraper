# Starbucks Schedule → Google Calendar Sync

Automatically scrapes your Starbucks WFM schedule and syncs shifts to Google Calendar.
Optionally lists available shifts offered by other partners at stores you care about.

---

## Setup

### 1. Install Python dependencies

```bash
pip install -r requirements.txt
playwright install chromium
```

### 2. Configure credentials

```bash
cp .env.example .env
```

Open `.env` and set:
- `STARBUCKS_EMPLOYEE_ID` — your partner number (e.g. `US32129630`)
- `GOOGLE_CALENDAR_ID` — `primary` for your main calendar, or paste a specific calendar ID

### 3. Configure settings.json

```json
{
  "timezone": "America/New_York",

  "available_shifts": {
    "enabled": false,
    "store_ids": []
  }
}
```

- **`timezone`** — your IANA timezone. Common US options:
  `America/New_York`, `America/Chicago`, `America/Denver`, `America/Los_Angeles`
- **`available_shifts.enabled`** — set to `true` to show shifts being offered by other partners
- **`available_shifts.store_ids`** — list of store IDs you want to filter by, e.g. `["61921", "13329"]`.
  Leave empty (`[]`) to see all stores. Store IDs are the numbers before the dash in the site name
  (e.g. `"61921"` from `"61921 - Kingston, Market St"`).

### 4. Set up Google Calendar API

1. Go to [Google Cloud Console](https://console.cloud.google.com/)
2. Create a project (or select an existing one)
3. Enable the **Google Calendar API**
   - APIs & Services → Library → search "Google Calendar API" → Enable
4. Configure the OAuth consent screen
   - APIs & Services → OAuth consent screen
   - User type: **External** (unless you have a Google Workspace org), then Create
   - Fill in the required app info (app name, your email) and continue
   - On the **Scopes** step, click **Add or Remove Scopes**, search for `calendar`,
     and check the box for `.../auth/calendar` ("See, edit, share, and permanently
     delete all the calendars you can access using Google Calendar"), then Save
   - On the **Test users** step, click **Add Users** and add your own Gmail address
     — this is required while the app is in Testing mode, or Google will block login
     with an "app not verified" error
5. Create OAuth credentials
   - APIs & Services → Credentials → Create Credentials → OAuth client ID
   - Application type: **Desktop app**
   - Download the JSON and save it as **`credentials.json`** in this folder
6. **Publish the app to Production** — do this before setting up automated runs
   - APIs & Services → OAuth consent screen → **Publish App**
   - While the app is in **Testing**, Google forces refresh tokens to expire after
     **7 days**, no matter what — you'll get kicked back to an interactive browser
     login every week, which can't happen from a scheduled/unattended run.
     Publishing removes that timer.
   - Since the app isn't Google-verified, you'll see one "unverified app" warning
     the *next* time you log in interactively — click **Advanced → Go to
     [app name] (unsafe)**. That's expected and fine for a personal script; you
     don't need to complete Google's verification process.
   - After that, your refresh token stays valid indefinitely — it only breaks if
     you revoke access, don't use it for ~6 months, have a Google account
     security event (e.g. password change), or exceed 6 active refresh tokens
     for the same client.

### 5. First run (OAuth consent)

```bash
python sync_schedule.py --headed
```

On first run, a browser tab opens asking you to authorise Google Calendar access.
After you approve, a `token.pickle` file is saved so future runs are fully automatic.

---

## Usage

**Normal headless sync:**
```bash
python sync_schedule.py
```

**Debug with visible browser:**
```bash
python sync_schedule.py --headed
```

**Only show available shifts (no calendar sync):**
```bash
python sync_schedule.py --shifts-only
```

**Force fresh Google login** (run manually, e.g. if you ever revoke access or
switch Google accounts):
```bash
python sync_schedule.py --reauth
```

**Unattended/scheduled run** — never opens a browser for Google auth; if the
stored token can't be refreshed, it prints an error and exits instead of
hanging (use this flag for cron / Task Scheduler, see below):
```bash
python sync_schedule.py --no-interactive
```

---

## Running it automatically once a day

Once you've done a normal interactive run (step 5 above) and published the
OAuth app to Production (step 6), the only thing left to happen live is the
**2FA push notification on your phone** — everything else can run unattended.

### macOS / Linux — cron

```bash
crontab -e
```

Add a line for whatever time you want it to run (this example is 8:00 AM daily):

```
0 8 * * * cd /path/to/starbucks-schedule-sync && /usr/bin/python3 sync_schedule.py --no-interactive >> sync.log 2>&1
```

- Use the full path to your project folder and to `python3` (`which python3` to find it).
- `>> sync.log 2>&1` keeps a running log you can check if a sync fails.

### macOS — launchd (alternative to cron)

Create `~/Library/LaunchAgents/com.starbucks.sync.plist` with a
`ProgramArguments` array pointing at `python3 sync_schedule.py --no-interactive`
and a `StartCalendarInterval` for your preferred hour/minute, then:

```bash
launchctl load ~/Library/LaunchAgents/com.starbucks.sync.plist
```

### Windows — Task Scheduler

1. Open **Task Scheduler** → **Create Basic Task**
2. Trigger: **Daily**, pick a time
3. Action: **Start a program**
   - Program/script: full path to `python.exe`
   - Add arguments: `sync_schedule.py --no-interactive`
   - Start in: the folder containing `sync_schedule.py`
4. Under the task's **Settings**, tick "Run task as soon as possible after a
   scheduled start is missed" in case your machine is asleep at the scheduled time

### What "minimal input" looks like day to day

- The script runs on its own at the scheduled time.
- If the 2FA symbol prompt appears, you'll get the push notification on your
  phone — approve it within 90 seconds and the run continues automatically.
- If Google auth ever truly breaks (revoked access, account security event,
  etc.), `--no-interactive` will make the run fail with a clear message in
  your log rather than hang. Run `python sync_schedule.py --reauth` once by
  hand to fix it.

---

## How it works

1. **Login** — fills your employee ID on the SecureAuth page
2. **2FA** — reads the symbol shown on screen, prints it, and waits for you to approve the push notification on your phone
3. **Google auth check** — refreshes (or flags a problem with) your Calendar token *before* touching the portal, so a scheduled run doesn't waste your 2FA window if calendar sync can't happen anyway
4. **My schedule** — clicks through weeks collecting shifts until "Schedules have not yet been posted"
5. **Available shifts** *(if enabled)* — reads the Available Shifts tab and filters by your store list
6. **Calendar upsert** — for each shift: creates, updates, or skips based on whether it already exists and whether the times changed

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| Script can't find login field | Run with `--headed` and watch the browser |
| 2FA symbol not detected | Run `--headed` — confirm the symbol element appears |
| No shifts found | Run `--headed` to verify the schedule iframe loads |
| Available shifts always empty | Check your `store_ids` match the number before the dash in the site name |
| Google auth popup doesn't open | Ensure `credentials.json` is in the same folder |
| `token.pickle` error | Delete it and re-run to re-authenticate, or run `python sync_schedule.py --reauth` |
| Auth expires every ~7 days | Your OAuth consent screen is still in **Testing** mode — publish it to Production (see Setup step 6) |
| Scheduled run just hangs | Make sure you're passing `--no-interactive` in cron/Task Scheduler — without it, a dead token triggers a browser popup that can't be answered unattended |
| Shifting to wrong calendar account | Change `GOOGLE_CALENDAR_ID` in `.env`, delete `token.pickle`, re-run |