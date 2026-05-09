"""
Airport Pickup Monitor — FastAPI backend
Deploy on exo.dev or run locally: uvicorn server:app --reload

Required env vars (set in exo.dev dashboard or .env file):
  AVIATIONSTACK_KEY    free at aviationstack.com
  GOOGLE_MAPS_KEY      Google Maps Distance Matrix API key
  NTFY_TOPIC           your private ntfy.sh topic name
  PARK_WALK_MINUTES    parking + walk buffer (default 20)
  COMFORT_BUFFER_MIN   arrive-early buffer (default 10)

Origin location is provided by the browser (Geolocation API).
Airport coordinates are inferred from the flight's destination IATA code.

Install: pip install fastapi uvicorn httpx python-dotenv
"""

import os, asyncio, httpx, time as _time
from datetime import datetime, timedelta
from math import ceil
from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from dotenv import load_dotenv

load_dotenv()

# ── Config ────────────────────────────────────────────────────────────────────
AV_KEY    = os.environ["AVIATIONSTACK_KEY"]
MAPS_KEY  = os.environ["GOOGLE_MAPS_KEY"]
NTFY_TOPIC = os.environ["NTFY_TOPIC"]
PARK_WALK = int(os.getenv("PARK_WALK_MINUTES",  "20"))
COMFORT   = int(os.getenv("COMFORT_BUFFER_MIN", "10"))
POLL_SEC  = int(os.getenv("POLL_INTERVAL_SEC",  "120"))

# ── Per-request caches ────────────────────────────────────────────────────────
_flight_cache: dict[str, dict] = {}   # icao -> {data, ts}
_drive_cache:  dict            = {"min": None, "origin": None, "dest": None, "ts": 0.0}
FLIGHT_CACHE_TTL = 60
DRIVE_CACHE_TTL  = 120

user_origin: str | None = None

# ── Notification state (reset when active flight changes) ─────────────────────
active_flight: str | None = None
_notif: dict = {
    "flight":        None,
    "last_status":   None,
    "last_delay":    None,
    "departure_sent": False,
}

# ── Helpers ───────────────────────────────────────────────────────────────────
def _parse_local(iso: str) -> datetime:
    # AviationStack free tier returns local airport times mislabeled as UTC.
    dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    return dt.replace(tzinfo=None)

def fmt_time(iso: str | None) -> str:
    if not iso:
        return "—"
    try:
        return _parse_local(iso).strftime("%H:%M")
    except Exception:
        return iso

def mins_until(iso: str | None) -> int | None:
    if not iso:
        return None
    try:
        return ceil((_parse_local(iso) - datetime.now()).total_seconds() / 60)
    except Exception as e:
        print(f"[WARN] mins_until({iso!r}): {e}")
        return None

async def send_notification(title: str, message: str, priority: str = "default", tags: list[str] = []):
    async with httpx.AsyncClient() as client:
        payload = {"topic": NTFY_TOPIC, "title": title, "message": message,
                   "priority": priority, "tags": tags}
        try:
            await client.post("https://ntfy.sh", json=payload, timeout=10)
            print(f"[NOTIFY] {title}: {message}")
        except Exception as e:
            print(f"[NOTIFY ERROR] {e}")

# ── API calls ─────────────────────────────────────────────────────────────────
async def fetch_flight(icao: str) -> dict:
    url = f"http://api.aviationstack.com/v1/flights?access_key={AV_KEY}&flight_icao={icao}"
    async with httpx.AsyncClient() as client:
        r = await client.get(url, timeout=15)
        r.raise_for_status()
        data = r.json()
    flights = data.get("data", [])
    if not flights:
        raise ValueError(f"Flight {icao} not found")
    f = flights[0]
    return {
        "status":      f.get("flight_status", "unknown"),
        "airline":     (f.get("airline") or {}).get("name", "—"),
        "origin":      (f.get("departure") or {}).get("iata", "—"),
        "destination": (f.get("arrival") or {}).get("iata", "—"),
        "scheduled":   (f.get("arrival") or {}).get("scheduled"),
        "estimated":   (f.get("arrival") or {}).get("estimated"),
        "actual":      (f.get("arrival") or {}).get("actual"),
        "delay":       (f.get("arrival") or {}).get("delay") or 0,
        "terminal":    (f.get("arrival") or {}).get("terminal", "—"),
        "gate":        (f.get("arrival") or {}).get("gate", "—"),
    }

