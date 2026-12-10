from datetime import datetime, timezone
import json
import os
import re
import sqlite3
import threading
import uuid

import anthropic
from dotenv import load_dotenv
from flask import Flask, jsonify, render_template, request

load_dotenv()

app = Flask(__name__)

DB_PATH = os.environ.get(
    "OMOSH_DB_PATH",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "omosh_tents.db"),
)

TENTS = {
    "omega_one": {
        "name": "Omega One",
        "price_per_day": 10000,
        "capacity": "300+ guests",
        "size": "Large (20m x 40m)",
        "best_for": "Weddings, big ceremonies, conferences",
        "description": (
            "Our flagship marquee. Full-height clear-span tent with side walls, "
            "ideal for weddings and large ceremonies. Includes seats and staging space."
        ),
        "image": "omega_one.jpg",
        "default_status": "available",
    },
    "brax_tent": {
        "name": "Brax Tent",
        "price_per_day": 7000,
        "capacity": "150-250 guests",
        "size": "Large (15m x 30m)",
        "best_for": "Corporate events, church conventions, big parties",
        "description": (
            "A strong, spacious tent for company events and conventions. "
            "Good headroom, solid frame, handles wind well."
        ),
        "image": "brax_tent.jpg",
        "default_status": "available",
    },
    "loud_voice_tent": {
        "name": "Loud Voice Tent",
        "price_per_day": 5500,
        "capacity": "80-150 guests",
        "size": "Medium (10m x 20m)",
        "best_for": "Parties, church services, graduations",
        "description": (
            "Medium event tent that fits a stage, sound system and seating. "
            "The middle option when a small tent is too tight but a big one is overkill."
        ),
        "image": "loud_voice_tent.jpg",
        "default_status": "available",
    },
    "jaboda_tent": {
        "name": "Jaboda Tent",
        "price_per_day": 4000,
        "capacity": "Up to 60 guests",
        "size": "Small (6m x 12m)",
        "best_for": "Small family functions, birthdays, meetings",
        "description": (
            "Our budget-friendly tent for small gatherings. Quick to set up, "
            "perfect for a family function or a small meeting."
        ),
        "image": "jaboda_tent.jpg",
        "default_status": "available",
    },
}

STATUSES = ("Pending", "Approved", "Active", "Returned", "Cancelled")

db_lock = threading.Lock()
conversations = {}
conversations_lock = threading.Lock()



