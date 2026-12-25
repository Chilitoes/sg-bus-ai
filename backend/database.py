"""
SQLAlchemy database models and session management.

Tables
------
bus_arrival_records  – raw API snapshots used to train the ML model
bus_tracking         – links consecutive snapshots of the same bus to derive
                       a ground-truth delay once the bus "disappears" from
                       the API (i.e. it has arrived)
monitored_stops      – bus stop codes the background collector polls
bus_stops            – full Singapore bus stop directory (synced from LTA)
checkpoint_samples   – Woodlands / Tuas traffic level per camera, every 5 min
"""

import hashlib
from datetime import datetime

from sqlalchemy import (
    Text,
    Boolean,
    Column,
    DateTime,
    Float,
    Index,
    Integer,
    String,
    UniqueConstraint,
    and_,
    create_engine,
    event,
    exists,
    inspect,
    or_,
    text,
)
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from config import DATABASE_URL

# ── Engine & session ──────────────────────────────────────────────────────────
connect_args = {"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {}
# Connection pool. SQLite connections are cheap file handles and WAL lets readers
# run side by side, so the pool is sized to the work that can really hold one at
# once rather than to the database: 10 kept open (each keeps its page cache warm,
# which matters on the HDD) plus up to 20 for bursts, still below the 40 worker
# threads that run sync endpoints. Writes queue on SQLite's single writer lock
# (busy_timeout below), not on the pool. A request that still finds the pool empty
# gives up after 10 s (SQLAlchemy's default is 30 s): it waits in a worker thread,
# never on the event loop, and a fast 500 beats a long hang.
POOL_SIZE, POOL_MAX_OVERFLOW, POOL_TIMEOUT_SEC = 10, 20, 10
engine = create_engine(
    DATABASE_URL, connect_args=connect_args,
    **({"pool_size": POOL_SIZE, "max_overflow": POOL_MAX_OVERFLOW, "pool_timeout": POOL_TIMEOUT_SEC}
       if DATABASE_URL.startswith("sqlite") and ":memory:" not in DATABASE_URL else {}),
)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


# SQLite tuning: WAL lets readers run concurrently with a writer (the background
# collector + every passive-collection write would otherwise lock out readers),
# and busy_timeout makes a writer wait instead of erroring with "database is
# locked". Applied per-connection; no-op on non-SQLite engines.
if DATABASE_URL.startswith("sqlite"):
    @event.listens_for(engine, "connect")
    def _set_sqlite_pragmas(dbapi_conn, _record):  # noqa: ANN001
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA busy_timeout=5000")
        cur.execute("PRAGMA synchronous=NORMAL")
        cur.close()


class Base(DeclarativeBase):
    pass


# ── Models ────────────────────────────────────────────────────────────────────

class BusArrivalRecord(Base):
    """
    One row per (collection_time, stop, service, bus slot).

    The 'delay_seconds' column is populated retroactively by the tracker once
    we know the bus arrived (i.e. the tracking row is closed).
    Positive delay  → bus ran late vs its first reported estimate.
    Negative delay  → bus ran early.
    """
    __tablename__ = "bus_arrival_records"

    id = Column(Integer, primary_key=True, index=True)
    bus_stop_code    = Column(String(10), index=True, nullable=False)
    bus_service      = Column(String(10), index=True, nullable=False)
    # ISO-8601 timestamp when we queried the API
    collection_time  = Column(DateTime, nullable=False, default=datetime.utcnow)
    # Estimated arrival reported by the LTA API at collection_time
    estimated_arrival = Column(DateTime, nullable=False)
    # Seconds until arrival at collection_time  (estimated_arrival − collection_time)
    wait_seconds     = Column(Float, nullable=False)
    # Populated once we have ground truth
    delay_seconds    = Column(Float, nullable=True)

    # Derived convenience columns (denormalised for fast ML queries)
    hour_of_day  = Column(Integer, nullable=False)   # 0–23
    day_of_week  = Column(Integer, nullable=False)   # 0=Mon … 6=Sun
    is_peak      = Column(Boolean, nullable=False, default=False)
    is_weekend   = Column(Boolean, nullable=False, default=False)

    bus_load  = Column(String(5), nullable=True)   # SEA | SDA | LSD
    bus_type  = Column(String(5), nullable=True)   # SD | DD | BD
    # Which slot this came from (1/2/3)
    slot = Column(Integer, nullable=True)
    # Labelling method that wrote delay_seconds. 2 = tolerant re-linking with
    # an arrival check (2026-11). NULL on older labels, which keyed each bus by
    # its exact estimate minute and so mistook most estimate jumps for an
    # arrival; the model trains on version 2 only.
    label_v = Column(Integer, nullable=True)
    # Where the bus was, and whether LTA tracked it (False: timetable time).
    # Collected from 2026-12-26 on, to test better predictions.
    lat       = Column(Float, nullable=True)
    lng       = Column(Float, nullable=True)
    monitored = Column(Boolean, nullable=True)


class BusTracking(Base):
    """
    Tracks a specific bus journey across consecutive API polls so we can
    compute a ground-truth delay when the bus disappears from the API.

    A bus is identified by (stop, service, rounded estimated_arrival).
    We round to the nearest minute to tolerate small API fluctuations.
    """
    __tablename__ = "bus_tracking"
    __table_args__ = (
        UniqueConstraint("bus_stop_code", "bus_service", "arrival_key",
                         name="uq_tracking"),
    )

    id = Column(Integer, primary_key=True, index=True)
    bus_stop_code = Column(String(10), index=True, nullable=False)
    bus_service   = Column(String(10), nullable=False)
    # Rounded estimated arrival used as a stable key across polls
    arrival_key   = Column(DateTime, nullable=False)

    first_seen        = Column(DateTime, nullable=False)
    first_estimate    = Column(DateTime, nullable=False)
    last_seen         = Column(DateTime, nullable=True)
    last_estimate     = Column(DateTime, nullable=True)

    # Filled in once the bus disappears (arrived)
    is_closed       = Column(Boolean, default=False, nullable=False)
    delay_seconds   = Column(Float, nullable=True)  # last_estimate − first_estimate


class BusStop(Base):
    """Full Singapore bus stop directory, synced from LTA on startup."""
    __tablename__ = "bus_stops"

    bus_stop_code = Column(String(10), primary_key=True)
    road_name     = Column(String(100), nullable=True)
    description   = Column(String(200), nullable=True)
    latitude      = Column(Float, nullable=True)
    longitude     = Column(Float, nullable=True)
    synced_at     = Column(DateTime, default=datetime.utcnow, nullable=False)


class MonitoredStop(Base):
    """Bus stop codes the background data collector actively polls.

    Favourited stops are added automatically and polled only while someone
    still has them saved (see collected_stop_clause). ``pinned`` stops (added
    by the admin or the MONITORED_STOPS env var) are polled regardless."""
    __tablename__ = "monitored_stops"

    bus_stop_code = Column(String(10), primary_key=True)
    added_at      = Column(DateTime, default=datetime.utcnow, nullable=False)
    is_active     = Column(Boolean, default=True, nullable=False)
    pinned        = Column(Boolean, default=False, nullable=False)


class BusRoute(Base):
    """LTA bus route data: which stops each service visits, in sequence order."""
    __tablename__ = "bus_routes"
    __table_args__ = (
        UniqueConstraint("service_no", "direction", "stop_sequence", name="uq_route_seq"),
    )

    id            = Column(Integer, primary_key=True)
    service_no    = Column(String(10), nullable=False, index=True)
    direction     = Column(Integer, nullable=False)
    stop_sequence = Column(Integer, nullable=False)
    bus_stop_code = Column(String(10), nullable=False, index=True)
    distance_km   = Column(Float, nullable=True)
    synced_at     = Column(DateTime, default=datetime.utcnow, nullable=False)


class User(Base):
    """Registered account.

    Two ways to sign in:
    - Password accounts: ``password_hash`` is a salted PBKDF2 hash.
    - Google accounts: ``google_sub`` is the Google subject id; ``password_hash``
      holds an unusable random hash so password login can never succeed.
    """
    __tablename__ = "users"

    id            = Column(Integer, primary_key=True)
    username      = Column(String(30), unique=True, index=True, nullable=False)
    password_hash = Column(String(200), nullable=False)
    created_at    = Column(DateTime, default=datetime.utcnow, nullable=False)

    # Explicit admin flag — authorization no longer depends on the username
    # string being "admin". Set only on the provisioned admin account.
    is_admin      = Column(Boolean, default=False, nullable=False)

    # OAuth / profile (nullable: password-only accounts leave these empty)
    email         = Column(String(255), index=True, nullable=True)
    google_sub    = Column(String(64), unique=True, index=True, nullable=True)
    auth_provider = Column(String(20), default="password", nullable=True)
    # Human name exactly as the provider gives it ("Jayden Ng"). `username` is
    # the login handle, restricted to [A-Za-z0-9_], so it can't keep the space —
    # this is what the UI greets people by.
    display_name  = Column(String(120), nullable=True)

    # Notifications: all system notifications created after this timestamp are
    # "unread" for this user. NULL means never checked → all are unread.
    notifications_seen_at = Column(DateTime, nullable=True)


class UserSession(Base):
    """Opaque bearer tokens. One row per logged-in device; revocable.
    Only the token's SHA-256 (token_hash()) is stored, so a leaked database
    can't be replayed as live logins."""
    __tablename__ = "user_sessions"

    token_hash = Column(String(64), primary_key=True)
    user_id    = Column(Integer, index=True, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    last_used  = Column(DateTime, default=datetime.utcnow, nullable=False)


class UserFavourite(Base):
    """Server-side favourite stops, so they follow the account across devices."""
    __tablename__ = "user_favourites"
    __table_args__ = (
        UniqueConstraint("user_id", "bus_stop_code", name="uq_user_fav"),
    )

    id            = Column(Integer, primary_key=True)
    user_id       = Column(Integer, index=True, nullable=False)
    bus_stop_code = Column(String(10), nullable=False)
    description   = Column(String(200), nullable=True)
    road_name     = Column(String(100), nullable=True)
    added_at      = Column(DateTime, default=datetime.utcnow, nullable=False)


class SavedCarpark(Base):
    """Carparks a user saved (Carpark tab), synced across their devices.
    Live lot counts aren't stored — they're merged in from the LTA snapshot."""
    __tablename__ = "saved_carparks"
    __table_args__ = (
        UniqueConstraint("user_id", "carpark_id", name="uq_user_carpark"),
    )

    id         = Column(Integer, primary_key=True)
    user_id    = Column(Integer, index=True, nullable=False)
    carpark_id = Column(String(20), nullable=False)
    name       = Column(String(200), nullable=True)
    added_at   = Column(DateTime, default=datetime.utcnow, nullable=False)


class RouteShape(Base):
    """Road-following geometry for one direction of a bus service, derived
    once from OSRM (see route_shapes.py). coords: JSON [[lat, lng], …];
    stop_index: JSON list, the coords index of each stop in sequence."""
    __tablename__ = "route_shapes"
    __table_args__ = (
        UniqueConstraint("service_no", "direction", name="uq_route_shape"),
    )

    id            = Column(Integer, primary_key=True)
    service_no    = Column(String(10), nullable=False, index=True)
    direction     = Column(Integer, nullable=False)
    coords        = Column(Text, nullable=False)
    stop_index    = Column(Text, nullable=False)
    straight_legs = Column(Integer, default=0, nullable=False)
    created_at    = Column(DateTime, default=datetime.utcnow, nullable=False)


class PushAlert(Base):
    """A pending bus alert delivered by Web Push, so it reaches the phone even
    when the app is closed (see push_routes.py). One-shot: deleted once sent,
    cancelled or expired. Not tied to an account; `id` is a random secret the
    device uses to cancel it.

    kind "arrive": ping when the next bus (after `skip_until`) of `service_no`
                   is ~1 min from `watch_stop`.
    kind "alight": the rider is on (or about to board at `board_stop`) a bus of
                   `service_no`; ping when that bus reaches `watch_stop`, the
                   stop before `dest_stop`. The bus is followed by its live
                   position (`bus_lat`/`bus_lng`), updated every poll.
    kind "checkpoint": ping once when checkpoint `watch_stop` ("woodlands" |
                   "tuas"), direction `service_no` ("in" | "out"), reads
                   Moderate or better twice in a row (checkpoint_samples).
    """
    __tablename__ = "push_alerts"

    id          = Column(String(40), primary_key=True)
    kind        = Column(String(10), nullable=False)
    endpoint    = Column(String(1000), nullable=False, index=True)
    p256dh      = Column(String(200), nullable=False)
    auth        = Column(String(100), nullable=False)
    service_no  = Column(String(8), nullable=False)
    watch_stop  = Column(String(10), nullable=False)
    board_stop  = Column(String(10), nullable=True)
    dest_stop   = Column(String(10), nullable=True)
    title_stop  = Column(String(120), nullable=True)   # name used in the message
    skip_until  = Column(DateTime, nullable=True)       # UTC; ignore buses due before this
    bus_lat     = Column(Float, nullable=True)
    bus_lng     = Column(Float, nullable=True)
    phase       = Column(String(10), nullable=True)     # alight: "boarding" | "riding"
    created_at  = Column(DateTime, default=datetime.utcnow, nullable=False)
    expires_at  = Column(DateTime, nullable=False)
    client_ip   = Column(String(64), nullable=True, index=True)  # rate_limit._limit_key form


class SavedStation(Base):
    """MRT/LRT stations a user saved (MRT map mode), synced across devices.
    Keyed by station name, as used by /api/mrt/station/{name}."""
    __tablename__ = "saved_stations"
    __table_args__ = (
        UniqueConstraint("user_id", "station", name="uq_user_station"),
    )

    id       = Column(Integer, primary_key=True)
    user_id  = Column(Integer, index=True, nullable=False)
    station  = Column(String(60), nullable=False)
    added_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class SavedJourney(Base):
    """Saved origin→destination pairs stored per user account."""
    __tablename__ = "saved_journeys"
    __table_args__ = (
        UniqueConstraint("user_id", "from_lat", "from_lng", "to_lat", "to_lng",
                         name="uq_user_journey"),
    )

    id        = Column(Integer, primary_key=True)
    user_id   = Column(Integer, index=True, nullable=False)
    from_name = Column(String(200), nullable=False)
    from_lat  = Column(Float, nullable=False)
    from_lng  = Column(Float, nullable=False)
    to_name   = Column(String(200), nullable=False)
    to_lat    = Column(Float, nullable=False)
    to_lng    = Column(Float, nullable=False)
    saved_at  = Column(DateTime, default=datetime.utcnow, nullable=False)


class Feedback(Base):
    """User-submitted feedback (anonymous; no auth required)."""
    __tablename__ = "feedback"

    id           = Column(Integer, primary_key=True)
    rating       = Column(Integer, nullable=True)         # 1–5
    message      = Column(String(2000), nullable=True)
    context      = Column(String(50),   nullable=True)    # e.g. "arrivals", "plan"
    username     = Column(String(50),   nullable=True)    # logged-in user, if any
    ip_address   = Column(String(45),   nullable=True)    # IPv4 or IPv6
    user_agent   = Column(String(300),  nullable=True)
    submitted_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class SystemNotification(Base):
    """Admin-created system notifications visible to all logged-in users."""
    __tablename__ = "system_notifications"

    id         = Column(Integer, primary_key=True)
    title      = Column(String(120), nullable=False)
    body       = Column(String(2000), nullable=True)
    level      = Column(String(10), default="info", nullable=False)  # info | warning | update
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    # Set when an admin re-broadcasts this as a popup; clients show it once per
    # new popup_at, even if already read.
    popup_at   = Column(DateTime, nullable=True)


class DailyActivity(Base):
    """Daily request counters keyed by (date_sgt, metric, label).

    Metrics: "arrivals" (label=stop_code), "journey_plan", "multimodal_plan".
    Incremented as FastAPI background tasks so they never slow a response.
    """
    __tablename__ = "daily_activity"
    __table_args__ = (
        UniqueConstraint("date", "metric", "label", name="uq_daily_activity"),
    )

    id     = Column(Integer, primary_key=True)
    date   = Column(String(10), nullable=False, index=True)  # "YYYY-MM-DD" SGT
    metric = Column(String(30), nullable=False)
    label  = Column(String(30), nullable=False, default="")
    count  = Column(Integer,    default=0,      nullable=False)


class CheckpointSample(Base):
    """One scored camera image at a checkpoint (checkpoint_scorer.py).

    direction "in" = into Singapore, "out" = to JB. `count` is the weighted
    vehicle count in that direction's lane polygon (car 1, motorcycle 0.5,
    bus/lorry 2); `level` indexes checkpoint_scorer.LEVELS (0 clear … 3 jammed).
    """
    __tablename__ = "checkpoint_samples"
    __table_args__ = (
        UniqueConstraint("camera", "direction", "taken_at", name="uq_checkpoint_sample"),
        Index("ix_checkpoint_samples_cp_time", "checkpoint", "direction", "taken_at"),
    )

    id         = Column(Integer, primary_key=True)
    taken_at   = Column(DateTime, nullable=False, index=True)   # UTC, when LTA took the photo
    checkpoint = Column(String(12), nullable=False)             # "woodlands" | "tuas"
    direction  = Column(String(4), nullable=False)              # "in" | "out"
    camera     = Column(String(8), nullable=False)
    count      = Column(Float, nullable=False)
    level      = Column(Integer, nullable=False)
    travel_min = Column(Integer, nullable=True)                 # LTA EstTravelTimes, SG-side stretch


# ── Helpers ───────────────────────────────────────────────────────────────────

def token_hash(token: str) -> str:
    """What user_sessions stores for a bearer token."""
    return hashlib.sha256(token.encode()).hexdigest()


def collected_stop_clause():
    """Monitored stops the collector polls: active, and either pinned or still
    in at least one user's favourites (so a deleted favourite stops costing
    LTA calls)."""
    favourited = exists().where(UserFavourite.bus_stop_code == MonitoredStop.bus_stop_code)
    return and_(MonitoredStop.is_active.is_(True), or_(MonitoredStop.pinned.is_(True), favourited))


def get_db():
    """FastAPI dependency that yields a DB session and closes it afterwards."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def get_db_connected():
    """get_db for async endpoints that still run queries themselves: the pool
    checkout happens here, in FastAPI's worker thread, so waiting for a free
    connection can never freeze the event loop. The session then keeps that
    connection until the request ends."""
    db = SessionLocal()
    try:
        db.connection()
        yield db
    finally:
        db.close()


def _migrate_feedback_columns() -> None:
    """Add username/ip_address/user_agent to a pre-existing feedback table."""
    insp = inspect(engine)
    if "feedback" not in insp.get_table_names():
        return
    existing = {c["name"] for c in insp.get_columns("feedback")}
    additions = {
        "username":   "VARCHAR(50)",
        "ip_address": "VARCHAR(45)",
        "user_agent": "VARCHAR(300)",
    }
    with engine.begin() as conn:
        for name, ddl in additions.items():
            if name not in existing:
                conn.execute(text(f"ALTER TABLE feedback ADD COLUMN {name} {ddl}"))


def _migrate_user_columns() -> None:
    """Add the OAuth columns to a pre-existing ``users`` table.

    ``create_all`` only creates *missing tables*, never missing columns, so an
    older database that predates Google sign-in needs the new columns added by
    hand. Portable across SQLite and PostgreSQL.
    """
    insp = inspect(engine)
    if "users" not in insp.get_table_names():
        return
    existing = {c["name"] for c in insp.get_columns("users")}
    additions = {
        "email": "VARCHAR(255)",
        "google_sub": "VARCHAR(64)",
        "auth_provider": "VARCHAR(20) DEFAULT 'password'",
        "display_name": "VARCHAR(120)",
    }
    with engine.begin() as conn:
        for name, ddl in additions.items():
            if name not in existing:
                conn.execute(text(f"ALTER TABLE users ADD COLUMN {name} {ddl}"))
        # Unique index on google_sub (NULLs are allowed to repeat on both engines)
        conn.execute(text(
            "CREATE UNIQUE INDEX IF NOT EXISTS ix_users_google_sub "
            "ON users (google_sub)"
        ))


def _migrate_notifications_column() -> None:
    """Add notifications_seen_at to a pre-existing users table."""
    insp = inspect(engine)
    if "users" not in insp.get_table_names():
        return
    existing = {c["name"] for c in insp.get_columns("users")}
    if "notifications_seen_at" not in existing:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE users ADD COLUMN notifications_seen_at DATETIME"))


def _migrate_notification_popup_column() -> None:
    """Add popup_at to a pre-existing system_notifications table."""
    insp = inspect(engine)
    if "system_notifications" not in insp.get_table_names():
        return
    existing = {c["name"] for c in insp.get_columns("system_notifications")}
    if "popup_at" not in existing:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE system_notifications ADD COLUMN popup_at DATETIME"))


def _migrate_admin_column() -> None:
    """Add the is_admin flag to a pre-existing users table and set it on the
    existing 'admin' account so it keeps its access after the upgrade."""
    insp = inspect(engine)
    if "users" not in insp.get_table_names():
        return
    existing = {c["name"] for c in insp.get_columns("users")}
    if "is_admin" not in existing:
        with engine.begin() as conn:
            # SQLite needs a literal default; 0/1 works on both SQLite and Postgres.
            conn.execute(text("ALTER TABLE users ADD COLUMN is_admin BOOLEAN NOT NULL DEFAULT 0"))
            conn.execute(text("UPDATE users SET is_admin = 1 WHERE lower(username) = 'admin'"))


def _migrate_label_version_column() -> None:
    """Add label_v to a pre-existing bus_arrival_records table (O(1) in SQLite)."""
    insp = inspect(engine)
    if "bus_arrival_records" not in insp.get_table_names():
        return
    existing = {c["name"] for c in insp.get_columns("bus_arrival_records")}
    if "label_v" not in existing:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE bus_arrival_records ADD COLUMN label_v INTEGER"))


def _migrate_bus_position_columns() -> None:
    """Add lat, lng and monitored to a pre-existing bus_arrival_records table (instant: no rows are rewritten)."""
    insp = inspect(engine)
    if "bus_arrival_records" not in insp.get_table_names():
        return
    have = {c["name"] for c in insp.get_columns("bus_arrival_records")}
    with engine.begin() as conn:
        for name, ddl in (("lat", "FLOAT"), ("lng", "FLOAT"), ("monitored", "BOOLEAN")):
            if name not in have:
                conn.execute(text(f"ALTER TABLE bus_arrival_records ADD COLUMN {name} {ddl}"))


def _migrate_arrival_indexes() -> None:
    """Composite / partial indexes for the hot bus_arrival_records read paths.

    create_all() only builds indexes when it first creates a table, so an
    existing database needs them added explicitly. Partial indexes
    (WHERE delay_seconds IS NOT NULL) are far smaller because only the labelled
    minority of rows is indexed, and every hot aggregation filters on exactly
    that predicate. Each statement is independent and best-effort.
    """
    if "bus_arrival_records" not in inspect(engine).get_table_names():
        return
    statements = [
        # /arrivals reliability + /stats: stop + time window over labelled rows.
        "CREATE INDEX IF NOT EXISTS ix_arr_stop_time_lbl ON bus_arrival_records "
        "(bus_stop_code, collection_time) WHERE delay_seconds IS NOT NULL",
        # Leaderboards: time window over labelled rows, grouped by service/stop.
        "CREATE INDEX IF NOT EXISTS ix_arr_time_lbl ON bus_arrival_records "
        "(collection_time) WHERE delay_seconds IS NOT NULL",
        # Heatmap: group-by (day_of_week, hour_of_day) over labelled rows.
        "CREATE INDEX IF NOT EXISTS ix_arr_dow_hour_lbl ON bus_arrival_records "
        "(day_of_week, hour_of_day) WHERE delay_seconds IS NOT NULL",
        # Collector back-fill: find the open (delay NULL) row for a tracked bus.
        "CREATE INDEX IF NOT EXISTS ix_arr_stop_svc_est ON bus_arrival_records "
        "(bus_stop_code, bus_service, estimated_arrival)",
        # Daily prune scans by collection_time.
        "CREATE INDEX IF NOT EXISTS ix_arr_collection_time ON bus_arrival_records "
        "(collection_time)",
    ]
    for stmt in statements:
        try:
            with engine.begin() as conn:
                conn.execute(text(stmt))
        except Exception:  # noqa: BLE001 — a single index failure must not block startup
            pass


def _migrate_monitored_pinned() -> None:
    """Add monitored_stops.pinned. On that first run, pin the active stops
    nobody has favourited (seeded or admin-added) so they keep being polled."""
    insp = inspect(engine)
    if "monitored_stops" not in insp.get_table_names():
        return
    if "pinned" in {c["name"] for c in insp.get_columns("monitored_stops")}:
        return
    with engine.begin() as conn:
        conn.exec_driver_sql("BEGIN IMMEDIATE")  # sqlite3 auto-commits DDL otherwise; keep the whole migration atomic
        conn.execute(text("ALTER TABLE monitored_stops ADD COLUMN pinned BOOLEAN NOT NULL DEFAULT 0"))
        conn.execute(text(
            "UPDATE monitored_stops SET pinned = 1 WHERE is_active = 1 AND bus_stop_code NOT IN "
            "(SELECT bus_stop_code FROM user_favourites)"
        ))


def _migrate_push_client_ip() -> None:
    """Add push_alerts.client_ip (per-network alert cap)."""
    insp = inspect(engine)
    if "push_alerts" not in insp.get_table_names():
        return
    if "client_ip" not in {c["name"] for c in insp.get_columns("push_alerts")}:
        with engine.begin() as conn:
            conn.exec_driver_sql("BEGIN IMMEDIATE")
            conn.execute(text("ALTER TABLE push_alerts ADD COLUMN client_ip VARCHAR(64)"))
            conn.execute(text("CREATE INDEX IF NOT EXISTS ix_push_alerts_client_ip ON push_alerts (client_ip)"))


def _migrate_session_token_hash() -> None:
    """Replace plain-text session tokens with their SHA-256, in place, so
    nobody is logged out. Runs once: it renames the `token` column to
    `token_hash` in the same transaction, so a second run finds nothing to do
    and a failure leaves the table untouched."""
    insp = inspect(engine)
    if "user_sessions" not in insp.get_table_names():
        return
    if "token" not in {c["name"] for c in insp.get_columns("user_sessions")}:
        return
    with engine.begin() as conn:
        conn.exec_driver_sql("BEGIN IMMEDIATE")  # sqlite3 auto-commits DDL otherwise; keep the whole migration atomic
        plain = [row[0] for row in conn.execute(text("SELECT token FROM user_sessions"))]
        conn.execute(text("ALTER TABLE user_sessions RENAME COLUMN token TO token_hash"))
        for tok in plain:
            conn.execute(text("UPDATE user_sessions SET token_hash = :h WHERE token_hash = :t"),
                         {"h": token_hash(tok), "t": tok})


def init_db(seed_stops: list[str] | None = None) -> None:
    """Create all tables and optionally seed the monitored-stops list."""
    Base.metadata.create_all(bind=engine)
    _migrate_user_columns()
    _migrate_feedback_columns()
    _migrate_notifications_column()
    _migrate_notification_popup_column()
    _migrate_admin_column()
    _migrate_label_version_column()
    _migrate_bus_position_columns()
    _migrate_arrival_indexes()
    _migrate_monitored_pinned()
    _migrate_push_client_ip()
    _migrate_session_token_hash()
    # DailyActivity and CheckpointSample are whole new tables: create_all makes
    # them (with their indexes); no column migration needed.
    if seed_stops:
        db = SessionLocal()
        try:
            for code in seed_stops:
                row = db.query(MonitoredStop).filter_by(bus_stop_code=code).first()
                if row:
                    row.pinned = True
                else:
                    db.add(MonitoredStop(bus_stop_code=code, pinned=True))
            db.commit()
        finally:
            db.close()
