"""Per-client-IP request limits for the public API (in-process, sliding window).

Why: the backend is a home PC served straight to the internet through Tailscale Funnel,
so password guessing, sign-up/feedback spam and plain request floods need a ceiling here.

Client IP: uvicorn runs with its default proxy_headers=True / forwarded_allow_ips=127.0.0.1,
so scope["client"] is already the visitor's address taken from the X-Forwarded-For header
that Funnel sets. Funnel replaces any X-Forwarded-For the visitor sends, so it can't be
spoofed through the public URL (checked 2026-12-07: a forged header was ignored).

Loopback and tailnet addresses (family devices, the server itself) are not limited.
The existing in-handler throttles (auth_routes._throttle, the feedback limiter) still apply;
these limits sit in front of them.
"""
import ipaddress
import json
import time
from collections import defaultdict, deque

# (method, exact path, max requests, window seconds). Checked in addition to the global limit.
ROUTE_LIMITS = [
    ("POST", "/api/auth/login", 5, 60),
    ("POST", "/api/auth/register", 5, 60),
    ("POST", "/api/auth/change-password", 5, 60),
    ("POST", "/api/auth/delete-account", 5, 60),
    ("POST", "/api/auth/google", 10, 60),
    ("POST", "/api/feedback", 5, 60),
    ("POST", "/api/push/alerts", 10, 60),
    ("POST", "/api/push/checkpoint-alerts", 10, 60),
]
# Real visitors peak below ~100 requests a minute (journal, 2026-12-04..07); scanners hit 300+.
GLOBAL_LIMIT = (240, 60)

_EXEMPT_NETS = [ipaddress.ip_network(n) for n in
                ("127.0.0.0/8", "::1/128", "100.64.0.0/10", "fd7a:115c:a1e0::/48")]
_MAX_KEYS = 20_000


def _exempt(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return any(addr in n for n in _EXEMPT_NETS)


def _limit_key(ip: str) -> str:
    """Bucket key: IPv6 by its /64 (one customer usually gets a whole /64, so rotating inside it
    must not mint fresh buckets); IPv4-mapped IPv6 as plain IPv4. Exemption checks use the raw address."""
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    if a.version == 6 and a.ipv4_mapped:
        return str(a.ipv4_mapped)
    return str(ipaddress.ip_network(f"{a}/64", strict=False)) if a.version == 6 else ip


class _Window:
    def __init__(self, limit: int, window: float):
        self.limit, self.window = limit, window
        self.hits: dict[str, deque] = defaultdict(deque)

    def hit(self, key: str, now: float) -> float:
        """Record a hit; return 0 if allowed, else seconds until a slot frees up."""
        q = self.hits[key]
        while q and now - q[0] >= self.window:
            q.popleft()
        if len(q) >= self.limit:
            return self.window - (now - q[0])
        q.append(now)
        if len(self.hits) > _MAX_KEYS:
            for k in [k for k, v in self.hits.items() if not v or now - v[-1] >= self.window]:
                del self.hits[k]
        return 0.0


class RateLimitMiddleware:
    """Pure ASGI middleware. Add it before CORSMiddleware so 429s still carry CORS headers."""

    def __init__(self, app):
        self.app = app
        self.global_window = _Window(*GLOBAL_LIMIT)
        self.routes = {(m, p): _Window(n, w) for m, p, n, w in ROUTE_LIMITS}

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] == "OPTIONS":
            return await self.app(scope, receive, send)
        client = scope.get("client")
        ip = client[0] if client else "unknown"
        if not _exempt(ip):
            now = time.monotonic()
            path = scope["path"].rstrip("/") or "/"
            route = self.routes.get((scope["method"], path))
            key = _limit_key(ip)
            wait = route.hit(key, now) if route else 0.0
            if not wait:
                wait = self.global_window.hit(key, now)
            if wait:
                return await _too_many(send, wait)
        return await self.app(scope, receive, send)


async def _too_many(send, wait: float) -> None:
    body = json.dumps({"detail": "Too many requests. Try again shortly."}).encode()
    await send({
        "type": "http.response.start",
        "status": 429,
        "headers": [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
            (b"retry-after", str(max(1, int(wait + 0.999))).encode()),
        ],
    })
    await send({"type": "http.response.body", "body": body})
