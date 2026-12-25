"""
FastAPI application entry point.

Startup sequence
----------------
1. Create all DB tables (idempotent).
2. Seed monitored stops from MONITORED_STOPS env var.
3. Load the prediction model (trained nightly by delay_training.py).
4. Launch the background data-collection loop as an asyncio task.
5. Launch the checkpoint traffic scorer (checkpoint_scorer.py), every 5 min.

All API endpoints are available under "/api/". The app itself is served from
alstonshi.com/bus; any other path here redirects there (see old_frontend).
"""

import asyncio
import logging
import os
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import RedirectResponse, Response
from starlette.middleware.base import BaseHTTPMiddleware

from api_routes import router
from auth_routes import router as auth_router, hash_password, verify_password
from carpark_routes import router as carpark_router
from checkpoint_scorer import checkpoint_watcher
from mrt_routes import router as mrt_router
from push_routes import push_watcher, router as push_router
from route_shapes import router as shape_router
from rate_limit import RateLimitMiddleware
from config import DEFAULT_MONITORED_STOPS
from data_collector import start_data_collection, start_fast_tracking
from database import init_db, SessionLocal, User
from ml_model import model
from release_notes import seed_release_notes

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(name)s  %(message)s",
)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # ── Startup ───────────────────────────────────────────────────────────────
    logger.info("Initialising database …")
    init_db(seed_stops=DEFAULT_MONITORED_STOPS)

    # Provision the admin account from the ADMIN_PASSWORD env var (.env on the
    # server). Never hardcoded — this repo is public.
    admin_pw = os.getenv("ADMIN_PASSWORD")
    if admin_pw:
        db = SessionLocal()
        try:
            admin = db.query(User).filter_by(username="admin").first()
            if admin is None:
                db.add(User(username="admin", password_hash=hash_password(admin_pw), is_admin=True))
                logger.info("Admin account created.")
            else:
                if not verify_password(admin_pw, admin.password_hash):
                    admin.password_hash = hash_password(admin_pw)
                    logger.info("Admin password rotated from ADMIN_PASSWORD.")
                # Idempotently ensure the flag is set (covers pre-is_admin accounts).
                admin.is_admin = True
            db.commit()
        finally:
            db.close()
    else:
        logger.warning("ADMIN_PASSWORD not set — admin account not provisioned.")

    seed_release_notes()

    model.reload_if_changed()     # none yet: LTA's own times, until the collector's first training is done

    logger.info("Syncing bus stop directory from LTA …")
    try:
        from api_routes import _sync_stops_impl
        await _sync_stops_impl()
        logger.info("Bus stop directory synced.")
    except Exception as exc:
        logger.warning("Bus stop sync failed (non-fatal): %s", exc)

    logger.info("Starting background data collector …")
    collector_task = asyncio.create_task(start_data_collection())
    fast_task = asyncio.create_task(start_fast_tracking())
    warmer_task = asyncio.create_task(_admin_cache_warmer())
    push_task = asyncio.create_task(push_watcher())
    checkpoint_task = asyncio.create_task(checkpoint_watcher())

    yield

    # ── Shutdown ──────────────────────────────────────────────────────────────
    logger.info("Shutting down …")
    for task in (collector_task, fast_task, warmer_task, push_task, checkpoint_task):
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


async def _admin_cache_warmer() -> None:
    """Keep the Data tab's aggregates precomputed (see warm_admin_cache) so
    opening it never waits on a full-table scan. Starts after a short delay so
    it doesn't compete with startup, then refreshes every 5 minutes."""
    from api_routes import warm_admin_cache
    await asyncio.sleep(30)
    while True:
        await asyncio.to_thread(warm_admin_cache)
        await asyncio.sleep(300)


# ── App ───────────────────────────────────────────────────────────────────────

_PRODUCTION = not os.getenv("DEBUG")

app = FastAPI(
    title="Singapore AI Bus Predictor",
    description="Real-time bus arrivals with ML-adjusted predictions.",
    version="1.0.0",
    lifespan=lifespan,
    # Disable interactive docs in production — they expose the full API surface
    # and let anyone fire requests from a browser UI without credentials.
    docs_url=None if _PRODUCTION else "/docs",
    redoc_url=None if _PRODUCTION else "/redoc",
    openapi_url=None if _PRODUCTION else "/openapi.json",
)

