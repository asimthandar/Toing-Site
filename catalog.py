"""Live catalog adapter for the Flask site.

The repo already speaks to Swiggy through small handler modules written for
Vercel. This module calls their `handle()` functions directly and keeps a
short in-process cache so a page render does not hammer Swiggy:

  restaurants.py  -> the live restaurant list for a lat/lng
  menu_search.py  -> one restaurant's real dishes (menu/pl is WAF-blocked)
  menu.py         -> the real menu when Swiggy stops challenging it
  search.py       -> live dish / restaurant search

Nothing here invents a restaurant, dish or price. When Swiggy answers with
nothing, the callers get an empty list and a truthful note.
"""
import threading
import time

from menu import handle as _menu
from menu_search import handle as _menu_search
from restaurants import fetch_all_restaurants
from search import handle as _search
from suggest import handle as _suggest

_REST_TTL = 10 * 60      # restaurant list: 10 minutes
_MENU_TTL = 30 * 60      # a restaurant's dishes: 30 minutes
_SEARCH_TTL = 5 * 60     # search results: 5 minutes
_SUGGEST_TTL = 10 * 60   # autocomplete suggestions: 10 minutes

_cache = {}
_lock = threading.Lock()


def _point(lat, lng):
    return (round(float(lat), 3), round(float(lng), 3))


def _get(key, ttl):
    with _lock:
        row = _cache.get(key)
        if row and time.time() - row[0] < ttl:
            return row[1]
    return None


def _put(key, value):
    with _lock:
        _cache[key] = (time.time(), value)
        if len(_cache) > 240:
            for k in sorted(_cache, key=lambda k: _cache[k][0])[:120]:
                _cache.pop(k, None)


def restaurants(lat, lng):
    """(restaurants, error) for a location, from the live Swiggy list."""
    key = ("restaurants",) + _point(lat, lng)
    hit = _get(key, _REST_TTL)
    if hit is not None:
        return hit
    rests, _routes, err = fetch_all_restaurants(lat, lng)
    out = (rests or [], err)
    if rests or err == "swiggy_blocked":
        _put(key, out)
    return out


def find_restaurant(restaurant_id, lat, lng):
    """The restaurant's own card from the live list, or None."""
    rests, _err = restaurants(lat, lng)
    for r in rests:
        if str(r.get("id")) == str(restaurant_id):
            return r
    return None


def dishes(restaurant_id, name, cuisines, lat, lng):
    """(dishes, note) for one restaurant.

    menu_search.py searches the live dish index and keeps only dishes whose
    restaurant id matches. menu.py is tried second (it usually answers 202
    from a server, but a real menu is used the day Swiggy lets it through).
    """
    key = ("dishes", str(restaurant_id)) + _point(lat, lng)
    hit = _get(key, _MENU_TTL)
    if hit is not None:
        return hit

    found = []
    note = None
    try:
        _status, payload = _menu_search({
            "restaurantId": str(restaurant_id),
            "lat": lat,
            "lng": lng,
            "name": name or "",
            "cuisines": ",".join(cuisines or []),
        })
        if isinstance(payload, dict):
            found = payload.get("dishes") or []
    except Exception:
        found = []

    if not found:
        try:
            _status, payload = _menu({"restaurantId": str(restaurant_id),
                                      "lat": lat, "lng": lng})
            if isinstance(payload, dict):
                found = payload.get("items") or []
                if not found:
                    note = payload.get("message") or payload.get("error")
        except Exception:
            pass

    if found:
        note = None
        # in-stock dishes first, then the rest, keeping Swiggy's own order
        found = [d for d in found if d.get("inStock", True)] + \
                [d for d in found if not d.get("inStock", True)]
    if not note:
        note = ("This restaurant's dishes are not in the live search right "
                "now. Try searching for a dish instead.")
    out = (found, note if not found else None)
    if found:
        _put(key, out)
    return out


def suggest(query, lat, lng):
    """Live Swiggy autocomplete suggestions for a partial query."""
    q = (query or "").strip()
    if len(q) < 2:
        return []
    key = ("suggest", q.lower()) + _point(lat, lng)
    hit = _get(key, _SUGGEST_TTL)
    if hit is not None:
        return hit
    try:
        status, payload = _suggest({"q": q, "lat": lat, "lng": lng})
    except Exception:
        return []
    items = (payload or {}).get("suggestions") if status == 200 else None
    items = items or []
    if items:
        _put(key, items)
    return items


def search(query, lat, lng):
    """(payload, error) for a live dish/restaurant search."""
    q = (query or "").strip()
    if not q:
        return None, None
    key = ("search", q.lower()) + _point(lat, lng)
    hit = _get(key, _SEARCH_TTL)
    if hit is not None:
        return hit
    try:
        status, payload = _search({"q": q, "lat": lat, "lng": lng})
    except Exception as exc:  # network surprise, never a 500 page
        return None, "Search failed: %s" % exc
    if status != 200 or not isinstance(payload, dict) or not payload.get("ok"):
        message = ""
        if isinstance(payload, dict):
            message = payload.get("message") or payload.get("error") or ""
        return None, message or ("Search failed (HTTP %s)" % status)
    out = (payload, None)
    _put(key, out)
    return out
