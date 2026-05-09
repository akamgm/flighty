# Airport Pickup Monitor

A lightweight flight + traffic monitor with push notifications via ntfy.sh.
HTMX frontend + FastAPI backend — no build step, no npm, no React.

## Files

- `server.py`   — FastAPI backend (polls flight/traffic APIs, sends notifications)
- `index.html`  — HTMX frontend (auto-refreshes every 30s via hx-trigger)

## Setup

```bash
pip install fastapi uvicorn httpx python-dotenv
```

Create a `.env` file:

```
FLIGHT_ICAO=UAL123
AVIATIONSTACK_KEY=your_key_here      # free tier: aviationstack.com
GOOGLE_MAPS_KEY=your_key_here        # Google Cloud Console, enable Distance Matrix API
NTFY_TOPIC=your-secret-topic-name    # e.g. "mgm-airport-abc123" — keep this private
ORIGIN_LAT=37.7749
ORIGIN_LNG=-122.4194
AIRPORT_LAT=37.6213
AIRPORT_LNG=-122.3790
PARK_WALK_MINUTES=20
COMFORT_BUFFER_MIN=10
POLL_INTERVAL_SEC=120
```

## Run locally

```bash
uvicorn server:app --reload
# open http://localhost:8000
```

## Deploy on exo.dev

1. Upload `server.py` and `index.html` to your exo.dev project
2. Set the env vars in the exo.dev dashboard
3. Set the start command to: `uvicorn server:app --host 0.0.0.0 --port 8000`

## How it works

- Backend polls AviationStack every 2 min for flight status
- Backend polls Google Maps Distance Matrix for live traffic
- Calculates: leave_time = arrival − drive_time − park_walk − comfort_buffer
- Sends ntfy.sh push to your phone when:
  - Flight status changes (scheduled → active → landed)
  - Delay increases or decreases by ≥5 min
  - It's time to leave (leave_in ≤ 2 min)
- Frontend polls `/status` every 30s via HTMX `hx-trigger="every 30s"` — no JS needed

## ntfy.sh setup (free, no account needed)

Install the ntfy app on your phone, subscribe to your topic name.
Keep the topic name random/private — it's your only "password".
