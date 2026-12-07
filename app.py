from datetime import datetime, timedelta
from functools import wraps
import os
import shutil
from flask import Flask, render_template, request, redirect, url_for, session, flash, send_file
from config import Config
from models.db import get_connection, init_db

app = Flask(__name__, template_folder="views", static_folder="static")
app.config.from_object(Config)


# Restaurant Pricing & Tax Policy Defaults
PRICING_POLICY = {
    "default_discount_type": "none",  # "none", "percent", or "fixed"
    "default_discount_value": 0.0,    # e.g., 10.0 for 10% or 42.0 for ₱42
    "service_charge_rate": 0.0,       # e.g., 0.10 for 10% (0.0 if not applicable)
    "vat_rate": 0.0,                  # e.g., 0.12 for 12% VAT (0.0 if not applicable)
    "vat_inclusive": True,            # True if menu prices already include VAT
}


def calculate_bill_breakdown(
    subtotal,
    discount_type=None,
    discount_value=None,
    service_charge_rate=None,
    vat_rate=None,
    vat_inclusive=None,
):
    subtotal = round(max(float(subtotal or 0.0), 0.0), 2)
    dtype = (discount_type or PRICING_POLICY["default_discount_type"]).lower()
    dval = max(float(PRICING_POLICY["default_discount_value"] if discount_value is None else discount_value), 0.0)
    sc_rate = max(float(PRICING_POLICY["service_charge_rate"] if service_charge_rate is None else service_charge_rate), 0.0)
    v_rate = max(float(PRICING_POLICY["vat_rate"] if vat_rate is None else vat_rate), 0.0)
    inclusive = PRICING_POLICY["vat_inclusive"] if vat_inclusive is None else bool(vat_inclusive)

    if dtype == "percent":
        discount_amount = round(subtotal * (dval / 100.0), 2)
    elif dtype == "fixed":
        discount_amount = round(dval, 2)
    else:
        discount_amount = 0.0

    discount_amount = min(discount_amount, subtotal)
    discounted_subtotal = round(subtotal - discount_amount, 2)

    service_charge = round(discounted_subtotal * sc_rate, 2)

    if v_rate > 0 and not inclusive:
        vat_amount = round((discounted_subtotal + service_charge) * v_rate, 2)
    else:
        vat_amount = 0.0

    other_charges = round(service_charge + vat_amount, 2)
    final_total = round(discounted_subtotal + other_charges, 2)

    return {
        "subtotal": subtotal,
        "discount_amount": discount_amount,
        "service_charge": service_charge,
        "vat_amount": vat_amount,
        "other_charges": other_charges,
        "final_total": final_total,
    }


def parse_positive_int(raw_value):
    try:
        value = int(raw_value)
    except (TypeError, ValueError):
        return None, "Quantity must be a whole number."
    if value == 0:
        return None, "Quantity cannot be zero."
    if value < 0:
        return None, "Quantity cannot be negative."
    return value, None


def get_cart():
    cart = session.get("cart")
    if not isinstance(cart, dict):
        cart = {}
        session["cart"] = cart
    return cart


def get_cart_summary(cart):
    cart_items = []
    total_qty = 0
    grand_total = 0.0
    for key, entry in cart.items():
        qty = int(entry.get("qty", 0))
        price = float(entry.get("price", 0.0))
        subtotal = round(price * qty, 2)
        total_qty += qty
        grand_total = round(grand_total + subtotal, 2)
        cart_items.append({
            "item_id": str(key),
            "name": entry.get("name", "Item"),
            "price": price,
            "qty": qty,
            "subtotal": subtotal,
        })
    return cart_items, total_qty, grand_total


@app.context_processor
def inject_globals():
    cart = get_cart()
    _, cart_total_qty, cart_grand_total = get_cart_summary(cart)
    return {
        "restaurant_name": app.config["RESTAURANT_NAME"],
        "theme_primary": app.config["THEME_PRIMARY"],
        "theme_secondary": app.config["THEME_SECONDARY"],
        "cart_total_qty": cart_total_qty,
        "cart_grand_total": cart_grand_total,
    }


DEFAULT_USERS = {
    "admin": ("admin123", "System Administrator", "Administrator"),
    "manager": ("manager123", "Store Manager", "Manager"),
    "cashier": ("cashier123", "Front Cashier", "Cashier"),
    "kitchen": ("kitchen123", "Kitchen Crew", "Kitchen Staff"),
    "staff": ("staff123", "Service Staff", "Staff"),
}

ALL_ROLES = {"Administrator", "Manager", "Cashier", "Kitchen Staff", "Staff"}

ROLE_PERMISSIONS = {
    "dashboard": ALL_ROLES,
    "customers": {"Administrator", "Manager", "Cashier", "Staff"},
    "menu": {"Administrator", "Manager", "Staff"},
    "orders": {"Administrator", "Manager", "Cashier", "Staff"},
    "kitchen": {"Administrator", "Manager", "Kitchen Staff"},
    "billing": {"Administrator", "Manager", "Cashier"},
    "reports": {"Administrator", "Manager"},
    "admin": {"Administrator"},
}


def require_role(module_key):
    allowed = ROLE_PERMISSIONS.get(module_key, ALL_ROLES)

    def decorator(view_func):
        @wraps(view_func)
        def wrapped(*args, **kwargs):
            if not session.get("user_id"):
                return redirect(url_for("login"))
            role = session.get("role", "Staff")
            if role not in allowed:
                flash(f"Access denied for role '{role}'.", "error")
                return redirect(url_for("dashboard.index"))
            return view_func(*args, **kwargs)

        return wrapped

    return decorator


def seed_sample_categories():
    conn = get_connection()
    cur = conn.cursor()
    for cat in ["Appetizers", "Main Dishes", "Drinks", "Desserts"]:
        try:
            cur.execute("INSERT OR IGNORE INTO categories (category_name) VALUES (?)", (cat,))
        except Exception:
            try:
                cur.execute(
                    "INSERT INTO categories (category_name) VALUES (?) ON CONFLICT DO NOTHING",
                    (cat,),
                )
            except Exception:
                pass
    conn.commit()
    conn.close()


def _parse_order_date(raw_val):
    s = str(raw_val or "").strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d"):
        try:
            return datetime.strptime(s[:26], fmt)
        except ValueError:
            continue
    if len(s) >= 10:
        try:
            return datetime.strptime(s[:10], "%Y-%m-%d")
        except ValueError:
            pass
    return None


def _format_report_date(created_str, fallback_date):
    dt = _parse_order_date(created_str)
    if dt:
        return f"{dt.strftime('%b')}. {dt.day}"
    fb_dt = _parse_order_date(fallback_date)
    if fb_dt:
        return f"{fb_dt.strftime('%b')}. {fb_dt.day}"
    return created_str[:10] if len(created_str) >= 10 else fallback_date