# The app (and the Play TWA, which opens alstonshi.com/bus) is the only browser caller.
_ALLOWED_ORIGINS = [
    "https://alstonshi.com",
    "https://www.alstonshi.com",
]

# Per-IP request limits (rate_limit.py). Added first so it sits inside CORS and the
# security headers: a 429 still reaches the browser as a readable response.
app.add_middleware(RateLimitMiddleware)

app.add_middleware(
    CORSMiddleware,
    allow_origins=_ALLOWED_ORIGINS,
    allow_methods=["GET", "POST", "DELETE"],
    allow_headers=["Authorization", "Content-Type"],
)


# Request timing: slow requests (1 s or more, until the response starts) are
# logged at WARNING with the route template, never the raw path, so stop codes,
# tokens and IPs stay out of it; the rest only at DEBUG.
SLOW_REQUEST_MS = 1000
timing_log = logging.getLogger("kerbside.timing")


class _SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Inject defensive HTTP response headers on every reply, and time it."""
    async def dispatch(self, request: Request, call_next):
        t0 = time.perf_counter()
        response: Response = await call_next(request)
        ms = (time.perf_counter() - t0) * 1000
        template = getattr(request.scope.get("route"), "path", None) or "(unmatched)"
        # Routes included under the /api prefix report their router-relative path.
        if request.scope["path"].startswith("/api/") and not template.startswith("/api"):
            template = "/api" + template
        timing_log.log(logging.WARNING if ms >= SLOW_REQUEST_MS else logging.DEBUG,
                       "%s %s %d %.0f ms", request.method, template, response.status_code, ms)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Permissions-Policy"] = "geolocation=(), camera=(), microphone=()"
        # The service is only ever reached over HTTPS (Tailscale Funnel terminates
        # TLS). Tell browsers to refuse plain-HTTP for a year so a downgrade /
        # SSL-strip attack can't trick a client into sending a Bearer token in the
        # clear. No `preload`/`includeSubDomains` — keep the policy scoped.
        response.headers["Strict-Transport-Security"] = "max-age=31536000"
        # Remove the server banner so version-fingerprinting is harder
        if "server" in response.headers:
            del response.headers["server"]
        return response


app.add_middleware(_SecurityHeadersMiddleware)
# Compress large JSON/text responses (e.g. /api/stops/all ~5000 rows, the admin
# dashboards). ~5–10× smaller over the wire for a few ms of CPU.
app.add_middleware(GZipMiddleware, minimum_size=1024)

app.include_router(router, prefix="/api")
app.include_router(auth_router, prefix="/api")
app.include_router(carpark_router, prefix="/api")
app.include_router(mrt_router, prefix="/api")
app.include_router(push_router, prefix="/api")
app.include_router(shape_router, prefix="/api")

# This host used to serve its own copy of the app (last: 1.2.73). Old links and
# bookmarks now go to the real one. Registered AFTER the API routers.
_APP_URL = "https://alstonshi.com/bus/"
_SAME_NAME_PAGES = {"privacy.html", "delete-account.html"}
# Replaces the old copy's service worker: clears its caches, unregisters, and
# sends open windows to the app. Browsers re-fetch sw.js on navigation, and
# refuse a redirect for it, so this has to be a real script.
_RETIRE_SW = """self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (e) => e.waitUntil((async () => {
  for (const k of await caches.keys()) await caches.delete(k);
  await self.registration.unregister();
  for (const c of await self.clients.matchAll({ type: "window" })) c.navigate("%s");
})()));
""" % _APP_URL


@app.api_route("/{path:path}", methods=["GET", "HEAD"], include_in_schema=False)
def old_frontend(path: str) -> Response:
    if path == "api" or path.startswith("api/"):
        raise HTTPException(status_code=404, detail="Not Found")
    if path == "sw.js":
        return Response(_RETIRE_SW, media_type="text/javascript", headers={"Cache-Control": "no-cache"})
    return RedirectResponse(_APP_URL + (path if path in _SAME_NAME_PAGES else ""), status_code=302)


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
