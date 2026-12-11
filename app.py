import os
import re
import sqlite3
import time
from datetime import date, datetime
from functools import wraps

from flask import (Flask, Response, abort, flash, g, jsonify, redirect,
                   render_template, request, session, url_for)
from prometheus_client import (CONTENT_TYPE_LATEST, Counter, Histogram,
                               generate_latest)
from werkzeug.security import check_password_hash, generate_password_hash

BASE_DIR = os.path.abspath(os.path.dirname(__file__))
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
ISSUE_STATUSES = ("Reported", "In Progress", "Resolved")

app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "dev-secret-change-me")
app.config["DATABASE"] = os.environ.get(
    "DATABASE", os.path.join(BASE_DIR, "labtrack.db"))
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

# ---------- Prometheus metrics ----------
REQUEST_COUNT = Counter(
    "labtrack_http_requests_total", "Total HTTP requests",
    ["method", "endpoint", "status"])
REQUEST_LATENCY = Histogram(
    "labtrack_http_request_duration_seconds", "Request latency in seconds",
    ["method", "endpoint"])

# ---------- Database ----------
SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    email TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'student',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS equipment (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    category TEXT NOT NULL,
    quantity INTEGER NOT NULL CHECK (quantity >= 0),
    available INTEGER NOT NULL CHECK (available >= 0),
    description TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS bookings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id),
    equipment_id INTEGER NOT NULL REFERENCES equipment(id),
    quantity INTEGER NOT NULL,
    start_date TEXT NOT NULL,
    end_date TEXT NOT NULL,
    purpose TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'Pending',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS issues (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id),
    equipment_id INTEGER NOT NULL REFERENCES equipment(id),
    description TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'Reported',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""

SEED_EQUIPMENT = [
    ("Digital Oscilloscope", "Electronics", 4, "100 MHz, 2-channel scope for signal analysis."),
    ("Digital Multimeter", "Electronics", 10, "True-RMS multimeter for voltage, current and resistance."),
    ("Arduino Uno Kit", "Microcontrollers", 12, "Arduino Uno R3 with sensors, LEDs and breadboard."),
    ("Raspberry Pi 4 Kit", "Microcontrollers", 8, "Pi 4 (4 GB) with power supply, SD card and case."),
    ("ESP32 Dev Kit", "Microcontrollers", 10, "WiFi + Bluetooth development boards."),
    ("Logic Analyzer", "Electronics", 5, "8-channel USB logic analyzer, 24 MHz."),
    ("Function Generator", "Electronics", 4, "Sine, square and triangle waveforms up to 20 MHz."),
    ("Bench Power Supply", "Power", 6, "0-30 V / 0-5 A programmable DC supply."),
    ("Soldering Station", "Fabrication", 8, "Temperature-controlled station with fume extractor."),
    ("Spectrum Analyzer", "RF", 2, "9 kHz - 3 GHz spectrum analyzer."),
    ("3D Printer", "Fabrication", 2, "FDM printer, 220x220x250 mm build volume."),
    ("Stereo Microscope", "Optics", 6, "10x-40x zoom for PCB inspection."),
]


def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(app.config["DATABASE"])
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db():
    path = app.config["DATABASE"]
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    db = sqlite3.connect(path)
    db.executescript(SCHEMA)
    if db.execute("SELECT COUNT(*) FROM equipment").fetchone()[0] == 0:
        db.executemany(
            "INSERT INTO equipment (name, category, quantity, available, description)"
            " VALUES (?, ?, ?, ?, ?)",
            [(n, c, q, q, d) for n, c, q, d in SEED_EQUIPMENT])
    if not db.execute("SELECT 1 FROM users WHERE role = 'admin'").fetchone():
        db.execute(
            "INSERT INTO users (name, email, password_hash, role) VALUES (?, ?, ?, 'admin')",
            ("Lab Administrator",
             os.environ.get("ADMIN_EMAIL", "admin@labtrack.local"),
             generate_password_hash(os.environ.get("ADMIN_PASSWORD", "admin123"))))
    db.commit()
    db.close()


# ---------- Helpers ----------
def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if "user_id" not in session:
            flash("Please log in to continue.", "warning")
            return redirect(url_for("login", next=request.path))
        return view(*args, **kwargs)
    return wrapped


def admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if "user_id" not in session:
            flash("Please log in to continue.", "warning")
            return redirect(url_for("login", next=request.path))
        if session.get("role") != "admin":
            abort(403)
        return view(*args, **kwargs)
    return wrapped


def parse_date(value):
    try:
        return datetime.strptime(value or "", "%Y-%m-%d").date()
    except ValueError:
        return None


def to_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


BOOKING_SQL = """
    SELECT b.*, e.name AS equipment_name, u.name AS user_name
    FROM bookings b
    JOIN equipment e ON e.id = b.equipment_id
    JOIN users u ON u.id = b.user_id
"""
ISSUE_SQL = """
    SELECT i.*, e.name AS equipment_name, u.name AS user_name
    FROM issues i
    JOIN equipment e ON e.id = i.equipment_id
    JOIN users u ON u.id = i.user_id
"""


@app.context_processor
def inject_globals():
    return {"today": date.today().isoformat()}


@app.before_request
def start_timer():
    g.start = time.perf_counter()


@app.after_request
def record_metrics(response):
    endpoint = request.endpoint or "unknown"
    REQUEST_COUNT.labels(request.method, endpoint, response.status_code).inc()
    if hasattr(g, "start"):
        REQUEST_LATENCY.labels(request.method, endpoint).observe(
            time.perf_counter() - g.start)
    return response


@app.errorhandler(403)
def forbidden(_e):
    return render_template("error.html", code=403,
                           message="You don't have permission to view this page."), 403


@app.errorhandler(404)
def not_found(_e):
    return render_template("error.html", code=404,
                           message="That page could not be found."), 404


# ---------- Public routes ----------
@app.route("/")
def index():
    db = get_db()
    preview = db.execute("SELECT * FROM equipment ORDER BY id LIMIT 6").fetchall()
    stats = {
        "types": db.execute("SELECT COUNT(*) FROM equipment").fetchone()[0],
        "units": db.execute("SELECT COALESCE(SUM(quantity),0) FROM equipment").fetchone()[0],
        "bookings": db.execute("SELECT COUNT(*) FROM bookings").fetchone()[0],
    }
    return render_template("index.html", preview=preview, stats=stats)


@app.route("/health")
def health():
    return jsonify(status="ok")


@app.route("/metrics")
def metrics():
    return Response(generate_latest(), mimetype=CONTENT_TYPE_LATEST)


# ---------- Auth ----------
@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        confirm = request.form.get("confirm", "")
        errors = []
        if len(name) < 2:
            errors.append("Name must be at least 2 characters.")
        if not EMAIL_RE.match(email):
            errors.append("Please enter a valid email address.")
        if len(password) < 6:
            errors.append("Password must be at least 6 characters.")
        if password != confirm:
            errors.append("Passwords do not match.")
        db = get_db()
        if not errors and db.execute(
                "SELECT 1 FROM users WHERE email = ?", (email,)).fetchone():
            errors.append("That email is already registered.")
        if errors:
            for msg in errors:
                flash(msg, "danger")
            return render_template("register.html", name=name, email=email), 400
        db.execute(
            "INSERT INTO users (name, email, password_hash) VALUES (?, ?, ?)",
            (name, email, generate_password_hash(password)))
        db.commit()
        flash("Account created! Please log in.", "success")
        return redirect(url_for("login"))
    return render_template("register.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        user = get_db().execute(
            "SELECT * FROM users WHERE email = ?", (email,)).fetchone()
        if user and check_password_hash(user["password_hash"], password):
            session.clear()
            session["user_id"] = user["id"]
            session["user_name"] = user["name"]
            session["role"] = user["role"]
            flash(f"Welcome back, {user['name']}!", "success")
            nxt = request.args.get("next", "")
            if nxt.startswith("/") and not nxt.startswith("//"):
                return redirect(nxt)
            return redirect(url_for("admin" if user["role"] == "admin" else "dashboard"))
        flash("Invalid email or password.", "danger")
        return render_template("login.html", email=email), 401
    return render_template("login.html")


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    flash("You have been logged out.", "info")
    return redirect(url_for("index"))


# ---------- Student routes ----------
@app.route("/dashboard")
@login_required
def dashboard():
    db = get_db()
    uid = session["user_id"]
    equipment = db.execute("SELECT * FROM equipment ORDER BY category, name").fetchall()
    bookings = db.execute(BOOKING_SQL + " WHERE b.user_id = ? ORDER BY b.id DESC", (uid,)).fetchall()
    issues = db.execute(ISSUE_SQL + " WHERE i.user_id = ? ORDER BY i.id DESC", (uid,)).fetchall()
    return render_template("dashboard.html", equipment=equipment,
                           bookings=bookings, issues=issues)