def _build_daily_sales_data(conn, selected_date):
    try:
        rows = conn.execute(
            """
            SELECT o.order_id, o.order_number, o.order_type, o.status, o.total_amount, o.created_at,
                   COALESCE(c.full_name, 'Walk-in Guest') AS customer_name,
                   COALESCE(p.payment_method, 'Cash') AS payment_method
            FROM orders o
            LEFT JOIN customers c ON o.customer_id = c.customer_id
            LEFT JOIN payments p ON p.payment_id = (
                SELECT MAX(p2.payment_id)
                FROM payments p2
                WHERE p2.order_id = o.order_id
            )
            WHERE o.status IN ('PAID', 'COMPLETED')
            ORDER BY o.order_id DESC
            """
        ).fetchall()
    except Exception:
        rows = conn.execute(
            """
            SELECT o.order_id, o.order_number, o.order_type, o.status, o.total_amount, o.created_at,
                   COALESCE(c.full_name, 'Walk-in Guest') AS customer_name,
                   'Cash' AS payment_method
            FROM orders o
            LEFT JOIN customers c ON o.customer_id = c.customer_id
            WHERE o.status IN ('PAID', 'COMPLETED')
            ORDER BY o.order_id DESC
            """
        ).fetchall()

    sales_rows = []
    daily_total_revenue = 0.0
    for r in rows:
        created_str = str(r["created_at"] or "")
        if selected_date and selected_date not in created_str:
            continue
        total_val = round(float(r["total_amount"] or 0.0), 2)
        daily_total_revenue = round(daily_total_revenue + total_val, 2)
        raw_ord_num = str(r["order_number"] or "").strip()
        order_label = raw_ord_num if raw_ord_num else str(r["order_id"])
        sales_rows.append({
            "order_id": r["order_id"],
            "order": order_label,
            "order_number": r["order_number"],
            "customer": r["customer_name"],
            "total": total_val,
            "payment": r["payment_method"] or "Cash",
            "date": _format_report_date(created_str, selected_date),
            "iso_date": created_str[:10] if len(created_str) >= 10 else selected_date,
        })
    return sales_rows, daily_total_revenue


def _resolve_db_path():
    db_path = app.config.get("DATABASE_PATH", "restaurant.db")
    if os.path.exists(db_path):
        return db_path
    for candidate in ("database/restaurant.db", "instance/restaurant.db", "velire.db", "app.db"):
        if os.path.exists(candidate):
            return candidate
    return db_path


def _customers_has_email(conn):
    try:
        cols = [row["name"] for row in conn.execute("PRAGMA table_info(customers)").fetchall()]
        return "email" in cols
    except Exception:
        return True


@app.route("/", methods=["GET", "POST"])
@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "").strip()
        if not username or not password:
            flash("Username and password are required.", "error")
            return render_template("auth/login.html")
        if username in DEFAULT_USERS and DEFAULT_USERS[username][0] == password:
            _, full_name, role = DEFAULT_USERS[username]
            session["user_id"] = username
            session["full_name"] = full_name
            session["role"] = role
            flash(f"Welcome to {app.config['RESTAURANT_NAME']}, {full_name}!", "info")
            return redirect(url_for("dashboard.index"))
        flash("Invalid username or password.", "error")
    return render_template("auth/login.html")


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/dashboard")
@require_role("dashboard")
def dashboard_index():
    now = datetime.now()
    today_str = now.strftime("%Y-%m-%d")

    conn = get_connection()
    all_orders = conn.execute(
        "SELECT order_id, status, total_amount, created_at FROM orders"
    ).fetchall()

    todays_orders = 0
    todays_sales = 0.0
    pending_orders = 0
    preparing_orders = 0
    completed_orders = 0
    status_counts = {}
    daily_sales_map = {}

    for o in all_orders:
        status = str(o["status"] or "PENDING").upper().strip()
        amt = round(float(o["total_amount"] or 0.0), 2)
        created_str = str(o["created_at"] or "")
        day_key = created_str[:10] if len(created_str) >= 10 else today_str

        status_counts[status] = status_counts.get(status, 0) + 1

        if status == "PENDING":
            pending_orders += 1
        elif status == "PREPARING":
            preparing_orders += 1
        elif status in ("PAID", "COMPLETED"):
            completed_orders += 1

        if today_str and today_str in created_str:
            todays_orders += 1
            if status in ("PAID", "COMPLETED"):
                todays_sales = round(todays_sales + amt, 2)

        if status in ("PAID", "COMPLETED") and day_key:
            daily_sales_map[day_key] = round(daily_sales_map.get(day_key, 0.0) + amt, 2)

    sorted_days = sorted(daily_sales_map.keys())[-7:]
    daily_chart_labels = sorted_days
    daily_chart_values = [daily_sales_map[d] for d in sorted_days]

    try:
        top_items_raw = conn.execute(
            """
            SELECT m.item_name,
                   COALESCE(SUM(oi.quantity), 0) AS quantity_sold,
                   COALESCE(SUM(oi.subtotal), 0.0) AS sales
            FROM order_items oi
            JOIN menu_items m ON oi.item_id = m.item_id
            JOIN orders o ON oi.order_id = o.order_id
            WHERE o.status IN ('PAID', 'COMPLETED')
            GROUP BY m.item_id, m.item_name
            ORDER BY sales DESC, quantity_sold DESC
            LIMIT 5
            """
        ).fetchall()
    except Exception:
        top_items_raw = []

    top_items = [
        {
            "item_name": r["item_name"],
            "quantity_sold": int(r["quantity_sold"] or 0),
            "sales": round(float(r["sales"] or 0.0), 2),
        }
        for r in (top_items_raw or [])
    ]

    try:
        category_sales_raw = conn.execute(
            """
            SELECT COALESCE(c.category_name, 'Uncategorized') AS category_name,
                   COALESCE(SUM(oi.subtotal), 0.0) AS sales
            FROM order_items oi
            JOIN menu_items m ON oi.item_id = m.item_id
            LEFT JOIN categories c ON m.category_id = c.category_id
            JOIN orders o ON oi.order_id = o.order_id
            WHERE o.status IN ('PAID', 'COMPLETED')
            GROUP BY c.category_id, c.category_name
            ORDER BY sales DESC
            """
        ).fetchall()
    except Exception:
        category_sales_raw = []

    category_sales = [
        {
            "category_name": r["category_name"],
            "sales": round(float(r["sales"] or 0.0), 2),
        }
        for r in (category_sales_raw or [])
    ]

    try:
        payment_methods_raw = conn.execute(
            """
            SELECT COALESCE(payment_method, 'Cash') AS payment_method,
                   COUNT(*) AS orders_count,
                   COALESCE(SUM(amount_paid), 0.0) AS total_paid
            FROM payments
            GROUP BY payment_method
            ORDER BY total_paid DESC
            """
        ).fetchall()
    except Exception:
        payment_methods_raw = []

    payment_methods = [
        {
            "payment_method": r["payment_method"],
            "orders_count": int(r["orders_count"] or 0),
            "total_paid": round(float(r["total_paid"] or 0.0), 2),
        }
        for r in (payment_methods_raw or [])
    ]

    recent_orders = conn.execute(
        """
        SELECT o.order_id, o.order_number, o.order_type, o.status, o.total_amount,
               COALESCE(c.full_name, 'Walk-in Guest') AS customer_name
        FROM orders o
        LEFT JOIN customers c ON o.customer_id = c.customer_id
        ORDER BY o.order_id DESC
        LIMIT 10
        """
    ).fetchall()
    conn.close()

    status_labels = list(status_counts.keys()) if status_counts else ["PENDING", "PREPARING", "PAID", "COMPLETED"]
    status_values = [status_counts.get(k, 0) for k in status_labels]

    return render_template(
        "dashboard.html",
        todays_orders=todays_orders,
        todays_sales=todays_sales,
        pending_orders=pending_orders,
        preparing_orders=preparing_orders,
        completed_orders=completed_orders,
        top_items=top_items,
        category_sales=category_sales,
        payment_methods=payment_methods,
        recent_orders=recent_orders,
        daily_chart_labels=daily_chart_labels,
        daily_chart_values=daily_chart_values,
        status_labels=status_labels,
        status_values=status_values,
    )