def get_db():
    conn = sqlite3.connect(DB_PATH, timeout=10, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with db_lock, get_db() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS tents (
                tent_id TEXT PRIMARY KEY,
                status  TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS orders (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id      TEXT UNIQUE NOT NULL,
                tent_id       TEXT NOT NULL,
                phone         TEXT NOT NULL,
                location      TEXT NOT NULL,
                days          INTEGER NOT NULL,
                price_per_day INTEGER NOT NULL,
                total         INTEGER NOT NULL,
                status        TEXT NOT NULL,
                note          TEXT NOT NULL DEFAULT '',
                created_at    TEXT NOT NULL,
                updated_at    TEXT NOT NULL
            )
            """
        )
        for tent_id, info in TENTS.items():
            conn.execute(
                "INSERT OR IGNORE INTO tents (tent_id, status) VALUES (?, ?)",
                (tent_id, info["default_status"]),
            )
        conn.commit()


init_db()


def get_tent_status_map():
    with db_lock, get_db() as conn:
        rows = conn.execute("SELECT tent_id, status FROM tents").fetchall()
    result = {tid: info["default_status"] for tid, info in TENTS.items()}
    for row in rows:
        result[row["tent_id"]] = row["status"]
    return result


def set_tent_status(tent_id, status):
    with db_lock, get_db() as conn:
        conn.execute(
            "INSERT INTO tents (tent_id, status) VALUES (?, ?) "
            "ON CONFLICT(tent_id) DO UPDATE SET status = excluded.status",
            (tent_id, status),
        )
        conn.commit()


def check_manager_pin():
    """If MANAGER_PIN is set, manager actions need the X-Manager-Pin header."""
    expected = (os.getenv("MANAGER_PIN") or "").strip()
    if not expected:
        return True
    return (request.headers.get("X-Manager-Pin") or "").strip() == expected


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def normalize_phone(raw):
    """Keep digits only; must be exactly 10 (e.g. 0712345678)."""
    digits = re.sub(r"\D", "", str(raw or ""))
    return digits


def normalize_tent_id(raw):
    raw = str(raw or "").strip().lower()
    slug = re.sub(r"[\s\-]+", "_", raw)
    return slug


def tent_public(tent_id, statuses):
    info = TENTS[tent_id]
    return {
        "id": tent_id,
        "name": info["name"],
        "price_per_day": info["price_per_day"],
        "capacity": info["capacity"],
        "size": info["size"],
        "best_for": info["best_for"],
        "description": info["description"],
        "image": info["image"],
        "status": statuses.get(tent_id, "available"),
    }


def list_tents():
    statuses = get_tent_status_map()
    return [tent_public(tid, statuses) for tid in TENTS]


def create_order(tent_id, phone, location, days):
    """Validate + save an order. Returns (payload, http_status)."""
    tent_id = normalize_tent_id(tent_id)
    phone = normalize_phone(phone)
    location = str(location or "").strip()
    note = ""

    if tent_id not in TENTS:
        return {"error": "Unknown tent. Choose one of: " + ", ".join(TENTS)}, 400

    if len(phone) != 10:
        return {"error": "Phone number must be exactly 10 digits, e.g. 0712345678"}, 400

    if len(location) < 3:
        return {"error": "Delivery location is required (at least 3 characters)"}, 400

    try:
        days = int(days)
    except (TypeError, ValueError):
        return {"error": "Number of days must be a whole number"}, 400
    if days < 1 or days > 30:
        return {"error": "Number of days must be between 1 and 30"}, 400

    if get_tent_status_map().get(tent_id) != "available":
        return {"error": f"{TENTS[tent_id]['name']} is currently unavailable (maintenance)"}, 409

    price = TENTS[tent_id]["price_per_day"]
    total = price * days
    order = {
        "order_id": "TNT-" + uuid.uuid4().hex[:6].upper(),
        "tent_id": tent_id,
        "tent_name": TENTS[tent_id]["name"],
        "phone": phone,
        "location": location,
        "days": days,
        "price_per_day": price,
        "total": total,
        "status": "Pending",
        "note": note,
        "created_at": now_iso(),
        "updated_at": now_iso(),
    }

    with db_lock, get_db() as conn:
        conn.execute(
            """
            INSERT INTO orders (order_id, tent_id, phone, location, days,
                                price_per_day, total, status, note, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                order["order_id"], order["tent_id"], order["phone"], order["location"],
                order["days"], order["price_per_day"], order["total"], order["status"],
                order["note"], order["created_at"], order["updated_at"],
            ),
        )
        conn.commit()

    return order, 201


def fetch_orders(phone=None):
    query = (
        "SELECT order_id, tent_id, phone, location, days, price_per_day, total, "
        "status, note, created_at, updated_at FROM orders"
    )
    params = ()
    if phone:
        query += " WHERE phone = ?"
        params = (normalize_phone(phone),)
    query += " ORDER BY id ASC"
    with db_lock, get_db() as conn:
        rows = conn.execute(query, params).fetchall()
    orders = []
    for row in rows:
        item = dict(row)
        item["tent_name"] = TENTS.get(item["tent_id"], {}).get("name", item["tent_id"])
        orders.append(item)
    return orders



def get_client():
    key = (os.getenv("ANTHROPIC_API_KEY") or "").strip()
    return anthropic.Anthropic(api_key=key) if key else None


AI_TOOLS = [
    {
        "name": "list_tents",
        "description": "List every tent with its price per day, capacity, best use and availability.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_tent",
        "description": "Get details for one tent by id.",
        "input_schema": {
            "type": "object",
            "properties": {"tent_id": {"type": "string"}},
            "required": ["tent_id"],
        },
    },
    {
        "name": "create_booking",
        "description": (
            "Create a tent booking. Only call when you have: tent id, customer phone "
            "(10 digits), delivery location, and number of days."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "tent_id": {"type": "string", "enum": list(TENTS.keys())},
                "phone": {"type": "string"},
                "location": {"type": "string"},
                "days": {"type": "integer", "minimum": 1, "maximum": 30},
            },
            "required": ["tent_id", "phone", "location", "days"],
        },
    },
]