@app.route("/equipment")
@login_required
def equipment():
    db = get_db()
    q = request.args.get("q", "").strip()
    category = request.args.get("category", "").strip()
    sql, args = "SELECT * FROM equipment WHERE 1=1", []
    if q:
        sql += " AND (name LIKE ? OR description LIKE ?)"
        args += [f"%{q}%", f"%{q}%"]
    if category:
        sql += " AND category = ?"
        args.append(category)
    items = db.execute(sql + " ORDER BY category, name", args).fetchall()
    categories = [r[0] for r in db.execute(
        "SELECT DISTINCT category FROM equipment ORDER BY category")]
    return render_template("equipment.html", items=items, categories=categories,
                           q=q, category=category)


@app.route("/equipment/<int:eid>/book", methods=["POST"])
@login_required
def book_equipment(eid):
    db = get_db()
    item = db.execute("SELECT * FROM equipment WHERE id = ?", (eid,)).fetchone()
    if item is None:
        abort(404)
    qty = to_int(request.form.get("quantity"))
    start = parse_date(request.form.get("start_date"))
    end = parse_date(request.form.get("end_date"))
    purpose = request.form.get("purpose", "").strip()

    error = None
    if qty < 1:
        error = "Quantity must be at least 1."
    elif qty > item["available"]:
        error = f"Only {item['available']} unit(s) of {item['name']} available."
    elif not start or not end:
        error = "Please choose valid start and end dates."
    elif start < date.today():
        error = "Start date cannot be in the past."
    elif end < start:
        error = "End date cannot be before the start date."
    elif (end - start).days > 30:
        error = "Bookings are limited to 30 days."
    elif len(purpose) < 3 or len(purpose) > 200:
        error = "Please describe the purpose (3-200 characters)."
    if error:
        flash(error, "danger")
        return redirect(url_for("equipment"))

    db.execute(
        "INSERT INTO bookings (user_id, equipment_id, quantity, start_date, end_date, purpose)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (session["user_id"], eid, qty, start.isoformat(), end.isoformat(), purpose))
    db.commit()
    flash("Booking request submitted and awaiting approval.", "success")
    return redirect(url_for("bookings"))


@app.route("/bookings")
@login_required
def bookings():
    rows = get_db().execute(
        BOOKING_SQL + " WHERE b.user_id = ? ORDER BY b.id DESC",
        (session["user_id"],)).fetchall()
    return render_template("bookings.html", bookings=rows)


@app.route("/maintenance", methods=["GET", "POST"])
@login_required
def maintenance():
    db = get_db()
    if request.method == "POST":
        eid = to_int(request.form.get("equipment_id"))
        description = request.form.get("description", "").strip()
        if not db.execute("SELECT 1 FROM equipment WHERE id = ?", (eid,)).fetchone():
            flash("Please choose a valid equipment item.", "danger")
        elif len(description) < 10 or len(description) > 1000:
            flash("Please describe the issue (10-1000 characters).", "danger")
        else:
            db.execute(
                "INSERT INTO issues (user_id, equipment_id, description) VALUES (?, ?, ?)",
                (session["user_id"], eid, description))
            db.commit()
            flash("Maintenance issue reported. Thank you!", "success")
        return redirect(url_for("maintenance"))
    items = db.execute("SELECT id, name FROM equipment ORDER BY name").fetchall()
    issues = db.execute(
        ISSUE_SQL + " WHERE i.user_id = ? ORDER BY i.id DESC",
        (session["user_id"],)).fetchall()
    return render_template("maintenance.html", items=items, issues=issues)


# ---------- Admin routes ----------
@app.route("/admin")
@admin_required
def admin():
    db = get_db()
    pending = db.execute(BOOKING_SQL + " WHERE b.status = 'Pending' ORDER BY b.id").fetchall()
    active = db.execute(BOOKING_SQL + " WHERE b.status = 'Approved' ORDER BY b.id").fetchall()
    issues = db.execute(
        ISSUE_SQL + " ORDER BY CASE i.status WHEN 'Resolved' THEN 1 ELSE 0 END, i.id DESC").fetchall()
    items = db.execute("SELECT * FROM equipment ORDER BY category, name").fetchall()
    return render_template("admin.html", pending=pending, active=active,
                           issues=issues, items=items,
                           statuses=ISSUE_STATUSES)


@app.route("/admin/bookings/<int:bid>/<action>", methods=["POST"])
@admin_required
def admin_booking_action(bid, action):
    if action not in ("approve", "reject", "return"):
        abort(404)
    db = get_db()
    b = db.execute("SELECT * FROM bookings WHERE id = ?", (bid,)).fetchone()
    if b is None:
        abort(404)

    if action in ("approve", "reject") and b["status"] != "Pending":
        flash("Only pending requests can be approved or rejected.", "warning")
    elif action == "return" and b["status"] != "Approved":
        flash("Only approved bookings can be marked as returned.", "warning")
    elif action == "approve":
        # Atomic stock check + decrement prevents overbooking.
        cur = db.execute(
            "UPDATE equipment SET available = available - ? WHERE id = ? AND available >= ?",
            (b["quantity"], b["equipment_id"], b["quantity"]))
        if cur.rowcount == 0:
            flash("Not enough stock available to approve this request.", "danger")
        else:
            db.execute("UPDATE bookings SET status = 'Approved' WHERE id = ?", (bid,))
            flash("Booking approved.", "success")
    elif action == "reject":
        db.execute("UPDATE bookings SET status = 'Rejected' WHERE id = ?", (bid,))
        flash("Booking rejected.", "info")
    else:  # return
        db.execute(
            "UPDATE equipment SET available = MIN(quantity, available + ?) WHERE id = ?",
            (b["quantity"], b["equipment_id"]))
        db.execute("UPDATE bookings SET status = 'Returned' WHERE id = ?", (bid,))
        flash("Equipment marked as returned and stock restored.", "success")
    db.commit()
    return redirect(url_for("admin"))


@app.route("/admin/issues/<int:iid>/status", methods=["POST"])
@admin_required
def admin_issue_status(iid):
    status = request.form.get("status", "")
    db = get_db()
    if status not in ISSUE_STATUSES:
        flash("Invalid status.", "danger")
    elif not db.execute("SELECT 1 FROM issues WHERE id = ?", (iid,)).fetchone():
        abort(404)
    else:
        db.execute("UPDATE issues SET status = ? WHERE id = ?", (status, iid))
        db.commit()
        flash(f"Issue #{iid} marked {status}.", "success")
    return redirect(url_for("admin"))


@app.route("/admin/equipment/add", methods=["POST"])
@admin_required
def admin_add_equipment():
    name = request.form.get("name", "").strip()
    category = request.form.get("category", "").strip()
    description = request.form.get("description", "").strip()
    qty = to_int(request.form.get("quantity"), -1)
    if len(name) < 2 or len(category) < 2:
        flash("Name and category are required.", "danger")
    elif not 0 <= qty <= 1000:
        flash("Quantity must be between 0 and 1000.", "danger")
    else:
        db = get_db()
        db.execute(
            "INSERT INTO equipment (name, category, quantity, available, description)"
            " VALUES (?, ?, ?, ?, ?)", (name, category, qty, qty, description))
        db.commit()
        flash(f"Added {name} to the catalog.", "success")
    return redirect(url_for("admin"))


@app.route("/admin/equipment/<int:eid>/stock", methods=["POST"])
@admin_required
def admin_adjust_stock(eid):
    db = get_db()
    item = db.execute("SELECT * FROM equipment WHERE id = ?", (eid,)).fetchone()
    if item is None:
        abort(404)
    new_total = to_int(request.form.get("quantity"), -1)
    in_use = item["quantity"] - item["available"]
    if not 0 <= new_total <= 1000:
        flash("Quantity must be between 0 and 1000.", "danger")
    elif new_total < in_use:
        flash(f"{in_use} unit(s) are currently booked; total cannot be lower.", "danger")
    else:
        db.execute("UPDATE equipment SET quantity = ?, available = ? WHERE id = ?",
                   (new_total, new_total - in_use, eid))
        db.commit()
        flash(f"Stock for {item['name']} updated to {new_total}.", "success")
    return redirect(url_for("admin"))


init_db()

if __name__ == "__main__":
    app.run(debug=os.environ.get("FLASK_DEBUG") == "1")