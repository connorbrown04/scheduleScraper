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

---

## How it works

1. **Login** — fills your employee ID on the SecureAuth page
2. **2FA** — reads the symbol shown on screen, prints it, and waits for you to approve the push notification on your phone
3. **My schedule** — clicks through weeks collecting shifts until "Schedules have not yet been posted"
4. **Available shifts** *(if enabled)* — reads the Available Shifts tab and filters by your store list
5. **Calendar upsert** — for each shift: creates, updates, or skips based on whether it already exists and whether the times changed

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| Script can't find login field | Run with `--headed` and watch the browser |
| 2FA symbol not detected | Run `--headed` — confirm the symbol element appears |
| No shifts found | Run `--headed` to verify the schedule iframe loads |
| Available shifts always empty | Check your `store_ids` match the number before the dash in the site name |
| Google auth popup doesn't open | Ensure `credentials.json` is in the same folder |
| `token.pickle` error | Delete it and re-run to re-authenticate |
| Shifting to wrong calendar account | Change `GOOGLE_CALENDAR_ID` in `.env`, delete `token.pickle`, re-run |