SYSTEM_PROMPT = (
    "You are the friendly booking assistant for Omosh Tent Rentals in Kenya. "
    "Tents (id — name — price per day KES — best for):\n"
    "omega_one — Omega One — KES 10,000/day — 300+ guests: weddings, big ceremonies, conferences\n"
    "brax_tent — Brax Tent — KES 7,000/day — 150-250 guests: corporate events, conventions\n"
    "loud_voice_tent — Loud Voice Tent — KES 5,500/day — 80-150 guests: parties, church, graduations\n"
    "jaboda_tent — Jaboda Tent — KES 4,000/day — up to 60 guests: small family functions, birthdays, meetings\n"
    "Rules: recommend the SMALLEST tent that fits the occasion (small gathering -> jaboda_tent, "
    "medium -> loud_voice_tent, big -> brax_tent, very large/wedding -> omega_one). "
    "Always quote price per day AND the total for the number of days. "
    "To book you need: tent, phone number (10 digits), delivery location, days. "
    "Never invent a booking confirmation — only a successful create_booking tool result counts."
    "if any question is outside your scope then say, please contact support line - 0741756028 for more information"
)


def execute_tool(name, args):
    args = args or {}
    if name == "list_tents":
        return json.dumps(list_tents())
    if name == "get_tent":
        tid = normalize_tent_id(args.get("tent_id", ""))
        if tid in TENTS:
            return json.dumps(tent_public(tid, get_tent_status_map()))
        return json.dumps({"error": "Unknown tent"})
    if name == "create_booking":
        payload, status = create_order(
            args.get("tent_id", ""), args.get("phone", ""),
            args.get("location", ""), args.get("days", 0),
        )
        return json.dumps(payload)
    return json.dumps({"error": f"Unknown tool {name}"})



@app.route("/")
def home():
    return render_template("index.html")


@app.route("/manager")
@app.route("/admin")
def manager_portal():
    pin_required = bool((os.getenv("MANAGER_PIN") or "").strip())
    return render_template("manager.html", pin_required=pin_required)


@app.route("/api/tents", methods=["GET"])
def api_tents():
    return jsonify(list_tents())


@app.route("/api/tents/<tent_id>", methods=["PATCH"])
def api_update_tent(tent_id):
    if not check_manager_pin():
        return jsonify({"error": "Invalid Manager PIN"}), 401
    tid = normalize_tent_id(tent_id)
    if tid not in TENTS:
        return jsonify({"error": "Unknown tent"}), 404
    status = str((request.get_json(silent=True) or {}).get("status", "")).strip().lower()
    if status not in ("available", "maintenance"):
        return jsonify({"error": "status must be 'available' or 'maintenance'"}), 400
    set_tent_status(tid, status)
    return jsonify({"id": tid, "status": status})


@app.route("/api/order", methods=["POST"])
def api_create_order():
    data = request.get_json(silent=True) or {}
    payload, status = create_order(
        data.get("tent_id"), data.get("phone"), data.get("location"), data.get("days")
    )
    return jsonify(payload), status


@app.route("/api/orders", methods=["GET"])
def api_orders():
    phone = request.args.get("phone")
    return jsonify(fetch_orders(phone))


@app.route("/api/order/<order_id>", methods=["GET"])
def api_get_order(order_id):
    clean = str(order_id).strip().upper()
    with db_lock, get_db() as conn:
        row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (clean,)).fetchone()
    if not row:
        return jsonify({"error": "Order not found"}), 404
    item = dict(row)
    item["tent_name"] = TENTS.get(item["tent_id"], {}).get("name", item["tent_id"])
    return jsonify(item)


