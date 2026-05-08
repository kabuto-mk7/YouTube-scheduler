# YouTube Bulk Scheduler (Windows, Local Python)

This project uploads and schedules YouTube Shorts/Reels-style videos in bulk using metadata + optional SEO JSON.

It is designed for a simple local workflow:
1. Put video files into `videos/`
2. Fill `metadata.xlsx` (or CSV)
3. Run `python main.py`

The app will:
- read metadata rows
- match each row to a local video by exact filename
- schedule each upload in `Europe/London` timezone at configured times
- upload as `private` with `publishAt`
- mark videos as not made for kids (based on config)
- optionally apply per-video SEO overrides from JSON (`title`, `description`, `tags`)
- write all outcomes to `upload_log.csv`
- skip videos already uploaded successfully (resume-safe)

## Project Structure

```text
youtube_bulk_scheduler/
├─ main.py
├─ config.py
├─ requirements.txt
├─ README.md
├─ client_secret.json
├─ metadata.xlsx
├─ upload_log.csv
└─ videos/
   ├─ example1.mp4
   ├─ example2.mp4
```

## 1) Create Google Cloud Project + OAuth Credentials

1. Go to Google Cloud Console: https://console.cloud.google.com/
2. Create a new project (or select an existing one).
3. In that project, enable **YouTube Data API v3**:
   - APIs & Services -> Library -> search `YouTube Data API v3` -> Enable
4. Configure OAuth consent screen:
   - APIs & Services -> OAuth consent screen
   - Choose **External** (or Internal if your org requires)
   - Fill required app info
   - Add your Google account as a Test User (if app is in testing mode)
5. Create OAuth client credentials:
   - APIs & Services -> Credentials -> Create Credentials -> OAuth client ID
   - Application type: **Desktop app**
6. Download the JSON credentials file.

## 2) Provide OAuth App Credentials (No JSON File Required)

You have two options:

1. Recommended for your request (no credentials JSON file):
   - Open `config.py`
   - Set:
     - `GOOGLE_OAUTH_CLIENT_ID = "your-desktop-client-id.apps.googleusercontent.com"`
     - `GOOGLE_OAUTH_CLIENT_SECRET = "your-desktop-client-secret"`

2. Optional fallback:
   - Place downloaded OAuth JSON as:
     - `youtube_bulk_scheduler/client_secret.json`

## 3) Prepare Videos

Place your video files in:
- `youtube_bulk_scheduler/videos/`

Filename matching is exact against spreadsheet values.

You can also drag-and-drop video files directly into the app. They will be copied into `videos/`.

## 4) Prepare Metadata Spreadsheet

Default metadata file is:
- `youtube_bulk_scheduler/metadata.xlsx`

Required logical columns:
- `filename`
- `title`
- `description`

Also supported alternative column names:
- Filename: `video filename`, `filename`, `file`
- Title: `facebook title`, `youtube title`, `title`
- Description: `facebook caption`, `youtube description`, `description`, `caption`

Example rows:
- `example1.mp4`, `My Short Title`, `Caption text here`
- `example2.mp4`, `Another Short Title`, `More caption text`

CSV is also supported (for example `metadata.csv`). If using CSV, update `METADATA_FILE` in `config.py`.

## 5) Optional SEO JSON

Use the **Upload SEO JSON** button to load SEO overrides by filename.

Supported JSON shapes:

1. List of objects:
   - `[{"filename":"video1.mp4","title":"...","description":"...","tags":["tag1","tag2"]}]`
2. Object keyed by filename:
   - `{"video1.mp4":{"title":"...","description":"...","tags":["tag1","tag2"]}}`
3. Wrapper object:
   - `{"videos":[...]}`

Notes:
- `title` and `description` override spreadsheet values when provided.
- `tags` are optional and sent as `snippet.tags` on upload.
- If a selected video is not in metadata, you can still upload it if SEO JSON provides at least a title.

## 6) Configure Schedule + Defaults

Edit `config.py`:

- `VIDEO_FOLDER = "videos"`
- `METADATA_FILE = "metadata.xlsx"`
- `LOG_FILE = "upload_log.csv"`
- `START_DATE = "2026-05-07"`
- `POST_TIMES = ["15:45", "18:00", "21:30"]`
- `TIMEZONE = "Europe/London"`
- `CATEGORY_ID = "24"`
- `MADE_FOR_KIDS = False`
- `PRIVACY_STATUS = "private"`
- `NOTIFY_SUBSCRIBERS = False`
- `GOOGLE_OAUTH_CLIENT_ID = ""`
- `GOOGLE_OAUTH_CLIENT_SECRET = ""`

Behavior notes:
- Rows are sorted naturally by filename (for example `0506(2)` before `0506(10)`).
- Scheduling starts from `START_DATE`.
- Any schedule slot already in the past is skipped automatically.
- Videos are assigned the next available future slot.

In the GUI you can override scheduling each run:
- choose `1`, `2`, or `3` videos per day
- set the enabled `HH:MM` times
- set a start date

## 7) Install Python Dependencies

From VS Code terminal (inside `youtube_bulk_scheduler`):

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

## 8) Run

```powershell
python main.py
```

When the app opens:
- click `Sign in / Switch Channel`
- complete browser OAuth sign-in
- choose the YouTube channel you want to upload to during OAuth
- drag/drop videos (or click `Add Videos`)
- optionally click `Upload SEO JSON`
- choose `1/2/3` videos per day and set times
- click `Preview Upload Plan` to review:
  - video filename
  - attached SEO title
  - SEO attached status
  - scheduled date/time
- click `Start Uploads`

On each run:
- sign-in is done interactively in browser
- the app shows `Active upload channel: <name> (<channel_id>)` before upload starts
- no local auth token file is stored by this script
- upload progress is printed in the terminal
- drag-and-drop requires `tkinterdnd2` (included in `requirements.txt`).

## 9) Output Log and Safe Restart

The script appends all results to:
- `upload_log.csv`

Log columns:
- `filename`
- `title`
- `scheduled_time`
- `upload_status`
- `youtube_video_id`
- `error_message`

Restart safety:
- If upload is interrupted, run `python main.py` again.
- Files with prior `SUCCESS` + `youtube_video_id` are skipped automatically.
- Validation failures and API failures are logged with clear reasons.

## Validation and Error Handling Included

The script handles:
- missing files
- missing titles
- duplicate filenames in metadata
- long titles/descriptions (truncated safely)
- API errors (with retry for transient server errors)
- bad config date/time formats

## Notes

- This script uploads via YouTube Data API v3.
- Ensure the OAuth account has permission to upload on the target channel.
- If you manage multiple channels, use `Sign in / Switch Channel` and choose the target channel before starting uploads.
- Standard YouTube accounts cannot force uploads to arbitrary channel IDs in one token; channel choice is made during OAuth sign-in.
- Keep `PRIVACY_STATUS` as `private` when using `publishAt` scheduling.
