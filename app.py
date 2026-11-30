from flask import Flask, render_template, request, redirect, url_for, flash, session
import sqlite3
import requests
from datetime import date, datetime
import os

app = Flask(__name__)
# Secret key needed for flash messages and admin login sessions
app.secret_key = os.environ.get("SECRET_KEY", "blood_bank_mini_project_2026")

# Admin credentials for protecting delete/fulfill actions
ADMIN_USERNAME = "admin"
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "admin123")

# Minimum gap between two blood donations (standard 90 days)
DONATION_COOLDOWN_DAYS = 90

# SMS API configuration (set SMS_ENABLED = True with a real key to send live SMS)
SMS_ENABLED = False
SMS_API_URL = "https://www.fast2sms.com/dev/bulkV2"
SMS_API_KEY = os.environ.get("SMS_API_KEY", "YOUR_API_KEY_HERE")

BLOOD_GROUPS = ["A+", "A-", "B+", "B-", "O+", "O-", "AB+", "AB-"]

# Limits enforced on the server (HTML limits alone can be bypassed)
MAX_DONATION_UNITS = 5
MAX_REQUEST_UNITS = 10

# A blood group with fewer units than this is shown in red on the home page
LOW_STOCK_LIMIT = 3


def get_db_connection():
    conn = sqlite3.connect("blood_bank.db")
    # sqlite3.Row lets us access columns by name like donor['name'] instead of donor[1]
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = get_db_connection()
    cursor = conn.cursor()

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS donors (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            age INTEGER NOT NULL,
            blood_group TEXT NOT NULL,
            phone TEXT NOT NULL,
            city TEXT NOT NULL,
            last_donated TEXT DEFAULT 'Never',
            total_units INTEGER DEFAULT 0,
            units_available INTEGER DEFAULT 0
        )
    """)

    # Safely add any missing columns to an existing database
    cursor.execute("PRAGMA table_info(donors)")
    existing_columns = [col["name"] for col in cursor.fetchall()]
    if "last_donated" not in existing_columns:
        cursor.execute("ALTER TABLE donors ADD COLUMN last_donated TEXT DEFAULT 'Never'")
    if "total_units" not in existing_columns:
        cursor.execute("ALTER TABLE donors ADD COLUMN total_units INTEGER DEFAULT 0")
    if "units_available" not in existing_columns:
        cursor.execute("ALTER TABLE donors ADD COLUMN units_available INTEGER DEFAULT 0")

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS donations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            donor_id INTEGER NOT NULL,
            units INTEGER NOT NULL,
            donated_on TEXT NOT NULL,
            action_type TEXT DEFAULT 'Donated'
        )
    """)

    cursor.execute("PRAGMA table_info(donations)")
    donation_cols = [col["name"] for col in cursor.fetchall()]
    if "action_type" not in donation_cols:
        cursor.execute("ALTER TABLE donations ADD COLUMN action_type TEXT DEFAULT 'Donated'")

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            patient_name TEXT NOT NULL,
            blood_group TEXT NOT NULL,
            units INTEGER NOT NULL,
            hospital TEXT NOT NULL,
            contact TEXT NOT NULL,
            urgency TEXT NOT NULL,
            status TEXT DEFAULT 'Pending',
            created_on TEXT DEFAULT ''
        )
    """)

    cursor.execute("PRAGMA table_info(requests)")
    req_cols = [col["name"] for col in cursor.fetchall()]
    if "status" not in req_cols:
        cursor.execute("ALTER TABLE requests ADD COLUMN status TEXT DEFAULT 'Pending'")
    if "created_on" not in req_cols:
        cursor.execute("ALTER TABLE requests ADD COLUMN created_on TEXT DEFAULT ''")

    conn.commit()
    conn.close()


init_db()


def check_donor_eligibility(last_donated_str):
    """Checks if 90 days have passed since the donor's last donation."""
    if not last_donated_str or last_donated_str == "Never":
        return True, 0

    try:
        last_date = datetime.strptime(last_donated_str, "%Y-%m-%d").date()
        days_passed = (date.today() - last_date).days
        if days_passed >= DONATION_COOLDOWN_DAYS:
            return True, 0
        else:
            return False, DONATION_COOLDOWN_DAYS - days_passed
    except ValueError:
        return True, 0


