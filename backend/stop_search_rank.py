"""B3: ranking for GET /api/stops/search (SG Bus).

Drop-in helper. In the existing /api/stops/search handler, load the stop rows
(bus_stop_code, description, road_name, latitude, longitude; ~5.2k rows, the same
data /api/stops/all serves) and return:

    {"results": rank_stops(stops, q, limit)}

Ranking (same as localStopSearch() in bus/app.js, the offline fallback):
  0 exact code, 1 code prefix, 2 name starts with the query,
  3 every query word starts a word in the name (any order),
  4 ... in name + road, 5 name contains the query, 6 road contains the query.
Ties: shorter name first for name tiers, then stop code.
"""
import re

_WORD = re.compile(r"[^a-z0-9']+")


def _words(text: str) -> list[str]:
    return [w for w in _WORD.split(text) if w]


def rank_stops(stops, q: str, limit: int = 6):
    s = " ".join((q or "").lower().split())
    if not s:
        return []
    toks = _words(s)

    def prefix_in(words):
        return bool(toks) and all(any(w.startswith(t) for w in words) for t in toks)

    scored = []
    for st in stops:
        code = (st.get("bus_stop_code") or "").lower()
        desc = (st.get("description") or "").lower()
        road = (st.get("road_name") or "").lower()
        dw = _words(desc)
        if code == s:
            score = 0
        elif code.startswith(s):
            score = 1
        elif desc.startswith(s):
            score = 2
        elif prefix_in(dw):
            score = 3
        elif prefix_in(dw + _words(road)):
            score = 4
        elif s in desc:
            score = 5
        elif s in road:
            score = 6
        else:
            continue
        scored.append((score, len(st.get("description") or "") if score >= 2 else 0, st.get("bus_stop_code") or "", st))
    scored.sort(key=lambda x: x[:3])
    return [x[3] for x in scored[:limit]]
