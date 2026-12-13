"""Storage. SQLite for records (with change-capture triggers), JSON files for logs and reviews."""
import hashlib
import json
import os
import secrets
import sqlite3
import threading
import time
from pathlib import Path

DATA = Path(os.environ.get("WATTWAY_DATA", Path(__file__).parent / "data"))
LOCK = threading.RLock()
con = None

SCHEMA = """
CREATE TABLE users(id INTEGER PRIMARY KEY, username TEXT UNIQUE, name TEXT, role TEXT,
  salt BLOB, password BLOB, plaza_id INTEGER);
CREATE TABLE plazas(id INTEGER PRIMARY KEY, name TEXT, km INTEGER, amenities TEXT);
CREATE TABLE bays(id INTEGER PRIMARY KEY, plaza_id INTEGER, label TEXT, connector TEXT, kw INTEGER,
  fault INTEGER DEFAULT 0);
CREATE TABLE reservations(id INTEGER PRIMARY KEY, user_id INTEGER, bay_id INTEGER, arrive REAL,
  status TEXT DEFAULT 'booked');
CREATE TABLE sessions(id INTEGER PRIMARY KEY, reservation_id INTEGER, user_id INTEGER, bay_id INTEGER,
  started REAL, ended REAL, alerted INTEGER DEFAULT 0, kwh REAL, idle_fee REAL, total REAL, paid_by TEXT);
CREATE TABLE menu(id INTEGER PRIMARY KEY, item TEXT, price INTEGER, minutes INTEGER);
CREATE TABLE orders(id INTEGER PRIMARY KEY, user_id INTEGER, plaza_id INTEGER, items TEXT, total INTEGER,
  ready_by REAL, status TEXT DEFAULT 'cooking');
CREATE TABLE alerts(id INTEGER PRIMARY KEY, user_id INTEGER, message TEXT, at REAL);
CREATE TABLE settlements(id INTEGER PRIMARY KEY, session_id INTEGER, request TEXT, response TEXT);
CREATE TABLE outbox(id INTEGER PRIMARY KEY, source TEXT, row_id INTEGER, at REAL, sent INTEGER DEFAULT 0);
"""

# Change data capture: every change to these tables is copied to the outbox by the database itself.
WATCHED = ("bays", "reservations", "sessions", "orders", "alerts")


def hash_password(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 200_000)


def start():
    """Create a fresh demo database."""
    global con
    if con:
        con.close()
    DATA.mkdir(parents=True, exist_ok=True)
    for old in DATA.glob("*.jsonl"):
        old.unlink()
    con = sqlite3.connect(DATA / "wattway.db", check_same_thread=False, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("BEGIN EXCLUSIVE")
    try:
        for table in ("users", "plazas", "bays", "reservations", "sessions", "menu",
                      "orders", "alerts", "settlements", "outbox"):
            con.execute(f"DROP TABLE IF EXISTS {table}")
        for statement in SCHEMA.split(";"):
            if statement.strip():
                con.execute(statement)
        trigger = ("CREATE TRIGGER cdc_{t}_{op} AFTER {op} ON {t} BEGIN INSERT INTO outbox(source,row_id,at) "
                   "VALUES('{t}',NEW.id,strftime('%s','now')); END")  # nosec B608
        for table in WATCHED:  # both values are constants from this file, never user input
            for op in ("INSERT", "UPDATE"):
                con.execute(trigger.format(t=table, op=op))
        seed()
        con.commit()
    except Exception:
        con.rollback()
        con.close()
        con = None
        raise


def seed():
    for uid, username, name, role, password, plaza in (
        (1, "sreeraj", "Sreeraj", "driver", "sreerajshaji", None),
        (2, "rahul", "Rahul", "driver", "rahulraj", None),
        (3, "meera", "Meera", "staff", "meeraraju", 1),
        (4, "anjali", "Anjali", "staff", "anjalinair", 2),
    ):
        salt = secrets.token_bytes(16)
        run("INSERT INTO users VALUES(?,?,?,?,?,?,?)",
            uid, username, name, role, salt, hash_password(password, salt), plaza)
    run("INSERT INTO plazas VALUES(1,'Metro Station',42,'Restrooms, café, lift access')")
    run("INSERT INTO plazas VALUES(2,'LuLu Mall',88,'Restrooms, café, shopping centre')")
    run("INSERT INTO plazas VALUES(3,'ALSAJ Convention Centre',126,'Restrooms, café, parking')")
    for plaza in (1, 2, 3):
        for label, connector, kw in (("A1", "CCS", 120), ("A2", "CCS", 60), ("B1", "CCS", 60), ("B2", "Type-2", 22)):
            run("INSERT INTO bays(plaza_id,label,connector,kw) VALUES(?,?,?,?)", plaza, label, connector, kw)
    for item, price, minutes in (("Filter coffee", 40, 4), ("Masala dosa", 90, 12), ("Veg puff", 35, 3),
                                 ("Chicken biryani", 180, 15), ("Lime juice", 45, 3)):
        run("INSERT INTO menu(item,price,minutes) VALUES(?,?,?)", item, price, minutes)


def run(sql, *args):
    with LOCK:
        return con.execute(sql, args).lastrowid


def rows(sql, *args):
    with LOCK:
        return [dict(r) for r in con.execute(sql, args)]


def one(sql, *args):
    found = rows(sql, *args)
    return found[0] if found else None


def add_doc(collection, **doc):
    """Document store: one JSON object per line. Stand-in for MongoDB."""
    with LOCK, open(DATA / f"{collection}.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps({"at": time.time(), **doc}) + "\n")


def docs(collection, limit=20):
    path = DATA / f"{collection}.jsonl"
    with LOCK:
        lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    return [json.loads(line) for line in reversed(lines[-limit:])]