@app.route("/customers/list_customers", methods=["GET", "POST"])
@require_role("customers")
def list_customers():
    conn = get_connection()
    has_email = _customers_has_email(conn)

    if request.method == "POST":
        full_name = request.form.get("full_name", "").strip()
        phone = request.form.get("phone", "").strip()
        email = request.form.get("email", "").strip()
        if full_name:
            dup = conn.execute(
                "SELECT customer_id FROM customers WHERE LOWER(full_name) = LOWER(?) AND (? = '' OR phone = ?)",
                (full_name, phone, phone),
            ).fetchone()
            if dup:
                flash(f"Customer '{full_name}' already exists.", "error")
            else:
                if has_email:
                    conn.execute(
                        "INSERT INTO customers (full_name, phone, email) VALUES (?, ?, ?)",
                        (full_name, phone, email),
                    )
                else:
                    conn.execute(
                        "INSERT INTO customers (full_name, phone) VALUES (?, ?)",
                        (full_name, phone),
                    )
                conn.commit()
                flash(f"Added customer: {full_name}", "info")
        else:
            flash("Customer name is required.", "error")
        conn.close()
        return redirect(url_for("customers.list_customers"))

    q = request.args.get("q", "").strip()
    params = []
    if has_email:
        sql = "SELECT customer_id, full_name, phone, email FROM customers WHERE 1=1"
        if q:
            sql += " AND (LOWER(full_name) LIKE LOWER(?) OR LOWER(phone) LIKE LOWER(?) OR LOWER(COALESCE(email, '')) LIKE LOWER(?))"
            like_q = f"%{q}%"
            params.extend([like_q, like_q, like_q])
    else:
        sql = "SELECT customer_id, full_name, phone FROM customers WHERE 1=1"
        if q:
            sql += " AND (LOWER(full_name) LIKE LOWER(?) OR LOWER(phone) LIKE LOWER(?))"
            like_q = f"%{q}%"
            params.extend([like_q, like_q])

    sql += " ORDER BY customer_id DESC"
    customers = conn.execute(sql, params).fetchall()
    conn.close()
    return render_template("customers/list.html", customers=customers, q=q, has_email=has_email)


@app.route("/customers/<int:customer_id>/edit", methods=["GET", "POST"])
@require_role("customers")
def edit_customer(customer_id):
    conn = get_connection()
    has_email = _customers_has_email(conn)
    if has_email:
        customer = conn.execute(
            "SELECT customer_id, full_name, phone, email FROM customers WHERE customer_id = ?",
            (customer_id,),
        ).fetchone()
    else:
        customer = conn.execute(
            "SELECT customer_id, full_name, phone FROM customers WHERE customer_id = ?",
            (customer_id,),
        ).fetchone()

    if not customer:
        conn.close()
        flash("Customer not found.", "error")
        return redirect(url_for("customers.list_customers"))

    if request.method == "POST":
        full_name = request.form.get("full_name", "").strip()
        phone = request.form.get("phone", "").strip()
        email = request.form.get("email", "").strip()
        if not full_name:
            conn.close()
            flash("Customer name is required.", "error")
            return render_template("customers/edit.html", customer=customer, has_email=has_email)

        if has_email:
            conn.execute(
                "UPDATE customers SET full_name = ?, phone = ?, email = ? WHERE customer_id = ?",
                (full_name, phone, email, customer_id),
            )
        else:
            conn.execute(
                "UPDATE customers SET full_name = ?, phone = ? WHERE customer_id = ?",
                (full_name, phone, customer_id),
            )
        conn.commit()
        conn.close()
        flash(f"Updated customer: {full_name}", "info")
        return redirect(url_for("customers.list_customers"))

    conn.close()
    return render_template("customers/edit.html", customer=customer, has_email=has_email)


@app.route("/customers/<int:customer_id>/delete", methods=["POST"])
@require_role("customers")
def delete_customer(customer_id):
    conn = get_connection()
    row = conn.execute(
        "SELECT full_name FROM customers WHERE customer_id = ?",
        (customer_id,),
    ).fetchone()
    if row:
        try:
            conn.execute("DELETE FROM customers WHERE customer_id = ?", (customer_id,))
            conn.commit()
            flash(f"Deleted customer: {row['full_name']}", "info")
        except Exception:
            conn.rollback()
            flash(f"Cannot delete '{row['full_name']}' because they have linked orders.", "error")
    else:
        flash("Customer not found.", "error")
    conn.close()
    return redirect(url_for("customers.list_customers"))


@app.route("/menu/categories")
@require_role("menu")
def menu_categories():
    conn = get_connection()
    categories = conn.execute(
        """
        SELECT c.category_id, c.category_name, COUNT(m.item_id) AS item_count
        FROM categories c
        LEFT JOIN menu_items m ON c.category_id = m.category_id
        GROUP BY c.category_id, c.category_name
        ORDER BY c.category_name
        """
    ).fetchall()
    conn.close()
    return render_template("menu/categories.html", categories=categories)


@app.route("/menu/display")
@require_role("menu")
def menu_display():
    conn = get_connection()
    categories = conn.execute("SELECT * FROM categories ORDER BY category_name").fetchall()
    items = conn.execute(
        """
        SELECT m.item_id, m.item_name, m.price, m.is_available, c.category_name
        FROM menu_items m
        JOIN categories c ON m.category_id = c.category_id
        ORDER BY c.category_name, m.item_name
        """
    ).fetchall()
    conn.close()
    return render_template("menu/display.html", categories=categories, items=items)


@app.route("/menu/manage_items", methods=["GET", "POST"])
@require_role("menu")
def manage_items():
    conn = get_connection()
    if request.method == "POST":
        item_name = request.form.get("item_name", "").strip()
        category_id = request.form.get("category_id", "").strip()
        price_raw = request.form.get("price", "0").strip()
        is_available = 1 if request.form.get("is_available") == "1" else 0
        try:
            price = float(price_raw)
        except ValueError:
            price = -1.0
        if item_name and category_id and price >= 0:
            conn.execute(
                """
                INSERT INTO menu_items (category_id, item_name, price, is_available)
                VALUES (?, ?, ?, ?)
                """,
                (int(category_id), item_name, price, is_available),
            )
            conn.commit()
            flash(f"Added menu item: {item_name} (₱{price:.2f})", "info")
        else:
            flash("Please provide a valid item name, category, and non-negative price.", "error")
        conn.close()
        return redirect(url_for("menu.manage_items"))

    q = request.args.get("q", "").strip()
    availability = request.args.get("availability", "").strip()

    categories = conn.execute("SELECT * FROM categories ORDER BY category_name").fetchall()
    query = """
        SELECT m.item_id, m.item_name, m.price, m.is_available, c.category_name
        FROM menu_items m
        JOIN categories c ON m.category_id = c.category_id
        WHERE 1=1
    """
    params = []
    if q:
        query += " AND (LOWER(m.item_name) LIKE LOWER(?) OR LOWER(c.category_name) LIKE LOWER(?))"
        like_q = f"%{q}%"
        params.extend([like_q, like_q])
    if availability == "available":
        query += " AND m.is_available = 1"
    elif availability == "unavailable":
        query += " AND m.is_available = 0"
    query += " ORDER BY m.item_id DESC"

    items = conn.execute(query, params).fetchall()
    conn.close()
    return render_template(
        "menu/items.html",
        categories=categories,
        items=items,
        q=q,
        availability=availability,
    )


