"""Toing Web — a mobile-first Python (Flask) front end for the Toing app flow.

Flow: phone OTP login (the real Toing auth through profile.swiggy.com) or a
pasted session JSON -> pick the delivery area -> home / search -> restaurant
menu -> cart (incognito, coupons, refer cash) -> saved address, delivery
instructions & payment -> order draft, plus the signed-in account's real
Toing order history.

Restaurants, dishes, prices, ETAs, suggestions and delivery fees come live
from the modules in this repo (restaurants.py, search.py, menu_search.py,
suggest.py, geocode.py) and the bill rules are _lib.calc_bill. Nothing is
invented: when Swiggy does not answer, the page says so.

Run:  python app.py        (http://0.0.0.0:3000)
"""
import datetime
import functools
import hashlib
import json
import os
import random
import re
import string
import uuid

from flask import (Flask, flash, jsonify, redirect, render_template, request,
                   session, url_for)

import catalog
import geocode
import orders as toing_orders
import otp_send
import otp_verify
from _lib import COUPONS, REFER_CASH, calc_bill, reverse_geocode, valid_login

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
INSTANCE_DIR = os.path.join(BASE_DIR, "instance")
ACCOUNT_DIR = os.path.join(INSTANCE_DIR, "accounts")

MAX_QTY = 12
DELIVERY_FALLBACK = 29.0   # shown as an estimate only when Swiggy sends no fee
MAX_ORDERS = 3
MAX_ADDRESSES = 4
MAX_FAVOURITES = 24
MAX_RECENT = 6
MAX_ACCOUNTS = 5

NOTE_OPTIONS = ("Leave at door", "Avoid calling", "Ring the bell", "Pet at home")


def _secret_key():
    """Stable key so the cart and login survive a restart, never hard-coded."""
    env = os.environ.get("SECRET_KEY")
    if env:
        return env
    os.makedirs(INSTANCE_DIR, exist_ok=True)
    path = os.path.join(INSTANCE_DIR, "session_secret")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            value = fh.read().strip()
            if value:
                return value
    value = "".join(random.choices(string.ascii_letters + string.digits, k=64))
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(value)
    return value


app = Flask(__name__)
app.secret_key = _secret_key()

DEFAULT_LOC = {"lat": 17.3850, "lng": 78.4867,
               "title": "Hyderabad", "sub": "Telangana, India"}

PLACES = {
    "hitech-city": {"lat": 17.4435, "lng": 78.3772, "title": "Hitech City",
                    "sub": "Hyderabad, Telangana"},
    "gachibowli": {"lat": 17.4401, "lng": 78.3489, "title": "Gachibowli",
                   "sub": "Hyderabad, Telangana"},
    "madhapur": {"lat": 17.4483, "lng": 78.3915, "title": "Madhapur",
                 "sub": "Hyderabad, Telangana"},
    "jubilee-hills": {"lat": 17.4310, "lng": 78.4073, "title": "Jubilee Hills",
                      "sub": "Hyderabad, Telangana"},
    "banjara-hills": {"lat": 17.4126, "lng": 78.4391, "title": "Banjara Hills",
                      "sub": "Hyderabad, Telangana"},
    "kukatpally": {"lat": 17.4849, "lng": 78.4138, "title": "Kukatpally",
                   "sub": "Hyderabad, Telangana"},
    "secunderabad": {"lat": 17.4399, "lng": 78.4983, "title": "Secunderabad",
                     "sub": "Telangana, India"},
}

CATEGORIES = [
    ("Biryani", "🍛"), ("Pizza", "🍕"), ("Burger", "🍔"), ("Dosa", "🥞"),
    ("Chinese", "🥡"), ("Bakery", "🥐"), ("Desserts", "🍰"), ("Ice Cream", "🍦"),
]

PAYMENTS = [
    ("upi", "UPI", "Google Pay, PhonePe, Paytm or any UPI app"),
    ("cod", "Cash on delivery", "Pay the rider when the food arrives"),
]

REST_SORTS = {"relevance": "Relevance", "rating": "Rating", "eta": "Fastest",
              "cost_low": "Cost: low", "cost_high": "Cost: high"}
DISH_SORTS = {"relevance": "Relevance", "price_low": "Price: low",
              "price_high": "Price: high"}


# --------------------------------------------------------------- helpers
def loc():
    return session.get("loc") or DEFAULT_LOC


def cart_state():
    cart = session.get("cart")
    if not isinstance(cart, dict) or "lines" not in cart:
        cart = {"restaurant": None, "lines": []}
    return cart


def cart_summary(cart=None):
    cart = cart if cart is not None else cart_state()
    lines = cart.get("lines") or []
    return {
        "count": sum(int(l.get("qty") or 0) for l in lines),
        "total": round(sum(float(l["price"]) * int(l["qty"]) for l in lines), 2),
        "restaurant": cart.get("restaurant"),
    }


def item_qty_map():
    return {l["id"]: int(l["qty"]) for l in cart_state()["lines"]}


def incognito():
    return bool(session.get("incognito"))


