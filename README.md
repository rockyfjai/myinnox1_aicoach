# MyInnoX1 — AI Coach & Closed-Loop Telemetry Edition

> **Unofficial.** Not affiliated with or endorsed by INNODIGYM or its vendor. This fork extends [`dalocar/myinnox1`](https://github.com/dalocar/myinnox1) with real-time wireless ADB telemetry, VBT (Velocity-Based Training) analytics, and an autonomous AI Coach Auto-Pipeline.

## Key Enhancements over Upstream

- **Real-Time ADB Telemetry & VBT Analytics (`collector.py`, `telemetry_engine.py`)**
  - Streams live displacement/velocity packets from the INNODIGYM X1 Pro over wireless ADB (`0x0902` / `0x0914`), with raw daily packet logging and `--replay` recovery.
  - Computes per-set **Max ROM (L/R mm)**, **ROM Drop-off %**, **Best / Min MCV (mm/s)**, **Velocity Loss (`VL%`)**, **Actual Tempo (`s↓ / s↑`)**, **Intra-Set Rest-Pauses**, and **Actual Rest** across midnight-safe workout sessions.
  - **Manual Overrides:** Interactive **Manual Range Trim** (waveform slice) and **Manual Reps / Sync Official Reps** controls on each Telemetry set card, synced directly to `clean_training_log.jsonl`.
- **Closed-Loop AI Coach & Auto-Pipeline (`autopilot.py`, `static/ai-kit*.js`)**
  - Top-level **AI Coach** workspace with body-composition tracking (including segmental muscle/fat and circumferences), training goal & split selectors, and **Single-Day (Last Completed / Next Day)** or **Progress-Only** routine generation.
  - **Autonomous Auto-Pipeline:** Automatically aligns finished sessions with cloud workout history, applies 3-tier VBT Double Progression rules (`VL%`, `ROM Drop-off`, `Tempo`, and user-lowered load detection), updates `[AI] ` cloud routines via atomic swap, and sends multilingual (`en` / `zh-HK`) diff notifications via Home Assistant webhook.
  - **Resilient LLM Fallback Chain:** Supports Google Gemini models with fast failover to a local OpenAI-compatible Ollama / LM Studio server.

## Quick Start (Docker Compose)

1. Clone the repository and start the service:

```bash
docker compose up -d --build
```

2. Open `http://localhost:8787` (or `http://<your-host-ip>:8787`) in your browser and log in with your INNODIGYM account.

Persistent runtime files (settings, telemetry logs, body metrics, and clean training logs) are stored in `./data` (bind-mounted to `/app/data` and excluded from Git).

## Configuration via Settings Page

Click **⚙ Settings** in the top header to configure device and AI credentials without editing code:

- **Innodigym X1 / ADB Device IP** (e.g., `192.168.1.100:5555`): Wireless ADB target for live telemetry capture.
- **Local Ollama URL** (e.g., `http://localhost:11434`): Local OpenAI-compatible endpoint used for direct `local:<model>` runs or automatic cloud fallback.
- **Google Gemini API Key**: Stored masked on read and used by the Auto-Pipeline.

Settings are saved to `data/config.json` (git-ignored). Environment variables (`ADB_SERIAL`, `LOCAL_OLLAMA_URL`, `GEMINI_API_KEY`) are used as fallback defaults if a field is not set in `data/config.json`.

## Architecture & Auto-Pipeline Flow

```text
INNODIGYM X1 (Wireless ADB)
   │
   ▼
collector.py ──▶ Raw packet log (data/telemetry/raw/) + Set CSV/JSON
   │
   ▼
telemetry_engine.py ──▶ Peak filtering, VBT (VL%, MCV, Tempo), Manual Trim/Reps
   │
   ▼
server.py ──▶ Static UI + API proxy + clean_training_log.jsonl + data/config.json
   │
   ▼ (on ADB disconnect / manual trigger)
autopilot.py ──▶ History alignment + VBT Prompt ──▶ Gemini / Local Ollama ──▶ Atomic Cloud Plan Update + HA Webhook
```

## Support & Credits

- **Upstream Author (`dalocar/myinnox1`):** [Buy Me a Coffee — dalocar](https://buymeacoffee.com/dalocar)
- **AI Coach & Closed-Loop Telemetry Fork:** [Support this AI Coach fork ☕](https://buymeacoffee.com/star910525z)