def is_valid_phone(phone):
    """Checks that phone number contains 10 digits."""
    cleaned = phone.replace("+", "").replace("-", "").replace(" ", "")
    return cleaned.isdigit() and len(cleaned) == 10


def is_valid_date(date_str):
    """Checks that the date is real (YYYY-MM-DD) and not in the future."""
    try:
        parsed = datetime.strptime(date_str, "%Y-%m-%d").date()
    except ValueError:
        return False
    return parsed <= date.today()


@app.template_filter("mask_phone")
def mask_phone(phone):
    """Hides the middle digits of a phone number, e.g. 9876543210 -> 98******10.
    Used in templates so normal visitors can't see full numbers."""
    phone = str(phone or "")
    if len(phone) <= 4:
        return phone
    return phone[:2] + "*" * (len(phone) - 4) + phone[-2:]


def add_donation_record(donor_id, units, donated_on):
    conn = get_db_connection()
    cursor = conn.cursor()

    cursor.execute(
        """
        INSERT INTO donations (donor_id, units, donated_on, action_type)
        VALUES (?, ?, ?, 'Donated')
        """,
        (donor_id, units, donated_on),
    )
    cursor.execute(
        """
        UPDATE donors
        SET last_donated = ?,
            total_units = COALESCE(total_units, 0) + ?,
            units_available = COALESCE(units_available, 0) + ?
        WHERE id = ?
        """,
        (donated_on, units, units, donor_id),
    )

    conn.commit()
    conn.close()


def remove_donor_units(donor_id, units, action_date):
    """Deducts units from a donor's stock. Returns how many units were actually removed
    (can be less than requested if the donor doesn't have that many)."""
    conn = get_db_connection()
    cursor = conn.cursor()

    cursor.execute("SELECT COALESCE(units_available, 0) AS stock FROM donors WHERE id = ?", (donor_id,))
    current_stock = cursor.fetchone()["stock"]

    # Never remove more than what is actually available
    units_removed = min(units, current_stock)

    cursor.execute(
        "UPDATE donors SET units_available = units_available - ? WHERE id = ?",
        (units_removed, donor_id),
    )
    # Log the real amount removed so the audit log always matches the stock
    cursor.execute(
        """
        INSERT INTO donations (donor_id, units, donated_on, action_type)
        VALUES (?, ?, ?, 'Removed / Used')
        """,
        (donor_id, units_removed, action_date),
    )

    conn.commit()
    conn.close()
    return units_removed


def send_sms_alert(blood_group, units, hospital, contact, urgency):
    """Finds matching donors by blood group and sends them an emergency SMS alert."""
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT name, phone FROM donors WHERE blood_group = ?", (blood_group,))
    matching_donors = cursor.fetchall()
    conn.close()

    if not matching_donors:
        print(f"[SMS INFO] No registered donors found for blood group {blood_group}.")
        return 0

    donor_phones = ",".join([d["phone"] for d in matching_donors])
    message = (
        f"URGENT BLOOD NEEDED: {units} unit(s) of {blood_group} at {hospital} "
        f"({urgency}). Patient Contact: {contact}"
    )

    if not SMS_ENABLED:
        print(f"[DEMO SMS SENT TO {len(matching_donors)} {blood_group} DONOR(S): {donor_phones}]")
        print("Message:", message)
        return len(matching_donors)

    try:
        payload = {
            "message": message,
            "route": "q",
            "numbers": donor_phones,
        }
        headers = {
            "authorization": SMS_API_KEY,
            "Content-Type": "application/json",
        }
        response = requests.post(SMS_API_URL, json=payload, headers=headers, timeout=5)
        print("SMS API Response:", response.status_code, response.text)
    except Exception as e:
        print("Failed to send SMS:", e)

    return len(matching_donors)