@app.route("/orders/cart/add", methods=["POST"])
@require_role("orders")
def cart_add():
    item_id_raw = request.form.get("item_id", "").strip()
    qty_raw = request.form.get("quantity", "").strip()
    try:
        item_id = int(item_id_raw)
    except (TypeError, ValueError):
        flash("Please select a valid menu item.", "error")
        return redirect(url_for("orders.new_order"))
    qty, qty_error = parse_positive_int(qty_raw)
    if qty_error:
        flash(qty_error, "error")
        return redirect(url_for("orders.new_order"))
    conn = get_connection()
    row = conn.execute(
        "SELECT item_id, item_name, price, is_available FROM menu_items WHERE item_id = ?",
        (item_id,),
    ).fetchone()
    conn.close()
    if not row:
        flash("Menu item does not exist.", "error")
        return redirect(url_for("orders.new_order"))
    if not row["is_available"]:
        flash(f"'{row['item_name']}' is currently unavailable and cannot be ordered.", "error")
        return redirect(url_for("orders.new_order"))
    cart = get_cart()
    key = str(row["item_id"])
    if key in cart:
        cart[key]["qty"] = int(cart[key].get("qty", 0)) + qty
        cart[key]["price"] = float(row["price"])
        cart[key]["name"] = row["item_name"]
        flash(f"Updated '{row['item_name']}' quantity in cart (+{qty}).", "info")
    else:
        cart[key] = {
            "item_id": int(row["item_id"]),
            "name": row["item_name"],
            "price": float(row["price"]),
            "qty": qty,
        }
        flash(f"Added {qty} x {row['item_name']} to cart.", "info")
    session["cart"] = cart
    session.modified = True
    return redirect(url_for("orders.new_order"))


@app.route("/menu/items/<int:item_id>/toggle", methods=["POST"])
@require_role("menu")
def toggle_menu_item_availability(item_id):
    conn = get_connection()
    row = conn.execute(
        "SELECT item_id, item_name, is_available FROM menu_items WHERE item_id = ?",
        (item_id,),
    ).fetchone()
    if row:
        new_status = 0 if row["is_available"] else 1
        conn.execute(
            "UPDATE menu_items SET is_available = ? WHERE item_id = ?",
            (new_status, item_id),
        )
        conn.commit()
        status_text = "Available" if new_status else "Unavailable"
        flash(f"Marked '{row['item_name']}' as {status_text}.", "info")
    else:
        flash("Menu item not found.", "error")
    conn.close()
    return redirect(request.referrer or url_for("menu.display"))


@app.route("/menu/items/<int:item_id>/edit", methods=["GET", "POST"])
@require_role("menu")
def edit_menu_item(item_id):
    conn = get_connection()
    item = conn.execute(
        "SELECT item_id, category_id, item_name, price, is_available FROM menu_items WHERE item_id = ?",
        (item_id,),
    ).fetchone()
    categories = conn.execute("SELECT * FROM categories ORDER BY category_name").fetchall()

    if not item:
        conn.close()
        flash("Menu item not found.", "error")
        return redirect(url_for("menu.display"))

    if request.method == "POST":
        item_name = request.form.get("item_name", "").strip()
        category_id_raw = request.form.get("category_id", "").strip()
        price_raw = request.form.get("price", "").strip()
        is_available = 1 if request.form.get("is_available") == "1" else 0

        try:
            category_id = int(category_id_raw)
            price = float(price_raw)
            if not item_name or price < 0:
                raise ValueError("Invalid menu item fields")
        except (TypeError, ValueError):
            conn.close()
            flash("Please enter a valid item name, category, and non-negative price.", "error")
            return render_template("menu/edit.html", item=item, categories=categories)

        conn.execute(
            """
            UPDATE menu_items
            SET category_id = ?, item_name = ?, price = ?, is_available = ?
            WHERE item_id = ?
            """,
            (category_id, item_name, price, is_available, item_id),
        )
        conn.commit()
        conn.close()
        flash(f"Updated '{item_name}' (₱{price:.2f}).", "info")
        return redirect(url_for("menu.display"))

    conn.close()
    return render_template("menu/edit.html", item=item, categories=categories)


@app.route("/menu/items/<int:item_id>/delete", methods=["POST"])
@require_role("menu")
def delete_menu_item(item_id):
    conn = get_connection()
    row = conn.execute(
        "SELECT item_name FROM menu_items WHERE item_id = ?",
        (item_id,),
    ).fetchone()
    if row:
        try:
            conn.execute("DELETE FROM menu_items WHERE item_id = ?", (item_id,))
            conn.commit()
            flash(f"Deleted menu item '{row['item_name']}'.", "info")
        except Exception:
            conn.rollback()
            flash(f"Cannot delete '{row['item_name']}' because it is linked to existing orders. Mark it Unavailable instead.", "error")
    else:
        flash("Menu item not found.", "error")
    conn.close()
    return redirect(request.referrer or url_for("menu.display"))


@app.route("/orders/cart/update", methods=["POST"])
@require_role("orders")
def cart_update():
    item_id = request.form.get("item_id", "").strip()
    qty_raw = request.form.get("quantity", "").strip()
    qty, qty_error = parse_positive_int(qty_raw)
    if qty_error:
        flash(qty_error, "error")
        return redirect(url_for("orders.new_order"))
    cart = get_cart()
    if item_id not in cart:
        flash("Item not found in cart.", "error")
        return redirect(url_for("orders.new_order"))
    cart[item_id]["qty"] = qty
    session["cart"] = cart
    session.modified = True
    flash(f"Updated quantity for {cart[item_id].get('name', 'item')} to {qty}.", "info")
    return redirect(url_for("orders.new_order"))


@app.route("/orders/cart/remove/<item_id>", methods=["POST"])
@require_role("orders")
def cart_remove(item_id):
    cart = get_cart()
    if item_id in cart:
        removed_name = cart.pop(item_id).get("name", "Item")
        session["cart"] = cart
        session.modified = True
        flash(f"Removed {removed_name} from cart.", "info")
    return redirect(url_for("orders.new_order"))


@app.route("/orders/cart/clear", methods=["POST"])
@require_role("orders")
def cart_clear():
    session["cart"] = {}
    session.modified = True
    flash("Cleared all items from cart.", "info")
    return redirect(url_for("orders.new_order"))


