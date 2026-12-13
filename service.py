"""Business rules: reservations, charging, café orders, faults and the live event relay."""
import json
import os
import threading
import time

import db
import erp

SPEED = float(os.environ.get("WATTWAY_SPEED", "60"))  # 60 means 1 real second = 1 charging minute
SLOT = 30 * 60          # length of a reserved slot
HOLD = 15 * 60          # bay is held this long after the arrival time
EARLY = 10 * 60         # how early a driver may plug in
BATTERY_KWH = 50
START_PCT = 20
RATE = 22               # rupees per kWh
IDLE_GRACE_MIN = 10     # charging minutes allowed after 80% before the idle fee starts
IDLE_PER_MIN = 10

changed = threading.Condition()
version = 0
_cache = {}             # live bay status, kept for 5 seconds at most. Stand-in for Redis


class Refused(Exception):
    def __init__(self, message, code=400):
        super().__init__(message)
        self.code = code


def relay():
    """Publish captured changes: clear the cache and wake every connected screen."""
    global version
    with db.LOCK:
        pending = db.rows("SELECT * FROM outbox WHERE sent=0 ORDER BY id")
        if not pending:
            return
        db.run("UPDATE outbox SET sent=1 WHERE id<=?", pending[-1]["id"])
        _cache.clear()
    with changed:
        version += 1
        changed.notify_all()


def alert(user_id, message):
    db.run("INSERT INTO alerts(user_id,message,at) VALUES(?,?,?)", user_id, message, time.time())


def progress(session, kw, now=None):
    """Battery level and idle fee, worked out from the time since plug-in."""
    now = session["ended"] or now or time.time()
    minutes = (now - session["started"]) * SPEED / 60
    power = min(kw, 100)
    to_80 = (80 - START_PCT) / 100 * BATTERY_KWH / power * 60
    if minutes < to_80:
        pct = START_PCT + (80 - START_PCT) * minutes / to_80
    else:  # charging slows above 80%
        pct = min(100, 80 + (minutes - to_80) * power * 0.3 / 60 / BATTERY_KWH * 100)
    idle = max(0, int(minutes - to_80 - IDLE_GRACE_MIN))
    kwh = round((pct - START_PCT) / 100 * BATTERY_KWH, 2)
    return {"pct": int(pct), "kwh": kwh, "idle_fee": idle * IDLE_PER_MIN,
            "cost": round(kwh * RATE, 2), "minutes_to_80": max(0, int(to_80 - minutes + 0.999))}


def tick(now=None):
    """Runs every half second: release no-shows and send the 80% alert."""
    now = now or time.time()
    with db.LOCK:
        for r in db.rows("SELECT * FROM reservations WHERE status='booked' AND arrive+?<?", HOLD, now):
            db.run("UPDATE reservations SET status='expired' WHERE id=?", r["id"])
            alert(r["user_id"], "Your reservation expired: you did not plug in within 15 minutes.")
        for s in db.rows("SELECT s.*, b.kw, b.label FROM sessions s JOIN bays b ON b.id=s.bay_id "
                         "WHERE s.ended IS NULL AND s.alerted=0"):
            if progress(s, s["kw"], now)["pct"] >= 80:
                db.run("UPDATE sessions SET alerted=1 WHERE id=?", s["id"])
                alert(s["user_id"], f"Battery at 80%. Move your car from bay {s['label']} within "
                                    f"{IDLE_GRACE_MIN} minutes to avoid the idle fee.")
                db.add_doc("telemetry", bay=s["bay_id"], event="reached 80%")
    relay()


def bay_status():
    with db.LOCK:
        now = time.time()
        if now - _cache.get("at", 0) > 5:
            _cache["at"] = now
            busy = {r["bay_id"] for r in db.rows("SELECT bay_id FROM sessions WHERE ended IS NULL")}
            held = {r["bay_id"] for r in db.rows(
                "SELECT bay_id FROM reservations WHERE status='booked' AND arrive<?", now + SLOT)}
            _cache["bays"] = [
                {**b, "status": "Fault" if b["fault"] else "Busy" if b["id"] in busy
                 else "Reserved" if b["id"] in held else "Available"}
                for b in db.rows("SELECT * FROM bays ORDER BY id")]
        return _cache["bays"]


def overlapping(bay_id, arrive):
    if db.one("SELECT 1 FROM reservations WHERE bay_id=? AND status='booked' AND abs(arrive-?)<?",
              bay_id, arrive, SLOT):
        return True
    session = db.one("SELECT started FROM sessions WHERE bay_id=? AND ended IS NULL", bay_id)
    return bool(session and arrive < session["started"] + SLOT)