@app.route("/")
def home():
    conn = get_db_connection()
    cursor = conn.cursor()

    cursor.execute("SELECT COUNT(*) as count FROM donors")
    total_donors = cursor.fetchone()["count"]

    cursor.execute("SELECT COALESCE(SUM(units_available), 0) as total FROM donors")
    total_units = cursor.fetchone()["total"]

    cursor.execute("SELECT COUNT(*) as count FROM requests WHERE status = 'Pending'")
    pending_requests = cursor.fetchone()["count"]

    # Build live blood stock count per blood group
    stock_by_group = {}
    for grp in BLOOD_GROUPS:
        cursor.execute(
            "SELECT COALESCE(SUM(units_available), 0) as units FROM donors WHERE blood_group = ?",
            (grp,),
        )
        stock_by_group[grp] = cursor.fetchone()["units"]

    conn.close()
    return render_template(
        "index.html",
        total_donors=total_donors,
        total_units=total_units,
        pending_requests=pending_requests,
        stock_by_group=stock_by_group,
        low_stock_limit=LOW_STOCK_LIMIT,
    )


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "").strip()

        if username == ADMIN_USERNAME and password == ADMIN_PASSWORD:
            session["is_admin"] = True
            flash("Logged in as Admin.", "success")
            return redirect(url_for("view_data"))
        else:
            flash("Invalid admin username or password.", "error")

    return render_template("login.html")


@app.route("/logout")
def logout():
    session.pop("is_admin", None)
    flash("Logged out from Admin mode.", "success")
    return redirect(url_for("home"))


@app.route("/register", methods=["GET", "POST"])
def register():
    existing_donor = None

    if request.method == "POST":
        name = request.form.get("name", "").strip()
        age_str = request.form.get("age", "").strip()
        blood_group = request.form.get("blood_group", "").strip()
        phone = request.form.get("phone", "").strip()
        city = request.form.get("city", "").strip()

        # Input validation (done again here because HTML checks can be bypassed).
        # We send request.form back to the page so the user doesn't have to retype everything.
        if not name or not city:
            flash("Name and city cannot be empty.", "error")
            return render_template("register.html", existing_donor=None, blood_groups=BLOOD_GROUPS, form=request.form)

        if blood_group not in BLOOD_GROUPS:
            flash("Please choose a valid blood group.", "error")
            return render_template("register.html", existing_donor=None, blood_groups=BLOOD_GROUPS, form=request.form)

        if not age_str.isdigit() or not (18 <= int(age_str) <= 65):
            flash("Age must be a valid number between 18 and 65.", "error")
            return render_template("register.html", existing_donor=None, blood_groups=BLOOD_GROUPS, form=request.form)

        if not is_valid_phone(phone):
            flash("Please enter a valid 10-digit phone number.", "error")
            return render_template("register.html", existing_donor=None, blood_groups=BLOOD_GROUPS, form=request.form)

        conn = get_db_connection()
        cursor = conn.cursor()

        # Check duplicate by phone number (unique per person)
        cursor.execute("SELECT * FROM donors WHERE phone = ?", (phone,))
        existing_donor = cursor.fetchone()

        if existing_donor:
            conn.close()
            flash("A donor with this phone number is already registered.", "error")
            return render_template("register.html", existing_donor=existing_donor, blood_groups=BLOOD_GROUPS, form=request.form)

        cursor.execute(
            """
            INSERT INTO donors (name, age, blood_group, phone, city, last_donated, total_units, units_available)
            VALUES (?, ?, ?, ?, ?, 'Never', 0, 0)
            """,
            (name, int(age_str), blood_group, phone, city),
        )
        conn.commit()
        conn.close()

        flash(f"Donor {name} ({blood_group}) registered successfully!", "success")
        return redirect(url_for("view_data"))

    return render_template("register.html", existing_donor=existing_donor, blood_groups=BLOOD_GROUPS, form={})