async def get_flight_cached(icao: str) -> dict:
    now = _time.monotonic()
    cached = _flight_cache.get(icao)
    if cached and now - cached["ts"] < FLIGHT_CACHE_TTL:
        return cached["data"]
    data = await fetch_flight(icao)
    _flight_cache[icao] = {"data": data, "ts": now}
    return data

async def fetch_drive_minutes(origin: str, dest_iata: str) -> int:
    url = (
        "https://maps.googleapis.com/maps/api/distancematrix/json"
        f"?origins={origin}&destinations={dest_iata} airport"
        f"&departure_time=now&traffic_model=best_guess&key={MAPS_KEY}"
    )
    async with httpx.AsyncClient() as client:
        r = await client.get(url, timeout=15)
        r.raise_for_status()
        data = r.json()
    el = data["rows"][0]["elements"][0]
    el_status = el.get("status")
    if el_status != "OK":
        raise ValueError(f"Drive time unavailable (status: {el_status})")
    return ceil(el["duration_in_traffic"]["value"] / 60)

async def get_drive_minutes_cached(origin: str, dest_iata: str) -> int:
    global _drive_cache
    now = _time.monotonic()
    if (_drive_cache["origin"] == origin and
            _drive_cache["dest"] == dest_iata and
            now - _drive_cache["ts"] < DRIVE_CACHE_TTL):
        return _drive_cache["min"]
    minutes = await fetch_drive_minutes(origin, dest_iata)
    _drive_cache = {"min": minutes, "origin": origin, "dest": dest_iata, "ts": now}
    return minutes

# ── Background polling loop (notifications only) ──────────────────────────────
async def poll_loop():
    global _notif
    while True:
        if active_flight:
            icao = active_flight
            if _notif["flight"] != icao:
                _notif = {"flight": icao, "last_status": None, "last_delay": None, "departure_sent": False}
            try:
                flight = await get_flight_cached(icao)
                arrival_iso = flight["actual"] or flight["estimated"] or flight["scheduled"]
                status = flight["status"]
                emoji  = {"scheduled": "🗓️", "active": "✈️", "landed": "🛬", "cancelled": "❌"}.get(status, "ℹ️")

                if status != _notif["last_status"]:
                    _notif["last_status"] = status
                    await send_notification(
                        f"{emoji} {icao} is {status.upper()}",
                        f"Arrives {fmt_time(arrival_iso)} · Delay {flight['delay']} min",
                        priority="urgent" if status == "cancelled" else "default",
                        tags=["airplane"] if status != "cancelled" else ["x"],
                    )

                delay = flight["delay"]
                if _notif["last_delay"] is not None and delay != _notif["last_delay"] and abs(delay - _notif["last_delay"]) >= 5:
                    _notif["last_delay"] = delay
                    await send_notification(
                        f"⏱ Delay update for {icao}",
                        f"Now {delay} min late · New arrival: {fmt_time(arrival_iso)}",
                        priority="high", tags=["clock1"],
                    )
                elif _notif["last_delay"] is None:
                    _notif["last_delay"] = delay

                print(f"[{datetime.now().strftime('%H:%M:%S')}] {icao} {status} · arrives {fmt_time(arrival_iso)}")
            except Exception as e:
                print(f"[ERROR] {e}")
        await asyncio.sleep(POLL_SEC)

@asynccontextmanager
async def lifespan(app: FastAPI):
    task = asyncio.create_task(poll_loop())
    yield
    task.cancel()

app = FastAPI(lifespan=lifespan)