def price_bill(cart, coupon=None):
    """Item total -> coupon -> refer cash -> GST -> delivery (_lib rules)."""
    items = round(sum(float(l["price"]) * int(l["qty"]) for l in cart["lines"]), 2)
    code = (coupon if coupon is not None else session.get("coupon") or "").strip().upper()
    calc = calc_bill(items, code, refer_balance=REFER_CASH)
    restaurant = cart.get("restaurant") or {}
    fee = restaurant.get("delivery_fee")
    estimated = fee is None
    if fee is None:
        fee = DELIVERY_FALLBACK
    fee = round(float(fee), 2)
    total = round(max(0.0, items - calc["couponOff"] - calc["referOff"])
                  + calc["gst"] + fee, 2)
    return {
        "item_total": items,
        "coupon_code": code or None,
        "coupon_off": calc["couponOff"],
        "coupon_msg": calc["couponMsg"],
        "cashback": calc["cashback"],
        "refer_off": calc["referOff"],
        "refer_msg": calc["referMsg"],
        "gst": calc["gst"],
        "delivery": fee,
        "delivery_estimated": estimated,
        "total": total,
    }


def _initial(pub):
    name = (pub or {}).get("name") or ""
    letters = "".join(w[0] for w in name.split()[:2] if w)
    return letters.upper() or "T"


def _account_id(pub):
    raw = "%s|%s" % (pub.get("mobile") or "", pub.get("customerId") or "")
    return hashlib.md5(raw.encode("utf-8")).hexdigest()[:10]


# --------------------------------------------------------------- accounts
def _bucket():
    key = session.get("bucket")
    if not isinstance(key, str) or not re.fullmatch(r"[a-f0-9]{32}", key):
        key = uuid.uuid4().hex
        session["bucket"] = key
    return key


def _account_path():
    return os.path.join(ACCOUNT_DIR, _bucket() + ".json")


def accounts():
    """Saved Toing accounts for this browser, kept server-side by bucket."""
    try:
        with open(_account_path(), encoding="utf-8") as fh:
            rows = json.load(fh)
            return rows if isinstance(rows, list) else []
    except (OSError, ValueError):
        return []


def _write_accounts(rows):
    os.makedirs(ACCOUNT_DIR, exist_ok=True)
    path = _account_path()
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(rows[:MAX_ACCOUNTS], fh)
    os.replace(tmp, path)


def save_account(pub):
    pub = dict(pub)
    pub["id"] = _account_id(pub)
    rows = [a for a in accounts() if a.get("id") != pub["id"]]
    _write_accounts([pub] + rows)
    session["account_id"] = pub["id"]
    session.pop("login", None)
    return pub


def active_account():
    """Only the account explicitly chosen in this session (None when logged out)."""
    wanted = session.get("account_id")
    if not wanted:
        return None
    return next((row for row in accounts() if row.get("id") == wanted), None)


def me():
    """The active Toing account (public login JSON) or None."""
    raw = session.get("login")
    if isinstance(raw, dict):                 # migrate an old cookie session
        ok, pub = valid_login(raw)
        if ok:
            save_account(pub)
            return pub
    account = active_account()
    if not account:
        return None
    ok, pub = valid_login(account)
    return pub if ok else None


def switch_account(account_id):
    rows = accounts()
    chosen = next((a for a in rows if a.get("id") == account_id), None)
    if not chosen:
        return None
    ok, pub = valid_login(chosen)
    if not ok:
        return None
    session["account_id"] = chosen["id"]
    session.pop("login", None)
    return pub


def remove_account(account_id):
    rows = [a for a in accounts() if a.get("id") != account_id]
    _write_accounts(rows)
    if session.get("account_id") == account_id:
        session.pop("account_id", None)
        if rows:
            session["account_id"] = rows[0]["id"]
    return rows


def login_required(view):
    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        if me() is None:
            session["after_login"] = (request.full_path if request.method == "GET"
                                      else request.path)
            flash("Log in with your Toing number to continue.", "info")
            return redirect(url_for("login"))
        return view(*args, **kwargs)
    return wrapped


def _next_target(fallback):
    remembered = session.pop("after_login", None)
    raw = request.form.get("next") or request.args.get("next") or ""
    if not (raw.startswith("/") and not raw.startswith("//")):
        raw = remembered if isinstance(remembered, str) else ""
    if raw.startswith("/") and not raw.startswith("//"):
        return raw
    return fallback


def _wants_json():
    return request.headers.get("X-Requested-With") == "fetch"


def _safe_next(default):
    return redirect(_next_target(default))


def _find_order(order_id):
    for order in session.get("orders") or []:
        if order.get("id") == order_id:
            return order
    last = session.get("last_order")
    if isinstance(last, dict) and last.get("id") == order_id:
        return last
    return None