@app.route("/donate", methods=["GET", "POST"])
def donate_page():
    today_str = date.today().isoformat()

    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM donors ORDER BY name")
    raw_donors = cursor.fetchall()

    # Attach eligibility info so the dropdown can show "Wait 12d" next to recent donors
    all_donors = []
    for d in raw_donors:
        eligible, days_left = check_donor_eligibility(d["last_donated"])
        donor_dict = dict(d)
        donor_dict["is_eligible"] = eligible
        donor_dict["days_left"] = days_left
        all_donors.append(donor_dict)

    if request.method == "POST":
        mode = request.form.get("mode", "add")
        selected_donor_id = request.form.get("donor_id", "").strip()
        lookup_name = request.form.get("lookup_name", "").strip()
        lookup_phone = request.form.get("lookup_phone", "").strip()
        selected_group = request.form.get("blood_group", "").strip()
        units_str = request.form.get("units", "1").strip()
        donated_on = request.form.get("donated_on") or today_str

        if not units_str.isdigit() or not (1 <= int(units_str) <= MAX_DONATION_UNITS):
            conn.close()
            flash(f"Units must be a number between 1 and {MAX_DONATION_UNITS}.", "error")
            return redirect(url_for("donate_page"))

        if not is_valid_date(donated_on):
            conn.close()
            flash("Please enter a valid date (it cannot be in the future).", "error")
            return redirect(url_for("donate_page"))

        units = int(units_str)
        donor = None

        if selected_donor_id and selected_donor_id.isdigit():
            cursor.execute("SELECT * FROM donors WHERE id = ?", (int(selected_donor_id),))
            donor = cursor.fetchone()
        elif lookup_phone:
            cursor.execute("SELECT * FROM donors WHERE phone = ?", (lookup_phone,))
            donor = cursor.fetchone()
        elif lookup_name:
            cursor.execute("SELECT * FROM donors WHERE LOWER(name) = LOWER(?)", (lookup_name,))
            donor = cursor.fetchone()

        conn.close()

        if not donor:
            flash("No matching registered donor found. Please select from the dropdown or check phone/name.", "error")
            return render_template(
                "donate_page.html",
                donors=all_donors,
                today_str=today_str,
                selected_group=selected_group,
                blood_groups=BLOOD_GROUPS,
            )

        # Ensure selected blood group matches the donor's actual blood group
        if selected_group and donor["blood_group"] != selected_group:
            flash(
                f"Blood group mismatch! {donor['name']} is registered as {donor['blood_group']}, not {selected_group}.",
                "error",
            )
            return render_template(
                "donate_page.html",
                donors=all_donors,
                today_str=today_str,
                selected_group=donor["blood_group"],
                blood_groups=BLOOD_GROUPS,
            )

        if mode == "remove":
            if not session.get("is_admin"):
                flash("Admin login is required to remove/deduct blood units.", "error")
                return redirect(url_for("login"))

            units_removed = remove_donor_units(donor["id"], units, donated_on)
            if units_removed < units:
                flash(
                    f"{donor['name']} only had {units_removed} unit(s) available, so {units_removed} were deducted.",
                    "error",
                )
            else:
                flash(f"Deducted {units_removed} unit(s) from {donor['name']}'s available stock.", "success")
        else:
            # Check 90-day cooldown before adding a new donation
            eligible, days_left = check_donor_eligibility(donor["last_donated"])
            if not eligible:
                flash(
                    f"{donor['name']} donated recently ({donor['last_donated']}). Must wait {days_left} more day(s) before donating again.",
                    "error",
                )
                return redirect(url_for("donate_page"))

            add_donation_record(donor["id"], units, donated_on)
            flash(f"Recorded {units} unit(s) donated by {donor['name']}!", "success")

        return redirect(url_for("view_data"))

    conn.close()
    return render_template(
        "donate_page.html",
        donors=all_donors,
        today_str=today_str,
        selected_group="",
        blood_groups=BLOOD_GROUPS,
    )


@app.route("/donate/<int:donor_id>", methods=["GET", "POST"])
def log_donation(donor_id):
    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM donors WHERE id = ?", (donor_id,))
    donor = cursor.fetchone()
    conn.close()

    if not donor:
        flash("Donor not found.", "error")
        return redirect(url_for("view_data"))

    eligible, days_left = check_donor_eligibility(donor["last_donated"])

    if request.method == "POST":
        if not eligible:
            flash(f"Cannot log donation: {donor['name']} must wait {days_left} more day(s).", "error")
            return redirect(url_for("view_data"))

        units_str = request.form.get("units", "1").strip()
        if not units_str.isdigit() or not (1 <= int(units_str) <= MAX_DONATION_UNITS):
            flash(f"Units must be a number between 1 and {MAX_DONATION_UNITS}.", "error")
            return redirect(url_for("log_donation", donor_id=donor_id))

        units = int(units_str)
        donated_on = request.form.get("donated_on") or date.today().isoformat()
        if not is_valid_date(donated_on):
            flash("Please enter a valid date (it cannot be in the future).", "error")
            return redirect(url_for("log_donation", donor_id=donor_id))

        add_donation_record(donor_id, units, donated_on)
        flash(f"Donation of {units} unit(s) saved for {donor['name']}!", "success")
        return redirect(url_for("view_data"))

    today_str = date.today().isoformat()
    return render_template(
        "donate.html",
        donor=donor,
        today_str=today_str,
        eligible=eligible,
        days_left=days_left,
    )


