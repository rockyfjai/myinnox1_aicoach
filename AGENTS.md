# MyInnoX1 Repository Guide

Persistent workspace instructions and implementation context for coding agents working in this repository. Keep this document aligned with the code when architecture, data formats, deployment, or hardware behavior changes.

## Project Overview

MyInnoX1 (`innodigym-editor`) is an unofficial web client for INNODIGYM Power / X1 Pro. It provides custom program editing, movement browsing, workout history, training-mode editing, JSON import/export, and an AI Coach that builds a prompt from the movement library, logged exercise performance, and optional body-composition measurements. The app talks to the vendor's private API at `https://power.renhesports.com`.

The frontend is plain HTML, CSS, and Vanilla JavaScript under `static/`; there is no frontend build step or framework. Keep runtime dependencies unchanged unless explicitly requested.

### Key files

- `server.py` — Python standard-library `http.server` static server and API proxy. It forwards authenticated vendor API requests and owns the local JSON persistence endpoints described below.
- `static/index.html` — app shell, navigation, dialogs, and AI Coach markup.
- `static/style.css`, `static/themes.css` — component styling and theme tokens. Use the existing CSS variables and button classes.
- `static/app.js` — main application flows, including programs/actions and common UI behavior.
- `static/ai-kit.js` — AI Coach UI bindings, preferences/body snapshot loading and saving, history acquisition, and prompt preview updates.
- `static/ai-kit-core.js` — pure AI prompt, body metric/trend analysis, history summarization, AI library export, and `myinnox1-routines` validation/hydration logic. It can be required from Node for tests.
- `static/exercise-progress.js`, `static/activity-core.js` — complete workout-history synchronization/export and set normalization/grouping.
- `static/activity-dashboard.js` — History Summary and its `Export JSON` action.
- `static/program-io.js`, `static/program-io-core.js` — import/export UI and validation/conversion of program JSON into the custom-course save payload.
- `static/step-mode-core.js` — editing, formatting, unit conversion, and validation for resistance mode parameters.
- `server.py`, `docker-compose.yml`, `Dockerfile` — service/runtime and deployment configuration.
- `docs/innodigym-power.postman_collection.json` — reverse-engineered API request/response examples. Treat these as valuable evidence but remember the upstream API is private and can change.

### Backend constraints

- `server.py` must remain dependency-free and use only Python's standard library. Do not add pip dependencies for local persistence or routing.
- The HTTP server listens on port `8787`, serves `static/`, and proxies other `/api/*` requests upstream while forwarding the browser's `Authorization` header. The access token stays in browser `localStorage`; do not persist credentials on the server.
- `/api/body-metrics` and `/api/ai-coach-settings` are local endpoints handled before the generic upstream proxy.
- Static-only deployments may not provide these local endpoints. Frontend AI Coach functionality must fall back gracefully to browser `localStorage` when local persistence APIs are unavailable.
- `Dockerfile` copies `server.py` and `static/` into the image. There is no compiled frontend artifact.

## Local Data Persistence and APIs

The JSON files live in `./data/` relative to `server.py` (inside Docker this is `/app/data`). `data/` is git-ignored; never commit live user records or preferences.

### `data/body_metrics.json`

The file is a chronological JSON array of snapshots. Current normalized snapshot shape:

```json
{
  "date": "YYYY-MM-DD",
  "overall": {
    "weightKg": 77.8,
    "bodyFatPct": 21.1,
    "skeletalMuscleKg": 34.9
  },
  "segments": {
    "rightArm": { "muscleKg": 3.2, "fatKg": 0.9 },
    "leftArm": { "muscleKg": 3.2, "fatKg": 0.9 },
    "trunk": { "muscleKg": 25.0, "fatKg": 8.0 },
    "rightLeg": { "muscleKg": 8.5, "fatKg": 2.1 },
    "leftLeg": { "muscleKg": 8.5, "fatKg": 2.1 }
  },
  "circumferences": {
    "chestCm": 102.0,
    "waistCm": 86.5,
    "armLeftCm": 34.5,
    "armRightCm": 34.5,
    "thighLeftCm": 57.0,
    "thighRightCm": 57.0
  }
}
```