def reserve(user, bay_id, in_minutes):
    if in_minutes not in (0, 30, 60, 120):
        raise Refused("Choose one of the arrival times.")
    with db.LOCK:
        bay = db.one("SELECT * FROM bays WHERE id=?", bay_id)
        if not bay:
            raise Refused("No such bay.", 404)
        if bay["fault"]:
            raise Refused("That charger is out of order.", 409)
        if (db.one("SELECT 1 FROM reservations WHERE user_id=? AND status='booked'", user["id"])
                or db.one("SELECT 1 FROM sessions WHERE user_id=? AND ended IS NULL", user["id"])):
            raise Refused("You already have a booking or a charge in progress.", 409)
        arrive = time.time() + in_minutes * 60
        if overlapping(bay_id, arrive):
            raise Refused("Someone else has that slot.", 409)
        db.run("INSERT INTO reservations(user_id,bay_id,arrive) VALUES(?,?,?)", user["id"], bay_id, arrive)


def own_booking(user, reservation_id):
    r = db.one("SELECT * FROM reservations WHERE id=? AND user_id=? AND status='booked'",
               reservation_id, user["id"])
    if not r:
        raise Refused("That is not your active booking.", 404)
    return r


def cancel(user, reservation_id):
    with db.LOCK:
        own_booking(user, reservation_id)
        db.run("UPDATE reservations SET status='cancelled' WHERE id=?", reservation_id)


def plug_in(user, reservation_id):
    with db.LOCK:
        r = own_booking(user, reservation_id)
        if time.time() < r["arrive"] - EARLY:
            raise Refused("You can plug in from 10 minutes before your arrival time.", 409)
        if db.one("SELECT 1 FROM sessions WHERE bay_id=? AND ended IS NULL", r["bay_id"]):
            raise Refused("The bay is still occupied.", 409)
        db.run("UPDATE reservations SET status='charging' WHERE id=?", r["id"])
        db.run("INSERT INTO sessions(reservation_id,user_id,bay_id,started) VALUES(?,?,?,?)",
               r["id"], user["id"], r["bay_id"], time.time())
        db.add_doc("telemetry", bay=r["bay_id"], event="plugged in")


def _finish(session, paid_by, charge_idle=True):
    now = time.time()
    bay = db.one("SELECT * FROM bays WHERE id=?", session["bay_id"])
    p = progress(session, bay["kw"], now)
    idle = p["idle_fee"] if charge_idle else 0
    total = round(p["cost"] + idle, 2)
    db.run("UPDATE sessions SET ended=?, kwh=?, idle_fee=?, total=?, paid_by=? WHERE id=?",
           now, p["kwh"], idle, total, paid_by, session["id"])
    db.run("UPDATE reservations SET status='done' WHERE id=?", session["reservation_id"])
    db.add_doc("telemetry", bay=bay["id"], event="stopped", kwh=p["kwh"])
    return p["kwh"], total


def stop(user, session_id, pay_by):
    if pay_by not in ("UPI", "Card", "Fleet card"):
        raise Refused("Choose how to pay.")
    with db.LOCK:
        s = db.one("SELECT * FROM sessions WHERE id=? AND user_id=? AND ended IS NULL", session_id, user["id"])
        if not s:
            raise Refused("That is not your charging session.", 404)
        kwh, total = _finish(s, pay_by)
        if pay_by == "Fleet card":
            db.run("INSERT INTO settlements(session_id,request,response) VALUES(?,?,?)",
                   s["id"], *erp.settle(s["id"], user["name"], kwh, total))


def set_fault(user, bay_id, fault):
    """Staff report or clear a fault. Affected drivers are moved to another bay automatically."""
    with db.LOCK:
        bay = db.one("SELECT * FROM bays WHERE id=? AND plaza_id=?", bay_id, user["plaza_id"])
        if not bay:
            raise Refused("That bay is not at your plaza.", 403)
        db.run("UPDATE bays SET fault=? WHERE id=?", int(fault), bay_id)
        db.add_doc("telemetry", bay=bay_id, event="fault" if fault else "repaired")
        if not fault:
            return
        for s in db.rows("SELECT * FROM sessions WHERE bay_id=? AND ended IS NULL", bay_id):
            _finish(s, "Pay at counter", charge_idle=False)
            alert(s["user_id"], f"Bay {bay['label']} failed and your charge stopped. No idle fee applies.")
        for r in db.rows("SELECT * FROM reservations WHERE bay_id=? AND status='booked'", bay_id):
            spare = next((b for b in db.rows(
                "SELECT * FROM bays WHERE plaza_id=? AND connector=? AND fault=0 AND id<>? ORDER BY kw DESC",
                bay["plaza_id"], bay["connector"], bay_id) if not overlapping(b["id"], r["arrive"])), None)
            if spare:
                db.run("UPDATE reservations SET bay_id=? WHERE id=?", spare["id"], r["id"])
                alert(r["user_id"], f"Bay {bay['label']} has a fault. We moved you to bay {spare['label']}.")
            else:
                db.run("UPDATE reservations SET status='cancelled' WHERE id=?", r["id"])
                alert(r["user_id"], f"Bay {bay['label']} has a fault and no other bay is free. Booking cancelled.")