# ── Shared CSS/shell ──────────────────────────────────────────────────────────
_CSS = """
  :root {
    --bg:        #0a0a08;
    --surface:   #111110;
    --border:    #2a2a24;
    --amber:     #f5a623;
    --amber-dim: #7a5010;
    --green:     #39d353;
    --red:       #ff4444;
    --yellow:    #ffe066;
    --text:      #c8b88a;
    --dim:       #4a4538;
    --font-mono: 'Share Tech Mono', monospace;
    --font-disp: 'Bebas Neue', sans-serif;
  }
  *, *::before, *::after { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    background: var(--bg);
    color: var(--text);
    font-family: var(--font-mono);
    min-height: 100vh;
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: flex-start;
    padding: 2rem 1rem;
    background-image: repeating-linear-gradient(
      0deg, transparent, transparent 2px,
      rgba(0,0,0,0.15) 2px, rgba(0,0,0,0.15) 4px
    );
  }
  .header {
    width: 100%; max-width: 680px;
    display: flex; align-items: baseline; gap: 1rem;
    margin-bottom: 2rem;
    border-bottom: 1px solid var(--border);
    padding-bottom: 1rem;
  }
  .header h1 {
    font-family: var(--font-disp);
    font-size: 2.8rem; letter-spacing: 0.08em;
    color: var(--amber);
    text-shadow: 0 0 20px rgba(245,166,35,0.4);
    line-height: 1;
  }
  .header .sub { font-size: 0.75rem; color: var(--dim); letter-spacing: 0.15em; text-transform: uppercase; }
  .dot {
    width: 8px; height: 8px; border-radius: 50%;
    background: var(--green); box-shadow: 0 0 8px var(--green);
    animation: pulse 2s ease-in-out infinite;
    margin-left: auto; flex-shrink: 0;
  }
  @keyframes pulse { 0%, 100% { opacity: 1; } 50% { opacity: 0.3; } }
"""

_FONTS = '<link rel="preconnect" href="https://fonts.googleapis.com"><link href="https://fonts.googleapis.com/css2?family=Share+Tech+Mono&family=Bebas+Neue&display=swap" rel="stylesheet">'

# ── Routes ────────────────────────────────────────────────────────────────────
@app.get("/", response_class=HTMLResponse)
async def landing():
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>✈ Airport Pickup Monitor</title>
{_FONTS}
<style>
{_CSS}
  .search-card {{
    width: 100%; max-width: 680px;
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 4px;
    padding: 2rem 1.5rem;
    box-shadow: 0 0 60px rgba(0,0,0,0.8), inset 0 1px 0 rgba(255,255,255,0.03);
  }}
  .search-label {{
    font-size: 0.65rem; letter-spacing: 0.2em;
    color: var(--dim); text-transform: uppercase;
    margin-bottom: 1rem; display: block;
  }}
  .search-row {{ display: flex; gap: 0.75rem; }}
  input[type=text] {{
    flex: 1;
    background: var(--bg); border: 1px solid var(--border);
    color: var(--amber); font-family: var(--font-mono);
    font-size: 1.4rem; letter-spacing: 0.08em;
    padding: 0.6rem 0.8rem; border-radius: 3px;
    outline: none; text-transform: uppercase;
  }}
  input[type=text]::placeholder {{ color: var(--dim); }}
  input[type=text]:focus {{ border-color: var(--amber-dim); }}
  button {{
    background: var(--amber-dim); border: 1px solid var(--amber);
    color: var(--amber); font-family: var(--font-mono);
    font-size: 0.85rem; letter-spacing: 0.15em;
    padding: 0.6rem 1.2rem; border-radius: 3px;
    cursor: pointer; text-transform: uppercase;
  }}
  button:hover {{ background: rgba(245,166,35,0.2); }}
</style>
</head>
<body>
<div class="header">
  <h1>✈ ARRIVALS</h1>
  <span class="sub">Pickup Monitor</span>
  <div class="dot"></div>
</div>
<div class="search-card">
  <label class="search-label">Enter flight number</label>
  <div class="search-row">
    <input type="text" id="flight" placeholder="DAL1082" autofocus>
    <button onclick="go()">TRACK</button>
  </div>
</div>
<script>
  function go() {{
    const v = document.getElementById('flight').value.trim().toUpperCase();
    if (v) window.location.href = '/' + v;
  }}
  document.getElementById('flight').addEventListener('keydown', e => {{
    if (e.key === 'Enter') go();
  }});
