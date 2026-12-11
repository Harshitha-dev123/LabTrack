import os
import sqlite3
import tempfile
from datetime import date, timedelta

# Must be set BEFORE importing the app so tests never touch the real DB.
os.environ["DATABASE"] = os.path.join(tempfile.mkdtemp(), "test.db")

import pytest  # noqa: E402
import app as labtrack  # noqa: E402

TODAY = date.today()
START = TODAY.isoformat()
END = (TODAY + timedelta(days=2)).isoformat()


@pytest.fixture
def client():
    path = labtrack.app.config["DATABASE"]
    if os.path.exists(path):
        os.remove(path)
    labtrack.app.config["TESTING"] = True
    labtrack.init_db()
    with labtrack.app.test_client() as c:
        yield c


def query(sql, args=()):
    con = sqlite3.connect(labtrack.app.config["DATABASE"])
    con.row_factory = sqlite3.Row
    rows = con.execute(sql, args).fetchall()
    con.close()
    return rows


def register(c, email="stu@test.com", password="secret12", name="Stu Dent"):
    return c.post("/register", data={"name": name, "email": email,
                                     "password": password, "confirm": password},
                  follow_redirects=True)


def login(c, email="stu@test.com", password="secret12"):
    return c.post("/login", data={"email": email, "password": password},
                  follow_redirects=True)


def login_admin(c):
    return login(c, "admin@labtrack.local", "admin123")


def book(c, eid=1, qty=2):
    return c.post(f"/equipment/{eid}/book", data={
        "quantity": qty, "start_date": START, "end_date": END,
        "purpose": "Lab experiment"}, follow_redirects=True)


def test_homepage(client):
    r = client.get("/")
    assert r.status_code == 200
    assert b"LabTrack" in r.data
    assert b"Digital Oscilloscope" in r.data


def test_seed_catalog_is_rich(client):
    assert len(query("SELECT * FROM equipment")) >= 10


def test_register_and_login(client):
    r = register(client)
    assert b"Account created" in r.data
    r = login(client)
    assert b"Student Dashboard" in r.data
    assert b"My Bookings" in r.data


def test_password_is_hashed(client):
    register(client)
    row = query("SELECT password_hash FROM users WHERE email='stu@test.com'")[0]
    assert row["password_hash"] != "secret12"


def test_register_validation_and_duplicates(client):
    r = client.post("/register", data={"name": "A", "email": "bad",
                                       "password": "1", "confirm": "2"})
    assert r.status_code == 400
    register(client)
    r = register(client)
    assert b"already registered" in r.data


def test_login_failure(client):
    r = login(client, "nobody@test.com", "wrongpass")
    assert r.status_code == 401


def test_dashboard_requires_login(client):
    r = client.get("/dashboard")
    assert r.status_code == 302 and "/login" in r.headers["Location"]


def test_equipment_booking(client):
    register(client)
    login(client)
    r = book(client, eid=1, qty=2)
    assert b"Booking request submitted" in r.data
    rows = query("SELECT * FROM bookings")
    assert len(rows) == 1 and rows[0]["status"] == "Pending"


def test_booking_rejects_bad_input(client):
    register(client)
    login(client)
    r = book(client, eid=1, qty=999)
    assert b"available" in r.data
    assert len(query("SELECT * FROM bookings")) == 0


def test_maintenance_reporting(client):
    register(client)
    login(client)
    r = client.post("/maintenance", data={
        "equipment_id": 1, "description": "Probe input channel 2 is dead."},
        follow_redirects=True)
    assert b"Maintenance issue reported" in r.data
    assert b"Reported" in client.get("/maintenance").data


def test_admin_forbidden_for_students(client):
    register(client)
    login(client)
    assert client.get("/admin").status_code == 403


def test_admin_approval_flow(client):
    register(client)
    login(client)
    book(client, eid=1, qty=2)
    client.post("/logout")
    assert b"Administrator Dashboard" in login_admin(client).data
    bid = query("SELECT id FROM bookings")[0]["id"]
    r = client.post(f"/admin/bookings/{bid}/approve", follow_redirects=True)
    assert b"Booking approved" in r.data
    item = query("SELECT * FROM equipment WHERE id=1")[0]
    assert item["available"] == item["quantity"] - 2
    client.post(f"/admin/bookings/{bid}/return")
    assert query("SELECT * FROM equipment WHERE id=1")[0]["available"] == item["quantity"]


def test_admin_reject_keeps_stock(client):
    register(client)
    login(client)
    book(client, eid=1, qty=2)
    client.post("/logout")
    login_admin(client)
    bid = query("SELECT id FROM bookings")[0]["id"]
    client.post(f"/admin/bookings/{bid}/reject")
    assert query("SELECT status FROM bookings")[0]["status"] == "Rejected"
    item = query("SELECT * FROM equipment WHERE id=1")[0]
    assert item["available"] == item["quantity"]


def test_overbooking_is_prevented(client):
    register(client)
    login(client)
    qty = query("SELECT quantity FROM equipment WHERE id=1")[0]["quantity"]
    take = qty - 1  # two requests that individually fit, but not together
    book(client, eid=1, qty=take)
    book(client, eid=1, qty=take)
    client.post("/logout")
    login_admin(client)
    ids = [r["id"] for r in query("SELECT id FROM bookings ORDER BY id")]
    client.post(f"/admin/bookings/{ids[0]}/approve")
    r = client.post(f"/admin/bookings/{ids[1]}/approve", follow_redirects=True)
    assert b"Not enough stock" in r.data
    assert query("SELECT status FROM bookings WHERE id=?", (ids[1],))[0]["status"] == "Pending"
    assert query("SELECT available FROM equipment WHERE id=1")[0]["available"] == 1


def test_admin_updates_issue_and_adds_equipment(client):
    register(client)
    login(client)
    client.post("/maintenance", data={"equipment_id": 1,
                                      "description": "Screen flickers constantly."})
    client.post("/logout")
    login_admin(client)
    iid = query("SELECT id FROM issues")[0]["id"]
    client.post(f"/admin/issues/{iid}/status", data={"status": "In Progress"})
    assert query("SELECT status FROM issues")[0]["status"] == "In Progress"
    client.post(f"/admin/issues/{iid}/status", data={"status": "Resolved"})
    assert query("SELECT status FROM issues")[0]["status"] == "Resolved"

    r = client.post("/admin/equipment/add", data={
        "name": "Thermal Camera", "category": "Imaging", "quantity": 3,
        "description": "Handheld IR camera"}, follow_redirects=True)
    assert b"Added Thermal Camera" in r.data
    eid = query("SELECT id FROM equipment WHERE name='Thermal Camera'")[0]["id"]
    client.post(f"/admin/equipment/{eid}/stock", data={"quantity": 7})
    row = query("SELECT * FROM equipment WHERE id=?", (eid,))[0]
    assert row["quantity"] == 7 and row["available"] == 7


def test_health_and_metrics(client):
    assert client.get("/health").get_json() == {"status": "ok"}
    client.get("/")
    body = client.get("/metrics").data
    assert b"labtrack_http_requests_total" in body