def current_stop(user):
    """The plaza the driver is booked at or charging at, and when they will be ready to leave."""
    s = db.one("SELECT s.*, b.kw, b.plaza_id FROM sessions s JOIN bays b ON b.id=s.bay_id "
               "WHERE s.user_id=? AND s.ended IS NULL", user["id"])
    if s:
        return s["plaza_id"], time.time() + progress(s, s["kw"])["minutes_to_80"] * 60
    r = db.one("SELECT r.arrive, b.plaza_id FROM reservations r JOIN bays b ON b.id=r.bay_id "
               "WHERE r.user_id=? AND r.status='booked'", user["id"])
    return (r["plaza_id"], r["arrive"] + 15 * 60) if r else None


def order(user, quantities):
    with db.LOCK:
        where = current_stop(user)
        if not where:
            raise Refused("Reserve a charger first, so we know where to cook.", 409)
        menu = {str(m["id"]): m for m in db.rows("SELECT * FROM menu")}
        if not isinstance(quantities, dict) or not quantities or any(
                k not in menu or type(q) is not int or not 1 <= q <= 9 for k, q in quantities.items()):
            raise Refused("Pick between 1 and 9 of at least one item.")
        items = ", ".join(f"{q} × {menu[k]['item']}" for k, q in quantities.items())
        total = sum(menu[k]["price"] * q for k, q in quantities.items())
        cook = max(menu[k]["minutes"] for k in quantities) * 60
        db.run("INSERT INTO orders(user_id,plaza_id,items,total,ready_by) VALUES(?,?,?,?,?)",
               user["id"], where[0], items, total, max(where[1], time.time() + cook))


def mark_ready(user, order_id):
    with db.LOCK:
        o = db.one("SELECT * FROM orders WHERE id=? AND plaza_id=? AND status='cooking'", order_id, user["plaza_id"])
        if not o:
            raise Refused("No such order at your plaza.", 404)
        db.run("UPDATE orders SET status='ready' WHERE id=?", order_id)
        alert(o["user_id"], f"Your food is ready at the café counter: {o['items']}.")


def review(user, plaza_id, stars, text):
    text = str(text).strip()[:200]
    if stars not in (1, 2, 3, 4, 5) or not text or not db.one("SELECT 1 FROM plazas WHERE id=?", plaza_id):
        raise Refused("Give a star rating and a short comment.")
    db.add_doc("reviews", plaza_id=plaza_id, stars=stars, text=text, by=user["name"])
    db.run("UPDATE bays SET fault=fault WHERE plaza_id=?", plaza_id)  # tell screens to refresh


def state(user):
    """Backend for front end: everything one screen needs, limited to what this user may see."""
    with db.LOCK:
        out = {"user": {k: user[k] for k in ("name", "role", "plaza_id")},
               "plazas": db.rows("SELECT * FROM plazas"), "bays": bay_status()}
        session_sql = ("SELECT s.*, b.kw, b.label, b.plaza_id, p.name plaza_name, u.name driver FROM sessions s "
                       "JOIN bays b ON b.id=s.bay_id JOIN plazas p ON p.id=b.plaza_id JOIN users u ON u.id=s.user_id ")
        if user["role"] == "driver":
            booking = db.one("SELECT r.*, b.label, b.kw, b.plaza_id, p.name plaza_name FROM reservations r JOIN bays b "
                             "ON b.id=r.bay_id JOIN plazas p ON p.id=b.plaza_id WHERE r.user_id=? AND r.status='booked'", user["id"])
            sessions = db.rows(session_sql + "WHERE s.user_id=? ORDER BY s.id DESC LIMIT 3", user["id"])
            out.update(
                booking=booking,
                menu=db.rows("SELECT * FROM menu"),
                orders=db.rows("SELECT * FROM orders WHERE user_id=? ORDER BY id DESC LIMIT 5", user["id"]),
                alerts=db.rows("SELECT * FROM alerts WHERE user_id=? ORDER BY id DESC LIMIT 5", user["id"]),
                reviews=db.docs("reviews"),
                stop_plaza=(current_stop(user) or [None])[0])
        else:
            plaza = user["plaza_id"]
            sessions = db.rows(session_sql + "WHERE b.plaza_id=? ORDER BY s.id DESC LIMIT 8", plaza)
            labels = {b["id"]: b["label"] for b in out["bays"] if b["plaza_id"] == plaza}
            out.update(
                orders=db.rows("SELECT o.*, u.name driver FROM orders o JOIN users u ON u.id=o.user_id "
                               "WHERE o.plaza_id=? ORDER BY o.id DESC LIMIT 8", plaza),
                logs=[{**d, "label": labels[d["bay"]]} for d in db.docs("telemetry", 50) if d["bay"] in labels][:8],
                settlements=db.rows(
                    "SELECT t.* FROM settlements t JOIN sessions s ON s.id=t.session_id "
                    "JOIN bays b ON b.id=s.bay_id WHERE b.plaza_id=? ORDER BY t.id DESC LIMIT 2", plaza))
        out["sessions"] = [{**s, **({} if s["ended"] else progress(s, s["kw"]))} for s in sessions]
        return out


def dumps(value):
    return json.dumps(value).encode()
