"""POST /api/orders {login} -> REAL order history from the Toing app.

The Toing app does NOT use the Swiggy web /dapi/order/all endpoint (that
needs a browser WAF token). It calls the Toing app's own order-history
endpoint on disc.swiggy.com, which answers a protobuf payload authenticated
with the tid + token from the login JSON. We parse that protobuf here with a
small built-in decoder (no third-party protobuf dependency) and return the
same normalised order list the frontend already renders.
"""
import os
import re
import struct
import sys
from http.server import BaseHTTPRequestHandler

sys.path.insert(0, os.path.dirname(__file__))
from _lib import (http_bytes, proxy_override_from_headers, read_json_body,
                  send_json, valid_login)

DISC_BASE = "https://disc.swiggy.com"


def _read_varint(data, i):
    shift = 0
    res = 0
    while i < len(data):
        b = data[i]
        i += 1
        res |= (b & 0x7F) << shift
        if not (b & 0x80):
            return res, i
        shift += 7
    raise ValueError("truncated varint")


def _decode_fields(data):
    """Return {field_number: [values]} for a protobuf message (bytes)."""
    fields = {}
    i = 0
    n = len(data)
    while i < n:
        tag, i = _read_varint(data, i)
        field = tag >> 3
        wire = tag & 7
        if wire == 0:
            val, i = _read_varint(data, i)
        elif wire == 2:
            ln, i = _read_varint(data, i)
            val = data[i:i + ln]
            i += ln
        elif wire == 1:
            val = data[i:i + 8]
            i += 8
        elif wire == 5:
            val = data[i:i + 4]
            i += 4
        else:
            raise ValueError("unsupported wire type %d" % wire)
        fields.setdefault(field, []).append(val)
    return fields


def _as_str(value):
    if isinstance(value, (bytes, bytearray)):
        try:
            return value.decode("utf-8")
        except UnicodeDecodeError:
            return value.decode("latin-1")
    return str(value)


def _as_int(value):
    if isinstance(value, (bytes, bytearray)):
        try:
            return int.from_bytes(value, "little")
        except Exception:
            return 0
    return int(value or 0)


def _first(fields, number, default=None):
    vals = fields.get(number)
    if not vals:
        return default
    return vals[0]


def _norm_order(order_fields):
    order_id = _as_str(_first(order_fields, 1, b"")).strip()
    if not order_id:
        return None
    restaurant = _as_str(_first(order_fields, 3, b"")).strip()
    area = _as_str(_first(order_fields, 4, b"")).strip()
    if area and area not in restaurant:
        restaurant = "%s, %s" % (restaurant, area) if restaurant else area
    total_raw = _as_str(_first(order_fields, 5, b"")).strip()
    total = 0.0
    m = re.search(r"(\d+(?:\.\d+)?)", total_raw.replace(",", ""))
    if m:
        try:
            total = float(m.group(1))
        except ValueError:
            total = 0.0
    # Some payloads store paise; normalise obvious paise values.
    if total > 10000:
        total = round(total / 100.0, 2)
    else:
        total = round(total, 2)
    items = _as_str(_first(order_fields, 12, b"")).strip()
    when = _as_str(_first(order_fields, 13, b"")).strip()
    status = (_as_str(_first(order_fields, 6, b"")).strip()
              or _as_str(_first(order_fields, 7, b"")).strip())
    return {
        "id": order_id,
        "restaurant": restaurant or "Restaurant",
        "items": items,
        "total": total,
        "status": status,
        "when": when,
        "payment": _as_str(_first(order_fields, 8, b"")).strip(),
    }


def _parse_orders(blob):
    root = _decode_fields(blob)
    orders = []
    # Root field 21 = Response { StatusMsg=1, repeated Data=3 }
    for resp_blob in root.get(21, []):
        try:
            resp = _decode_fields(resp_blob if isinstance(resp_blob, (bytes, bytearray))
                                 else bytes(resp_blob))
        except Exception:
            continue
        for data_blob in resp.get(3, []):
            try:
                data_fields = _decode_fields(data_blob if isinstance(data_blob, (bytes, bytearray))
                                            else bytes(data_blob))
            except Exception:
                continue
            card_blob = _first(data_fields, 1)
            if not isinstance(card_blob, (bytes, bytearray)):
                continue
            try:
                card_fields = _decode_fields(card_blob)
            except Exception:
                continue
            order_card_blob = _first(card_fields, 1)
            if not isinstance(order_card_blob, (bytes, bytearray)):
                continue
            try:
                order_card_fields = _decode_fields(order_card_blob)
            except Exception:
                continue
            order_details_blob = _first(order_card_fields, 2)
            if not isinstance(order_details_blob, (bytes, bytearray)):
                continue
            try:
                order_fields = _decode_fields(order_details_blob)
            except Exception:
                continue
            norm = _norm_order(order_fields)
            if norm and norm["id"]:
                orders.append(norm)
    # de-dupe by id, keep order
    seen = set()
    out = []
    for o in orders:
        if o["id"] in seen:
            continue
        seen.add(o["id"])
        out.append(o)
    return out, root


def handle(body, proxy_override=None):
    login = body.get("login") or body
    ok, pub_or_err = valid_login(login)
    if not ok:
        return 400, {"ok": False, "error": pub_or_err}
    pub = pub_or_err

    # Toing app auth: tid + token as headers, plus the device location.
    headers = {
        "tid": str(pub.get("tid") or ""),
        "token": str(pub.get("token") or ""),
        "latitude": "17.3850",
        "longitude": "78.4867",
    }
    url = "%s/api/v1/account/orders?order_count=5&order_id=" % DISC_BASE

    status, content, _hdrs = http_bytes("GET", url, headers=headers, timeout=20,
                                       proxy_override=proxy_override)
    if status is None:
        return 502, {"ok": False, "error": "Toing server tak request nahi pahunchi"}
    if status in (401, 403):
        return 401, {"ok": False, "error": "session_expired",
                    "message": "Session expire ho gaya — dobara login karein"}
    if status != 200:
        return 502, {"ok": False, "error": "Toing se orders nahi mile (HTTP %s)" % status}
    try:
        orders, _root = _parse_orders(content)
    except Exception as exc:
        return 502, {"ok": False, "error": "Order response parse nahi hua: %s" % exc}
    return 200, {"ok": True, "count": len(orders), "orders": orders}


class handler(BaseHTTPRequestHandler):
    def do_OPTIONS(self):
        send_json(self, 200, {"ok": True})

    def do_POST(self):
        ov, _rej = proxy_override_from_headers(self)
        status, payload = handle(read_json_body(self), proxy_override=ov)
        send_json(self, status, payload)

    def do_GET(self):
        send_json(self, 405, {"ok": False, "error": "POST use karein: {login}"})

    def log_message(self, *args):
        pass