@app.route("/api/order/<order_id>", methods=["PATCH"])
def api_update_order(order_id):
    if not check_manager_pin():
        return jsonify({"error": "Invalid Manager PIN"}), 401
    clean = str(order_id).strip().upper()
    data = request.get_json(silent=True) or {}
    new_status = data.get("status")
    note = data.get("note", "")

    if new_status is not None and new_status not in STATUSES:
        return jsonify({"error": "Invalid status. Allowed: " + ", ".join(STATUSES)}), 400

    with db_lock, get_db() as conn:
        row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (clean,)).fetchone()
        if not row:
            return jsonify({"error": "Order not found"}), 404
        final_status = new_status or row["status"]
        final_note = note.strip() if isinstance(note, str) else row["note"]
        conn.execute(
            "UPDATE orders SET status = ?, note = ?, updated_at = ? WHERE order_id = ?",
            (final_status, final_note, now_iso(), clean),
        )
        conn.commit()
        updated = conn.execute("SELECT * FROM orders WHERE order_id = ?", (clean,)).fetchone()
    item = dict(updated)
    item["tent_name"] = TENTS.get(item["tent_id"], {}).get("name", item["tent_id"])
    return jsonify(item)


@app.route("/api/order/<order_id>", methods=["DELETE"])
def api_delete_order(order_id):
    if not check_manager_pin():
        return jsonify({"error": "Invalid Manager PIN"}), 401
    clean = str(order_id).strip().upper()
    with db_lock, get_db() as conn:
        cur = conn.execute("DELETE FROM orders WHERE order_id = ?", (clean,))
        conn.commit()
    if cur.rowcount == 0:
        return jsonify({"error": "Order not found"}), 404
    return jsonify({"deleted": clean})


@app.route("/api/chat", methods=["POST"])
def api_chat():
    data = request.get_json(silent=True) or {}
    message = str(data.get("message") or "").strip()
    if not message:
        return jsonify({"error": "Message is required"}), 400

    client = get_client()
    if client is None:
        return jsonify({"error": "ANTHROPIC_API_KEY is not configured"}), 503

    session_id = str(data.get("session_id") or "").strip()
    with conversations_lock:
        history = list(conversations.get(session_id, [])) if session_id else []

    messages = history + [{"role": "user", "content": message}]
    created = []

    try:
        response = None
        for _ in range(5):
            response = client.messages.create(
                model="claude-haiku-4-5",
                max_tokens=600,
                system=SYSTEM_PROMPT,
                tools=AI_TOOLS,
                messages=messages,
            )
            if response.stop_reason != "tool_use":
                break

            results = []
            for block in response.content:
                if block.type == "tool_use":
                    out = execute_tool(block.name, block.input)
                    if block.name == "create_booking":
                        try:
                            parsed = json.loads(out)
                            if "order_id" in parsed:
                                created.append(parsed)
                        except ValueError:
                            pass
                    results.append({
                        "type": "tool_result",
                        "tool_use_id": block.id,
                        "content": out,
                    })
            messages.append({"role": "assistant", "content": response.content})
            messages.append({"role": "user", "content": results})

        reply = "".join(
            b.text for b in (response.content if response else [])
            if getattr(b, "type", "") == "text"
        ).strip()

        if not reply and created:
            o = created[-1]
            reply = (
                f"Booked! Order {o['order_id']} — {o['tent_name']} for {o['days']} day(s) "
                f"at {o['location']}. Total: KES {o['total']:,}. Status: pending approval."
            )

        if session_id and reply:
            with conversations_lock:
                stored = conversations.get(session_id, [])
                stored += [
                    {"role": "user", "content": message},
                    {"role": "assistant", "content": reply},
                ]
                conversations[session_id] = stored[-20:]

        payload = {"reply": reply}
        if created:
            payload["orders"] = created
        return jsonify(payload)

    except anthropic.AuthenticationError:
        return jsonify({"error": "Invalid ANTHROPIC_API_KEY"}), 401
    except anthropic.APIError as exc:
        return jsonify({"error": f"AI error: {exc}"}), 502


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=True)