@app.route("/request_blood", methods=["GET", "POST"])
def request_blood():
    if request.method == "POST":
        patient_name = request.form.get("patient_name", "").strip()
        blood_group = request.form.get("blood_group", "").strip()
        units_str = request.form.get("units", "1").strip()
        hospital = request.form.get("hospital", "").strip()
        contact = request.form.get("contact", "").strip()
        urgency = request.form.get("urgency", "").strip()

        # Validation (form is sent back so the user keeps what they typed)
        if not patient_name or not hospital:
            flash("Patient name and hospital cannot be empty.", "error")
            return render_template("request.html", blood_groups=BLOOD_GROUPS, form=request.form)

        if blood_group not in BLOOD_GROUPS:
            flash("Please choose a valid blood group.", "error")
            return render_template("request.html", blood_groups=BLOOD_GROUPS, form=request.form)

        if not units_str.isdigit() or not (1 <= int(units_str) <= MAX_REQUEST_UNITS):
            flash(f"Units required must be a number between 1 and {MAX_REQUEST_UNITS}.", "error")
            return render_template("request.html", blood_groups=BLOOD_GROUPS, form=request.form)

        if not is_valid_phone(contact):
            flash("Please enter a valid 10-digit contact number.", "error")
            return render_template("request.html", blood_groups=BLOOD_GROUPS, form=request.form)

        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute(
            """
            INSERT INTO requests (patient_name, blood_group, units, hospital, contact, urgency, status, created_on)
            VALUES (?, ?, ?, ?, ?, ?, 'Pending', ?)
            """,
            (patient_name, blood_group, int(units_str), hospital, contact, urgency, date.today().isoformat()),
        )
        conn.commit()
        conn.close()

        notified_count = send_sms_alert(blood_group, int(units_str), hospital, contact, urgency)
        flash(
            f"Emergency request submitted! Alert triggered for {notified_count} matching {blood_group} donor(s).",
            "success",
        )
        return redirect(url_for("view_data"))

    return render_template("request.html", blood_groups=BLOOD_GROUPS, form={})


@app.route("/data")
def view_data():
    selected_group = request.args.get("blood_group", "ALL")
    # Optional city search (only filters the donors table, since requests have no city)
    search_city = request.args.get("city", "").strip()

    conn = get_db_connection()
    cursor = conn.cursor()

    # Build the donor query step by step: start with all donors, then add filters if chosen
    donor_query = "SELECT * FROM donors WHERE 1=1"
    donor_params = []
    if selected_group and selected_group != "ALL":
        donor_query += " AND blood_group = ?"
        donor_params.append(selected_group)
    if search_city:
        donor_query += " AND LOWER(city) LIKE LOWER(?)"
        donor_params.append(f"%{search_city}%")
    donor_query += " ORDER BY name"
    cursor.execute(donor_query, donor_params)
    raw_donors = cursor.fetchall()

    if selected_group and selected_group != "ALL":
        cursor.execute(
            "SELECT * FROM requests WHERE blood_group = ? ORDER BY status DESC, id DESC",
            (selected_group,),
        )
        all_requests = cursor.fetchall()

        cursor.execute(
            """
            SELECT donations.id, donors.name, donors.blood_group, donations.units,
                   donations.donated_on, donations.action_type
            FROM donations
            JOIN donors ON donations.donor_id = donors.id
            WHERE donors.blood_group = ?
            ORDER BY donations.id DESC
            """,
            (selected_group,),
        )
        recent_donations = cursor.fetchall()
    else:
        cursor.execute("SELECT * FROM requests ORDER BY status DESC, id DESC")
        all_requests = cursor.fetchall()

        cursor.execute(
            """
            SELECT donations.id, donors.name, donors.blood_group, donations.units,
                   donations.donated_on, donations.action_type
            FROM donations
            JOIN donors ON donations.donor_id = donors.id
            ORDER BY donations.id DESC
            """
        )
        recent_donations = cursor.fetchall()

    # Attach live eligibility status to each donor row
    donors_with_status = []
    for d in raw_donors:
        eligible, days_left = check_donor_eligibility(d["last_donated"])
        donor_dict = dict(d)
        donor_dict["is_eligible"] = eligible
        donor_dict["days_left"] = days_left
        donors_with_status.append(donor_dict)

    conn.close()
    return render_template(
        "data.html",
        donors=donors_with_status,
        requests=all_requests,
        donations=recent_donations,
        selected_group=selected_group,
        search_city=search_city,
        blood_groups=BLOOD_GROUPS,
    )