</script>
</body>
</html>"""

@app.get("/location")
async def set_location(lat: float, lng: float):
    global user_origin
    user_origin = f"{lat},{lng}"
    return {"ok": True}

@app.get("/{flight_icao}", response_class=HTMLResponse)
async def board(flight_icao: str):
    global active_flight
    icao = flight_icao.upper()
    active_flight = icao
    with open("index.html") as f:
        return f.read().replace("__FLIGHT__", icao)

@app.get("/status/{flight_icao}", response_class=HTMLResponse)
async def status_fragment(flight_icao: str):
    global _notif

    icao = flight_icao.upper()

    # ── Flight data ────────────────────────────────────────────────────────
    flight_err = None
    flight     = None
    try:
        flight = await get_flight_cached(icao)
    except Exception as e:
        flight_err = str(e)

    arrival_iso  = (flight["actual"] or flight["estimated"] or flight["scheduled"]) if flight else None
    arrival_time = fmt_time(arrival_iso)
    delay_min    = flight["delay"] if flight else 0
    destination  = flight["destination"] if flight else None

    # ── Departure notification check ───────────────────────────────────────
    if flight and _notif["flight"] == icao and not _notif["departure_sent"]:
        arr_min_check = mins_until(arrival_iso)
        if arr_min_check is not None and user_origin and destination:
            try:
                dm = _drive_cache["min"] if _drive_cache["dest"] == destination and _drive_cache["min"] else None
                if dm is not None:
                    li = arr_min_check - (dm + PARK_WALK + COMFORT)
                    if 0 <= li <= 2:
                        _notif["departure_sent"] = True
                        asyncio.create_task(send_notification(
                            "🚗 Time to leave NOW",
                            f"Drive {dm} min + {PARK_WALK} min park/walk. Arrives {arrival_time}.",
                            priority="urgent", tags=["car", "rotating_light"],
                        ))
            except Exception:
                pass

    # ── Drive time ─────────────────────────────────────────────────────────
    drive_min  = None
    drive_html = '<div class="value mono dim">—</div>'
    drive_err  = None

    if not user_origin:
        drive_html = '<div class="value mono dim" style="font-size:0.7rem">ACQUIRING…</div>'
    elif destination and destination != "—":
        try:
            drive_min  = await get_drive_minutes_cached(user_origin, destination)
            drive_html = f'<div class="value mono">{drive_min} MIN</div>'
        except Exception as e:
            drive_err  = str(e)
            drive_html = '<div class="value mono dim">ERR</div>'

    arr_min = mins_until(arrival_iso)

    # ── Render ─────────────────────────────────────────────────────────────
    delay_badge = f'<span class="badge delay">+{delay_min} MIN DELAY</span>' if delay_min and delay_min > 0 else ""

    status_cls = {
        "scheduled": "status-scheduled",
        "active":    "status-active",
        "landed":    "status-landed",
        "cancelled": "status-cancelled",
    }.get(flight["status"] if flight else "", "")

    flight_status = flight["status"].upper() if flight else "—"
    origin        = flight["origin"]   if flight else "—"
    airline       = flight["airline"]  if flight else "—"
    terminal      = (flight["terminal"] or "—") if flight else "—"
    gate          = (flight["gate"]    or "—") if flight else "—"

    errors     = [e for e in [flight_err, drive_err] if e]
    error_html = "".join(f'<div class="error-bar">⚠ {e}</div>' for e in errors)
    arr_min_attr  = arr_min  if arr_min  is not None else ""
    drive_min_attr = drive_min if drive_min is not None else ""

    return f"""
{error_html}
<div class="board-row header-row">
  <span>FLIGHT</span><span>FROM</span><span>ARRIVES</span><span>STATUS</span>
</div>
<div class="board-row data-row">
  <span class="mono">{icao}</span>
  <span class="mono">{origin}</span>
  <span class="mono">{arrival_time} {delay_badge}</span>
  <span class="mono {status_cls}">{flight_status}</span>
</div>

<div class="divider"></div>

<div class="info-grid">
  <div class="info-cell">
    <div class="label">AIRLINE</div>
    <div class="value">{airline}</div>
  </div>
  <div class="info-cell">
    <div class="label">TERMINAL</div>
    <div class="value mono">{terminal}</div>
  </div>
  <div class="info-cell">
    <div class="label">GATE</div>
    <div class="value mono">{gate}</div>
  </div>
  <div class="info-cell">
    <div class="label">DRIVE TIME</div>
    {drive_html}
  </div>
</div>

<div class="divider"></div>

<div class="departure-panel" id="departure-panel"
     data-arr-min="{arr_min_attr}" data-drive-min="{drive_min_attr}">
  <div class="dep-label">LEAVE HOME AT</div>
  <div class="dep-time mono" id="dep-time">—</div>
  <div class="dep-sub" id="dep-sub">—</div>
</div>

<div class="footer">Last updated {datetime.now().strftime('%H:%M:%S')} · refreshing every 30s</div>
"""