@app.route("/orders/new_order", methods=["GET", "POST"])
@require_role("orders")
def new_order():
    conn = get_connection()
    cart = get_cart()
    cart_items, total_qty, grand_total = get_cart_summary(cart)
    if request.method == "POST":
        if not cart_items:
            conn.close()
            flash("Cannot place an empty order. Add at least one item to the cart.", "error")
            return redirect(url_for("orders.new_order"))
        customer_id_raw = request.form.get("customer_id", "").strip()
        customer_id = None
        if customer_id_raw:
            try:
                parsed_cid = int(customer_id_raw)
            except ValueError:
                conn.close()
                flash("Invalid customer selection.", "error")
                return redirect(url_for("orders.new_order"))
            cust_row = conn.execute(
                "SELECT customer_id FROM customers WHERE customer_id = ?", (parsed_cid,)
            ).fetchone()
            if not cust_row:
                conn.close()
                flash("Selected customer does not exist.", "error")
                return redirect(url_for("orders.new_order"))
            customer_id = parsed_cid
        merged_cart = {}
        for entry in cart_items:
            try:
                parsed_iid = int(entry["item_id"])
            except (TypeError, ValueError):
                conn.close()
                flash("Invalid menu item found in cart.", "error")
                return redirect(url_for("orders.new_order"))
            qty, qty_error = parse_positive_int(entry["qty"])
            if qty_error:
                conn.close()
                flash(f"Invalid quantity for '{entry['name']}': {qty_error}", "error")
                return redirect(url_for("orders.new_order"))
            if parsed_iid in merged_cart:
                merged_cart[parsed_iid] += qty
            else:
                merged_cart[parsed_iid] = qty
        validated_items = []
        for item_id_val, qty in merged_cart.items():
            db_item = conn.execute(
                "SELECT item_id, item_name, price, is_available FROM menu_items WHERE item_id = ?",
                (item_id_val,),
            ).fetchone()
            if not db_item:
                conn.close()
                flash(f"Menu item #{item_id_val} no longer exists.", "error")
                return redirect(url_for("orders.new_order"))
            if not db_item["is_available"]:
                conn.close()
                flash(f"'{db_item['item_name']}' is currently unavailable. Remove it before placing the order.", "error")
                return redirect(url_for("orders.new_order"))
            unit_price = float(db_item["price"])
            subtotal = round(unit_price * qty, 2)
            validated_items.append({
                "item_id": int(db_item["item_id"]),
                "qty": qty,
                "unit_price": unit_price,
                "subtotal": subtotal,
            })
        final_total = round(sum(i["subtotal"] for i in validated_items), 2)
        final_qty = sum(i["qty"] for i in validated_items)
        order_type = request.form.get("order_type", "Dine-In").strip() or "Dine-In"
        order_number = f"ORD-{datetime.now().strftime('%Y%m%d%H%M%S')}"
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO orders (order_number, customer_id, order_type, status, total_amount)
            VALUES (?, ?, ?, 'PENDING', ?)
            """,
            (order_number, customer_id, order_type, final_total),
        )
        new_order_id = cur.lastrowid
        for entry in validated_items:
            try:
                cur.execute(
                    """
                    INSERT INTO order_items (order_id, item_id, quantity, unit_price, subtotal)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        new_order_id,
                        entry["item_id"],
                        entry["qty"],
                        entry["unit_price"],
                        entry["subtotal"],
                    ),
                )
            except Exception:
                pass
        conn.commit()
        conn.close()
        session["cart"] = {}
        session.modified = True
        flash(f"Created order {order_number} ({final_qty} items, ₱{final_total:.2f})!", "info")
        return redirect(url_for("orders.list_orders"))
    customers = conn.execute("SELECT * FROM customers ORDER BY full_name").fetchall()
    categories = conn.execute("SELECT category_id, category_name FROM categories ORDER BY category_name").fetchall()
    items = conn.execute(
        """
        SELECT m.item_id, m.category_id, m.item_name, m.price, m.is_available,
               COALESCE(c.category_name, 'Uncategorized') AS category_name
        FROM menu_items m
        LEFT JOIN categories c ON m.category_id = c.category_id
        WHERE m.is_available = 1
        ORDER BY c.category_name, m.item_name
        """
    ).fetchall()
    conn.close()
    return render_template(
        "orders/new.html",
        customers=customers,
        categories=categories,
        items=items,
        cart_items=cart_items,
        total_qty=total_qty,
        grand_total=grand_total,
    )


@app.route("/orders/list_orders")
@require_role("orders")
def list_orders():
    conn = get_connection()
    orders = conn.execute(
        """
        SELECT o.order_id, o.order_number, o.order_type, o.status, o.total_amount, o.created_at,
               COALESCE(c.full_name, 'Walk-in Guest') AS customer_name
        FROM orders o
        LEFT JOIN customers c ON o.customer_id = c.customer_id
        ORDER BY o.order_id DESC
        """
    ).fetchall()
    conn.close()
    return render_template("orders/list.html", orders=orders)


@app.route("/orders/<int:order_id>", methods=["GET", "POST"])
@require_role("orders")
def order_detail(order_id):
    conn = get_connection()
    if request.method == "POST":
        new_status = request.form.get("status", "").strip()
        if new_status in ("PENDING", "SENT TO KITCHEN", "PREPARING", "READY", "COMPLETED", "SERVED", "PAID", "CANCELLED"):
            conn.execute("UPDATE orders SET status = ? WHERE order_id = ?", (new_status, order_id))
            conn.commit()
            flash(f"Order status updated to {new_status}.", "info")
    order = conn.execute(
        """
        SELECT o.*, COALESCE(c.full_name, 'Walk-in Guest') AS customer_name, c.phone
        FROM orders o
        LEFT JOIN customers c ON o.customer_id = c.customer_id
        WHERE o.order_id = ?
        """,
        (order_id,),
    ).fetchone()
    order_items = []
    try:
        order_items = conn.execute(
            """
            SELECT oi.*, m.item_name
            FROM order_items oi
            JOIN menu_items m ON oi.item_id = m.item_id
            WHERE oi.order_id = ?
            """,
            (order_id,),
        ).fetchall()
    except Exception:
        order_items = []
    conn.close()
    return render_template("orders/detail.html", order=order, order_items=order_items, order_id=order_id)


@app.route("/kitchen/display", methods=["GET", "POST"])
@require_role("kitchen")
def kitchen_display():
    conn = get_connection()
    if request.method == "POST":
        order_id = request.form.get("order_id")
        next_status = request.form.get("status")
        if order_id and next_status in ("PENDING", "SENT TO KITCHEN", "PREPARING", "READY", "COMPLETED"):
            conn.execute("UPDATE orders SET status = ? WHERE order_id = ?", (next_status, int(order_id)))
            conn.commit()
            flash(f"Kitchen order #{order_id} marked as {next_status}.", "info")
    rows = conn.execute(
        """
        SELECT o.order_id, o.order_number, o.order_type, o.status, o.total_amount, o.created_at,
               COALESCE(c.full_name, 'Walk-in Guest') AS customer_name
        FROM orders o
        LEFT JOIN customers c ON o.customer_id = c.customer_id
        WHERE o.status IN ('PENDING', 'SENT TO KITCHEN', 'PREPARING', 'READY')
        ORDER BY o.order_id ASC
        """
    ).fetchall()
    kitchen_orders = []
    for r in rows:
        order_dict = dict(r)
        try:
            items = conn.execute(
                """
                SELECT oi.quantity, m.item_name
                FROM order_items oi
                JOIN menu_items m ON oi.item_id = m.item_id
                WHERE oi.order_id = ?
                """,
                (r["order_id"],),
            ).fetchall()
        except Exception:
            items = []
        order_dict["items"] = items
        kitchen_orders.append(order_dict)
    conn.close()
    return render_template("kitchen/display.html", orders=kitchen_orders)