@app.route("/fulfill_request/<int:req_id>", methods=["POST"])
def fulfill_request(req_id):
    if not session.get("is_admin"):
        flash("Please log in as Admin to mark requests fulfilled.", "error")
        return redirect(url_for("login"))

    conn = get_db_connection()
    cursor = conn.cursor()

    cursor.execute("SELECT * FROM requests WHERE id = ?", (req_id,))
    req = cursor.fetchone()

    if req and req["status"] == "Pending":
        # Check there is enough stock of this blood group BEFORE marking as fulfilled
        cursor.execute(
            "SELECT COALESCE(SUM(units_available), 0) AS total FROM donors WHERE blood_group = ?",
            (req["blood_group"],),
        )
        stock_available = cursor.fetchone()["total"]

        if stock_available < req["units"]:
            conn.close()
            flash(
                f"Not enough {req['blood_group']} stock: {req['units']} unit(s) needed, "
                f"only {stock_available} available. Request left as Pending.",
                "error",
            )
            return redirect(url_for("view_data"))

        # Keep the record for audit trail instead of deleting it
        cursor.execute("UPDATE requests SET status = 'Fulfilled' WHERE id = ?", (req_id,))

        # Automatically deduct requested units from matching available donor stock
        units_needed = req["units"]
        cursor.execute(
            """
            SELECT id, units_available FROM donors
            WHERE blood_group = ? AND units_available > 0
            ORDER BY units_available DESC
            """,
            (req["blood_group"],),
        )
        matching_stock = cursor.fetchall()

        for donor in matching_stock:
            if units_needed <= 0:
                break
            take = min(donor["units_available"], units_needed)
            cursor.execute(
                "UPDATE donors SET units_available = units_available - ? WHERE id = ?",
                (take, donor["id"]),
            )
            cursor.execute(
                """
                INSERT INTO donations (donor_id, units, donated_on, action_type)
                VALUES (?, ?, ?, ?)
                """,
                (donor["id"], take, date.today().isoformat(), f"Issued to {req['patient_name']}"),
            )
            units_needed -= take

        conn.commit()
        flash(f"Request for {req['patient_name']} marked as Fulfilled and stock updated.", "success")

    conn.close()
    return redirect(url_for("view_data"))


@app.route("/delete_donor/<int:donor_id>", methods=["POST"])
def delete_donor(donor_id):
    if not session.get("is_admin"):
        flash("Please log in as Admin to delete donor records.", "error")
        return redirect(url_for("login"))

    conn = get_db_connection()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM donations WHERE donor_id = ?", (donor_id,))
    cursor.execute("DELETE FROM donors WHERE id = ?", (donor_id,))
    conn.commit()
    conn.close()

    flash("Donor record deleted.", "success")
    return redirect(url_for("view_data"))


@app.route("/hospitals")
def hospitals():
    local_places = [
        {"name": "City Civil Hospital Blood Bank", "address": "MG Road, Main Square", "phone": "020-25551234", "hours": "24/7"},
        {"name": "Red Cross Society Blood Center", "address": "Station Road, Near Bus Stand", "phone": "020-24445678", "hours": "24/7"},
        {"name": "Lifeline Multispeciality Hospital", "address": "College Road, Sector 4", "phone": "020-26669876", "hours": "8:00 AM - 10:00 PM"},
        {"name": "Sanjeevani Blood Storage Unit", "address": "Civil Lines, Near District Court", "phone": "020-27774321", "hours": "24/7"},
    ]
    return render_template("hospitals.html", hospitals=local_places)


if __name__ == "__main__":
    app.run(debug=False)