def _num(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------- filters
def list_options(dish=False):
    veg = request.args.get("veg") == "1"
    fast = request.args.get("fast") == "1"
    rating = _num(request.args.get("rating")) or 0.0
    sort = request.args.get("sort") or "relevance"
    if sort not in (DISH_SORTS if dish else REST_SORTS):
        sort = "relevance"
    return veg, rating, sort, fast


def filter_restaurants(items, veg=False, rating=0.0, sort="relevance",
                       fast=False, cuisine=""):
    out = list(items)
    if veg:
        out = [r for r in out if r.get("veg")]
    if rating:
        out = [r for r in out if (_num(r.get("avgRating")) or 0) >= rating]
    if fast:
        out = [r for r in out if (_num(r.get("deliveryTime")) or 999) <= 30]
    if cuisine:
        wanted = cuisine.strip().lower()
        out = [r for r in out
               if any((c or "").strip().lower() == wanted for c in r.get("cuisines") or [])]
    if sort == "rating":
        out.sort(key=lambda r: -(_num(r.get("avgRating")) or 0))
    elif sort == "eta":
        out.sort(key=lambda r: _num(r.get("deliveryTime")) or 999)
    elif sort == "cost_low":
        out.sort(key=lambda r: _num(r.get("costForTwo")) if r.get("costForTwo") else 99999)
    elif sort == "cost_high":
        out.sort(key=lambda r: -(_num(r.get("costForTwo")) or 0))
    return out


def filter_dishes(items, veg=False, sort="relevance"):
    out = list(items)
    if veg:
        out = [d for d in out if d.get("isVeg") is True]
    if sort == "price_low":
        out.sort(key=lambda d: _num(d.get("price")) or 0)
    elif sort == "price_high":
        out.sort(key=lambda d: -(_num(d.get("price")) or 0))
    return out


def cuisine_options(restaurants, limit=8):
    counts = {}
    for restaurant in restaurants:
        for name in restaurant.get("cuisines") or []:
            name = (name or "").strip()
            if name:
                counts[name] = counts.get(name, 0) + 1
    ordered = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    return [name for name, _ in ordered[:limit]]


@app.template_global()
def menu_url(**overrides):
    """Restaurant page URL with menu search / category filters changed."""
    args = {k: v for k, v in request.args.items()}
    for key, value in overrides.items():
        if value in (None, "", False, 0):
            args.pop(key, None)
        else:
            args[key] = value
    return url_for("restaurant_page",
                   restaurant_id=(request.view_args or {}).get("restaurant_id"),
                   **args)


@app.template_global()
def qurl(**overrides):
    """Current URL with query parameters changed (used by filters/tabs)."""
    args = {k: v for k, v in request.args.items()}
    for key, value in overrides.items():
        if value in (None, "", False, 0):
            args.pop(key, None)
        else:
            args[key] = value
    return url_for(request.endpoint, **args)


# --------------------------------------------------------------- favourites
def favourites():
    favs = session.get("favorites")
    return favs if isinstance(favs, list) else []


def _fav_record(source):
    keys = ("id", "name", "cuisines", "areaName", "avgRating", "slaString",
            "imageId", "costForTwoMessage", "isOpen", "discountHeader",
            "discountSubHeader", "deliveryFee", "veg", "deliveryTime")
    record = {}
    for key in keys:
        value = source.get(key)
        if value not in (None, "", []):
            record[key] = value
    record["id"] = str(source.get("id") or "")
    record["name"] = source.get("name") or "Restaurant"
    record.setdefault("cuisines", [])
    return record


# --------------------------------------------------------------- addresses
def saved_addresses():
    rows = session.get("addresses")
    return rows if isinstance(rows, list) else []


def _address_id(address):
    raw = "|".join(str(address.get(k) or "") for k in ("house", "area", "city", "pincode"))
    return hashlib.md5(raw.encode("utf-8")).hexdigest()[:8]


def save_address(address, label="Home"):
    entry = dict(address)
    entry["id"] = _address_id(address)
    entry["label"] = (label or "Home").strip()[:10] or "Home"
    rows = [a for a in saved_addresses() if a.get("id") != entry["id"]]
    session["addresses"] = ([entry] + rows)[:MAX_ADDRESSES]
    session["addr_id"] = entry["id"]
    session["addr"] = {k: entry.get(k, "") for k in
                       ("name", "phone", "house", "area", "city", "pincode")}
    return entry


def add_recent_search(term):
    term = (term or "").strip()
    if not term:
        return
    recent = [t for t in (session.get("recent") or []) if isinstance(t, str)
              and t.lower() != term.lower()]
    session["recent"] = ([term] + recent)[:MAX_RECENT]


def group_dishes(dishes):
    """Dish list grouped by Swiggy's own category, first-seen order."""
    buckets, order = {}, []
    for dish in dishes:
        name = (dish.get("category") or "Menu").strip() or "Menu"
        if name not in buckets:
            buckets[name] = []
            order.append(name)
        buckets[name].append(dish)
    return [{"name": name, "slug": "cat-%d" % i, "dishes": buckets[name]}
            for i, name in enumerate(order)]


@app.template_global()
def img(image_id, width=508):
    if not image_id:
        return ""
    return ("https://media-assets.swiggy.com/swiggy/image/upload/"
            "fl_lossy,f_auto,q_auto,w_%d/%s" % (int(width), str(image_id).strip("/")))


@app.template_filter("money")
def money(value):
    try:
        number = round(float(value or 0), 2)
    except (TypeError, ValueError):
        number = 0.0
    if number == int(number):
        return "₹%s" % format(int(number), ",")
    return "₹%s" % format(number, ",.2f")


def _asset_version():
    """Bust the CSS/JS cache whenever the files change."""
    try:
        return str(int(os.path.getmtime(os.path.join(BASE_DIR, "static", "css", "app.css"))))
    except OSError:
        return "1"


@app.context_processor
def inject_globals():
    account = me()
    rows = accounts()
    return {
        "asset_v": _asset_version(),
        "loc": loc(),
        "cart": cart_summary(),
        "places": PLACES,
        "categories": CATEGORIES,
        "coupons": [{"code": k, "desc": v.get("desc", ""),
                     "min": v.get("min"), "off": v.get("off"),
                     "cashback": v.get("cashback")}
                    for k, v in COUPONS.items()],
        "me": account,
        "initial": _initial(account),
        "accounts": rows,
        "active_account_id": session.get("account_id") or
                             ((account or {}).get("id") or ""),
        "favorite_count": len(favourites()),
        "fav_ids": {str(f.get("id")) for f in favourites()},
        "address_count": len(saved_addresses()),
        "saved": saved_addresses(),
        "note_options": NOTE_OPTIONS,
        "rest_sorts": REST_SORTS,
        "dish_sorts": DISH_SORTS,
        "incognito": incognito(),
        "refer_cash": REFER_CASH,
        "year": datetime.date.today().year,
    }


# --------------------------------------------------------------- login
def _start_otp(mobile):
    """Send a real Toing OTP. Returns (ok, message)."""
    try:
        status, payload = otp_send.handle({"mobile": mobile})
    except Exception as exc:                      # network surprise, never a 500
        return False, "OTP could not be sent: %s" % exc
    if status == 200 and payload.get("ok"):
        session["otp"] = {
            "mobile": payload.get("mobile") or mobile,
            "tid": payload.get("tid") or "",
            "sid": payload.get("sid") or "",
            "deviceId": payload.get("deviceId") or "",
            "round": 1,
        }
        return True, payload.get("message") or "OTP sent"
    return False, payload.get("error") or "OTP could not be sent."


@app.route("/login", methods=["GET", "POST"])
def login():
    mobile = ""
    if request.method == "POST":
        mobile = (request.form.get("mobile") or "").strip()
        ok, message = _start_otp(mobile)
        if ok:
            flash(message, "ok")
            return redirect(url_for("login_otp", next=request.form.get("next") or ""))
        flash(message, "err")
    return render_template("login.html", mobile=mobile,
                           next=request.args.get("next") or "")


@app.route("/login/otp", methods=["GET", "POST"])
def login_otp():
    pending = session.get("otp")
    if not isinstance(pending, dict) or not pending.get("mobile"):
        flash("Enter your number to get a fresh OTP.", "info")
        return redirect(url_for("login"))
    nxt = request.values.get("next") or ""
    otp = ""
    if request.method == "POST":
        otp = (request.form.get("otp") or "").strip()
        try:
            status, payload = otp_verify.handle({
                "mobile": pending["mobile"],
                "otp": otp,
                "tid": pending.get("tid") or "",
                "sid": pending.get("sid") or "",
                "deviceId": pending.get("deviceId") or "",
            })
        except Exception as exc:
            status, payload = 502, {"ok": False, "error": "Verify failed: %s" % exc}
        if status == 200 and payload.get("ok"):
            ok, pub = valid_login(payload.get("login") or {})
            if ok:
                save_account(pub)
                session.pop("otp", None)
                address = dict(session.get("addr") or {})
                if pub.get("name") and not address.get("name"):
                    address["name"] = pub["name"]
                if not address.get("phone"):
                    address["phone"] = pub.get("mobile") or ""
                session["addr"] = address
                flash("Logged in as %s" % (pub.get("name") or "+91 " + (pub.get("mobile") or "")), "ok")
                return redirect(_next_target(url_for("home")))
            flash("Toing did not return a usable session. Please try again.", "err")
        elif payload.get("round2"):
            session["otp"] = {
                "mobile": pending["mobile"],
                "tid": payload.get("tid") or "",
                "sid": payload.get("sid") or "",
                "deviceId": payload.get("deviceId") or pending.get("deviceId") or "",
                "round": 2,
            }
            otp = ""
            flash(payload.get("error") or "A fresh OTP was sent — enter that one.", "info")
            return redirect(url_for("login_otp", next=nxt))
        else:
            flash(payload.get("error") or "That OTP did not work.", "err")
    return render_template("otp.html", pending=session.get("otp") or pending, otp=otp, next=nxt)


@app.post("/login/json")
def login_json():
    """Log in by pasting the Toing session JSON (token, tid, sid, deviceId…)."""
    raw = (request.form.get("session_json") or "").strip()
    nxt = request.form.get("next") or ""
    try:
        data = json.loads(raw)
    except ValueError:
        flash("That is not valid JSON — paste the whole Toing login JSON.", "err")
        return render_template("login.html", mobile="", next=nxt)
    if isinstance(data, dict) and isinstance(data.get("login"), dict):
        data = data["login"]
    if not isinstance(data, dict):
        flash("Paste a Toing login JSON object.", "err")
        return render_template("login.html", mobile="", next=nxt)
    ok, pub = valid_login(data)
    if not ok:
        flash(pub, "err")
        return render_template("login.html", mobile="", next=nxt)
    save_account(pub)
    flash("Logged in as %s" % (pub.get("name") or "+91 " + (pub.get("mobile") or "")), "ok")
    return redirect(_next_target(url_for("home")))


@app.post("/login/resend")
def login_resend():
    pending = session.get("otp") or {}
    mobile = pending.get("mobile")
    if not mobile:
        flash("Enter your number again.", "info")
        return redirect(url_for("login"))
    ok, message = _start_otp(mobile)
    flash(message, "ok" if ok else "err")
    return redirect(url_for("login_otp", next=request.form.get("next") or ""))


@app.post("/logout")
def logout():
    session.pop("account_id", None)
    session.pop("login", None)
    session.pop("otp", None)
    session.pop("addr", None)
    flash("Logged out. Saved accounts and your cart are still here.", "ok")
    return redirect(url_for("home"))


@app.post("/account/switch")
def account_switch():
    account_id = (request.form.get("account_id") or "").strip()
    pub = switch_account(account_id)
    if pub:
        flash("Switched to %s" % (pub.get("name") or "+91 " + (pub.get("mobile") or "")), "ok")
    else:
        flash("That saved account could not be used.", "err")
    return redirect(request.form.get("next") or url_for("account"))


@app.post("/account/remove")
def account_remove():
    account_id = (request.form.get("account_id") or "").strip()
    remove_account(account_id)
    flash("Account removed from this browser.", "ok")
    return redirect(url_for("account"))


@app.get("/account/export")
def account_export():
    data = {
        "exportedAt": datetime.datetime.now().isoformat(timespec="seconds"),
        "accounts": accounts(),
        "addresses": saved_addresses(),
        "favourites": favourites(),
        "orders": session.get("orders") or [],
    }
    response = jsonify(data)
    response.headers["Content-Disposition"] = 'attachment; filename="toing-data.json"'
    return response


# --------------------------------------------------------------- browsing
@app.get("/")
def home():
    place = loc()
    restaurants, error = catalog.restaurants(place["lat"], place["lng"])
    veg, rating, sort, fast = list_options()
    cuisine = (request.args.get("cuisine") or "").strip()
    shown = filter_restaurants(restaurants, veg, rating, sort, fast, cuisine)
    offers = [r for r in restaurants if r.get("discountHeader")][:8]
    return render_template("index.html", restaurants=shown, total=len(restaurants),
                           offers=offers, error=error, qty=item_qty_map(),
                           veg=veg, rating=rating, sort=sort, fast=fast,
                           cuisine=cuisine, cuisines=cuisine_options(restaurants))


@app.get("/location")
def location_page():
    return render_template("location.html")


@app.get("/location/set")
def set_location():
    slug = request.args.get("place", "")
    if slug in PLACES:
        session["loc"] = PLACES[slug]
        flash("Delivering to %s" % PLACES[slug]["title"], "ok")
    return redirect(url_for("home"))


@app.post("/api/location")
def api_location():
    data = request.get_json(silent=True) or {}
    try:
        lat = float(data.get("lat"))
        lng = float(data.get("lng"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "lat/lng missing"}), 400
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        return jsonify({"ok": False, "error": "lat/lng out of range"}), 400
    title, sub = "Current location", "%.4f, %.4f" % (lat, lng)
    try:
        ok, geo = reverse_geocode(lat, lng)
    except Exception:
        ok, geo = False, {}
    if ok:
        title = geo.get("area") or geo.get("city") or title
        full = geo.get("text") or ""
        sub = full if len(full) <= 90 else full[:90] + "…"
    session["loc"] = {"lat": lat, "lng": lng, "title": title, "sub": sub}
    return jsonify({"ok": True, "loc": session["loc"]})


@app.post("/api/resolve-link")
def api_resolve_link():
    """Resolve a pasted Toing / Maps share link to a real address."""
    data = request.get_json(silent=True) or {}
    try:
        status, payload = geocode.handle({"op": "resolve",
                                          "url": data.get("url") or ""})
    except Exception as exc:
        return jsonify({"ok": False, "error": "Link resolve failed: %s" % exc}), 502
    if status != 200 or not payload.get("ok"):
        return jsonify({"ok": False,
                        "error": payload.get("error") or "Link resolve nahi hua"}), 400
    return jsonify({
        "ok": True,
        "text": payload.get("text") or "",
        "area": payload.get("area") or "",
        "city": payload.get("city") or "",
        "pincode": payload.get("postcode") or "",
        "lat": payload.get("lat"),
        "lng": payload.get("lng"),
    })


@app.get("/api/suggest")
def api_suggest():
    """Live Swiggy search suggestions for the search box."""
    q = (request.args.get("q") or "").strip()
    if len(q) < 2:
        return jsonify({"ok": True, "suggestions": []})
    place = loc()
    seen, out = set(), []
    for item in catalog.suggest(q, place["lat"], place["lng"]):
        text = (item.get("text") or "").strip()
        if text and text.lower() not in seen:
            seen.add(text.lower())
            out.append({"text": text, "type": item.get("type") or "",
                        "tag": item.get("tag") or ""})
        if len(out) >= 8:
            break
    return jsonify({"ok": True, "suggestions": out})


@app.get("/search")
def search_page():
    query = (request.args.get("q") or "").strip()
    tab = "restaurant" if request.args.get("tab") == "restaurant" else "dish"
    only_dishes = tab == "dish"
    veg, rating, sort, fast = list_options(dish=only_dishes)
    cuisine = (request.args.get("cuisine") or "").strip()
    place = loc()
    payload, error = (catalog.search(query, place["lat"], place["lng"])
                      if query else (None, None))
    dishes = (payload or {}).get("dishes") or []
    restaurants = (payload or {}).get("restaurants") or []
    all_restaurants = list(restaurants)
    if query:
        add_recent_search(query)
    if only_dishes:
        dishes = filter_dishes(dishes, veg, sort)
    else:
        restaurants = filter_restaurants(restaurants, veg, rating, sort, fast, cuisine)
    return render_template("search.html", q=query, tab=tab, dishes=dishes,
                           restaurants=restaurants, error=error, qty=item_qty_map(),
                           veg=veg, rating=rating, sort=sort, fast=fast,
                           cuisine=cuisine, cuisines=cuisine_options(all_restaurants),
                           recent=session.get("recent") or [])


@app.get("/restaurant/<restaurant_id>")
def restaurant_page(restaurant_id):
    place = loc()
    meta = catalog.find_restaurant(restaurant_id, place["lat"], place["lng"])
    if meta is None and not request.args.get("name"):
        return render_template("restaurant.html", r=None, dishes=[], note="",
                               qty=item_qty_map(), unavailable=True, groups=[],
                               all_dishes=[], menu_q="", menu_cat="", menu_cats=[])
    if meta is None:
        meta = {
            "id": restaurant_id,
            "name": request.args.get("name") or "Restaurant",
            "cuisines": [c for c in (request.args.get("cuisines") or "").split(",") if c],
            "areaName": request.args.get("area") or "",
            "avgRating": request.args.get("rating") or None,
            "slaString": "",
            "imageId": request.args.get("img") or "",
            "costForTwoMessage": "",
            "discountHeader": "",
            "discountSubHeader": "",
            "deliveryFee": None,
        }
    all_dishes, note = catalog.dishes(restaurant_id, meta.get("name"),
                                      meta.get("cuisines"), place["lat"], place["lng"])
    menu_q = (request.args.get("mq") or "").strip()
    menu_cat = (request.args.get("cat") or "").strip()
    menu_cats = []
    for dish in all_dishes:
        name = (dish.get("category") or "Menu").strip() or "Menu"
        if name not in menu_cats:
            menu_cats.append(name)
    menu_cats.sort()
    dishes = list(all_dishes)
    if menu_q:
        needle = menu_q.lower()
        dishes = [d for d in dishes if needle in (d.get("name") or "").lower()
                  or needle in (d.get("category") or "").lower()]
    if menu_cat:
        dishes = [d for d in dishes if (d.get("category") or "Menu") == menu_cat]
    return render_template("restaurant.html", r=meta, dishes=dishes, note=note,
                           qty=item_qty_map(), unavailable=False, all_dishes=all_dishes,
                           groups=group_dishes(dishes), menu_q=menu_q,
                           menu_cat=menu_cat, menu_cats=menu_cats)


# --------------------------------------------------------------- favourites
@app.get("/favorites")
def favorites_page():
    return render_template("favorites.html", favorites=favourites())


@app.post("/favorites/toggle")
def favorites_toggle():
    form = request.form
    restaurant_id = (form.get("restaurant_id") or "").strip()
    if not restaurant_id:
        if _wants_json():
            return jsonify({"ok": False, "error": "Missing restaurant"}), 400
        flash("That restaurant could not be saved.", "err")
        return _safe_next(url_for("home"))

    rows = favourites()
    existing = next((f for f in rows if str(f.get("id")) == restaurant_id), None)
    if existing:
        rows = [f for f in rows if str(f.get("id")) != restaurant_id]
        added = False
    else:
        record = _fav_record({
            "id": restaurant_id,
            "name": form.get("name") or "Restaurant",
            "cuisines": [c for c in (form.get("cuisines") or "").split(",") if c],
            "areaName": form.get("area") or "",
            "avgRating": form.get("rating") or None,
            "imageId": form.get("img") or "",
            "slaString": form.get("sla") or "",
            "discountHeader": form.get("offer") or "",
            "deliveryFee": _num(form.get("fee")),
        })
        rows = [record] + rows
        added = True
    session["favorites"] = rows[:MAX_FAVOURITES]
    if _wants_json():
        return jsonify({"ok": True, "added": added, "count": len(rows)})
    flash("Saved to favourites" if added else "Removed from favourites", "ok")
    return _safe_next(url_for("favorites_page"))


# --------------------------------------------------------------- offers
@app.get("/offers")
def offers_page():
    place = loc()
    restaurants, error = catalog.restaurants(place["lat"], place["lng"])
    live = [r for r in restaurants if r.get("discountHeader")]
    return render_template("offers.html", offers=live, error=error)


# --------------------------------------------------------------- cart
@app.post("/cart/add")
def cart_add():
    form = request.form
    restaurant_id = (form.get("restaurant_id") or "").strip()
    dish_id = (form.get("dish_id") or "").strip()
    name = (form.get("name") or "").strip()
    try:
        price = round(float(form.get("price") or 0), 2)
        qty = max(1, min(MAX_QTY, int(form.get("qty") or 1)))
    except ValueError:
        price, qty = 0.0, 1
    if not (restaurant_id and dish_id and name and price > 0):
        if _wants_json():
            return jsonify({"ok": False, "error": "Missing dish details"}), 400
        flash("That dish could not be added.", "err")
        return _safe_next(url_for("home"))

    cart = cart_state()
    reset = False
    same_restaurant = (cart.get("restaurant")
                       and str(cart["restaurant"].get("id")) == restaurant_id)
    if cart.get("restaurant") and not same_restaurant and cart["lines"]:
        reset = True
    if not same_restaurant:
        cart = {
            "restaurant": {
                "id": restaurant_id,
                "name": (form.get("restaurant_name") or "Restaurant").strip(),
                "delivery_fee": _num(form.get("delivery_fee")),
                "image": (form.get("restaurant_image") or "").strip(),
            },
            "lines": [],
        }
    line = next((l for l in cart["lines"] if l["id"] == dish_id), None)
    if line:
        line["qty"] = min(MAX_QTY, int(line["qty"]) + qty)
    else:
        line = {
            "id": dish_id,
            "name": name,
            "price": price,
            "qty": qty,
            "veg": form.get("veg") == "1",
            "image": (form.get("image") or "").strip(),
        }
        cart["lines"].append(line)
    session["cart"] = cart
    if reset:
        session.pop("coupon", None)

    if _wants_json():
        summary = cart_summary(cart)
        return jsonify({"ok": True, "reset": reset, "qty": line["qty"],
                        "count": summary["count"], "total": summary["total"],
                        "restaurant": cart["restaurant"]["name"]})
    if reset:
        flash("Started a new cart — dishes from two restaurants cannot be mixed.", "info")
    return _safe_next(url_for("cart_view"))


@app.post("/cart/qty")
def cart_qty():
    dish_id = (request.form.get("dish_id") or "").strip()
    try:
        delta = int(request.form.get("delta") or 0)
    except ValueError:
        delta = 0
    cart = cart_state()
    qty = 0
    for line in cart["lines"]:
        if line["id"] == dish_id:
            line["qty"] = max(0, min(MAX_QTY, int(line["qty"]) + delta))
            qty = line["qty"]
    cart["lines"] = [l for l in cart["lines"] if int(l["qty"]) > 0]
    if not cart["lines"]:
        cart["restaurant"] = None
        session.pop("coupon", None)
    session["cart"] = cart
    if _wants_json():
        summary = cart_summary(cart)
        return jsonify({"ok": True, "qty": qty, "count": summary["count"],
                        "total": summary["total"]})
    return redirect(url_for("cart_view"))


@app.post("/cart/clear")
def cart_clear():
    session["cart"] = {"restaurant": None, "lines": []}
    session.pop("coupon", None)
    flash("Cart cleared.", "ok")
    return redirect(url_for("cart_view"))


@app.post("/cart/incognito")
def cart_incognito():
    session["incognito"] = not incognito()
    flash("Incognito on — this order will not be saved to preview drafts." if incognito()
          else "Incognito off — orders are saved to preview drafts.", "info")
    return redirect(url_for("cart_view"))


@app.get("/cart")
def cart_view():
    cart = cart_state()
    bill = price_bill(cart) if cart["lines"] else None
    return render_template("cart.html", cart=cart, bill=bill)


@app.post("/cart/coupon")
def cart_coupon():
    code = (request.form.get("code") or "").strip().upper()
    if code:
        session["coupon"] = code
        bill = price_bill(cart_state(), code)
        if bill["coupon_off"] > 0:
            flash("%s applied — %s off" % (code, money(bill["coupon_off"])), "ok")
        else:
            flash(bill["coupon_msg"] or "%s could not be applied" % code, "info")
    else:
        session.pop("coupon", None)
        flash("Coupon removed.", "ok")
    return redirect(url_for("cart_view"))


# --------------------------------------------------------------- checkout & orders
def _address_fields(source):
    return {k: (source.get(k) or "").strip() for k in
            ("name", "phone", "house", "area", "city", "pincode")}


@app.get("/checkout")
@login_required
def checkout():
    cart = cart_state()
    if not cart["lines"]:
        flash("Your cart is empty — add something first.", "err")
        return redirect(url_for("cart_view"))
    bill = price_bill(cart)
    account = me()
    rows = saved_addresses()
    selected_id = request.args.get("address") or session.get("addr_id") or ""
    selected = next((a for a in rows if a.get("id") == selected_id), None)
    if selected is None and rows:
        selected = rows[0]
    address = dict(selected or {})
    fallback = session.get("addr") or {}
    address.setdefault("name", fallback.get("name") or account.get("name") or "")
    address.setdefault("phone", fallback.get("phone") or account.get("mobile") or "")
    return render_template("checkout.html", cart=cart, bill=bill,
                           address=address, payments=PAYMENTS, errors=[],
                           addresses=rows,
                           selected_id=(selected or {}).get("id") or "",
                           instructions=session.get("instructions") or [])


@app.post("/checkout")
@login_required
def checkout_place():
    cart = cart_state()
    if not cart["lines"]:
        return redirect(url_for("cart_view"))
    form = request.form
    rows = saved_addresses()
    chosen_id = (form.get("address_id") or "").strip()
    chosen = next((a for a in rows if a.get("id") == chosen_id), None)
    label = form.get("label") if form.get("label") in ("Home", "Work", "Other") else "Home"
    typed = _address_fields(form)
    errors = []

    if chosen:
        address = _address_fields(chosen)
    else:
        address = typed
        if len(address["name"]) < 2:
            errors.append("Enter the receiver's name.")
        if not re.fullmatch(r"[6-9]\d{9}", re.sub(r"\D", "", address["phone"])[-10:] or ""):
            errors.append("Enter a valid 10-digit mobile number.")
        if not address["house"]:
            errors.append("Enter the house / flat number.")
        if not address["area"]:
            errors.append("Enter the area or locality.")
        if not address["city"]:
            errors.append("Enter the city.")
        if not errors:
            address["phone"] = re.sub(r"\D", "", address["phone"])[-10:]

    notes = [n for n in form.getlist("note") if n in NOTE_OPTIONS]
    extra = (form.get("instruction_note") or "").strip()[:120]
    if extra:
        notes.append(extra)
    instructions = ", ".join(notes)
    payment = form.get("payment") if form.get("payment") in ("upi", "cod") else "upi"

    if not errors:
        bill = price_bill(cart)
        if not chosen:
            save_address(address, label)
        session["instructions"] = notes
        order = {
            "id": "TN" + "".join(random.choices(string.digits, k=6)),
            "when": datetime.datetime.now().strftime("%d %b %Y, %I:%M %p"),
            "restaurant": cart["restaurant"]["name"],
            "restaurant_id": cart["restaurant"].get("id") or "",
            "restaurant_image": cart["restaurant"].get("image") or "",
            "delivery_fee": cart["restaurant"].get("delivery_fee"),
            "items": [{"dish_id": l["id"], "name": l["name"], "qty": l["qty"],
                       "price": l["price"], "veg": bool(l.get("veg")),
                       "image": l.get("image") or "",
                       "line": round(float(l["price"]) * int(l["qty"]), 2)}
                      for l in cart["lines"]],
            "bill": bill,
            "address": address,
            "address_label": (chosen or {}).get("label") or label,
            "instructions": instructions,
            "payment": payment,
            "incognito": incognito(),
            "status": "Cash on delivery" if payment == "cod" else "Awaiting UPI payment",
        }
        if incognito():
            session["last_order"] = order
        else:
            drafts = session.get("orders") or []
            drafts.insert(0, order)
            session["orders"] = drafts[:MAX_ORDERS]
        session["cart"] = {"restaurant": None, "lines": []}
        session.pop("coupon", None)
        return redirect(url_for("order_detail", order_id=order["id"]))

    for message in errors:
        flash(message, "err")
    return render_template("checkout.html", cart=cart, bill=price_bill(cart),
                           address=typed, payments=PAYMENTS, errors=errors,
                           addresses=rows, selected_id=chosen_id,
                           instructions=notes)


@app.post("/address/delete")
def address_delete():
    address_id = (request.form.get("address_id") or "").strip()
    rows = [a for a in saved_addresses() if a.get("id") != address_id]
    session["addresses"] = rows
    if session.get("addr_id") == address_id:
        session.pop("addr_id", None)
    flash("Address removed.", "ok")
    return redirect(request.form.get("next") or url_for("account"))


@app.get("/orders")
@login_required
def orders_page():
    account = me()
    live, error, expired = [], None, False
    try:
        status, payload = toing_orders.handle({"login": account})
    except Exception as exc:
        status, payload = 502, {"ok": False, "error": str(exc)}
    if status == 200 and payload.get("ok"):
        live = payload.get("orders") or []
    else:
        error = payload.get("message") or payload.get("error") or "Orders could not be loaded."
        expired = error == "session_expired" or status == 401
    return render_template("orders.html", live=live, drafts=session.get("orders") or [],
                           error=error, expired=expired)


@app.get("/orders/<order_id>")
def order_detail(order_id):
    order = _find_order(order_id)
    if order is None:
        flash("That preview order is not in this browser session.", "err")
        return redirect(url_for("orders_page") if me() else url_for("home"))
    return render_template("order.html", o=order)


@app.post("/orders/<order_id>/repeat")
def order_repeat(order_id):
    order = _find_order(order_id)
    if order is None:
        flash("That order is not in this browser session.", "err")
        return redirect(url_for("home"))
    lines = []
    for item in order.get("items") or []:
        if not item.get("dish_id"):
            continue
        try:
            price = round(float(item.get("price") or 0), 2)
            qty = max(1, min(MAX_QTY, int(item.get("qty") or 1)))
        except (TypeError, ValueError):
            continue
        if price <= 0:
            continue
        lines.append({"id": str(item["dish_id"]), "name": item.get("name") or "Dish",
                      "price": price, "qty": qty, "veg": bool(item.get("veg")),
                      "image": item.get("image") or ""})
    if not lines:
        flash("This order cannot be rebuilt — its dishes are not in the preview cart data.", "err")
        return redirect(url_for("order_detail", order_id=order_id))
    session["cart"] = {
        "restaurant": {
            "id": order.get("restaurant_id") or "",
            "name": order.get("restaurant") or "Restaurant",
            "delivery_fee": order.get("delivery_fee"),
            "image": order.get("restaurant_image") or "",
        },
        "lines": lines,
    }
    session.pop("coupon", None)
    flash("Cart rebuilt from order #%s" % order_id, "ok")
    return redirect(url_for("cart_view"))


@app.get("/account")
def account():
    rows = saved_addresses()
    selected_id = session.get("addr_id") or ""
    return render_template("account.html", account=me(),
                           addresses=rows, selected_id=selected_id,
                           favorites=favourites(),
                           drafts=session.get("orders") or [],
                           last_order=session.get("last_order"))


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT") or 3000), debug=False)
