from datetime import datetime
from flask import Flask, render_template, request, redirect, url_for, session, flash
from config import Config
from models.db import get_connection, init_db

app = Flask(__name__, template_folder="views", static_folder="static")
app.config.from_object(Config)


@app.context_processor
def inject_globals():
    return {
        "restaurant_name": app.config["RESTAURANT_NAME"],
        "theme_primary": app.config["THEME_PRIMARY"],
        "theme_secondary": app.config["THEME_SECONDARY"],
    }


DEFAULT_USERS = {
    "admin": ("admin123", "System Administrator", "Administrator"),
    "manager": ("manager123", "Store Manager", "Manager"),
    "cashier": ("cashier123", "Front Cashier", "Cashier"),
    "kitchen": ("kitchen123", "Kitchen Crew", "Kitchen Staff"),
    "staff": ("staff123", "Service Staff", "Staff"),
}


def seed_sample_categories():
    conn = get_connection()
    cur = conn.cursor()
    for cat in ["Main Dishes", "Drinks", "Desserts"]:
        cur.execute("INSERT OR IGNORE INTO categories (category_name) VALUES (?)", (cat,))
    conn.commit()
    conn.close()


@app.route("/", methods=["GET", "POST"])
@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "").strip()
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
def dashboard_index():
    if not session.get("user_id"):
        return redirect(url_for("login"))

    conn = get_connection()
    todays_orders = conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
    todays_sales = conn.execute("SELECT COALESCE(SUM(total_amount), 0.0) FROM orders").fetchone()[0]
    pending_orders = conn.execute("SELECT COUNT(*) FROM orders WHERE status = 'PENDING'").fetchone()[0]
    preparing_orders = conn.execute("SELECT COUNT(*) FROM orders WHERE status = 'PREPARING'").fetchone()[0]
    completed_orders = conn.execute("SELECT COUNT(*) FROM orders WHERE status = 'PAID'").fetchone()[0]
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

    return render_template(
        "dashboard.html",
        todays_orders=todays_orders,
        todays_sales=todays_sales,
        pending_orders=pending_orders,
        preparing_orders=preparing_orders,
        completed_orders=completed_orders,
        top_items=[],
        category_sales=[],
        payment_methods=[],
        recent_orders=recent_orders,
    )


@app.route("/customers/list_customers", methods=["GET", "POST"])
def list_customers():
    if not session.get("user_id"):
        return redirect(url_for("login"))

    conn = get_connection()
    if request.method == "POST":
        full_name = request.form.get("full_name", "").strip()
        phone = request.form.get("phone", "").strip()
        if full_name:
            conn.execute(
                "INSERT INTO customers (full_name, phone) VALUES (?, ?)",
                (full_name, phone),
            )
            conn.commit()
            flash(f"Added customer: {full_name}", "info")
        else:
            flash("Customer name is required.", "error")

    customers = conn.execute("SELECT * FROM customers ORDER BY customer_id DESC").fetchall()
    conn.close()
    return render_template("customers/list.html", customers=customers)


@app.route("/menu/manage_items", methods=["GET", "POST"])
def manage_items():
    if not session.get("user_id"):
        return redirect(url_for("login"))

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

    categories = conn.execute("SELECT * FROM categories ORDER BY category_name").fetchall()
    items = conn.execute(
        """
        SELECT m.item_id, m.item_name, m.price, m.is_available, c.category_name
        FROM menu_items m
        JOIN categories c ON m.category_id = c.category_id
        ORDER BY m.item_id DESC
        """
    ).fetchall()
    conn.close()
    return render_template("menu/items.html", categories=categories, items=items)


@app.route("/orders/new_order", methods=["GET", "POST"])
def new_order():
    if not session.get("user_id"):
        return redirect(url_for("login"))

    conn = get_connection()
    if request.method == "POST":
        customer_id_raw = request.form.get("customer_id", "").strip()
        order_type = request.form.get("order_type", "Dine-In").strip() or "Dine-In"
        item_id_raw = request.form.get("item_id", "").strip()
        qty_raw = request.form.get("quantity", "1").strip()

        try:
            qty = max(1, int(qty_raw))
        except ValueError:
            qty = 1

        total_amount = 0.0
        if item_id_raw:
            row = conn.execute(
                "SELECT price FROM menu_items WHERE item_id = ?", (int(item_id_raw),)
            ).fetchone()
            if row:
                total_amount = round(float(row["price"]) * qty, 2)

        customer_id = int(customer_id_raw) if customer_id_raw else None
        order_number = f"ORD-{datetime.now().strftime('%Y%m%d%H%M%S')}"

        conn.execute(
            """
            INSERT INTO orders (order_number, customer_id, order_type, status, total_amount)
            VALUES (?, ?, ?, 'PENDING', ?)
            """,
            (order_number, customer_id, order_type, total_amount),
        )
        conn.commit()
        conn.close()
        flash(f"Created order {order_number} (₱{total_amount:.2f})!", "info")
        return redirect(url_for("orders.list_orders"))

    customers = conn.execute("SELECT * FROM customers ORDER BY full_name").fetchall()
    items = conn.execute("SELECT * FROM menu_items WHERE is_available = 1 ORDER BY item_name").fetchall()
    conn.close()
    return render_template("orders/new.html", customers=customers, items=items)


@app.route("/orders/list_orders")
def list_orders():
    if not session.get("user_id"):
        return redirect(url_for("login"))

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


app.add_url_rule("/login", endpoint="auth.login", view_func=login, methods=["GET", "POST"])
app.add_url_rule("/logout", endpoint="auth.logout", view_func=logout)
app.add_url_rule("/dashboard", endpoint="dashboard.index", view_func=dashboard_index)
app.add_url_rule("/customers/list_customers", endpoint="customers.list_customers", view_func=list_customers, methods=["GET", "POST"])
app.add_url_rule("/menu/manage_items", endpoint="menu.manage_items", view_func=manage_items, methods=["GET", "POST"])
app.add_url_rule("/orders/new_order", endpoint="orders.new_order", view_func=new_order, methods=["GET", "POST"])
app.add_url_rule("/orders/list_orders", endpoint="orders.list_orders", view_func=list_orders)

for ep, tpl in [
    ("menu.display", "menu/display.html"),
    ("menu.categories", "menu/categories.html"),
    ("kitchen.display", "kitchen/display.html"),
    ("billing.receipt_history", "billing/receipts.html"),
    ("reports.index", "reports/index.html"),
    ("admin.users", "admin/users.html"),
    ("admin.backup", "admin/backup.html"),
]:
    route_path = "/" + ep.replace(".", "/")

    def make_view(template_name):
        def _view():
            if not session.get("user_id"):
                return redirect(url_for("login"))
            return render_template(template_name)
        return _view

    app.add_url_rule(route_path, endpoint=ep, view_func=make_view(tpl))


@app.route("/orders/<int:order_id>")
def order_detail(order_id):
    if not session.get("user_id"):
        return redirect(url_for("login"))
    return render_template("orders/detail.html", order_id=order_id)


app.add_url_rule("/orders/<int:order_id>", endpoint="orders.detail", view_func=order_detail)


@app.route("/billing/checkout/<int:order_id>")
def billing_checkout(order_id):
    if not session.get("user_id"):
        return redirect(url_for("login"))
    return render_template("billing/checkout.html", order_id=order_id)


app.add_url_rule("/billing/checkout/<int:order_id>", endpoint="billing.checkout", view_func=billing_checkout)

if __name__ == "__main__":
    init_db()
    seed_sample_categories()
    app.run(host="127.0.0.1", port=5000, debug=True)