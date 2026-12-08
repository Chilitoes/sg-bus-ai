# Kerbside (formerly SG Bus AI) — Claude Context

## Project overview

Kerbside (formerly SG Bus AI) is a PWA at **alstonshi.com/bus** that predicts Singapore bus arrival times using historical LTA data.

Two-repo architecture:
- **`chilitoes/sg-bus-ai`** — FastAPI backend + SQLite DB + background data collector. `frontend/` is an old mirror of the app; the backend no longer serves it (non-API paths redirect to alstonshi.com/bus).
- **`chilitoes/main-portfolio`** — GitHub Pages site; the PWA lives at `bus/` (HTML, CSS, JS). GitHub Actions deploys `main` to alstonshi.com.

## Backend deployment

The backend runs as a **systemd service on the user's own Linux machine** — it is NOT on Fly.io, Railway, Render, or any cloud host.

It binds to `127.0.0.1:8000` and is exposed publicly over HTTPS via **Tailscale Funnel**.

### Redeploy after a backend change

SSH into the Linux machine and run:

```bash
cd ~/sg-bus-ai && git pull origin main && sudo systemctl restart sg-bus-ai
```

If `requirements.txt` changed, install first:

```bash
cd ~/sg-bus-ai && git pull origin main && .venv/bin/pip install -r requirements.txt && sudo systemctl restart sg-bus-ai
```

Web Push (bus alerts with the app closed, `backend/push_routes.py`) generates its
signing key on first start at `backend/vapid_private.pem` (gitignored). Keep that
file: replacing it invalidates every phone's push subscription.

### Useful commands

| Command | Purpose |
|---|---|
| `journalctl -u sg-bus-ai -f` | Tail live backend logs |
| `systemctl status sg-bus-ai` | Check service is running |
| `sudo systemctl restart sg-bus-ai` | Restart after a git pull |
| `tailscale funnel status` | Show the public HTTPS URL |

### Service details

- Service file: `/etc/systemd/system/sg-bus-ai.service` (source: `deploy/sg-bus-ai.service`)
- Working directory: `~/sg-bus-ai/backend`
- Venv: `~/sg-bus-ai/.venv`
- Env vars (LTA_API_KEY etc.): `~/sg-bus-ai/.env`
- Port: `8000` (localhost only; Tailscale Funnel proxies HTTPS → 8000)

## Frontend deployment

Frontend changes go in `chilitoes/main-portfolio` under `bus/`. Push to `main` and GitHub Actions deploys automatically. No manual step needed.

When bumping a version:
1. Update `APP_VERSION` in `bus/app.js`
2. Update `CACHE` in `bus/sw.js` (e.g. `sgbus-shell-v1.1.13`)
3. Update `?v=` query strings on `<link>` and `<script>` tags in `bus/index.html`

## Safe fallback version

Branch **`safe-v1.2.40`** in both repos is the known-good version from before the
MapLibre 3D map migration (bus app v1.2.40: Leaflet maps, push alerts working).
Don't delete or move it. To roll back:

- Frontend: in `main-portfolio`, `git checkout safe-v1.2.40 -- bus/`, bump the version
  past the current one (see the checklist below) so phones refresh, commit, push `main`.
- Backend: in `sg-bus-ai`, `git checkout safe-v1.2.40 -- backend/ frontend/ requirements.txt`,
  commit, push `main`, then redeploy as above.

## Development branch

Active feature branch: `claude/bus-portfolio-page-3yo82i` (both repos)

## Checkpoint traffic levels

`backend/checkpoint_scorer.py` scores the Woodlands and Tuas LTA cameras every
5 min (started from `main.py`): YOLOX-S (Apache-2.0) on onnxruntime, CPU only,
vehicles counted inside a hand-drawn lane polygon per direction, mapped to
Clear / Moderate / Busy / Jammed. Rows go to `checkpoint_samples`;
`/api/checkpoint/traffic` returns `levels`, `/api/checkpoint/history` the weekly
grid; `/api/push/checkpoint-alerts` is the "tell me when it eases" push.

- Model file: `models/yolox_s.onnx` (gitignored). Downloaded on first run from
  the YOLOX GitHub release and checked against a SHA-256 in the code.
- Backfill the camera archive (read-only input, skips rows already stored):
  `cd backend && ../.venv/bin/python -m checkpoint_scorer backfill /mnt/hdd/staging/checkpoint-cams`
- Tests: `cd backend && ../.venv/bin/python -m unittest tests.test_checkpoint -v`
- Polygons and thresholds are tuned to the current camera framing. If LTA moves
  a camera, re-draw its polygon and re-check thresholds.
