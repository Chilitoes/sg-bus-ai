# Kerbside (formerly SG Bus AI) — Real-time Arrivals & Predictions

A full-stack web application that shows real-time Singapore bus arrivals from the
LTA Datamall API and augments each arrival with an **AI-predicted adjustment**
computed by a Gradient Boosting model trained on historical delay patterns.

---

## How the AI prediction works

```
LTA API estimate  +  model_adjustment  =  AI predicted arrival
```

The model predicts *how many seconds* the next bus will arrive earlier (−) or
later (+) than the API claims, based on:

| Feature | Why |
|---|---|
| `hour_sin / hour_cos` | Cyclical time-of-day (midnight wraps to 1 am) |
| `dow_sin / dow_cos` | Cyclical day-of-week |
| `is_peak` | Mon–Fri 7–9 am or 5–7 pm flag |
| `is_weekend` | Sat/Sun flag |
| `load_code` | Bus crowding level (SEA/SDA/LSD) |
| `type_code` | Single-deck / double-deck / bendy |
| `wait_min` | Minutes until the current estimate (slip grows with distance) |
| `svc_cat` / `stop_cat` | Service and stop as categories |

**Ground-truth derivation** — the background collector re-finds each bus
across polls by tolerance (estimate within 4 min, seen within ~5 min), and
re-polls monitored stops every minute while a tracked bus is under 5 min away.
When a bus disappears *after it was due*, its last estimate is taken as the
actual arrival and every snapshot of it is labelled with
`residual = actual − estimate` (`label_v = 2`). Buses that vanish while still
far away are not counted as arrivals.

**Only when it helps** — the model trains on real labels only (no synthetic
bootstrap) and is validated on the most recent days it did not train on. The
adjustment is applied only in the wait bands where it beat raw LTA there by
2%+; elsewhere, and until there are 2 000 labels, the app shows LTA as-is.
`GET /api/model/status` reports the per-band comparison.

---

## Project structure

```
bus-ai-project/
├── backend/
│   ├── main.py            FastAPI app; startup + static file serving
│   ├── api_routes.py      /api/* endpoints
│   ├── ml_model.py        HistGradientBoostingRegressor wrapper
│   ├── data_collector.py  Async background LTA API poller
│   ├── database.py        SQLAlchemy models + session helpers
│   └── config.py          Env-var configuration
├── frontend/
│   ├── index.html         Single-page UI
│   ├── styles.css         Mobile-first stylesheet
│   └── app.js             Vanilla JS (no build step)
├── database/
│   └── schema.sql         Schema documentation
├── models/                Saved ML model (auto-created)
├── requirements.txt
├── .env.example
└── README.md
```

---

## Local setup

### 1. Get an LTA API key

Register at <https://datamall.lta.gov.sg/content/datamall/en/request-for-api.html>.
The key arrives by e-mail within 1–3 business days.

### 2. Clone / copy the project

```bash
cd bus-ai-project
```

### 3. Python environment

```bash
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

### 4. Environment variables

```bash
cp .env.example .env
# Edit .env and set LTA_API_KEY=your_key_here
```

### 5. Run

```bash
cd backend
python main.py
```

Open <http://localhost:8000> in a browser.

The app will:
1. Create `bus_data.db` (SQLite) automatically.
2. Train the ML model once enough real labels exist (until then, raw LTA is shown).
3. Start the background collector for the stops in `MONITORED_STOPS`.

---

## Configuration (`.env`)

| Variable | Default | Description |
|---|---|---|
| `LTA_API_KEY` | *(required)* | Your LTA Datamall account key |
| `DATABASE_URL` | `sqlite:///./bus_data.db` | SQLAlchemy DB URL |
| `COLLECTION_INTERVAL_MINUTES` | `5` | How often to poll LTA API |
| `MODEL_RETRAIN_INTERVAL_HOURS` | `1` | How often to retrain the model |
| `MONITORED_STOPS` | `83139,83141,…` | Comma-separated stops to collect data for |