Every measurement is optional. Values may be absent or `null`; the frontend treats blank/non-positive numeric entries as unpopulated. Segment keys are `rightArm`, `leftArm`, `trunk`, `rightLeg`, and `leftLeg`; each has optional `muscleKg` and `fatKg`. Circumference values are centimeters and are entered to one decimal place. Overall mass values are kilograms and body fat is a percentage.

Legacy circumference keys `armCm` and `thighCm` are supported. On read, a legacy arm/thigh value supplies either missing side-specific value; explicit left/right values take precedence. The normalizer may return the legacy key along with the canonical keys. Preserve this compatibility when changing the schema.

Endpoints:

- `GET /api/body-metrics` returns the chronological array or `[]` if the file is missing.
- `POST /api/body-metrics` accepts one snapshot with a valid ISO date. A new date is appended and sorted. A repeated date is recursively merged: new non-empty fields are merged into the existing date, preserving earlier fields; empty values do not erase them. This is a same-day merge, not a replacement.
- `DELETE /api/body-metrics/<YYYY-MM-DD>` deletes that dated snapshot.
- At frontend startup, if the server returns an empty list and legacy `myinnox1_body_metrics` browser storage exists, it is migrated to the server. The browser copy is removed only after server sync succeeds; when the endpoint is unavailable, the frontend continues using local storage.

### `data/ai_coach_settings.json`

The JSON object stores all five preferences:

```json
{
  "trainingGoal": "hypertrophy",
  "daysPerWeek": 5,
  "splitPreference": "auto",
  "customNotes": "",
  "includeCustomActions": true
}
```

Allowed `trainingGoal` values: `fat_loss`, `hypertrophy`, `strength`, `custom`. Allowed `daysPerWeek`: `3`, `4`, `5`, `6`. Allowed `splitPreference`: `auto`, `ppl_upper`, `upper_lower`, `full_body`. `customNotes` is capped at 500 characters; `includeCustomActions` is boolean. Missing or invalid fields read with the app defaults (`hypertrophy`, `5`, `auto`, empty notes, `true`). Older files containing only `{ "customNotes": "..." }` remain readable.

- `GET /api/ai-coach-settings` returns these normalized settings (defaults if the file does not exist).
- `POST /api/ai-coach-settings` validates and persists the five values.
- The **Save Preferences** button writes to the server and to local storage. If the API is unreachable or absent, use `myinnox1_ai_coach_preferences` in local storage; the older `myinnox1_ai_coach_custom_notes` key remains a notes fallback.

## Workout History, Import, and AI Coach

### History export

The History Summary `Export JSON` button is implemented in `static/activity-dashboard.js`; it delegates complete record enumeration and per-workout detail retrieval to `ExerciseProgressUI.exportAll()` in `static/exercise-progress.js`. It shows progress, downloads `innox1-all-exercise-history.json`, and attempts clipboard copy. The export has `exported_at`, kg unit metadata, and exercises grouped by `actionId`; each exercise includes name, `sideNum`, `side_mode`, and dated set history. Set fields include `load_per_cable_kg`, `total_kg`, `reps`, `duration_seconds`, `mode`, and `modeParam`.

`exportAll()` uses the same pacing/retry machinery as progress sync and fails rather than claiming completeness when the workout listing is saturated or workout-detail requests fail. Do not weaken this completeness check.

### AI prompt and history analysis

