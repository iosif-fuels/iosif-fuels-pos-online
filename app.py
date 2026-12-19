import hmac
import os
import re
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from io import BytesIO
from xml.sax.saxutils import escape as xml_escape

import psycopg2
import psycopg2.extras
from flask import (
    Flask, abort, flash, g, jsonify, redirect, render_template, request,
    send_file, session, url_for,
)
from markupsafe import escape as html_escape
from werkzeug.security import check_password_hash, generate_password_hash
from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT, TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import (
    Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle,
)

app = Flask(__name__)

# The secret key can now be set with a SECRET_KEY environment variable.
# The old value stays as a fallback so nothing breaks if it is not set.
app.secret_key = os.environ.get("SECRET_KEY", "iosif_pos_secret_123")
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax")

# Starting password. It is used only until a new one is saved on the
# Settings page; after that the saved (hashed) password is used instead.
POS_PASSWORD = "1122"

DATABASE_URL = os.environ.get("DATABASE_URL")

# Business time zone. Used so "today" and receipt times match local time
# instead of the server's UTC clock. Add `tzdata` to requirements.txt.
TZ_NAME = os.environ.get("TIMEZONE", "Asia/Nicosia")
try:
    from zoneinfo import ZoneInfo
    TZ = ZoneInfo(TZ_NAME)
except Exception:  # pragma: no cover - fallback if tz database is missing
    TZ = timezone(timedelta(hours=2))