---

## API reference

| Method | Path | Description |
|---|---|---|
| `GET` | `/api/arrivals/{stop_code}` | Real-time arrivals + AI predictions |
| `GET` | `/api/stats/{stop_code}` | Delay stats for charts (last 30 days) |
| `GET` | `/api/model/status` | Model metadata (MAE, training rows, etc.) |
| `POST` | `/api/model/retrain` | Trigger immediate model retrain |
| `GET` | `/api/monitor` | List monitored stops |
| `POST` | `/api/monitor/{stop_code}` | Add stop to collector |
| `DELETE` | `/api/monitor/{stop_code}` | Remove stop from collector |
| `POST` | `/api/auth/register` | Create an account `{username, password}` |
| `POST` | `/api/auth/login` | Log in, returns a bearer token |
| `POST` | `/api/auth/logout` | Revoke the current token |
| `GET` | `/api/auth/me` | Account info (auth) |
| `GET` | `/api/favourites` | List account favourites (auth) |
| `POST` | `/api/favourites/{stop_code}` | Add favourite (auth) |
| `DELETE` | `/api/favourites/{stop_code}` | Remove favourite (auth) |
| `POST` | `/api/favourites/sync` | Merge a local list into the account (auth) |

Interactive docs: <http://localhost:8000/docs>

### Data collection modes

| Mode | What | Ground truth? |
|---|---|---|
| Monitored stops | Polled every cycle (favourites auto-join) | Yes — disappearance tracking |
| Rotation scan | `ROTATION_BATCH_SIZE` (default 20) extra stops per cycle, sweeping all ~5,000 SG stops daily | No — snapshots only |
| Passive | Every visitor arrivals query is persisted as a snapshot | Yes, if the visitor keeps the page open |

---

## Deploying to a server (e.g. Ubuntu VPS / Render / Railway)

### Option A — Bare server

```bash
# Install Python 3.11+
pip install -r requirements.txt
# Set env vars (LTA_API_KEY, DATABASE_URL, etc.)
cd backend
uvicorn main:app --host 0.0.0.0 --port 8000
```

For production add a reverse proxy (nginx/caddy) with HTTPS.

### Option B — Docker

```dockerfile
FROM python:3.12-slim
WORKDIR /app
COPY . .
RUN pip install --no-cache-dir -r requirements.txt
EXPOSE 8000
CMD ["uvicorn", "backend.main:app", "--host", "0.0.0.0", "--port", "8000"]
```

```bash
docker build -t sg-bus-ai .
docker run -p 8000:8000 -e LTA_API_KEY=xxx sg-bus-ai
```

### Option C — Render / Railway (PaaS)

1. Push to GitHub.
2. Create a new Web Service; set **Start Command** to:
   `uvicorn backend.main:app --host 0.0.0.0 --port $PORT`
3. Add `LTA_API_KEY` as an environment variable in the dashboard.
4. For persistence, switch `DATABASE_URL` to a managed PostgreSQL URL.

---

## Using PostgreSQL instead of SQLite

```
DATABASE_URL=postgresql://user:password@host:5432/busai
```

The SQLAlchemy models are DB-agnostic; no code changes required.
Install the driver: `pip install psycopg2-binary`

---

## Improving model accuracy over time

The model improves automatically as the collector accumulates data:

1. **Day 1** — no labels yet; the app shows raw LTA estimates.
2. **Days 2–7** — labels accumulate; the model switches itself on per wait band
   once it beats LTA on held-out recent days.
3. **Month 1+** — weekday, weekend and peak patterns are covered.

You can force an immediate retrain via the API:
```bash
curl -X POST http://localhost:8000/api/model/retrain
```

Or add more stops to the collector to gather data faster:
```bash
curl -X POST http://localhost:8000/api/monitor/84009
```