- AI Coach is a top-level workspace with settings, body metrics, a collapsible `Body Map: Segmental & Circumferences (Optional)` and live prompt preview. The body map puts anatomical left/right segment muscle/fat and arm/thigh circumferences beside an inline front-view SVG; chest/waist and trunk metrics are centered. Focused cards highlight their SVG zones.
- `AIKitCore.summarizeHistory()` groups logged loaded strength sets by `(actionId, resistance mode)`, reads `powerMode` first (then `mode`, `trainMode`, `train_mode`, or `resistanceMode`), and preserves independent peaks, latest sessions, and plateau checks. Its plateau check considers the most recent three distinct dates in that exact mode group.
- `AIKitCore.bodyCompositionStatus()` compares the latest snapshot with the most recent earlier snapshot at least seven days old when possible, otherwise the immediately preceding snapshot. It emits only populated metrics and deltas where the same metric exists on both dates.
- Deterministic tags: `[RECOVERY ALERT]` for skeletal muscle loss of at least 0.3 kg or a drop of at least 0.5 cm in chest, either arm, or either thigh; `[RECOMP / FAT LOSS ON TRACK]` for waist reduction of at least 0.5 cm or body-fat reduction of at least 0.4 percentage points while available muscle/limb metrics hold steady or rise; `[ASYMMETRY ALERT]` for side muscle difference at least 0.3 kg or 5%, arm circumference difference at least 1.0 cm, or thigh difference at least 1.5 cm.
- `[TRUNK FAT PRIORITY]` currently uses a data-relative heuristic: when trunk muscle and fat are present and at least two limb muscle/fat pairs are present, it compares trunk fat as a fraction of trunk segment mass against the average of measured limb fat fractions. It flags the trunk when the trunk fraction is higher. This is not a clinical standard; explain and review this heuristic before changing its threshold/meaning.
- Prompt coaching cross-references body tags with matching-mode performance, applies overload only when appropriate, allocates accessory work from limb trends, and includes the requested routine safety reminder. The prompt template and AI JSON format live in `static/ai-kit-core.js`.
- The `## How to build the week` rules count the 5–8 main-part exercises by **unique `actionId`** (consecutive ramp-up, top working, and drop-set steps sharing the same `actionId` count as 1 distinct exercise) and calibrate Ramp-Up Warm-Up steps and 3-step Drop Set Finishers dynamically from the user's `Training goal`, `Custom notes`, and `[RECOVERY ALERT]` status (selective on Fat Loss for plateaus/lagging muscles, more frequent on isolation/accessories for Hypertrophy, avoided for Strength), while evaluating progression strictly on Top Working Sets without combining mode switches with weight jumps.

### Alternating-movement rep counting — important known exception

Use the following firmware/action-specific behavior when writing AI rules; do not infer rep counting solely from the word “Alternating”:

- Action `675`, **Seated Alternating Leg Extension**: the machine increments the rep count for each single-leg extension. To target 10–12 reps per leg, prescribe 20–24 logged reps.
- Action `515`, **Alternating Bench Press**: the machine increments one rep only after both sides complete the alternating cycle. Prescribe the target reps directly; do not double them.

**Completed in local checkout:** `static/ai-kit-core.js` now applies the 2x rep-doubling prompt rule and the `[Hardware counts 1 rep per leg; 24 logged = 12/leg]` history annotation specifically to action `675` (`Seated Alternating Leg Extension`), while leaving other alternating movements such as action `515` (`Alternating Bench Press`) on standard rep counting, with corresponding tests in `static/ai-kit-core.test.js`.

### Resistance modes and `modeParam`

The API step fields are `mode` and JSON-string `modeParam`; force values are stored in decagrams (`kg * 10`), while stroke length and speed use millimeters / millimeters per second:

| `mode` | AI prompt name | Official editor label | `modeParam` fields |
|---|---|---|---|
| `0` | Standard | Standard | `"{}"`; ordinary load remains in `sideWeight` |
| `1` | Eccentric / LX | Eccentric | `kgLX1` eccentric load × 10; `kgLX2` concentric load × 10 |
| `2` | Chains / Elastic / TL | Spring | `kgTL1` initial force × 10; `kgTL2` peak force × 10; `kgTL3` stroke length in mm (default `500`) |
| `3` | Speed / Isokinetic / SD | Isokinetic (UI may call the selected state “Constant”) | `kgSD1` speed in mm/s (default `500`) |

For AI routine JSON (`format: "myinnox1-routines"`), use `mode` 0–3 on strength steps. If `weightKg` is present for mode 1 or 2, omit `modeParam` so `AIKitCore.hydrateStep()` calculates safe values from weight: Eccentric 120%/100%, Chains 85%/115%, in `kg * 10` units. Explicit valid JSON `modeParam` is preserved except empty or recognized legacy placeholder values that need recalculation. Mode 0 maps to `modeParam: "{}"`. Do not describe the force fields as percentages; only their ratio to the chosen `weightKg` is a percentage.