# Default business settings. They can be changed on the Settings page;
# these values are used until something is saved there.
DEFAULT_SETTINGS = {
    "brand_name": "IOSIF FUELS",
    "company_name": "IOSIF P. IOSIF TRADING LTD",
    "address": "10, Marion Street",
    "phone": "26321425",
    "vat_number": "10162349G",
    "vat_rate": "19",
    "currency_symbol": "€",
    "currency_code": "EUR",
    "cashier_name": "IOSIF",
    "receipt_footer": "",
    "card_require_pin": "no",
    "fuel_types": "\n".join([
        "Unleaded 95",
        "Unleaded 98",
        "Eurodiesel",
        "Heating Diesel",
        "Kerosene",
        "Agriculture Diesel",
    ]),
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def now_local():
    return datetime.now(TZ)


def today_local():
    return now_local().date()


def D(value):
    """Safe Decimal conversion (accepts None, '', '12,5')."""
    if value is None or value == "":
        return Decimal(0)
    try:
        return Decimal(str(value).replace(",", "."))
    except InvalidOperation:
        return Decimal(0)


def money(value):
    """Decimal -> rounded float, for templates."""
    return float(round(D(value), 2))


def parse_date(text):
    try:
        return date.fromisoformat(text)
    except (TypeError, ValueError):
        return today_local()


def parse_month(text):
    if text and re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", text):
        return text
    return today_local().strftime("%Y-%m")


def esc(value):
    """Escape text for reportlab Paragraph (it parses XML-like markup)."""
    return xml_escape(str(value if value is not None else ""))


def parse_item(item):
    """'Cable x 3' -> ('Cable', 3). Falls back to (item, 1)."""
    item = item or ""
    if " x " in item:
        name, _, qty = item.rpartition(" x ")
        try:
            return name.strip(), int(qty)
        except ValueError:
            pass
    return item.strip(), 1


def get_db():
    conn = psycopg2.connect(DATABASE_URL, sslmode="require")
    try:
        with conn.cursor() as c:
            c.execute("SELECT set_config('TimeZone', %s, false)", (TZ_NAME,))
        conn.commit()
    except Exception:
        conn.rollback()
    return conn


@contextmanager
def db():
    """Yields a dict cursor. Commits on success, rolls back on error,
    and always closes the connection."""
    conn = get_db()
    try:
        cur = conn.cursor(cursor_factory=psycopg2.extras.DictCursor)
        try:
            yield cur
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            cur.close()
    finally:
        conn.close()


def init_db():
    """Adds the columns this version relies on, if they are missing."""
    try:
        with db() as cur:
            cur.execute(
                "ALTER TABLE transactions "
                "ADD COLUMN IF NOT EXISTS voided BOOLEAN DEFAULT FALSE"
            )
            cur.execute(
                "ALTER TABLE customers "
                "ADD COLUMN IF NOT EXISTS active BOOLEAN DEFAULT TRUE"
            )
            cur.execute(
                "ALTER TABLE accessories ADD COLUMN IF NOT EXISTS barcode TEXT"
            )
            cur.execute(
                "ALTER TABLE accessories "
                "ADD COLUMN IF NOT EXISTS min_qty INTEGER DEFAULT 0"
            )
            cur.execute(
                "ALTER TABLE accessories "
                "ADD COLUMN IF NOT EXISTS active BOOLEAN DEFAULT TRUE"
            )
            cur.execute("""
                CREATE TABLE IF NOT EXISTS stock_movements (
                    id SERIAL PRIMARY KEY,
                    accessory_id INTEGER,
                    accessory_name TEXT,
                    change_qty INTEGER NOT NULL,
                    reason TEXT NOT NULL,
                    note TEXT,
                    created_at TIMESTAMP DEFAULT NOW()
                )
            """)
            cur.execute(
                "ALTER TABLE customers ADD COLUMN IF NOT EXISTS card_uid TEXT"
            )
            cur.execute(
                "ALTER TABLE customers ADD COLUMN IF NOT EXISTS card_pin_hash TEXT"
            )
            cur.execute(
                "ALTER TABLE customers "
                "ADD COLUMN IF NOT EXISTS card_blocked BOOLEAN DEFAULT FALSE"
            )
            cur.execute(
                "ALTER TABLE customers "
                "ADD COLUMN IF NOT EXISTS card_registered_at TIMESTAMP"
            )
            cur.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS customers_card_uid_key
                ON customers (card_uid) WHERE card_uid IS NOT NULL
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS card_log (
                    id SERIAL PRIMARY KEY,
                    customer_id INTEGER,
                    customer_name TEXT,
                    event TEXT NOT NULL,
                    note TEXT,
                    created_at TIMESTAMP DEFAULT NOW()
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS wash_types (
                    id SERIAL PRIMARY KEY,
                    name TEXT NOT NULL,
                    price NUMERIC(8, 2) NOT NULL,
                    active BOOLEAN NOT NULL DEFAULT TRUE
                )
            """)
            cur.execute(
                "ALTER TABLE daily_closings "
                "ADD COLUMN IF NOT EXISTS carwash_sales NUMERIC DEFAULT 0"
            )
            cur.execute("""
                CREATE TABLE IF NOT EXISTS app_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT
                )
            """)
            cur.execute(
                "ALTER TABLE receipts "
                "ADD COLUMN IF NOT EXISTS vat_rate NUMERIC(5, 2)"
            )
    except Exception as exc:
        app.logger.warning("init_db skipped: %s", exc)


def get_settings():
    """Business settings for this request (read once, then cached)."""
    if "app_settings" in g:
        return g.app_settings

    values = dict(DEFAULT_SETTINGS)
    try:
        with db() as cur:
            cur.execute("SELECT key, value FROM app_settings")
            for row in cur.fetchall():
                if row["key"] in values and row["value"] is not None:
                    values[row["key"]] = row["value"]
    except Exception as exc:
        app.logger.warning("Settings not loaded, using defaults: %s", exc)

    g.app_settings = values
    return values


def parse_fuel_types(text):
    seen, result = set(), []
    for line in (text or "").splitlines():
        name = " ".join(line.split())[:40]
        if name and name.lower() not in seen:
            seen.add(name.lower())
            result.append(name)
    return result[:20]


def fuel_types_list():
    return (
        parse_fuel_types(get_settings()["fuel_types"])
        or parse_fuel_types(DEFAULT_SETTINGS["fuel_types"])
    )


def vat_percent():
    """Current VAT rate as a percentage, e.g. Decimal('19')."""
    rate = D(get_settings()["vat_rate"])
    return min(max(rate, Decimal(0)), Decimal(100))


def fmt_percent(rate):
    return f"{rate:.2f}".rstrip("0").rstrip(".") + "%"


def currency_code():
    return get_settings()["currency_code"]


def company_name():
    return get_settings()["company_name"]


def brand_name():
    return get_settings()["brand_name"]


@app.context_processor
def inject_business():
    """Makes `biz` (the business settings) available in every template."""
    values = dict(get_settings())
    values["fuel_list"] = fuel_types_list()
    return {"biz": values}


def to_int(value, default=0, minimum=0):
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    return max(number, minimum)


def log_stock(cur, accessory_id, name, change, reason, note=""):
    """Writes one line in the stock history."""
    if not change:
        return
    cur.execute("""
        INSERT INTO stock_movements
            (accessory_id, accessory_name, change_qty, reason, note, created_at)
        VALUES (%s, %s, %s, %s, %s, %s)
    """, (accessory_id, name, change, reason, (note or "")[:200], now_local()))


def product_conflict(cur, name, barcode, exclude_id=None):
    """Returns a message if the name or barcode belongs to another product."""
    sql = (
        "SELECT name, barcode FROM accessories "
        "WHERE COALESCE(active, TRUE) = TRUE AND (LOWER(name) = LOWER(%s)"
    )
    params = [name]
    if barcode:
        sql += " OR barcode = %s"
        params.append(barcode)
    sql += ")"
    if exclude_id:
        sql += " AND id <> %s"
        params.append(exclude_id)
    sql += " LIMIT 1"

    cur.execute(sql, params)
    row = cur.fetchone()
    if not row:
        return None
    if (row["name"] or "").lower() == name.lower():
        return f'A product named "{row["name"]}" already exists.'
    return "That barcode is already used by another product."


def read_product_form():
    form = request.form
    data = {
        "name": " ".join((form.get("name") or "").split())[:80],
        "barcode": (form.get("barcode") or "").strip()[:40],
        "buy_price": D(form.get("buy_price")),
        "sell_price": D(form.get("sell_price")),
        "min_qty": to_int(form.get("min_qty")),
    }
    errors = []
    if not data["name"]:
        errors.append("Product name is required.")
    if data["sell_price"] <= 0:
        errors.append("Enter the sell price.")
    if data["buy_price"] < 0:
        errors.append("Buy price cannot be negative.")
    return data, errors


def normalize_uid(text):
    """Card numbers from readers look different (04:A1:B2 or 04A1B2).
    Keep only letters and digits, in capitals."""
    return re.sub(r"[^0-9A-Za-z]", "", text or "").upper()[:40]


def valid_uid(uid):
    return 4 <= len(uid) <= 40


def log_card(cur, customer_id, name, event, note=""):
    cur.execute("""
        INSERT INTO card_log (customer_id, customer_name, event, note, created_at)
        VALUES (%s, %s, %s, %s, %s)
    """, (customer_id, name, event, (note or "")[:200], now_local()))


def check_card(cur, uid, customer_id, pin, is_payment):
    """Returns a message if this card may NOT be used for this customer,
    or None if everything is fine. Payments need no PIN."""
    key = "card:" + uid
    wait = login_wait(key)
    if wait:
        return wait_text(wait)

    cur.execute("""
        SELECT id, name, card_blocked, card_pin_hash
        FROM customers
        WHERE card_uid = %s AND COALESCE(active, TRUE) = TRUE
    """, (uid,))
    row = cur.fetchone()

    if not row or str(row["id"]) != str(customer_id):
        return "This card does not belong to the selected customer."

    if row["card_blocked"]:
        log_card(cur, row["id"], row["name"], "Blocked card used")
        return "This card is blocked."

    if not is_payment:
        if row["card_pin_hash"]:
            if not check_password_hash(row["card_pin_hash"], pin):
                login_failed(key)
                log_card(cur, row["id"], row["name"], "Wrong PIN")
                return "Wrong PIN."
        elif get_settings()["card_require_pin"] == "yes":
            return "This customer has no PIN yet. Set one on the Cards page first."

    LOGIN_ATTEMPTS.pop(key, None)
    return None


def normalize_plate(text):
    """Car plates are kept in capitals without spaces or dashes."""
    return re.sub(r"[^0-9A-Za-z]", "", text or "").upper()[:12]


def credit_problem(cur, customer_id, customer_name, credit_limit, amount):
    """Returns a message if this charge goes over the credit limit."""
    limit = D(credit_limit)
    if limit <= 0:
        return None

    cur.execute("""
        SELECT COALESCE(SUM(amount), 0) AS balance
        FROM transactions
        WHERE customer_id = %s AND COALESCE(voided, FALSE) = FALSE
    """, (customer_id,))
    balance = D(cur.fetchone()["balance"])

    if balance + amount > limit:
        return (
            f"Credit limit exceeded for {html_escape(customer_name)}. "
            f"Balance: {balance:.2f}, limit: {limit:.2f}, "
            f"this charge: {amount:.2f}. "
            f'<a href="{url_for("index")}">Back</a>'
        )
    return None


def redirect_back(default_endpoint):
    """Goes back to the page the form came from (only pages of this site)."""
    target = request.form.get("next") or ""
    if target.startswith("/") and not target.startswith("//"):
        return redirect(target)
    return redirect(url_for(default_endpoint))


def build_pdf(elements, filename, **doc_kwargs):
    buffer = BytesIO()
    SimpleDocTemplate(buffer, **doc_kwargs).build(elements)
    buffer.seek(0)
    return send_file(
        buffer,
        as_attachment=False,
        download_name=filename,
        mimetype="application/pdf",
    )


def accessory_sales_summary(cur, month):
    """Monthly accessory sales grouped by product, with cost and profit.
    Voided sales are ignored. Cost = current buy price x quantity sold."""
    cur.execute("SELECT name, buy_price FROM accessories ORDER BY id")
    buy_prices = {r["name"]: D(r["buy_price"]) for r in cur.fetchall()}

    cur.execute("""
        SELECT item, amount
        FROM transactions
        WHERE type = 'Accessories'
          AND TO_CHAR(date, 'YYYY-MM') = %s
          AND COALESCE(voided, FALSE) = FALSE
    """, (month,))

    grouped = {}
    for row in cur.fetchall():
        name, qty = parse_item(row["item"])
        entry = grouped.setdefault(
            name, {"qty": 0, "sales": Decimal(0), "cost": Decimal(0)}
        )
        entry["qty"] += qty
        entry["sales"] += D(row["amount"])
        entry["cost"] += buy_prices.get(name, Decimal(0)) * qty

    rows = []
    for name, e in grouped.items():
        rows.append({
            "item": name,
            "qty": e["qty"],
            "total_sales": money(e["sales"]),
            "total": money(e["sales"]),
            "cost": money(e["cost"]),
            "profit": money(e["sales"] - e["cost"]),
        })
    rows.sort(key=lambda r: r["total_sales"], reverse=True)

    total_sell = sum((D(r["total_sales"]) for r in rows), Decimal(0))
    total_buy = sum((D(r["cost"]) for r in rows), Decimal(0))
    totals = {
        "total_sell": money(total_sell),
        "total_buy": money(total_buy),
        "total_profit": money(total_sell - total_buy),
    }
    return rows, totals


def current_fuel_stock(cur, fuel):
    """Latest Tank Reading / Opening Stock is the baseline; only deliveries
    and sales recorded after it are added or subtracted."""
    cur.execute("""
        WITH base AS (
            SELECT liters, created_at
            FROM fuel_movements
            WHERE fuel_type = %s
              AND movement_type IN ('Tank Reading', 'Opening Stock')
            ORDER BY created_at DESC
            LIMIT 1
        )
        SELECT
            COALESCE((SELECT liters FROM base), 0)
            + COALESCE((
                SELECT SUM(CASE
                    WHEN movement_type = 'Delivery' THEN liters
                    WHEN movement_type = 'Sold' THEN -liters
                    ELSE 0 END)
                FROM fuel_movements
                WHERE fuel_type = %s
                  AND created_at >
                      COALESCE((SELECT created_at FROM base), '-infinity'::timestamp)
            ), 0) AS liters
    """, (fuel, fuel))
    return cur.fetchone()["liters"]


def create_customer(cur, name, phone, credit_limit, opening_balance=0):
    cur.execute("""
        INSERT INTO customers (name, phone, credit_limit)
        VALUES (%s, %s, %s)
        RETURNING id
    """, (name, phone, credit_limit))
    customer_id = cur.fetchone()[0]

    if D(opening_balance) > 0:
        cur.execute("""
            INSERT INTO transactions (customer_id, type, item, amount, car_reg, date)
            VALUES (%s, %s, %s, %s, %s, %s)
        """, (
            customer_id, "Opening Balance", "Previous Balance",
            D(opening_balance), "Opening Account", now_local(),
        ))
    return customer_id


# ---------------------------------------------------------------------------
# Login
# ---------------------------------------------------------------------------

@app.before_request
def require_login():
    if request.endpoint in ("login", "static") or request.endpoint is None:
        return
    if not session.get("logged_in"):
        return redirect(url_for("login"))


# Wrong-password limit: 5 wrong tries lock that device for 5 minutes.
LOGIN_ATTEMPTS = {}
MAX_LOGIN_FAILS = 5
LOGIN_LOCK_SECONDS = 300
LOGIN_FAIL_MEMORY = 900


def login_key():
    forwarded = request.headers.get("X-Forwarded-For", "")
    return forwarded.split(",")[0].strip() or request.remote_addr or "unknown"


def login_wait(key):
    """Seconds this device still has to wait, or 0."""
    entry = LOGIN_ATTEMPTS.get(key)
    if not entry:
        return 0
    fails, locked_until, last = entry
    now = time.time()
    if locked_until and now < locked_until:
        return int(locked_until - now) + 1
    if locked_until or now - last > LOGIN_FAIL_MEMORY:
        LOGIN_ATTEMPTS.pop(key, None)
    return 0


def login_failed(key):
    if len(LOGIN_ATTEMPTS) > 1000:
        LOGIN_ATTEMPTS.clear()
    fails = (LOGIN_ATTEMPTS.get(key) or (0, 0, 0))[0] + 1
    now = time.time()
    locked_until = now + LOGIN_LOCK_SECONDS if fails >= MAX_LOGIN_FAILS else 0
    LOGIN_ATTEMPTS[key] = (fails, locked_until, now)


def wait_text(seconds):
    minutes = -(-seconds // 60)
    return f"Too many wrong tries. Please wait {minutes} minute{'s' if minutes != 1 else ''}."


def verify_password(password):
    """True if the password is right. Until a new password is saved on the
    Settings page, the starting password from the code is used."""
    try:
        with db() as cur:
            cur.execute("SELECT value FROM app_settings WHERE key = 'password_hash'")
            row = cur.fetchone()
    except Exception as exc:
        app.logger.warning("Password check failed: %s", exc)
        return False

    if row and row["value"]:
        return check_password_hash(row["value"], password)
    return hmac.compare_digest(password.encode(), POS_PASSWORD.encode())


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        key = login_key()
        wait = login_wait(key)
        if wait:
            return render_template("login.html", error=wait_text(wait))

        password = request.form.get("password", "")
        if verify_password(password):
            LOGIN_ATTEMPTS.pop(key, None)
            session["logged_in"] = True
            return redirect(url_for("index"))

        login_failed(key)
        return render_template("login.html", error="Wrong password")
    return render_template("login.html")


@app.route("/change_password", methods=["POST"])
def change_password():
    current = request.form.get("current_password") or ""
    new = request.form.get("new_password") or ""
    confirm = request.form.get("confirm_password") or ""

    key = login_key()
    wait = login_wait(key)
    if wait:
        flash(wait_text(wait), "error")
        return redirect(url_for("settings_page"))

    if not verify_password(current):
        login_failed(key)
        flash("The current password is wrong. Nothing was changed.", "error")
        return redirect(url_for("settings_page"))

    if len(new) < 6:
        flash("The new password must have at least 6 characters.", "error")
    elif len(new) > 100:
        flash("The new password is too long (max 100 characters).", "error")
    elif new != confirm:
        flash("The two new passwords are not the same.", "error")
    elif new == current:
        flash("The new password must be different from the current one.", "error")
    else:
        with db() as cur:
            cur.execute("""
                INSERT INTO app_settings (key, value) VALUES ('password_hash', %s)
                ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
            """, (generate_password_hash(new),))
        LOGIN_ATTEMPTS.pop(key, None)
        flash("Password changed. Use the new password the next time you log in.")

    return redirect(url_for("settings_page"))


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


# ---------------------------------------------------------------------------
# Main screen
# ---------------------------------------------------------------------------

@app.route("/")
def index():
    with db() as cur:
        cur.execute("SELECT current_batch FROM settings WHERE id = 1")
        batch = cur.fetchone()[0]

        cur.execute("""
            SELECT * FROM customers
            WHERE COALESCE(active, TRUE) = TRUE
            ORDER BY name
        """)
        customers = cur.fetchall()

        cur.execute("SELECT * FROM accessories WHERE COALESCE(active, TRUE) = TRUE ORDER BY name")
        accessories = cur.fetchall()

        cur.execute("""
            SELECT t.*, c.name AS customer_name
            FROM transactions t
            LEFT JOIN customers c ON c.id = t.customer_id
            WHERE COALESCE(t.voided, FALSE) = FALSE
            ORDER BY t.id DESC
            LIMIT 10
        """)
        transactions = cur.fetchall()

        cur.execute("""
            SELECT c.id, c.name, c.phone, c.credit_limit,
                   COALESCE(SUM(t.amount), 0) AS balance
            FROM customers c
            LEFT JOIN transactions t
                   ON c.id = t.customer_id
                  AND COALESCE(t.voided, FALSE) = FALSE
            WHERE COALESCE(c.active, TRUE) = TRUE
            GROUP BY c.id, c.name, c.phone, c.credit_limit
            ORDER BY c.name
        """)
        balances = cur.fetchall()

        cur.execute("""
            SELECT id, name, price FROM wash_types
            WHERE COALESCE(active, TRUE) = TRUE
            ORDER BY price, name
        """)
        wash_types = cur.fetchall()

    return render_template(
        "index.html",
        customers=customers,
        accessories=accessories,
        transactions=transactions,
        balances=balances,
        wash_types=wash_types,
        batch=batch,
    )


# ---------------------------------------------------------------------------
# Customers
# ---------------------------------------------------------------------------

@app.route("/_customer", methods=["POST"])
def _customer():
    with db() as cur:
        create_customer(
            cur,
            request.form.get("name"),
            request.form.get("phone"),
            request.form.get("credit_limit") or 0,
        )
    return redirect(url_for("index"))


@app.route("/add_customer", methods=["POST"])
def add_customer():
    with db() as cur:
        create_customer(
            cur,
            request.form.get("name"),
            request.form.get("phone"),
            request.form.get("credit_limit") or 0,
            request.form.get("opening_balance") or 0,
        )
    return redirect(url_for("manager"))


@app.route("/customers")
def customers():
    with db() as cur:
        cur.execute("""
            SELECT c.id, c.name, c.phone, c.credit_limit,
                   COALESCE(SUM(t.amount), 0) AS balance
            FROM customers c
            LEFT JOIN transactions t
                   ON c.id = t.customer_id
                  AND COALESCE(t.voided, FALSE) = FALSE
            WHERE COALESCE(c.active, TRUE) = TRUE
            GROUP BY c.id, c.name, c.phone, c.credit_limit
            ORDER BY c.name
        """)
        rows = cur.fetchall()
    return render_template("customers.html", customers=rows)


@app.route("/edit_customer/<int:customer_id>", methods=["GET", "POST"])
def edit_customer(customer_id):
    with db() as cur:
        if request.method == "POST":
            cur.execute("""
                UPDATE customers
                SET name = %s, phone = %s, credit_limit = %s
                WHERE id = %s
            """, (
                request.form.get("name"),
                request.form.get("phone"),
                request.form.get("credit_limit") or 0,
                customer_id,
            ))
            return redirect(url_for("customers"))

        cur.execute("SELECT * FROM customers WHERE id = %s", (customer_id,))
        customer = cur.fetchone()

    if not customer:
        abort(404)
    return render_template("edit_customer.html", customer=customer)


@app.route("/delete_customer/<int:customer_id>", methods=["POST"])
def delete_customer(customer_id):
    # Soft delete: the customer disappears from lists, but every
    # transaction stays in the database for reports and the accounts.
    with db() as cur:
        cur.execute("""
            UPDATE customers
            SET active = FALSE, card_uid = NULL, card_pin_hash = NULL,
                card_blocked = FALSE
            WHERE id = %s
        """, (customer_id,))
    flash("Customer removed (history kept)")
    return redirect(url_for("customers"))


@app.route("/customer_statement/<int:customer_id>")
def customer_statement(customer_id):
    with db() as cur:
        cur.execute("SELECT * FROM customers WHERE id = %s", (customer_id,))
        customer = cur.fetchone()

        cur.execute("""
            SELECT * FROM transactions
            WHERE customer_id = %s AND COALESCE(voided, FALSE) = FALSE
            ORDER BY date DESC
        """, (customer_id,))
        transactions = cur.fetchall()

        cur.execute("""
            SELECT COALESCE(SUM(amount), 0) AS balance
            FROM transactions
            WHERE customer_id = %s AND COALESCE(voided, FALSE) = FALSE
        """, (customer_id,))
        balance = cur.fetchone()["balance"]

    if not customer:
        abort(404)
    return render_template(
        "customer_statement.html",
        customer=customer,
        transactions=transactions,
        balance=balance,
    )


# ---------------------------------------------------------------------------
# Charges, payments, voids
# ---------------------------------------------------------------------------

@app.route("/charge", methods=["POST"])
def charge():
    customer_id = request.form.get("customer_id") or None
    trans_type = request.form.get("type")
    item = request.form.get("item")
    car_reg = request.form.get("car_reg")
    amount = D(request.form.get("amount"))

    if amount <= 0:
        return "Please enter a valid amount greater than zero.", 400

    is_payment = trans_type == "Payment"
    card_uid = normalize_uid(request.form.get("card_uid"))
    card_pin = request.form.get("card_pin") or ""

    with db() as cur:
        customer_name = "Cash Sale"

        if customer_id:
            cur.execute(
                "SELECT name, credit_limit FROM customers WHERE id = %s",
                (customer_id,),
            )
            customer = cur.fetchone()
            if not customer:
                return "Customer not found.", 404
            customer_name = customer["name"] or ""

            # Paid with a customer card: the card (and PIN) must be right.
            if card_uid:
                problem = check_card(cur, card_uid, customer_id, card_pin, is_payment)
                if problem:
                    return html_escape(problem), 403

            # Credit limit (0 = no limit). Payments are always allowed.
            if not is_payment:
                too_much = credit_problem(
                    cur, customer_id, customer_name, customer["credit_limit"], amount
                )
                if too_much:
                    return too_much, 400

        signed = -amount if is_payment else amount

        cur.execute("""
            INSERT INTO transactions (customer_id, type, item, amount, car_reg, date)
            VALUES (%s, %s, %s, %s, %s, %s)
            RETURNING id
        """, (customer_id, trans_type, item, signed, car_reg, now_local()))
        transaction_id = cur.fetchone()[0]

        cur.execute("""
            INSERT INTO receipts
                (transaction_id, receipt_type, customer_name, item, amount,
                 created_at, vat_rate)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            RETURNING id
        """, (
            transaction_id, trans_type, customer_name, item, amount,
            now_local(), vat_percent(),
        ))
        receipt_id = cur.fetchone()[0]

        if card_uid and customer_id:
            log_card(
                cur, customer_id, customer_name, "Card charge",
                f"{trans_type} {amount}",
            )

    return redirect(url_for("receipt_pdf", receipt_id=receipt_id))


@app.route("/void_transaction/<int:transaction_id>", methods=["POST"])
def void_transaction(transaction_id):
    with db() as cur:
        cur.execute("""
            SELECT type, item FROM transactions
            WHERE id = %s AND COALESCE(voided, FALSE) = FALSE
            FOR UPDATE
        """, (transaction_id,))
        t = cur.fetchone()

        if t:
            cur.execute(
                "UPDATE transactions SET voided = TRUE WHERE id = %s",
                (transaction_id,),
            )
            # A voided accessory sale puts the items back in stock.
            if t["type"] == "Accessories":
                name, qty = parse_item(t["item"])
                cur.execute(
                    "SELECT id, name FROM accessories "
                    "WHERE name = %s ORDER BY id LIMIT 1",
                    (name,),
                )
                product = cur.fetchone()
                if product:
                    cur.execute(
                        "UPDATE accessories SET qty = COALESCE(qty, 0) + %s "
                        "WHERE id = %s",
                        (qty, product["id"]),
                    )
                    log_stock(
                        cur, product["id"], product["name"], qty, "Void",
                        f"Transaction #{transaction_id}",
                    )

    return redirect_back("index")


@app.route("/transactions")
def transactions_page():
    with db() as cur:
        cur.execute("""
            SELECT t.*, c.name AS customer_name
            FROM transactions t
            LEFT JOIN customers c ON c.id = t.customer_id
            WHERE COALESCE(t.voided, FALSE) = FALSE
            ORDER BY t.id DESC
            LIMIT 100
        """)
        rows = cur.fetchall()
    return render_template("transactions.html", transactions=rows)


# ---------------------------------------------------------------------------
# Accessories
# ---------------------------------------------------------------------------

@app.route("/add_accessory", methods=["POST"])
def add_accessory():
    data, errors = read_product_form()
    qty = to_int(request.form.get("qty"))

    if errors:
        flash(" ".join(errors), "error")
        return redirect(url_for("products"))

    with db() as cur:
        conflict = product_conflict(cur, data["name"], data["barcode"])
        if conflict:
            flash(conflict, "error")
            return redirect(url_for("products"))

        cur.execute("""
            INSERT INTO accessories
                (name, qty, buy_price, sell_price, price, barcode, min_qty)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            RETURNING id
        """, (
            data["name"], qty, data["buy_price"], data["sell_price"],
            data["sell_price"], data["barcode"] or None, data["min_qty"],
        ))
        accessory_id = cur.fetchone()[0]
        log_stock(cur, accessory_id, data["name"], qty, "Opening stock")

    flash(f'Product "{data["name"]}" added.')
    return redirect(url_for("products"))


@app.route("/sell_accessory", methods=["POST"])
def sell_accessory():
    accessory_id = request.form.get("accessory_id")
    try:
        qty_sold = int(request.form.get("qty") or 1)
    except ValueError:
        return "Invalid quantity", 400
    if qty_sold <= 0:
        return "Invalid quantity", 400

    with db() as cur:
        # Lock the row so two sales at once cannot oversell the stock.
        cur.execute(
            "SELECT * FROM accessories WHERE id = %s FOR UPDATE", (accessory_id,)
        )
        accessory = cur.fetchone()

        if not accessory:
            return "Accessory not found"
        if accessory["qty"] < qty_sold:
            return "Not enough stock"

        total = D(accessory["sell_price"] or accessory["price"]) * qty_sold
        item_text = f"{accessory['name']} x {qty_sold}"

        cur.execute("""
            INSERT INTO transactions (customer_id, type, item, amount, car_reg, date)
            VALUES (%s, %s, %s, %s, %s, %s)
            RETURNING id
        """, (None, "Accessories", item_text, total, "Cash Sale", now_local()))
        transaction_id = cur.fetchone()[0]

        cur.execute("""
            INSERT INTO receipts
                (transaction_id, receipt_type, customer_name, item, amount,
                 created_at, vat_rate)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            RETURNING id
        """, (
            transaction_id, "Accessory Sale", "Cash Sale", item_text, total,
            now_local(), vat_percent(),
        ))
        receipt_id = cur.fetchone()[0]

        cur.execute(
            "UPDATE accessories SET qty = qty - %s WHERE id = %s",
            (qty_sold, accessory_id),
        )
        log_stock(
            cur, accessory["id"], accessory["name"], -qty_sold, "Sale", item_text
        )

    return redirect(url_for("receipt_pdf", receipt_id=receipt_id))


@app.route("/products")
def products():
    vat = vat_percent()

    with db() as cur:
        cur.execute("""
            SELECT * FROM accessories
            WHERE COALESCE(active, TRUE) = TRUE
            ORDER BY name
        """)
        rows = cur.fetchall()

        cur.execute("""
            SELECT * FROM stock_movements
            ORDER BY id DESC
            LIMIT 8
        """)
        history = cur.fetchall()

    items = []
    stock_value = Decimal(0)
    low_count = out_count = 0

    for r in rows:
        qty = r["qty"] or 0
        min_qty = r["min_qty"] or 0
        buy = D(r["buy_price"])
        sell = D(r["sell_price"] or r["price"])

        # Profit is worked out on the price without VAT
        net = sell / (1 + vat / 100) if sell > 0 else Decimal(0)
        profit = net - buy
        margin = (profit / net * 100) if net > 0 else None

        if qty <= 0:
            status = "out"
            out_count += 1
        elif min_qty and qty <= min_qty:
            status = "low"
            low_count += 1
        else:
            status = "ok"

        stock_value += buy * max(qty, 0)

        items.append({
            "id": r["id"],
            "name": r["name"],
            "barcode": r["barcode"] or "",
            "qty": qty,
            "min_qty": min_qty,
            "buy": money(buy),
            "sell": money(sell),
            "profit": money(profit),
            "margin": float(round(margin, 1)) if margin is not None else None,
            "status": status,
        })

    return render_template(
        "products.html",
        items=items,
        history=history,
        total_products=len(items),
        stock_value=money(stock_value),
        low_count=low_count,
        out_count=out_count,
        initial_filter=request.args.get("filter", ""),
    )


@app.route("/edit_product/<int:product_id>", methods=["GET", "POST"])
def edit_product(product_id):
    errors = []

    with db() as cur:
        cur.execute("SELECT * FROM accessories WHERE id = %s", (product_id,))
        product = cur.fetchone()
        if not product:
            abort(404)

        if request.method == "POST":
            data, errors = read_product_form()

            if not errors:
                conflict = product_conflict(
                    cur, data["name"], data["barcode"], product_id
                )
                if conflict:
                    errors.append(conflict)

            if not errors:
                cur.execute("""
                    UPDATE accessories
                    SET name = %s, barcode = %s, buy_price = %s,
                        sell_price = %s, price = %s, min_qty = %s
                    WHERE id = %s
                """, (
                    data["name"], data["barcode"] or None, data["buy_price"],
                    data["sell_price"], data["sell_price"], data["min_qty"],
                    product_id,
                ))
                flash("Product updated.")
                return redirect(url_for("products"))

            # Show the form again with what was typed
            product = {**dict(product), **data}

    return render_template("edit_product.html", product=product, errors=errors)


@app.route("/add_stock/<int:product_id>", methods=["POST"])
def add_stock(product_id):
    qty = to_int(request.form.get("qty"))
    note = request.form.get("note", "")

    if qty <= 0:
        flash("Enter how many items arrived.", "error")
        return redirect(url_for("products"))

    with db() as cur:
        cur.execute(
            "SELECT name FROM accessories WHERE id = %s FOR UPDATE", (product_id,)
        )
        product = cur.fetchone()
        if not product:
            abort(404)

        cur.execute(
            "UPDATE accessories SET qty = COALESCE(qty, 0) + %s WHERE id = %s",
            (qty, product_id),
        )
        log_stock(cur, product_id, product["name"], qty, "Delivery", note)

    flash(f'Added {qty} to "{product["name"]}".')
    return redirect(url_for("products"))


@app.route("/adjust_stock/<int:product_id>", methods=["POST"])
def adjust_stock(product_id):
    counted_text = (request.form.get("counted") or "").strip()
    note = request.form.get("note", "")

    if not counted_text.isdigit():
        flash("Enter the number of items you counted.", "error")
        return redirect(url_for("products"))
    counted = int(counted_text)

    with db() as cur:
        cur.execute(
            "SELECT name, qty FROM accessories WHERE id = %s FOR UPDATE",
            (product_id,),
        )
        product = cur.fetchone()
        if not product:
            abort(404)

        change = counted - (product["qty"] or 0)
        cur.execute(
            "UPDATE accessories SET qty = %s WHERE id = %s", (counted, product_id)
        )
        log_stock(cur, product_id, product["name"], change, "Stock count", note)

    flash(f'Stock of "{product["name"]}" set to {counted}.')
    return redirect(url_for("products"))


@app.route("/archive_product/<int:product_id>", methods=["POST"])
def archive_product(product_id):
    # The product is hidden from lists but its sales history stays.
    with db() as cur:
        cur.execute(
            "UPDATE accessories SET active = FALSE WHERE id = %s", (product_id,)
        )
    flash("Product removed from the lists. Its history is kept.")
    return redirect(url_for("products"))


@app.route("/stock_history")
def stock_history():
    product_id = request.args.get("id", type=int)

    with db() as cur:
        if product_id:
            cur.execute("""
                SELECT * FROM stock_movements
                WHERE accessory_id = %s
                ORDER BY id DESC LIMIT 200
            """, (product_id,))
        else:
            cur.execute("""
                SELECT * FROM stock_movements
                ORDER BY id DESC LIMIT 200
            """)
        movements = cur.fetchall()

    return render_template(
        "stock_history.html", movements=movements, product_id=product_id
    )


@app.route("/accessories_statement")
def accessories_statement():
    selected_month = parse_month(request.args.get("month"))

    with db() as cur:
        cur.execute("SELECT * FROM accessories WHERE COALESCE(active, TRUE) = TRUE ORDER BY name")
        accessories = cur.fetchall()
        accessory_sales, monthly_totals = accessory_sales_summary(
            cur, selected_month
        )

    return render_template(
        "accessories_statement.html",
        accessories=accessories,
        accessory_sales=accessory_sales,
        selected_month=selected_month,
        monthly_totals=monthly_totals,
    )


# ---------------------------------------------------------------------------
# Reports
# ---------------------------------------------------------------------------

@app.route("/reports")
def reports():
    today = str(parse_date(request.args.get("report_date")))

    with db() as cur:
        cur.execute("""
            SELECT type, COALESCE(SUM(amount), 0) AS total
            FROM transactions
            WHERE DATE(date) = %s AND COALESCE(voided, FALSE) = FALSE
            GROUP BY type
        """, (today,))
        daily_by_type = cur.fetchall()

        cur.execute("""
            SELECT t.*, c.name AS customer_name
            FROM transactions t
            LEFT JOIN customers c ON c.id = t.customer_id
            WHERE DATE(t.date) = %s AND COALESCE(t.voided, FALSE) = FALSE
            ORDER BY t.id DESC
        """, (today,))
        daily_transactions = cur.fetchall()

        cur.execute("""
            SELECT COALESCE(SUM(amount), 0) AS total
            FROM transactions
            WHERE DATE(date) = %s AND amount > 0
              AND COALESCE(voided, FALSE) = FALSE
        """, (today,))
        daily_sales = cur.fetchone()["total"]

        cur.execute("""
            SELECT COALESCE(SUM(amount), 0) AS total
            FROM transactions
            WHERE DATE(date) = %s AND amount < 0
              AND COALESCE(voided, FALSE) = FALSE
        """, (today,))
        daily_payments = abs(cur.fetchone()["total"])

        cur.execute("SELECT * FROM daily_closings ORDER BY day DESC")
        closed_days = cur.fetchall()

    return render_template(
        "reports.html",
        today=today,
        daily_by_type=daily_by_type,
        daily_transactions=daily_transactions,
        daily_sales=daily_sales,
        daily_payments=daily_payments,
        closed_days=closed_days,
        selected_date=today,
    )


@app.route("/end_day", methods=["POST"])
def end_day():
    today = today_local()

    with db() as cur:
        cur.execute("""
            SELECT COALESCE(SUM(amount), 0) AS total
            FROM transactions
            WHERE DATE(date) = %s AND type = 'Accessories'
              AND COALESCE(voided, FALSE) = FALSE
        """, (today,))
        accessories_sales = cur.fetchone()["total"]

        cur.execute("""
            SELECT COALESCE(SUM(amount), 0) AS total
            FROM transactions
            WHERE DATE(date) = %s AND customer_id IS NOT NULL AND amount > 0
              AND COALESCE(voided, FALSE) = FALSE
        """, (today,))
        customer_charges = cur.fetchone()["total"]

        cur.execute("""
            SELECT COALESCE(SUM(amount), 0) AS total
            FROM transactions
            WHERE DATE(date) = %s AND customer_id IS NOT NULL AND amount < 0
              AND COALESCE(voided, FALSE) = FALSE
        """, (today,))
        customer_payments = abs(cur.fetchone()["total"])

        # Car washes paid in cash (washes on a customer account are already
        # inside the customer charges above)
        cur.execute("""
            SELECT COALESCE(SUM(amount), 0) AS total
            FROM transactions
            WHERE DATE(date) = %s AND type = 'Car Wash' AND customer_id IS NULL
              AND COALESCE(voided, FALSE) = FALSE
        """, (today,))
        carwash_sales = cur.fetchone()["total"]

        total_sales = accessories_sales + customer_charges + carwash_sales

        cur.execute("SELECT 1 FROM daily_closings WHERE day = %s", (today,))
        already_closed = cur.fetchone() is not None

        cur.execute("""
            INSERT INTO daily_closings
                (day, accessories_sales, customer_charges, customer_payments,
                 total_sales, closed_at, carwash_sales)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (day)
            DO UPDATE SET
                carwash_sales = EXCLUDED.carwash_sales,
                accessories_sales = EXCLUDED.accessories_sales,
                customer_charges = EXCLUDED.customer_charges,
                customer_payments = EXCLUDED.customer_payments,
                total_sales = EXCLUDED.total_sales,
                closed_at = EXCLUDED.closed_at
        """, (
            today, accessories_sales, customer_charges, customer_payments,
            total_sales, now_local(), carwash_sales,
        ))

        # Only the first close of the day starts a new batch, so pressing
        # the button twice no longer skips a batch number.
        if not already_closed:
            cur.execute(
                "UPDATE settings SET current_batch = current_batch + 1 WHERE id = 1"
            )

    return redirect(url_for("reports"))


@app.route("/monthly_report")
def monthly_report():
    selected_month = parse_month(request.args.get("month"))

    with db() as cur:
        cur.execute("""
            SELECT type, COALESCE(SUM(amount), 0) AS total
            FROM transactions
            WHERE TO_CHAR(date, 'YYYY-MM') = %s
              AND COALESCE(voided, FALSE) = FALSE
            GROUP BY type
            ORDER BY type
        """, (selected_month,))
        monthly_by_type = cur.fetchall()

        monthly_accessories, _ = accessory_sales_summary(cur, selected_month)

        cur.execute("""
            SELECT c.id, c.name,
                   COALESCE(SUM(CASE WHEN t.amount > 0 THEN t.amount ELSE 0 END), 0) AS charges,
                   COALESCE(SUM(CASE WHEN t.amount < 0 THEN t.amount ELSE 0 END), 0) AS payments,
                   COALESCE(SUM(t.amount), 0) AS balance_change
            FROM customers c
            LEFT JOIN transactions t
                   ON c.id = t.customer_id
                  AND TO_CHAR(t.date, 'YYYY-MM') = %s
                  AND COALESCE(t.voided, FALSE) = FALSE
            WHERE COALESCE(c.active, TRUE) = TRUE
            GROUP BY c.id, c.name
            ORDER BY c.name
        """, (selected_month,))
        customer_monthly = cur.fetchall()

    return render_template(
        "monthly_report.html",
        selected_month=selected_month,
        monthly_by_type=monthly_by_type,
        monthly_accessories=monthly_accessories,
        customer_monthly=customer_monthly,
    )


# ---------------------------------------------------------------------------
# PDFs
# ---------------------------------------------------------------------------

@app.route("/daily_report_pdf")
def daily_report_pdf():
    today = parse_date(request.args.get("report_date"))

    with db() as cur:
        cur.execute("""
            SELECT t.*, c.name AS customer_name
            FROM transactions t
            LEFT JOIN customers c ON c.id = t.customer_id
            WHERE DATE(t.date) = %s AND COALESCE(t.voided, FALSE) = FALSE
            ORDER BY t.id DESC
        """, (today,))
        transactions = cur.fetchall()

        cur.execute("""
            SELECT COALESCE(SUM(amount), 0) AS total
            FROM transactions
            WHERE DATE(date) = %s AND amount > 0
              AND COALESCE(voided, FALSE) = FALSE
        """, (today,))
        daily_sales = cur.fetchone()["total"]

        cur.execute("""
            SELECT COALESCE(SUM(amount), 0) AS total
            FROM transactions
            WHERE DATE(date) = %s AND amount < 0
              AND COALESCE(voided, FALSE) = FALSE
        """, (today,))
        daily_payments = abs(cur.fetchone()["total"])

    styles = getSampleStyleSheet()
    elements = [
        Paragraph(f"{esc(brand_name().upper())} DAILY REPORT", styles["Title"]),
        Paragraph(str(today), styles["Heading2"]),
        Spacer(1, 20),
        Paragraph(f"Sales: {currency_code()} {money(daily_sales):,.2f}", styles["Normal"]),
        Paragraph(f"Payments: {currency_code()} {money(daily_payments):,.2f}", styles["Normal"]),
        Spacer(1, 20),
    ]

    data = [["Date", "Customer", "Type", "Item", "Amount"]]
    for t in transactions:
        data.append([
            str(t["date"]),
            t["customer_name"] or "Cash",
            t["type"],
            t["item"],
            str(t["amount"]),
        ])

    table = Table(data, repeatRows=1)
    table.setStyle(TableStyle([
        ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#D0D5DD")),
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#F4F6F9")),
    ]))
    elements.append(table)

    return build_pdf(elements, "daily_report.pdf")


@app.route("/monthly_report_pdf")
def monthly_report_pdf():
    selected_month = parse_month(request.args.get("month"))

    with db() as cur:
        cur.execute("""
            SELECT * FROM transactions
            WHERE TO_CHAR(date, 'YYYY-MM') = %s
              AND COALESCE(voided, FALSE) = FALSE
            ORDER BY date DESC
        """, (selected_month,))
        transactions = cur.fetchall()

    styles = getSampleStyleSheet()
    elements = [
        Paragraph(f"{esc(brand_name().upper())} MONTHLY REPORT", styles["Title"]),
        Paragraph(selected_month, styles["Heading2"]),
        Spacer(1, 20),
    ]

    data = [["Date", "Type", "Item", "Amount"]]
    for t in transactions:
        data.append([str(t["date"]), t["type"], t["item"], str(t["amount"])])

    table = Table(data, repeatRows=1)
    table.setStyle(TableStyle([
        ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#D0D5DD")),
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#F4F6F9")),
    ]))
    elements.append(table)

    return build_pdf(elements, "monthly_report.pdf")


@app.route("/customer_statement_pdf/<int:customer_id>")
def customer_statement_pdf(customer_id):
    with db() as cur:
        cur.execute("SELECT * FROM customers WHERE id = %s", (customer_id,))
        customer = cur.fetchone()

        cur.execute("""
            SELECT * FROM transactions
            WHERE customer_id = %s AND COALESCE(voided, FALSE) = FALSE
            ORDER BY date DESC
        """, (customer_id,))
        transactions = cur.fetchall()

        cur.execute("""
            SELECT COALESCE(SUM(amount), 0) AS balance
            FROM transactions
            WHERE customer_id = %s AND COALESCE(voided, FALSE) = FALSE
        """, (customer_id,))
        balance = cur.fetchone()["balance"]

    if not customer:
        abort(404)

    base = getSampleStyleSheet()
    navy = colors.HexColor("#172238")
    grey = colors.HexColor("#667085")
    line = colors.HexColor("#D0D5DD")

    title_style = ParagraphStyle(
        "StatementTitle", parent=base["Title"], fontSize=22, leading=26,
        textColor=navy, spaceAfter=6,
    )
    company_style = ParagraphStyle(
        "Company", parent=base["Normal"], fontSize=10, textColor=grey,
        spaceAfter=15,
    )
    label_style = ParagraphStyle(
        "CustomerLabel", parent=base["Normal"], fontSize=9, textColor=grey,
    )
    value_style = ParagraphStyle(
        "CustomerValue", parent=base["Normal"], fontSize=11, leading=14,
        textColor=navy,
    )
    header_style = ParagraphStyle(
        "TableHeader", parent=base["Normal"], fontSize=9, leading=11,
        textColor=colors.white,
    )
    header_right = ParagraphStyle(
        "AmountHeader", parent=header_style, alignment=TA_RIGHT,
    )
    cell_style = ParagraphStyle(
        "TableCell", parent=base["Normal"], fontSize=8, leading=10,
        textColor=colors.HexColor("#344054"), wordWrap="CJK",
    )
    amount_style = ParagraphStyle(
        "Amount", parent=cell_style, alignment=TA_RIGHT,
    )
    footer_style = ParagraphStyle(
        "Footer", parent=base["Normal"], fontSize=8,
        textColor=colors.HexColor("#98A2B3"), alignment=TA_LEFT,
    )

    elements = [
        Paragraph("CUSTOMER STATEMENT", title_style),
        Paragraph(esc(company_name()), company_style),
    ]

    info_table = Table(
        [
            [
                Paragraph("CUSTOMER", label_style),
                Paragraph("PHONE", label_style),
                Paragraph("CURRENT BALANCE", label_style),
            ],
            [
                Paragraph(esc(customer["name"] or "-"), value_style),
                Paragraph(esc(customer["phone"] or "-"), value_style),
                Paragraph(f"{currency_code()} {money(balance):,.2f}", value_style),
            ],
        ],
        colWidths=[70 * mm, 50 * mm, 50 * mm],
    )
    info_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#F4F6F9")),
        ("BOX", (0, 0), (-1, -1), 0.5, line),
        ("INNERGRID", (0, 0), (-1, -1), 0.5, line),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 8),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
        ("LEFTPADDING", (0, 0), (-1, -1), 8),
        ("RIGHTPADDING", (0, 0), (-1, -1), 8),
    ]))
    elements.append(info_table)
    elements.append(Spacer(1, 18))
    elements.append(Paragraph("TRANSACTION HISTORY", base["Heading2"]))
    elements.append(Spacer(1, 8))

    data = [[
        Paragraph("DATE", header_style),
        Paragraph("TYPE", header_style),
        Paragraph("DESCRIPTION", header_style),
        Paragraph("AMOUNT", header_right),
    ]]

    for t in transactions:
        value = D(t["amount"])
        sign = "-" if value < 0 else "+"
        data.append([
            Paragraph(esc(t["date"] or ""), cell_style),
            Paragraph(esc(t["type"] or "-"), cell_style),
            Paragraph(esc(t["item"] or "-"), cell_style),
            Paragraph(f"{sign} {currency_code()} {abs(money(value)):,.2f}", amount_style),
        ])

    if len(data) == 1:
        data.append([Paragraph("No transactions found", cell_style), "", "", ""])

    transaction_table = Table(
        data,
        repeatRows=1,
        colWidths=[42 * mm, 28 * mm, 82 * mm, 38 * mm],
    )
    transaction_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), navy),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("GRID", (0, 0), (-1, -1), 0.4, line),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 7),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ("ALIGN", (3, 1), (3, -1), "RIGHT"),
        ("BACKGROUND", (0, 1), (-1, -1), colors.white),
    ]))
    elements.append(transaction_table)
    elements.append(Spacer(1, 20))
    elements.append(
        Paragraph(f"{esc(company_name())} | Customer Account Statement", footer_style)
    )

    return build_pdf(
        elements,
        f"{customer['name']}_statement.pdf",
        pagesize=A4,
        rightMargin=12 * mm,
        leftMargin=12 * mm,
        topMargin=15 * mm,
        bottomMargin=15 * mm,
    )


@app.route("/receipt_pdf/<int:receipt_id>")
def receipt_pdf(receipt_id):
    with db() as cur:
        cur.execute("SELECT * FROM receipts WHERE id = %s", (receipt_id,))
        receipt = cur.fetchone()

    if not receipt:
        return "Receipt not found", 404

    settings = get_settings()

    # Use the VAT rate saved when the receipt was issued, so reprinting an
    # old receipt never changes it. Fall back to the current rate.
    try:
        stored_rate = receipt["vat_rate"]
    except (KeyError, IndexError):
        stored_rate = None
    rate_percent = D(stored_rate) if stored_rate is not None else vat_percent()

    total = D(receipt["amount"])
    net = round(total / (1 + rate_percent / 100), 2)
    vat = round(total - net, 2)

    styles = getSampleStyleSheet()
    item = esc(receipt["item"])
    rule = "--------------------------------------"
    symbol = esc(settings["currency_symbol"])

    elements = [Paragraph(esc(settings["company_name"]), styles["Title"])]
    if settings["address"]:
        elements.append(Paragraph(esc(settings["address"]), styles["Normal"]))
    if settings["phone"]:
        elements.append(Paragraph(f"TEL: {esc(settings['phone'])}", styles["Normal"]))
    if settings["vat_number"]:
        elements.append(
            Paragraph(f"VAT REG. NO: {esc(settings['vat_number'])}", styles["Normal"])
        )

    elements += [
        Spacer(1, 10),
        Paragraph(rule, styles["Normal"]),
        Paragraph("PRODUCT   PRICE   QTY   VALUE", styles["Normal"]),
        Paragraph(f"{item}   {total}   1   {total}", styles["Normal"]),
        Paragraph(rule, styles["Normal"]),
        Paragraph(f"TOTAL ({symbol}): {total}", styles["Heading2"]),
        Paragraph(rule, styles["Normal"]),
        Paragraph("RATE   CODE   NET   VAT   TOTAL", styles["Normal"]),
        Paragraph(
            f"{fmt_percent(rate_percent)}    A    {net}   {vat}   {total}",
            styles["Normal"],
        ),
        Paragraph(rule, styles["Normal"]),
        Paragraph(f"DATE: {esc(receipt['created_at'])}", styles["Normal"]),
        Paragraph(f"CASHIER: {esc(settings['cashier_name'])}", styles["Normal"]),
        Paragraph(f"RECEIPT NO: {receipt['id']}", styles["Normal"]),
    ]

    if settings["receipt_footer"]:
        elements += [
            Spacer(1, 8),
            Paragraph(esc(settings["receipt_footer"]), styles["Normal"]),
        ]

    # Thermal receipt width
    return build_pdf(
        elements,
        f"receipt_{receipt_id}.pdf",
        pagesize=(220, 600),
        rightMargin=10,
        leftMargin=10,
        topMargin=10,
        bottomMargin=10,
    )


# ---------------------------------------------------------------------------
# Fuel stock
# ---------------------------------------------------------------------------

@app.route("/fuel_stock")
def fuel_stock():
    fuels = fuel_types_list()

    with db() as cur:
        current_stock = [
            {"fuel_type": fuel, "liters": current_fuel_stock(cur, fuel)}
            for fuel in fuels
        ]

        cur.execute("""
            SELECT * FROM fuel_movements
            ORDER BY created_at DESC
            LIMIT 50
        """)
        movements = cur.fetchall()

    return render_template(
        "fuel_stock.html",
        fuel_types=fuels,
        current_stock=current_stock,
        movements=movements,
    )


@app.route("/add_fuel_movement", methods=["POST"])
def add_fuel_movement():
    fuel_type = request.form.get("fuel_type")
    movement_type = request.form.get("movement_type")
    liters = D(request.form.get("liters"))
    note = request.form.get("note")

    with db() as cur:
        # Only one morning tank reading per fuel per day: a new one replaces
        # the earlier one. It also becomes the new baseline for the stock.
        if movement_type == "Tank Reading":
            cur.execute("""
                DELETE FROM fuel_movements
                WHERE fuel_type = %s
                  AND movement_type = 'Tank Reading'
                  AND DATE(created_at) = %s
            """, (fuel_type, today_local()))

        cur.execute("""
            INSERT INTO fuel_movements
                (fuel_type, movement_type, liters, note, created_at)
            VALUES (%s, %s, %s, %s, %s)
        """, (fuel_type, movement_type, liters, note, now_local()))

    return redirect(url_for("fuel_stock"))


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

@app.route("/settings", methods=["GET", "POST"])
def settings_page():
    values = dict(get_settings())
    errors = []

    if request.method == "POST":
        form = {
            key: (request.form.get(key) or "").strip()
            for key in DEFAULT_SETTINGS
            if key != "fuel_types"
        }
        form["fuel_types"] = request.form.get("fuel_types") or ""
        form["card_require_pin"] = (
            "yes" if request.form.get("card_require_pin") == "yes" else "no"
        )

        if not form["brand_name"]:
            errors.append("Short name is required.")
        if not form["company_name"]:
            errors.append("Company name is required.")

        limits = {
            "brand_name": 60, "company_name": 80, "address": 120, "phone": 30,
            "vat_number": 30, "cashier_name": 40, "receipt_footer": 120,
        }
        for key, limit in limits.items():
            if len(form[key]) > limit:
                errors.append(f"{key.replace('_', ' ').capitalize()} is too long (max {limit}).")

        try:
            rate = Decimal(form["vat_rate"].replace(",", "."))
            if rate < 0 or rate > 100:
                raise InvalidOperation
            form["vat_rate"] = f"{rate:.2f}".rstrip("0").rstrip(".")
        except InvalidOperation:
            errors.append("VAT rate must be a number from 0 to 100, for example 19.")

        if not form["currency_symbol"] or len(form["currency_symbol"]) > 3:
            errors.append("Currency symbol must be 1 to 3 characters, for example €.")

        form["currency_code"] = form["currency_code"].upper()
        if not re.fullmatch(r"[A-Z]{2,5}", form["currency_code"]):
            errors.append("Currency code must be 2 to 5 letters, for example EUR.")

        fuels = parse_fuel_types(form["fuel_types"])
        if not fuels:
            errors.append("Add at least one fuel type.")
        form["fuel_types"] = "\n".join(fuels)

        if not errors:
            with db() as cur:
                for key, value in form.items():
                    cur.execute("""
                        INSERT INTO app_settings (key, value) VALUES (%s, %s)
                        ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
                    """, (key, value))
            flash("Settings saved.")
            return redirect(url_for("settings_page"))

        values.update(form)

    return render_template("settings.html", values=values, errors=errors)


# ---------------------------------------------------------------------------
# Customer cards (NFC)
# ---------------------------------------------------------------------------

@app.route("/cards")
def cards_page():
    with db() as cur:
        cur.execute("""
            SELECT id, name, phone, card_uid, card_blocked,
                   (card_pin_hash IS NOT NULL) AS has_pin
            FROM customers
            WHERE COALESCE(active, TRUE) = TRUE
            ORDER BY name
        """)
        customers = cur.fetchall()

        cur.execute("SELECT * FROM card_log ORDER BY id DESC LIMIT 25")
        card_log = cur.fetchall()

    return render_template("cards.html", customers=customers, card_log=card_log)


@app.route("/card_lookup", methods=["POST"])
def card_lookup():
    """Called when a card is tapped on the main screen."""
    uid = normalize_uid(request.form.get("uid"))
    if not valid_uid(uid):
        return jsonify(status="unknown")

    with db() as cur:
        cur.execute("""
            SELECT c.id, c.name, c.credit_limit, c.card_blocked, c.card_pin_hash,
                   COALESCE(SUM(t.amount), 0) AS balance
            FROM customers c
            LEFT JOIN transactions t
                   ON t.customer_id = c.id AND COALESCE(t.voided, FALSE) = FALSE
            WHERE c.card_uid = %s AND COALESCE(c.active, TRUE) = TRUE
            GROUP BY c.id, c.name, c.credit_limit, c.card_blocked, c.card_pin_hash
        """, (uid,))
        row = cur.fetchone()

        if not row:
            return jsonify(status="unknown")

        if row["card_blocked"]:
            log_card(cur, row["id"], row["name"], "Blocked card used")
            return jsonify(status="blocked", name=row["name"])

        has_pin = bool(row["card_pin_hash"])
        return jsonify(
            status="ok",
            uid=uid,
            id=row["id"],
            name=row["name"],
            balance=money(row["balance"]),
            limit=money(row["credit_limit"]),
            needs_pin=has_pin,
            pin_missing=(not has_pin and get_settings()["card_require_pin"] == "yes"),
        )


@app.route("/card_register/<int:customer_id>", methods=["POST"])
def card_register(customer_id):
    uid = normalize_uid(request.form.get("uid"))
    if not valid_uid(uid):
        flash("Tap the card or type its number first.", "error")
        return redirect(url_for("cards_page"))

    with db() as cur:
        cur.execute("""
            SELECT name, card_uid FROM customers
            WHERE id = %s AND COALESCE(active, TRUE) = TRUE
            FOR UPDATE
        """, (customer_id,))
        customer = cur.fetchone()
        if not customer:
            abort(404)

        cur.execute(
            "SELECT name FROM customers WHERE card_uid = %s AND id <> %s",
            (uid, customer_id),
        )
        other = cur.fetchone()
        if other:
            flash(f'This card is already registered to {other["name"]}.', "error")
            return redirect(url_for("cards_page"))

        replaced = bool(customer["card_uid"])
        cur.execute("""
            UPDATE customers
            SET card_uid = %s, card_blocked = FALSE, card_registered_at = %s
            WHERE id = %s
        """, (uid, now_local(), customer_id))
        log_card(
            cur, customer_id, customer["name"],
            "Card replaced" if replaced else "Card registered",
            "ending " + uid[-4:],
        )

    flash(f'Card saved for {customer["name"]}.')
    return redirect(url_for("cards_page"))


@app.route("/card_pin/<int:customer_id>", methods=["POST"])
def card_pin(customer_id):
    pin = (request.form.get("pin") or "").strip()
    pin2 = (request.form.get("pin2") or "").strip()

    if not (pin.isdigit() and 4 <= len(pin) <= 8):
        flash("The PIN must be 4 to 8 digits.", "error")
    elif pin != pin2:
        flash("The two PINs are not the same.", "error")
    else:
        with db() as cur:
            cur.execute("""
                UPDATE customers SET card_pin_hash = %s
                WHERE id = %s AND COALESCE(active, TRUE) = TRUE
                RETURNING name
            """, (generate_password_hash(pin), customer_id))
            row = cur.fetchone()
            if not row:
                abort(404)
            log_card(cur, customer_id, row["name"], "PIN set")
        flash(f'PIN saved for {row["name"]}.')

    return redirect(url_for("cards_page"))


@app.route("/card_pin_remove/<int:customer_id>", methods=["POST"])
def card_pin_remove(customer_id):
    with db() as cur:
        cur.execute("""
            UPDATE customers SET card_pin_hash = NULL
            WHERE id = %s RETURNING name
        """, (customer_id,))
        row = cur.fetchone()
        if not row:
            abort(404)
        log_card(cur, customer_id, row["name"], "PIN removed")
    flash(f'PIN removed for {row["name"]}.')
    return redirect(url_for("cards_page"))


@app.route("/card_block/<int:customer_id>", methods=["POST"])
def card_block(customer_id):
    block = request.form.get("action") == "block"
    with db() as cur:
        cur.execute("""
            UPDATE customers SET card_blocked = %s
            WHERE id = %s AND card_uid IS NOT NULL
            RETURNING name
        """, (block, customer_id))
        row = cur.fetchone()
        if not row:
            abort(404)
        log_card(cur, customer_id, row["name"], "Card blocked" if block else "Card unblocked")
    flash(f'Card {"blocked" if block else "unblocked"} for {row["name"]}.')
    return redirect(url_for("cards_page"))


@app.route("/card_remove/<int:customer_id>", methods=["POST"])
def card_remove(customer_id):
    with db() as cur:
        cur.execute("""
            UPDATE customers
            SET card_uid = NULL, card_pin_hash = NULL, card_blocked = FALSE
            WHERE id = %s RETURNING name
        """, (customer_id,))
        row = cur.fetchone()
        if not row:
            abort(404)
        log_card(cur, customer_id, row["name"], "Card removed")
    flash(f'Card removed from {row["name"]}.')
    return redirect(url_for("cards_page"))


# ---------------------------------------------------------------------------
# Car wash
# ---------------------------------------------------------------------------

@app.route("/carwash")
def carwash_page():
    plate_search = normalize_plate(request.args.get("plate"))
    today = today_local()
    month = today.strftime("%Y-%m")

    with db() as cur:
        cur.execute("""
            SELECT id, name, price FROM wash_types
            WHERE COALESCE(active, TRUE) = TRUE
            ORDER BY price, name
        """)
        wash_types = cur.fetchall()

        cur.execute("""
            SELECT COUNT(*) AS n, COALESCE(SUM(amount), 0) AS total
            FROM transactions
            WHERE type = 'Car Wash' AND DATE(date) = %s
              AND COALESCE(voided, FALSE) = FALSE
        """, (today,))
        today_row = cur.fetchone()

        cur.execute("""
            SELECT COUNT(*) AS n, COALESCE(SUM(amount), 0) AS total
            FROM transactions
            WHERE type = 'Car Wash' AND TO_CHAR(date, 'YYYY-MM') = %s
              AND COALESCE(voided, FALSE) = FALSE
        """, (month,))
        month_row = cur.fetchone()

        cur.execute("""
            SELECT item, COUNT(*) AS n, COALESCE(SUM(amount), 0) AS total
            FROM transactions
            WHERE type = 'Car Wash' AND TO_CHAR(date, 'YYYY-MM') = %s
              AND COALESCE(voided, FALSE) = FALSE
            GROUP BY item
            ORDER BY n DESC
        """, (month,))
        by_type = cur.fetchall()

        sql = """
            SELECT t.id, t.date, t.item, t.amount, t.car_reg,
                   c.name AS customer_name
            FROM transactions t
            LEFT JOIN customers c ON c.id = t.customer_id
            WHERE t.type = 'Car Wash' AND COALESCE(t.voided, FALSE) = FALSE
        """
        params = []
        if plate_search:
            sql += " AND UPPER(t.car_reg) LIKE %s"
            params.append("%" + plate_search + "%")
        sql += " ORDER BY t.id DESC LIMIT 100"
        cur.execute(sql, params)
        washes = cur.fetchall()

    return render_template(
        "carwash.html",
        wash_types=wash_types,
        today_count=today_row["n"],
        today_total=money(today_row["total"]),
        month_count=month_row["n"],
        month_total=money(month_row["total"]),
        by_type=by_type,
        washes=washes,
        plate_search=plate_search,
    )


def read_wash_type_form():
    name = " ".join((request.form.get("name") or "").split())[:60]
    price = round(D(request.form.get("price")), 2)
    errors = []
    if not name:
        errors.append("Enter the name of the wash.")
    if price <= 0 or price >= 1000:
        errors.append("Enter a price, for example 8.50.")
    return name, price, errors


@app.route("/carwash_type_add", methods=["POST"])
def carwash_type_add():
    name, price, errors = read_wash_type_form()
    if errors:
        flash(" ".join(errors), "error")
        return redirect(url_for("carwash_page"))

    with db() as cur:
        cur.execute("""
            SELECT 1 FROM wash_types
            WHERE COALESCE(active, TRUE) = TRUE AND LOWER(name) = LOWER(%s)
        """, (name,))
        if cur.fetchone():
            flash(f'"{name}" already exists.', "error")
            return redirect(url_for("carwash_page"))

        cur.execute(
            "INSERT INTO wash_types (name, price) VALUES (%s, %s)", (name, price)
        )

    flash(f'Wash "{name}" added.')
    return redirect(url_for("carwash_page"))


@app.route("/carwash_type_edit/<int:type_id>", methods=["POST"])
def carwash_type_edit(type_id):
    name, price, errors = read_wash_type_form()
    if errors:
        flash(" ".join(errors), "error")
        return redirect(url_for("carwash_page"))

    with db() as cur:
        cur.execute("""
            SELECT 1 FROM wash_types
            WHERE COALESCE(active, TRUE) = TRUE AND LOWER(name) = LOWER(%s)
              AND id <> %s
        """, (name, type_id))
        if cur.fetchone():
            flash(f'"{name}" already exists.', "error")
            return redirect(url_for("carwash_page"))

        cur.execute(
            "UPDATE wash_types SET name = %s, price = %s WHERE id = %s",
            (name, price, type_id),
        )

    flash("Wash updated. The new price counts for new washes only.")
    return redirect(url_for("carwash_page"))


@app.route("/carwash_type_remove/<int:type_id>", methods=["POST"])
def carwash_type_remove(type_id):
    with db() as cur:
        cur.execute("UPDATE wash_types SET active = FALSE WHERE id = %s", (type_id,))
    flash("Wash removed from the list. Old washes are kept.")
    return redirect(url_for("carwash_page"))


@app.route("/carwash_sale", methods=["POST"])
def carwash_sale():
    wash_id = to_int(request.form.get("wash_type"), default=0)
    plate = normalize_plate(request.form.get("plate"))
    pay = request.form.get("pay")
    customer_id = request.form.get("customer_id") or None
    card_uid = normalize_uid(request.form.get("card_uid"))
    card_pin = request.form.get("card_pin") or ""

    if len(plate) < 2:
        return "Please enter the car registration plate.", 400

    with db() as cur:
        cur.execute("""
            SELECT name, price FROM wash_types
            WHERE id = %s AND COALESCE(active, TRUE) = TRUE
        """, (wash_id,))
        wash = cur.fetchone()
        if not wash:
            return "Wash type not found.", 404

        price = D(wash["price"])
        customer_name = "Cash Sale"

        if pay == "account":
            if not customer_id:
                return "Please choose the customer.", 400

            cur.execute("""
                SELECT name, credit_limit FROM customers
                WHERE id = %s AND COALESCE(active, TRUE) = TRUE
            """, (customer_id,))
            customer = cur.fetchone()
            if not customer:
                return "Customer not found.", 404
            customer_name = customer["name"] or ""

            if card_uid:
                problem = check_card(cur, card_uid, customer_id, card_pin, False)
                if problem:
                    return html_escape(problem), 403

            too_much = credit_problem(
                cur, customer_id, customer_name, customer["credit_limit"], price
            )
            if too_much:
                return too_much, 400
        else:
            customer_id = None
            card_uid = ""

        cur.execute("""
            INSERT INTO transactions (customer_id, type, item, amount, car_reg, date)
            VALUES (%s, %s, %s, %s, %s, %s)
            RETURNING id
        """, (customer_id, "Car Wash", wash["name"], price, plate, now_local()))
        transaction_id = cur.fetchone()[0]

        cur.execute("""
            INSERT INTO receipts
                (transaction_id, receipt_type, customer_name, item, amount,
                 created_at, vat_rate)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            RETURNING id
        """, (
            transaction_id, "Car Wash", customer_name,
            f"{wash['name']} - {plate}", price, now_local(), vat_percent(),
        ))
        receipt_id = cur.fetchone()[0]

        if card_uid and customer_id:
            log_card(cur, customer_id, customer_name, "Card charge", f"Car Wash {price}")

    return redirect(url_for("receipt_pdf", receipt_id=receipt_id))


# ---------------------------------------------------------------------------
# Manager
# ---------------------------------------------------------------------------

@app.route("/manager")
def manager():
    return render_template("manager.html")


# ---------------------------------------------------------------------------
# Reset (start over from zero)
# ---------------------------------------------------------------------------

@app.route("/reset", methods=["GET", "POST"])
def reset_data():
    """Clears test data so the POS can start from zero.
    Needs the POS password again and the word RESET typed in."""
    error = None

    if request.method == "POST":
        password = request.form.get("password", "")
        confirm_text = request.form.get("confirm_text", "").strip().upper()
        wipe_all = request.form.get("wipe_all") == "1"

        try:
            start_batch = max(1, int(request.form.get("start_batch") or 1))
        except ValueError:
            start_batch = 1

        if not verify_password(password):
            error = "Wrong password. Nothing was deleted."
        elif confirm_text != "RESET":
            error = "Type the word RESET to confirm. Nothing was deleted."
        else:
            tables = "transactions, receipts, daily_closings, fuel_movements, stock_movements"
            if wipe_all:
                tables += ", customers, accessories, card_log"

            with db() as cur:
                cur.execute("TRUNCATE " + tables + " RESTART IDENTITY")
                cur.execute(
                    "UPDATE settings SET current_batch = %s WHERE id = 1",
                    (start_batch,),
                )

            flash("All data cleared. You can start from zero.")
            return redirect(url_for("index"))

    return render_template("reset.html", error=error)


if DATABASE_URL:
    init_db()


if __name__ == "__main__":
    app.run(debug=os.environ.get("FLASK_DEBUG") == "1")