@app.route("/billing/checkout/<int:order_id>", methods=["GET", "POST"])
@require_role("billing")
def billing_checkout(order_id):
    conn = get_connection()
    order = conn.execute(
        """
        SELECT o.*, COALESCE(c.full_name, 'Walk-in Guest') AS customer_name
        FROM orders o
        LEFT JOIN customers c ON o.customer_id = c.customer_id
        WHERE o.order_id = ?
        """,
        (order_id,),
    ).fetchone()
    if not order:
        conn.close()
        flash("Order not found.", "error")
        return redirect(url_for("orders.list_orders"))

    base_total = round(float(order["total_amount"] or 0.0), 2)
    amount_due = base_total
    amount_paid = amount_due
    change = 0.0
    balance = 0.0

    if request.method == "POST":
        discount_raw = request.form.get("discount", "0").strip()
        extra_raw = request.form.get("other_charges", "0").strip()
        try:
            discount = max(round(float(discount_raw or 0.0), 2), 0.0)
            other_charges = max(round(float(extra_raw or 0.0), 2), 0.0)
        except (TypeError, ValueError):
            conn.close()
            flash("Discount and additional charges must be valid numbers.", "error")
            return redirect(url_for("billing.checkout", order_id=order_id))

        amount_due = max(round(base_total - discount + other_charges, 2), 0.0)
        payment_method = request.form.get("payment_method", "Cash").strip() or "Cash"
        paid_raw = request.form.get("amount_paid", "").strip()
        try:
            amount_paid = round(float(paid_raw), 2)
        except (TypeError, ValueError):
            conn.close()
            flash("Please enter a valid payment amount.", "error")
            return redirect(url_for("billing.checkout", order_id=order_id))
        if amount_paid < 0:
            conn.close()
            flash("Amount paid cannot be negative.", "error")
            return redirect(url_for("billing.checkout", order_id=order_id))
        if amount_paid < amount_due:
            balance = round(amount_due - amount_paid, 2)
            conn.close()
            flash(
                f"Insufficient payment. Amount Due: ₱{amount_due:.2f}, Paid: ₱{amount_paid:.2f}, Remaining Balance: ₱{balance:.2f}.",
                "error",
            )
            return redirect(url_for("billing.checkout", order_id=order_id))
        change = round(amount_paid - amount_due, 2)
        balance = 0.0
        receipt_number = f"RCP-{datetime.now().strftime('%Y%m%d%H%M%S')}-{order_id}"
        conn.execute("UPDATE orders SET status = 'PAID' WHERE order_id = ?", (order_id,))
        try:
            conn.execute(
                """
                INSERT INTO payments (order_id, amount_paid, payment_method, receipt_number, change_amount, balance_amount)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (order_id, amount_paid, payment_method, receipt_number, change, balance),
            )
        except Exception:
            try:
                conn.execute(
                    """
                    INSERT INTO payments (order_id, amount_paid, payment_method)
                    VALUES (?, ?, ?)
                    """,
                    (order_id, amount_paid, payment_method),
                )
            except Exception:
                pass
        conn.commit()
        conn.close()
        flash(
            f"Paid ₱{amount_paid:.2f} via {payment_method} for {order['order_number']} | Receipt: {receipt_number} | Change: ₱{change:.2f} | Balance: ₱{balance:.2f}",
            "info",
        )
        return redirect(url_for("billing.receipt", order_id=order_id))
    conn.close()
    return render_template(
        "billing/checkout.html",
        order=order,
        order_id=order_id,
        amount_due=amount_due,
        amount_paid=amount_paid,
        change=change,
        balance=balance,
    )


@app.route("/billing/receipt/<int:order_id>")
@require_role("billing")
def billing_receipt(order_id):
    conn = get_connection()
    order = conn.execute(
        """
        SELECT o.*, COALESCE(c.full_name, 'Walk-in Guest') AS customer_name
        FROM orders o
        LEFT JOIN customers c ON o.customer_id = c.customer_id
        WHERE o.order_id = ?
        """,
        (order_id,),
    ).fetchone()
    items = []
    try:
        items = conn.execute(
            """
            SELECT oi.quantity, oi.unit_price, oi.subtotal, m.item_name
            FROM order_items oi
            JOIN menu_items m ON oi.item_id = m.item_id
            WHERE oi.order_id = ?
            """,
            (order_id,),
        ).fetchall()
    except Exception:
        items = []
    payment = None
    try:
        payment = conn.execute(
            """
            SELECT * FROM payments
            WHERE order_id = ?
            ORDER BY payment_id DESC
            LIMIT 1
            """,
            (order_id,),
        ).fetchone()
    except Exception:
        payment = None
    conn.close()
    total_amount = round(float(order["total_amount"]), 2) if order else 0.0
    amount_paid = (
        round(float(payment["amount_paid"]), 2)
        if payment and payment["amount_paid"] is not None
        else total_amount
    )
    change_amount = (
        round(float(payment["change_amount"]), 2)
        if payment and "change_amount" in payment.keys() and payment["change_amount"] is not None
        else round(max(amount_paid - total_amount, 0.0), 2)
    )
    receipt_number = (
        payment["receipt_number"]
        if payment and "receipt_number" in payment.keys() and payment["receipt_number"]
        else f"RCP-{order_id:06d}"
    )
    payment_method = payment["payment_method"] if payment and payment["payment_method"] else "Cash"
    return render_template(
        "billing/receipt.html",
        order=order,
        items=items,
        receipt_number=receipt_number,
        payment_method=payment_method,
        total_amount=total_amount,
        amount_paid=amount_paid,
        change_amount=change_amount,
    )


@app.route("/billing/receipt_history")
@require_role("billing")
def billing_receipt_history():
    receipt_no = request.args.get("receipt_no", "").strip()
    order_no = request.args.get("order_no", "").strip()
    customer_q = request.args.get("customer", "").strip()
    date_q = request.args.get("date", "").strip()
    conn = get_connection()
    try:
        rows = conn.execute(
            """
            SELECT o.order_id, o.order_number, o.order_type, o.status, o.total_amount, o.created_at,
                   COALESCE(c.full_name, 'Walk-in Guest') AS customer_name,
                   p.receipt_number,
                   p.payment_method,
                   p.amount_paid,
                   p.change_amount
            FROM orders o
            LEFT JOIN customers c ON o.customer_id = c.customer_id
            LEFT JOIN payments p ON p.payment_id = (
                SELECT MAX(p2.payment_id)
                FROM payments p2
                WHERE p2.order_id = o.order_id
            )
            WHERE o.status = 'PAID'
            ORDER BY o.order_id DESC
            """
        ).fetchall()
    except Exception:
        rows = conn.execute(
            """
            SELECT o.order_id, o.order_number, o.order_type, o.status, o.total_amount, o.created_at,
                   COALESCE(c.full_name, 'Walk-in Guest') AS customer_name,
                   NULL AS receipt_number,
                   'Cash' AS payment_method,
                   o.total_amount AS amount_paid,
                   0.0 AS change_amount
            FROM orders o
            LEFT JOIN customers c ON o.customer_id = c.customer_id
            WHERE o.status = 'PAID'
            ORDER BY o.order_id DESC
            """
        ).fetchall()
    conn.close()
    receipts = []
    for r in rows:
        rec_num = (
            r["receipt_number"]
            if "receipt_number" in r.keys() and r["receipt_number"]
            else f"RCP-{r['order_id']:06d}"
        )
        ord_num = str(r["order_number"] or "")
        cust_name = str(r["customer_name"] or "")
        created_str = str(r["created_at"] or "")
        if receipt_no and receipt_no.lower() not in rec_num.lower():
            continue
        if order_no and order_no.lower() not in ord_num.lower():
            continue
        if customer_q and customer_q.lower() not in cust_name.lower():
            continue
        if date_q and date_q not in created_str:
            continue
        item = dict(r)
        item["display_receipt_number"] = rec_num
        receipts.append(item)
    return render_template(
        "billing/receipts.html",
        receipts=receipts,
        receipt_no=receipt_no,
        order_no=order_no,
        customer_q=customer_q,
        date_q=date_q,
    )


@app.route("/reports/index")
@require_role("reports")
def reports_index():
    selected_date = request.args.get("date", "").strip()
    if not selected_date:
        selected_date = datetime.now().strftime("%Y-%m-%d")

    conn = get_connection()
    total_orders = conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
    paid_orders = conn.execute("SELECT COUNT(*) FROM orders WHERE status = 'PAID'").fetchone()[0]
    total_revenue = conn.execute(
        "SELECT COALESCE(SUM(total_amount), 0.0) FROM orders WHERE status = 'PAID'"
    ).fetchone()[0]
    pending_revenue = conn.execute(
        "SELECT COALESCE(SUM(total_amount), 0.0) FROM orders WHERE status != 'PAID'"
    ).fetchone()[0]
    orders_by_type = conn.execute(
        """
        SELECT order_type, COUNT(*) AS count, COALESCE(SUM(total_amount), 0.0) AS revenue
        FROM orders
        GROUP BY order_type
        ORDER BY revenue DESC
        """
    ).fetchall()
    orders_by_status = conn.execute(
        """
        SELECT status, COUNT(*) AS count, COALESCE(SUM(total_amount), 0.0) AS total
        FROM orders
        GROUP BY status
        ORDER BY count DESC
        """
    ).fetchall()

    sales_rows, daily_total_revenue = _build_daily_sales_data(conn, selected_date)
    conn.close()

    return render_template(
        "reports/index.html",
        total_orders=total_orders,
        paid_orders=paid_orders,
        total_revenue=total_revenue,
        pending_revenue=pending_revenue,
        orders_by_type=orders_by_type,
        orders_by_status=orders_by_status,
        selected_date=selected_date,
        sales_rows=sales_rows,
        daily_total_revenue=daily_total_revenue,
    )


@app.route("/reports/daily_sales")
@require_role("reports")
def reports_daily_sales():
    selected_date = request.args.get("date", "").strip()
    if not selected_date:
        selected_date = datetime.now().strftime("%Y-%m-%d")
    conn = get_connection()
    sales_rows, daily_total_revenue = _build_daily_sales_data(conn, selected_date)
    conn.close()
    return render_template(
        "reports/daily_sales.html",
        selected_date=selected_date,
        sales_rows=sales_rows,
        daily_total_revenue=daily_total_revenue,
    )


@app.route("/reports/menu_item_sales")
@require_role("reports")
def reports_menu_item_sales():
    conn = get_connection()
    rows = conn.execute(
        """
        SELECT m.item_id,
               m.item_name,
               COALESCE(SUM(oi.quantity), 0) AS quantity_sold,
               COALESCE(SUM(oi.subtotal), 0.0) AS sales_amount
        FROM order_items oi
        JOIN menu_items m ON oi.item_id = m.item_id
        JOIN orders o ON oi.order_id = o.order_id
        WHERE o.status = 'PAID'
        GROUP BY m.item_id, m.item_name
        ORDER BY sales_amount DESC, quantity_sold DESC, m.item_name ASC
        """
    ).fetchall()
    conn.close()
    menu_sales = []
    total_qty_sold = 0
    total_menu_sales = 0.0
    for r in rows:
        qty = int(r["quantity_sold"] or 0)
        sales = round(float(r["sales_amount"] or 0.0), 2)
        total_qty_sold += qty
        total_menu_sales = round(total_menu_sales + sales, 2)
        menu_sales.append({
            "item_id": r["item_id"],
            "menu_item": r["item_name"],
            "quantity_sold": qty,
            "sales": sales,
        })
    return render_template(
        "reports/menu_item_sales.html",
        menu_sales=menu_sales,
        total_qty_sold=total_qty_sold,
        total_menu_sales=total_menu_sales,
    )


@app.route("/reports/summary")
@require_role("reports")
def reports_summary():
    now = datetime.now()
    today_str = now.strftime("%Y-%m-%d")
    week_start = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    month_prefix = now.strftime("%Y-%m")
    conn = get_connection()
    try:
        paid_orders_rows = conn.execute(
            """
            SELECT o.order_id, o.order_number, o.total_amount, o.created_at,
                   COALESCE(p.payment_method, 'Cash') AS payment_method
            FROM orders o
            LEFT JOIN payments p ON p.payment_id = (
                SELECT MAX(p2.payment_id)
                FROM payments p2
                WHERE p2.order_id = o.order_id
            )
            WHERE o.status = 'PAID'
            ORDER BY o.order_id DESC
            """
        ).fetchall()
    except Exception:
        paid_orders_rows = conn.execute(
            """
            SELECT o.order_id, o.order_number, o.total_amount, o.created_at,
                   'Cash' AS payment_method
            FROM orders o
            WHERE o.status = 'PAID'
            ORDER BY o.order_id DESC
            """
        ).fetchall()
    daily_sales = 0.0
    daily_orders = 0
    weekly_sales = 0.0
    weekly_orders = 0
    monthly_sales = 0.0
    monthly_orders = 0
    total_paid_sales = 0.0
    paid_order_count = 0
    payment_map = {}
    for r in paid_orders_rows:
        amt = round(float(r["total_amount"] or 0.0), 2)
        created_str = str(r["created_at"] or "")
        dt = _parse_order_date(created_str)
        pm = str(r["payment_method"] or "Cash").strip() or "Cash"
        total_paid_sales = round(total_paid_sales + amt, 2)
        paid_order_count += 1
        if today_str and today_str in created_str:
            daily_sales = round(daily_sales + amt, 2)
            daily_orders += 1
        if dt and dt >= week_start:
            weekly_sales = round(weekly_sales + amt, 2)
            weekly_orders += 1
        if month_prefix and month_prefix in created_str:
            monthly_sales = round(monthly_sales + amt, 2)
            monthly_orders += 1
        if pm not in payment_map:
            payment_map[pm] = {"payment_method": pm, "orders": 0, "sales": 0.0}
        payment_map[pm]["orders"] += 1
        payment_map[pm]["sales"] = round(payment_map[pm]["sales"] + amt, 2)
    avg_order_value = round(total_paid_sales / paid_order_count, 2) if paid_order_count > 0 else 0.0
    menu_item_rows = conn.execute(
        """
        SELECT m.item_name,
               COALESCE(SUM(oi.quantity), 0) AS quantity_sold,
               COALESCE(SUM(oi.subtotal), 0.0) AS sales
        FROM order_items oi
        JOIN menu_items m ON oi.item_id = m.item_id
        JOIN orders o ON oi.order_id = o.order_id
        WHERE o.status = 'PAID'
        GROUP BY m.item_id, m.item_name
        ORDER BY sales DESC, quantity_sold DESC, m.item_name ASC
        """
    ).fetchall()
    category_rows = conn.execute(
        """
        SELECT COALESCE(c.category_name, 'Uncategorized') AS category_name,
               COALESCE(SUM(oi.quantity), 0) AS quantity_sold,
               COALESCE(SUM(oi.subtotal), 0.0) AS sales
        FROM order_items oi
        JOIN menu_items m ON oi.item_id = m.item_id
        LEFT JOIN categories c ON m.category_id = c.category_id
        JOIN orders o ON oi.order_id = o.order_id
        WHERE o.status = 'PAID'
        GROUP BY c.category_id, c.category_name
        ORDER BY sales DESC, category_name ASC
        """
    ).fetchall()
    conn.close()
    payment_summary = sorted(payment_map.values(), key=lambda x: x["sales"], reverse=True)
    return render_template(
        "reports/summary.html",
        today_str=today_str,
        month_prefix=month_prefix,
        daily_sales=daily_sales,
        daily_orders=daily_orders,
        weekly_sales=weekly_sales,
        weekly_orders=weekly_orders,
        monthly_sales=monthly_sales,
        monthly_orders=monthly_orders,
        total_paid_sales=total_paid_sales,
        paid_order_count=paid_order_count,
        avg_order_value=avg_order_value,
        menu_item_sales=menu_item_rows,
        category_sales=category_rows,
        payment_summary=payment_summary,
    )


@app.route("/admin/users", methods=["GET", "POST"])
@require_role("admin")
def admin_users():
    if request.method == "POST":
        username = request.form.get("username", "").strip().lower()
        password = request.form.get("password", "").strip()
        full_name = request.form.get("full_name", "").strip()
        role = request.form.get("role", "Staff").strip()
        if role not in ALL_ROLES:
            role = "Staff"
        if username and password and full_name:
            DEFAULT_USERS[username] = (password, full_name, role)
            flash(f"Saved user account: {full_name} ({username}) [{role}]", "info")
        else:
            flash("All fields are required to add/update a user.", "error")
    return render_template("admin/users.html", users=DEFAULT_USERS)


@app.route("/admin/backup", methods=["GET", "POST"])
@require_role("admin")
def admin_backup():
    db_path = _resolve_db_path()
    backup_dir = "backups"
    os.makedirs(backup_dir, exist_ok=True)
    if request.method == "POST":
        action = request.form.get("action", "create")
        if action == "restore":
            backup_name = os.path.basename(request.form.get("backup_file", "").strip())
            restore_source = os.path.join(backup_dir, backup_name)
            if backup_name and os.path.exists(restore_source):
                os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)
                shutil.copy2(restore_source, db_path)
                flash(f"Restored database from backup: {backup_name}", "info")
            else:
                flash("Selected backup file was not found.", "error")
        elif os.path.exists(db_path):
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            backup_file = os.path.join(backup_dir, f"backup_{timestamp}.db")
            shutil.copy2(db_path, backup_file)
            if action == "download":
                return send_file(backup_file, as_attachment=True)
            flash(f"Backup created: {backup_file}", "info")
        else:
            flash("Database file not found to back up.", "error")
    backups = sorted(os.listdir(backup_dir), reverse=True) if os.path.exists(backup_dir) else []
    return render_template("admin/backup.html", backups=backups, db_path=db_path)


app.add_url_rule("/login", endpoint="auth.login", view_func=login, methods=["GET", "POST"])
app.add_url_rule("/logout", endpoint="auth.logout", view_func=logout)
app.add_url_rule("/dashboard", endpoint="dashboard.index", view_func=dashboard_index)
app.add_url_rule("/customers/list_customers", endpoint="customers.list_customers", view_func=list_customers, methods=["GET", "POST"])
app.add_url_rule("/customers/<int:customer_id>/edit", endpoint="customers.edit_customer", view_func=edit_customer, methods=["GET", "POST"])
app.add_url_rule("/customers/<int:customer_id>/delete", endpoint="customers.delete_customer", view_func=delete_customer, methods=["POST"])
app.add_url_rule("/menu/categories", endpoint="menu.categories", view_func=menu_categories)
app.add_url_rule("/menu/display", endpoint="menu.display", view_func=menu_display)
app.add_url_rule("/menu/manage_items", endpoint="menu.manage_items", view_func=manage_items, methods=["GET", "POST"])
app.add_url_rule("/menu/items/<int:item_id>/toggle", endpoint="menu.toggle_item", view_func=toggle_menu_item_availability, methods=["POST"])
app.add_url_rule("/menu/items/<int:item_id>/edit", endpoint="menu.edit_item", view_func=edit_menu_item, methods=["GET", "POST"])
app.add_url_rule("/menu/items/<int:item_id>/delete", endpoint="menu.delete_item", view_func=delete_menu_item, methods=["POST"])
app.add_url_rule("/orders/cart/add", endpoint="orders.cart_add", view_func=cart_add, methods=["POST"])
app.add_url_rule("/orders/cart/update", endpoint="orders.cart_update", view_func=cart_update, methods=["POST"])
app.add_url_rule("/orders/cart/remove/<item_id>", endpoint="orders.cart_remove", view_func=cart_remove, methods=["POST"])
app.add_url_rule("/orders/cart/clear", endpoint="orders.cart_clear", view_func=cart_clear, methods=["POST"])
app.add_url_rule("/orders/new_order", endpoint="orders.new_order", view_func=new_order, methods=["GET", "POST"])
app.add_url_rule("/orders/list_orders", endpoint="orders.list_orders", view_func=list_orders)
app.add_url_rule("/orders/<int:order_id>", endpoint="orders.detail", view_func=order_detail, methods=["GET", "POST"])
app.add_url_rule("/kitchen/display", endpoint="kitchen.display", view_func=kitchen_display, methods=["GET", "POST"])
app.add_url_rule("/billing/checkout/<int:order_id>", endpoint="billing.checkout", view_func=billing_checkout, methods=["GET", "POST"])
app.add_url_rule("/billing/receipt/<int:order_id>", endpoint="billing.receipt", view_func=billing_receipt)
app.add_url_rule("/billing/receipt_history", endpoint="billing.receipt_history", view_func=billing_receipt_history)
app.add_url_rule("/reports/index", endpoint="reports.index", view_func=reports_index)
app.add_url_rule("/reports/daily_sales", endpoint="reports.daily_sales", view_func=reports_daily_sales)
app.add_url_rule("/reports/menu_item_sales", endpoint="reports.menu_item_sales", view_func=reports_menu_item_sales)
app.add_url_rule("/reports/summary", endpoint="reports.summary", view_func=reports_summary)
app.add_url_rule("/admin/users", endpoint="admin.users", view_func=admin_users, methods=["GET", "POST"])
app.add_url_rule("/admin/backup", endpoint="admin.backup", view_func=admin_backup, methods=["GET", "POST"])


def ensure_payment_receipt_columns():
    conn = get_connection()
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS order_items (
                order_item_id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id INTEGER NOT NULL,
                item_id INTEGER NOT NULL,
                quantity INTEGER NOT NULL DEFAULT 1,
                unit_price REAL NOT NULL DEFAULT 0.0,
                subtotal REAL NOT NULL DEFAULT 0.0
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS payments (
                payment_id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id INTEGER NOT NULL,
                amount_paid REAL NOT NULL DEFAULT 0.0,
                payment_method TEXT DEFAULT 'Cash',
                receipt_number TEXT,
                change_amount REAL DEFAULT 0.0,
                balance_amount REAL DEFAULT 0.0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        cols = {row[1] for row in conn.execute("PRAGMA table_info(payments)").fetchall()}
        if "receipt_number" not in cols:
            conn.execute("ALTER TABLE payments ADD COLUMN receipt_number TEXT")
        if "change_amount" not in cols:
            conn.execute("ALTER TABLE payments ADD COLUMN change_amount REAL DEFAULT 0.0")
        if "balance_amount" not in cols:
            conn.execute("ALTER TABLE payments ADD COLUMN balance_amount REAL DEFAULT 0.0")
        conn.commit()
    except Exception:
        pass
    conn.close()


if __name__ == "__main__":
    init_db()
    ensure_payment_receipt_columns()
    seed_sample_categories()
    debug_mode = os.environ.get("FLASK_DEBUG", "1").strip().lower() in ("1", "true", "yes")
    host = os.environ.get("FLASK_HOST", "127.0.0.1").strip() or "127.0.0.1"
    port = int(os.environ.get("FLASK_PORT", "5000"))
    app.run(host=host, port=port, debug=debug_mode)