`static/program-io-core.js` validates ordinary program import/export and passes modes through. `static/ai-kit-core.js` parses/hydrates AI routine JSON. `static/step-mode-core.js` owns the interactive editor's unit-aware mode field behavior. The official app calls mode 2 “Spring”; the AI prompt calls it “Chains / Elastic”. Mode 6 appears in some official course data but is unknown and not selectable; preserve unknown existing modes rather than guessing.

## Raspberry Pi Deployment and Safe Sync

Target deployment (as provided for this workspace): Raspberry Pi 4, SSH user/host `user@<rpi-ip>` (e.g., `192.168.1.x`), repository directory `~/myinnox1_mod`, app port `8787`. Compose service is `innodigym-editor`, with `restart: unless-stopped` and `./data:/app/data`. The bind mount keeps live JSON records and preferences outside rebuildable container layers.

From **Windows Command Prompt**, run the archive command from the repository root. The `data` exclusion is mandatory: it prevents local files from replacing live RPi records. `.git` is also excluded to reduce transfer size.

```cmd
cd /d F:\myinnox1_mod
tar --exclude="data" --exclude=".git" -czf - . | ssh user@<rpi-ip> "mkdir -p ~/myinnox1_mod && tar -xzf - -C ~/myinnox1_mod && cd ~/myinnox1_mod && docker compose up -d --build"
```

The command updates the checkout on the Pi and rebuilds/restarts the Compose service while leaving the remote `~/myinnox1_mod/data` directory out of the archive. After deployment, verify with `docker compose ps` and inspect logs if needed (`docker compose logs --tail=100 innodigym-editor`). Do not claim a deployment succeeded until it has actually been run and checked on the Pi.

## Current Repository Status and Next Steps

- The checkout already contains the History JSON export, multi-mode AI history summarization, AI-routine mode parsing/import support, AI Coach tab, persisted body metrics, unified body map, and the five-field preference UI/API.
- Last observed commit: `4f97e4e` (`Local customization: AI Coach tab, Fitdays tracker, per-mode history`, dated 2026-11-23). At the time this guide was written, `git status` also showed modifications in `.gitignore`, `docker-compose.yml`, `server.py`, and the AI Coach files; these are worktree changes and should be reviewed/committed as appropriate.
- Raspberry Pi deployment state is **unverified** from this checkout. Treat current uncommitted backend/UI changes as not confirmed deployed until the safe sync command is run and the service is checked.
- Completed in local checkout: action-specific Alternating rep rule and history note for `675` vs `515` in `static/ai-kit-core.js` and `static/ai-kit-core.test.js`.
- Documentation follow-up: `README.md` still describes the older `Actions → Library → Use with AI` modal and asks the user to fill in a trailing `My goal:` line. The current product uses the top-level AI Coach workspace and selectors; refresh that README guidance.
- Continue to run focused tests when changing these modules. The repository's documented full JS suite is `node --test static/` (or `node --test static/*.test.js` on newer Node versions). Use Python syntax/endpoint checks for `server.py`; no extra packages are needed.

## Change Guidelines for Future Agents

- Before editing, inspect the current implementation and tests; this guide is context, not a substitute for source-of-truth code or API fixtures.
- Keep browser code Vanilla JS and styles compatible with `static/themes.css` tokens. Do not add frontend frameworks or runtime libraries for these features.
- Preserve static-only localStorage fallback, old JSON imports, `armCm`/`thighCm` compatibility, and unknown upstream mode values unless a deliberate migration is designed.
- Never overwrite a same-day body snapshot wholesale; preserve the backend's non-empty field merge behavior.
- Keep AI history clean: use verified set-level metrics only; do not invent per-rep ROM, tempo, or pace data.
- Keep live `data/` files off Git and out of the Windows-to-RPi sync archive.
- For browser-facing changes, keep UI text, accessibility state, responsive layout, and error/empty states aligned with the existing app patterns.
