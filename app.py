from flask import (
    Flask,
    render_template,
    request,
    redirect,
    url_for,
    flash,
    session,
    send_file,
)
from flask_sqlalchemy import SQLAlchemy
from config import Config
from models import db, Lab, Category, Component, Transaction, Trainer
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from functools import wraps
import io
import csv
import pandas as pd

IST = ZoneInfo("Asia/Kolkata")

# Predefined Admin login credentials
ADMIN_USERNAME = "admin"
ADMIN_PASSWORD = "admin123"

app = Flask(__name__)
app.config.from_object(Config)
db.init_app(app)

# Create tables
with app.app_context():
    db.create_all()


# ---------- Auth / Role helpers ---------- #
def login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not session.get("logged_in"):
            return redirect(url_for("login"))
        return f(*args, **kwargs)

    return decorated_function


def is_admin() -> bool:
    return session.get("role") == "admin"


def is_trainer() -> bool:
    return session.get("role") == "trainer"


def get_current_trainer():
    if not is_trainer():
        return None
    trainer_id = session.get("trainer_id")
    if not trainer_id:
        return None
    return Trainer.query.get(trainer_id)


def get_trainer_lab_ids():
    """Return list of lab IDs assigned to current trainer, or [] if none."""
    if not is_trainer():
        return []
    trainer = get_current_trainer()
    if not trainer or not trainer.labs:
        return []
    return [lab.id for lab in trainer.labs]


# ---------- Dashboard helper ---------- #
def get_dashboard_stats():
    # Role-based filtering
    if is_admin():
        components_q = Component.query
        tx_q = Transaction.query
        labs_q = Lab.query
        cats_q = Category.query
    else:
        lab_ids = get_trainer_lab_ids()
        if not lab_ids:
            # Trainer with no labs: everything is zero/empty
            return {
                "total_components": 0,
                "total_transactions": 0,
                "total_labs": 0,
                "total_categories": 0,
                "pending_returns": 0,
                "low_stock_components": 0,
                "out_of_stock_components": 0,
                "lab_stats": [],
                "recent_transactions": [],
            }

        components_q = Component.query.filter(Component.lab_id.in_(lab_ids))
        tx_q = Transaction.query.filter(Transaction.lab_id.in_(lab_ids))
        labs_q = Lab.query.filter(Lab.id.in_(lab_ids))
        cats_q = Category.query.filter(Category.lab_id.in_(lab_ids))

    components = components_q.all()

    total_components = len(components)
    total_transactions = tx_q.count()
    total_labs = labs_q.count()
    total_categories = cats_q.count()

    pending_returns = tx_q.filter(
        Transaction.status.in_(["Issued", "Partially Returned"])
    ).count()

    low_stock_components = 0
    out_of_stock_components = 0

    for c in components:
        available = c.available_quantity
        min_stock = c.min_stock_level or 0

        if available <= 0:
            out_of_stock_components += 1
        elif available <= min_stock:
            low_stock_components += 1

    lab_stats_query = db.session.query(
        Lab,
        db.func.count(Component.id).label("component_count"),
    ).outerjoin(Component, Component.lab_id == Lab.id)

    if is_trainer():
        lab_ids = get_trainer_lab_ids()
        lab_stats_query = lab_stats_query.filter(Lab.id.in_(lab_ids))

    lab_stats = lab_stats_query.group_by(Lab.id).all()

    lab_stats_list = []
    for lab, component_count in lab_stats:
        lab_stats_list.append(
            {
                "lab_name": lab.name,
                "component_count": component_count or 0,
            }
        )

    recent_transactions = (
        tx_q.order_by(Transaction.issue_date.desc())
        .limit(5)
        .all()
    )

    return {
        "total_components": total_components,
        "total_transactions": total_transactions,
        "total_labs": total_labs,
        "total_categories": total_categories,
        "pending_returns": pending_returns,
        "low_stock_components": low_stock_components,
        "out_of_stock_components": out_of_stock_components,
        "lab_stats": lab_stats_list,
        "recent_transactions": recent_transactions,
    }


# ---------- Auth Routes ---------- #
@app.route("/login", methods=["GET", "POST"])
def login():
    if session.get("logged_in"):
        return redirect(url_for("index"))

    if request.method == "POST":
        login_type = request.form.get("login_type", "admin")  # 'admin' or 'trainer'
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "").strip()

        if login_type == "admin":
            if username == ADMIN_USERNAME and password == ADMIN_PASSWORD:
                session["logged_in"] = True
                session["username"] = "Admin"
                session["role"] = "admin"
                session.pop("trainer_id", None)
                flash("Logged in as Admin.", "success")
                return redirect(url_for("index"))
            else:
                flash("Invalid admin username or password.", "danger")

        elif login_type == "trainer":
            trainer = Trainer.query.filter_by(username=username, password=password).first()
            if trainer:
                session["logged_in"] = True
                session["username"] = trainer.name or trainer.username
                session["role"] = "trainer"
                session["trainer_id"] = trainer.id
                flash("Logged in as Trainer.", "success")
                return redirect(url_for("index"))
            else:
                flash("Invalid trainer credentials.", "danger")
        else:
            flash("Invalid login type.", "danger")

    return render_template("login.html")


@app.route("/logout")
def logout():
    session.clear()
    flash("Logged out successfully.", "info")
    return redirect(url_for("login"))


# ---------- Routes: Dashboard ---------- #
@app.route("/")
@login_required
def index():
    stats = get_dashboard_stats()

    # transaction status aggregation is also role-aware
    if is_admin():
        tx_q = Transaction.query
    else:
        lab_ids = get_trainer_lab_ids()
        if lab_ids:
            tx_q = Transaction.query.filter(Transaction.lab_id.in_(lab_ids))
        else:
            tx_q = Transaction.query.filter(False)  # empty

    trans_type_agg = (
        tx_q.with_entities(Transaction.status, db.func.count(Transaction.id))
        .group_by(Transaction.status)
        .all()
    )
    transaction_types = [t[0] or "Unknown" for t in trans_type_agg]
    transaction_counts = [t[1] for t in trans_type_agg]

    return render_template(
        "index.html",
        stats=stats,
        transaction_types=transaction_types,
        transaction_counts=transaction_counts,
    )


# ---------- Labs CRUD ---------- #
@app.route("/labs", methods=["GET", "POST"])
@login_required
def labs():
    if request.method == "POST":
        if not is_admin():
            flash("Only admin can create labs.", "danger")
            return redirect(url_for("labs"))

        name = request.form.get("name", "").strip()
        location = request.form.get("location", "").strip()
        description = request.form.get("description", "").strip()
        if not name:
            flash("Lab name is required.", "danger")
        else:
            lab = Lab(name=name, location=location, description=description)
            db.session.add(lab)
            db.session.commit()
            flash("Lab added successfully.", "success")
            return redirect(url_for("labs"))

    if is_admin():
        labs_list = Lab.query.order_by(Lab.name).all()
    else:
        lab_ids = get_trainer_lab_ids()
        labs_list = Lab.query.filter(Lab.id.in_(lab_ids)).order_by(Lab.name).all()

    return render_template("labs.html", labs=labs_list)


@app.route("/labs/<int:lab_id>/edit", methods=["GET", "POST"])
@login_required
def edit_lab(lab_id):
    if not is_admin():
        flash("Only admin can edit labs.", "danger")
        return redirect(url_for("labs"))

    lab = Lab.query.get(lab_id)
    if not lab:
        flash("Lab not found.", "danger")
        return redirect(url_for("labs"))
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        location = request.form.get("location", "").strip()
        description = request.form.get("description", "").strip()
        if not name:
            flash("Lab name is required.", "danger")
        else:
            lab.name = name
            lab.location = location
            lab.description = description
            db.session.commit()
            flash("Lab updated successfully.", "success")
            return redirect(url_for("labs"))
    return render_template("edit_lab.html", lab=lab)


@app.route("/labs/<int:lab_id>/delete", methods=["POST"])
@login_required
def delete_lab(lab_id):
    if not is_admin():
        flash("Only admin can delete labs.", "danger")
        return redirect(url_for("labs"))

    lab = Lab.query.get(lab_id)
    if lab:
        db.session.delete(lab)
        db.session.commit()
        flash("Lab deleted.", "info")
    return redirect(url_for("labs"))


@app.route("/labs/<int:lab_id>/components")
@login_required
def lab_components(lab_id):
    # Trainers can only see their assigned labs
    if is_trainer() and lab_id not in get_trainer_lab_ids():
        flash("You are not allowed to view this lab.", "danger")
        return redirect(url_for("components"))

    lab = Lab.query.get(lab_id)
    if not lab:
        flash("Lab not found.", "danger")
        return redirect(url_for("labs"))

    components_list = (
        Component.query.options(
            db.joinedload(Component.category),
            db.joinedload(Component.lab),
        )
        .filter_by(lab_id=lab_id)
        .all()
    )

    for c in components_list:
        available = c.available_quantity
        min_stock = c.min_stock_level or 0
        if available <= 0:
            stock_state, stock_class = "Out of Stock", "out"
        elif available <= min_stock:
            stock_state, stock_class = "Low Stock", "low"
        else:
            stock_state, stock_class = "In Stock", "instock"
        c.stock_state = stock_state
        c.stock_state_class = stock_class
        c.status_label = stock_state

    # --- New: provide labs, categories & mapping data for components.html ---
    if is_admin():
        labs = Lab.query.order_by(Lab.name).all()
        categories = Category.query.order_by(Category.name).all()
    else:
        trainer_lab_ids = get_trainer_lab_ids()
        labs = Lab.query.filter(Lab.id.in_(trainer_lab_ids)).order_by(Lab.name).all()
        categories = Category.query.filter(Category.lab_id.in_(trainer_lab_ids)).order_by(
            Category.name
        ).all()

    # all component types (for filter UI)
    all_component_types_raw = db.session.query(Component.component_type).distinct().all()
    all_component_types = [ct[0] for ct in all_component_types_raw if ct[0]]

    lab_to_categories = {}
    lab_to_component_types = {}
    lab_category_to_component_types = {}

    for lab_obj in labs:
        lid = lab_obj.id
        # categories for this lab
        lab_categories = [
            {"id": cat.id, "name": cat.name}
            for cat in categories
            if cat.lab_id == lid
        ]
        lab_to_categories[lid] = lab_categories

        # components in this lab (only from components_list)
        lab_components_list = [comp for comp in components_list if comp.lab_id == lid]
        lab_types = list({comp.component_type for comp in lab_components_list if comp.component_type})
        lab_to_component_types[lid] = lab_types

        # component types per category in this lab
        for cat_dict in lab_categories:
            cid = cat_dict["id"]
            cat_components = [comp for comp in lab_components_list if comp.category_id == cid]
            cat_types = list({comp.component_type for comp in cat_components if comp.component_type})
            lab_category_to_component_types[f"{lid},{cid}"] = cat_types

    return render_template(
        "components.html",
        components=components_list,
        selected_lab=lab,
        selected_category=None,
        labs=labs,
        categories=categories,
        all_component_types=all_component_types,
        selected_component_types=[],
        filter_type="all",
        lab_to_categories=lab_to_categories,
        lab_to_component_types=lab_to_component_types,
        lab_category_to_component_types=lab_category_to_component_types,
    )


# ---------- Categories CRUD ---------- #
@app.route("/categories", methods=["GET", "POST"])
@login_required
def categories():
    if is_admin():
        labs = Lab.query.order_by(Lab.name).all()
    else:
        lab_ids = get_trainer_lab_ids()
        labs = Lab.query.filter(Lab.id.in_(lab_ids)).order_by(Lab.name).all()

    if request.method == "POST":
        lab_id = request.form.get("lab_id")
        name = request.form.get("name", "").strip()
        description = request.form.get("description", "").strip()
        if not (lab_id and name):
            flash("Lab and Category name are required.", "danger")
        else:
            lab_id_int = int(lab_id)
            if is_trainer() and lab_id_int not in get_trainer_lab_ids():
                flash("You can only create categories for your assigned labs.", "danger")
                return redirect(url_for("categories"))

            category = Category(name=name, description=description, lab_id=lab_id_int)
            db.session.add(category)
            db.session.commit()
            flash("Category added successfully.", "success")
            return redirect(url_for("categories"))

    results = (
        db.session.query(
            Category,
            db.func.count(Component.id).label("component_count"),
            db.func.sum(Component.quantity).label("total_quantity"),
        )
        .join(Component, Component.category_id == Category.id, isouter=True)
        .options(db.joinedload(Category.lab))
    )

    if is_trainer():
        lab_ids = get_trainer_lab_ids()
        results = results.filter(Category.lab_id.in_(lab_ids))

    results = results.group_by(Category.id).all()

    categories_list = []
    for result in results:
        category_data = {
            "id": result.Category.id,
            "name": result.Category.name,
            "description": result.Category.description,
            "lab": result.Category.lab,
            "created_at": result.Category.created_at,
            "component_count": result.component_count or 0,
            "total_quantity": result.total_quantity or 0,
        }
        categories_list.append(category_data)

    return render_template(
        "categories.html",
        categories=categories_list,
        labs=labs,
    )


@app.route("/categories/<int:category_id>/edit", methods=["GET", "POST"])
@login_required
def edit_category(category_id):
    category = Category.query.get(category_id)
    if not category:
        flash("Category not found.", "danger")
        return redirect(url_for("categories"))

    if is_trainer() and category.lab_id not in get_trainer_lab_ids():
        flash("You are not allowed to edit this category.", "danger")
        return redirect(url_for("categories"))

    if is_admin():
        labs = Lab.query.order_by(Lab.name).all()
    else:
        lab_ids = get_trainer_lab_ids()
        labs = Lab.query.filter(Lab.id.in_(lab_ids)).order_by(Lab.name).all()

    if request.method == "POST":
        lab_id = request.form.get("lab_id")
        name = request.form.get("name", "").strip()
        description = request.form.get("description", "").strip()
        if not (lab_id and name):
            flash("Lab and Category name are required.", "danger")
        else:
            lab_id_int = int(lab_id)
            if is_trainer() and lab_id_int not in get_trainer_lab_ids():
                flash("You can only assign categories to your labs.", "danger")
                return redirect(url_for("categories"))
            category.name = name
            category.description = description
            category.lab_id = lab_id_int
            db.session.commit()
            flash("Category updated successfully.", "success")
            return redirect(url_for("categories"))
    return render_template("edit_category.html", category=category, labs=labs)


@app.route("/categories/<int:category_id>/delete", methods=["POST"])
@login_required
def delete_category(category_id):
    category = Category.query.get(category_id)
    if category:
        if is_trainer() and category.lab_id not in get_trainer_lab_ids():
            flash("You are not allowed to delete this category.", "danger")
            return redirect(url_for("categories"))
        db.session.delete(category)
        db.session.commit()
        flash("Category deleted.", "info")
    return redirect(url_for("categories"))


@app.route("/categories/<int:category_id>/components")
@login_required
def category_components(category_id):
    category = Category.query.get(category_id)
    if not category:
        flash("Category not found.", "danger")
        return redirect(url_for("categories"))

    if is_trainer() and category.lab_id not in get_trainer_lab_ids():
        flash("You are not allowed to view this category.", "danger")
        return redirect(url_for("categories"))

    components_list = (
        Component.query.options(
            db.joinedload(Component.category),
            db.joinedload(Component.lab),
        )
        .filter_by(category_id=category_id)
        .all()
    )

    for c in components_list:
        available = c.available_quantity
        min_stock = c.min_stock_level or 0
        if available <= 0:
            stock_state, stock_class = "Out of Stock", "out"
        elif available <= min_stock:
            stock_state, stock_class = "Low Stock", "low"
        else:
            stock_state, stock_class = "In Stock", "instock"
        c.stock_state = stock_state
        c.stock_state_class = stock_class
        c.status_label = stock_state

    # --- New: provide labs, categories & mapping data for components.html ---
    if is_admin():
        labs = Lab.query.order_by(Lab.name).all()
        categories = Category.query.order_by(Category.name).all()
    else:
        trainer_lab_ids = get_trainer_lab_ids()
        labs = Lab.query.filter(Lab.id.in_(trainer_lab_ids)).order_by(Lab.name).all()
        categories = Category.query.filter(Category.lab_id.in_(trainer_lab_ids)).order_by(
            Category.name
        ).all()

    all_component_types_raw = db.session.query(Component.component_type).distinct().all()
    all_component_types = [ct[0] for ct in all_component_types_raw if ct[0]]

    lab_to_categories = {}
    lab_to_component_types = {}
    lab_category_to_component_types = {}

    for lab_obj in labs:
        lid = lab_obj.id
        lab_categories = [
            {"id": cat.id, "name": cat.name}
            for cat in categories
            if cat.lab_id == lid
        ]
        lab_to_categories[lid] = lab_categories

        # components in this lab but only ones currently loaded (components_list)
        lab_components_list = [comp for comp in components_list if comp.lab_id == lid]
        lab_types = list({comp.component_type for comp in lab_components_list if comp.component_type})
        lab_to_component_types[lid] = lab_types

        for cat_dict in lab_categories:
            cid = cat_dict["id"]
            cat_components = [comp for comp in lab_components_list if comp.category_id == cid]
            cat_types = list({comp.component_type for comp in cat_components if comp.component_type})
            lab_category_to_component_types[f"{lid},{cid}"] = cat_types

    return render_template(
        "components.html",
        components=components_list,
        selected_lab=None,
        selected_category=category,
        labs=labs,
        categories=categories,
        all_component_types=all_component_types,
        selected_component_types=[],
        filter_type="all",
        lab_to_categories=lab_to_categories,
        lab_to_component_types=lab_to_component_types,
        lab_category_to_component_types=lab_category_to_component_types,
    )


# ---------- Components CRUD + Import/Export ---------- #
@app.route("/components")
@login_required
def components():
    lab_id = request.args.get("lab_id", type=int)
    category_id = request.args.get("category_id", type=int)
    component_types_filter = request.args.getlist("component_types")
    filter_type = request.args.get("filter_type", "all")

    query = Component.query.options(
        db.joinedload(Component.category),
        db.joinedload(Component.lab),
    )

    if is_trainer():
        lab_ids = get_trainer_lab_ids()
        if lab_ids:
            query = query.filter(Component.lab_id.in_(lab_ids))
        else:
            query = query.filter(False)  # no data

    selected_lab = None
    selected_category = None

    if lab_id:
        selected_lab = Lab.query.get(lab_id)
        if selected_lab:
            if is_trainer() and selected_lab.id not in get_trainer_lab_ids():
                flash("You are not allowed to view this lab.", "danger")
                return redirect(url_for("components"))
            query = query.filter(Component.lab_id == lab_id)

    if category_id:
        selected_category = Category.query.get(category_id)
        if selected_category:
            if is_trainer() and selected_category.lab_id not in get_trainer_lab_ids():
                flash("You are not allowed to view this category.", "danger")
                return redirect(url_for("components"))
            query = query.filter(Component.category_id == category_id)

    # Apply component type filter if selected
    if component_types_filter:
        query = query.filter(Component.component_type.in_(component_types_filter))

    components_list = query.all()

    # labs and categories for filters
    if is_admin():
        labs = Lab.query.order_by(Lab.name).all()
        categories = Category.query.order_by(Category.name).all()
    else:
        lab_ids = get_trainer_lab_ids()
        labs = Lab.query.filter(Lab.id.in_(lab_ids)).order_by(Lab.name).all()
        categories = Category.query.filter(Category.lab_id.in_(lab_ids)).order_by(
            Category.name
        ).all()

    # Get all distinct component types for the filter
    all_component_types_raw = db.session.query(Component.component_type).distinct().all()
    all_component_types = [ct[0] for ct in all_component_types_raw if ct[0]]

    # Build mappings for cascading filters
    lab_to_categories = {}
    lab_to_component_types = {}
    lab_category_to_component_types = {}

    for lab_obj in labs:
        lid = lab_obj.id
        # Get categories for this lab
        lab_categories = [
            {"id": cat.id, "name": cat.name}
            for cat in categories
            if cat.lab_id == lid
        ]
        lab_to_categories[lid] = lab_categories

        # Get component types for this lab
        lab_components_list = [comp for comp in components_list if comp.lab_id == lid]
        lab_types = list({comp.component_type for comp in lab_components_list if comp.component_type})
        lab_to_component_types[lid] = lab_types

        # Get component types for each category in this lab
        for cat_dict in lab_categories:
            cid = cat_dict["id"]
            cat_components = [comp for comp in lab_components_list if comp.category_id == cid]
            cat_types = list({comp.component_type for comp in cat_components if comp.component_type})
            lab_category_to_component_types[f"{lid},{cid}"] = cat_types

    return render_template(
        "components.html",
        components=components_list,
        selected_lab=selected_lab,
        selected_category=selected_category,
        labs=labs,
        categories=categories,
        all_component_types=all_component_types,
        selected_component_types=component_types_filter,
        filter_type=filter_type,
        lab_to_categories=lab_to_categories,
        lab_to_component_types=lab_to_component_types,
        lab_category_to_component_types=lab_category_to_component_types,
    )


@app.route("/components/add", methods=["GET", "POST"])
@login_required
def add_component():
    if is_admin():
        labs = Lab.query.order_by(Lab.name).all()
        categories = Category.query.order_by(Category.name).all()
    else:
        lab_ids = get_trainer_lab_ids()
        labs = Lab.query.filter(Lab.id.in_(lab_ids)).order_by(Lab.name).all()
        categories = Category.query.filter(Category.lab_id.in_(lab_ids)).order_by(
            Category.name
        ).all()

    if request.method == "POST":
        name = request.form.get("name", "").strip()
        category_id = request.form.get("category_id")
        lab_id = request.form.get("lab_id")
        quantity = int(request.form.get("quantity") or 0)
        min_stock_level = int(request.form.get("min_stock_level") or 0)
        unit = request.form.get("unit", "").strip()
        description = request.form.get("description", "").strip()
        component_type = request.form.get("component_type", "").strip() or "Other"

        raw_initial = request.form.get("initial_quantity")
        raw_damaged = request.form.get("damaged_quantity")

        try:
            initial_quantity = (
                int(raw_initial) if raw_initial not in [None, ""] else quantity
            )
        except ValueError:
            initial_quantity = quantity

        try:
            damaged_quantity = (
                int(raw_damaged) if raw_damaged not in [None, ""] else 0
            )
        except ValueError:
            damaged_quantity = 0

        if not (name and category_id and lab_id):
            flash("Name, category, and lab are required.", "danger")
        else:
            lab_id_int = int(lab_id)
            if is_trainer() and lab_id_int not in get_trainer_lab_ids():
                flash("You can only add components to your assigned labs.", "danger")
                return redirect(url_for("components"))

            component = Component(
                name=name,
                category_id=category_id,
                lab_id=lab_id_int,
                quantity=quantity,
                min_stock_level=min_stock_level,
                unit=unit,
                description=description,
                component_type=component_type,
                initial_quantity=initial_quantity,
                damaged_quantity=damaged_quantity,
            )
            db.session.add(component)
            db.session.commit()
            flash("Component added successfully.", "success")
            return redirect(url_for("components"))
    return render_template(
        "add_component.html",
        labs=labs,
        categories=categories,
    )


@app.route("/components/<int:component_id>/edit", methods=["GET", "POST"])
@login_required
def edit_component(component_id):
    component = Component.query.options(
        db.joinedload(Component.category),
        db.joinedload(Component.lab),
    ).get(component_id)
    if not component:
        flash("Component not found.", "danger")
        return redirect(url_for("components"))

    if is_trainer() and component.lab_id not in get_trainer_lab_ids():
        flash("You are not allowed to edit this component.", "danger")
        return redirect(url_for("components"))

    if is_admin():
        labs = Lab.query.order_by(Lab.name).all()
        categories = Category.query.order_by(Category.name).all()
    else:
        lab_ids = get_trainer_lab_ids()
        labs = Lab.query.filter(Lab.id.in_(lab_ids)).order_by(Lab.name).all()
        categories = Category.query.filter(Category.lab_id.in_(lab_ids)).order_by(
            Category.name
        ).all()

    if request.method == "POST":
        name = request.form.get("name", "").strip()
        category_id = request.form.get("category_id")
        lab_id = request.form.get("lab_id")
        quantity = int(request.form.get("quantity") or 0)
        min_stock_level = int(request.form.get("min_stock_level") or 0)
        unit = request.form.get("unit", "").strip()
        description = request.form.get("description", "").strip()
        component_type = request.form.get("component_type", "").strip() or "Other"

        raw_initial = request.form.get("initial_quantity")
        raw_damaged = request.form.get("damaged_quantity")

        try:
            initial_quantity = (
                int(raw_initial) if raw_initial not in [None, ""] else quantity
            )
        except ValueError:
            initial_quantity = quantity

        try:
            damaged_quantity = (
                int(raw_damaged)
                if raw_damaged not in [None, ""]
                else component.damaged_quantity or 0
            )
        except ValueError:
            damaged_quantity = component.damaged_quantity or 0

        if not (name and category_id and lab_id):
            flash("Name, category, and lab are required.", "danger")
        else:
            lab_id_int = int(lab_id)
            if is_trainer() and lab_id_int not in get_trainer_lab_ids():
                flash("You can only move components within your labs.", "danger")
                return redirect(url_for("components"))

            component.name = name
            component.category_id = category_id
            component.lab_id = lab_id_int
            component.quantity = quantity
            component.min_stock_level = min_stock_level
            component.unit = unit
            component.description = description
            component.component_type = component_type
            component.initial_quantity = initial_quantity
            component.damaged_quantity = damaged_quantity
            component.last_updated = datetime.now(IST)
            db.session.commit()
            flash("Component updated successfully.", "success")
            return redirect(url_for("components"))
    return render_template(
        "edit_component.html",
        component=component,
        labs=labs,
        categories=categories,
    )


@app.route("/components/<int:component_id>/delete", methods=["POST"])
@login_required
def delete_component(component_id):
    component = Component.query.get(component_id)
    if component:
        if is_trainer() and component.lab_id not in get_trainer_lab_ids():
            flash("You are not allowed to delete this component.", "danger")
            return redirect(url_for("components"))
        db.session.delete(component)
        db.session.commit()
        flash("Component deleted.", "info")
    return redirect(url_for("components"))


# ---------- View Component Detail ---------- #
@app.route("/components/<int:component_id>/view")
@login_required
def view_component(component_id):
    component = Component.query.options(
        db.joinedload(Component.category),
        db.joinedload(Component.lab),
    ).get(component_id)

    if not component:
        flash("Component not found.", "danger")
        return redirect(url_for("components"))

    if is_trainer() and component.lab_id not in get_trainer_lab_ids():
        flash("You are not allowed to view this component.", "danger")
        return redirect(url_for("components"))

    initial_qty = component.initial_quantity or 0
    physical_qty = component.quantity or 0
    damaged_qty = component.damaged_quantity or 0
    available_qty = component.available_quantity
    min_stock = component.min_stock_level or 0

    if available_qty <= 0:
        stock_state = "Out of Stock"
        stock_class = "out"
    elif available_qty <= min_stock:
        stock_state = "Low Stock"
        stock_class = "low"
    else:
        stock_state = "In Stock"
        stock_class = "instock"

    txns_q = Transaction.query.options(
        db.joinedload(Transaction.lab),
    ).filter_by(component_id=component.id)

    if is_trainer():
        lab_ids = get_trainer_lab_ids()
        txns_q = txns_q.filter(Transaction.lab_id.in_(lab_ids))

    txns = txns_q.order_by(Transaction.issue_date.desc()).all()

    pending_txns = [t for t in txns if t.status in ("Issued", "Partially Returned")]
    completed_txns = [t for t in txns if t.status == "Completed"]

    totals = {
        "total_issued": sum(t.qty_issued or 0 for t in txns),
        "total_returned": sum(t.qty_returned or 0 for t in txns),
        "total_pending": sum(t.pending_qty or 0 for t in txns),
    }

    return render_template(
        "view_component.html",
        component=component,
        initial_qty=initial_qty,
        physical_qty=physical_qty,
        damaged_qty=damaged_qty,
        available_qty=available_qty,
        min_stock=min_stock,
        stock_state=stock_state,
        stock_class=stock_class,
        pending_txns=pending_txns,
        completed_txns=completed_txns,
        totals=totals,
    )


# ---------- Import Components (CSV / Excel) ---------- #
@app.route("/components/import", methods=["GET", "POST"])
@login_required
def import_components():
    if is_admin():
        labs = Lab.query.order_by(Lab.name).all()
        categories = Category.query.order_by(Category.name).all()
    else:
        lab_ids = get_trainer_lab_ids()
        labs = Lab.query.filter(Lab.id.in_(lab_ids)).order_by(Lab.name).all()
        categories = Category.query.filter(Category.lab_id.in_(lab_ids)).order_by(
            Category.name
        ).all()

    if request.method == "GET":
        return render_template(
            "import_components.html",
            labs=labs,
            categories=categories,
        )

    # For trainers, restrict import to their labs only
    allowed_lab_ids = set(get_trainer_lab_ids()) if is_trainer() else None

    file = request.files.get("file")
    if not file or file.filename == "":
        flash("Please choose a file to upload.", "danger")
        return redirect(url_for("import_components"))

    filename = file.filename.lower()
    try:
        if filename.endswith(".csv"):
            try:
                stream = io.StringIO(file.stream.read().decode("utf-8"))
            except UnicodeDecodeError:
                stream = io.StringIO(file.stream.read().decode("latin-1"))
            reader = csv.DictReader(stream)
            rows = list(reader)
        elif filename.endswith(".xlsx") or filename.endswith(".xls"):
            df = pd.read_excel(file)
            rows = df.to_dict(orient="records")
        else:
            flash("Only .csv and .xlsx files are supported.", "danger")
            return redirect(url_for("import_components"))
    except Exception as e:
        flash(f"Failed to read file: {e}", "danger")
        return redirect(url_for("import_components"))

    lab_by_name = {lab.name.strip().lower(): lab for lab in labs}
    existing_categories = Category.query.all()
    cat_by_name_lab = {
        (c.name.strip().lower(), c.lab_id): c for c in existing_categories
    }

    created = 0
    skipped = 0

    def to_int(val, default=0):
        try:
            return int(val)
        except (TypeError, ValueError):
            return default

    for row in rows:
        name = (row.get("name") or row.get("Name") or "").strip()
        if not name:
            skipped += 1
            continue

        lab_name = (row.get("lab") or row.get("Lab") or "").strip()
        cat_name = (row.get("category") or row.get("Category") or "").strip()
        if not lab_name or not cat_name:
            skipped += 1
            continue

        lab = lab_by_name.get(lab_name.lower())
        if not lab:
            skipped += 1
            continue

        if is_trainer() and lab.id not in allowed_lab_ids:
            # Trainer trying to import into a lab not theirs
            skipped += 1
            continue

        cat_key = (cat_name.lower(), lab.id)
        category = cat_by_name_lab.get(cat_key)
        if not category:
            category = Category(
                name=cat_name,
                lab_id=lab.id,
                description=(
                    row.get("description") or row.get("Description") or ""
                ).strip()
                or None,
            )
            db.session.add(category)
            db.session.flush()
            cat_by_name_lab[cat_key] = category

        quantity = to_int(row.get("quantity") or row.get("Quantity"), 0)
        min_stock = to_int(
            row.get("min_stock_level") or row.get("Min Stock Level"), 0
        )
        unit = (row.get("unit") or row.get("Unit") or "").strip() or None
        description = (
            row.get("description") or row.get("Description") or ""
        ).strip() or None
        ctype = (
            row.get("component_type") or row.get("Component Type") or ""
        ).strip() or "Other"

        initial_quantity = to_int(
            row.get("initial_quantity")
            or row.get("Initial Quantity")
            or quantity,
            quantity,
        )
        damaged_quantity = to_int(
            row.get("damaged_quantity") or row.get("Damaged Quantity"), 0
        )

        component = Component(
            name=name,
            category_id=category.id,
            lab_id=lab.id,
            quantity=quantity,
            min_stock_level=min_stock,
            unit=unit,
            description=description,
            component_type=ctype,
            initial_quantity=initial_quantity,
            damaged_quantity=damaged_quantity,
        )
        db.session.add(component)
        created += 1

    db.session.commit()
    if created:
        flash(f"Imported {created} components. Skipped {skipped} rows.", "success")
    else:
        flash(f"No components imported. Skipped {skipped} rows.", "warning")
    return redirect(url_for("components"))


# ---------- Export Components (CSV / Excel) ---------- #
@app.route("/components/export", methods=["GET", "POST"])
@login_required
def export_components():
    if is_admin():
        labs = Lab.query.order_by(Lab.name).all()
        categories = Category.query.order_by(Category.name).all()
    else:
        lab_ids = get_trainer_lab_ids()
        labs = Lab.query.filter(Lab.id.in_(lab_ids)).order_by(Lab.name).all()
        categories = Category.query.filter(Category.lab_id.in_(lab_ids)).order_by(
            Category.name
        ).all()

    if request.method == "GET":
        return render_template(
            "export_components.html",
            labs=labs,
            categories=categories,
        )

    fmt = request.form.get("format") or "csv"
    lab_id = request.form.get("lab_id") or ""
    category_id = request.form.get("category_id") or ""
    stock_filter = request.form.get("stock_filter") or "all"

    query = Component.query.options(
        db.joinedload(Component.category),
        db.joinedload(Component.lab),
    )

    if is_trainer():
        lab_ids = get_trainer_lab_ids()
        query = query.filter(Component.lab_id.in_(lab_ids))

    title_parts = []

    if lab_id:
        lab_id_int = int(lab_id)
        if is_trainer() and lab_id_int not in get_trainer_lab_ids():
            flash("You are not allowed to export components from this lab.", "danger")
            return redirect(url_for("export_components"))
        lab_obj = Lab.query.get(lab_id_int)
        if lab_obj:
            query = query.filter(Component.lab_id == lab_obj.id)
            title_parts.append(f"lab_{lab_obj.name}")

    if category_id:
        cat_id_int = int(category_id)
        cat_obj = Category.query.get(cat_id_int)
        if cat_obj:
            if is_trainer() and cat_obj.lab_id not in get_trainer_lab_ids():
                flash("You are not allowed to export this category.", "danger")
                return redirect(url_for("export_components"))
            query = query.filter(Component.category_id == cat_obj.id)
            title_parts.append(f"cat_{cat_obj.name}")

    components_list = query.order_by(Component.name).all()

    filtered_components = []
    for c in components_list:
        available = c.available_quantity

        if available <= 0:
            state_key = "out"
        elif available <= (c.min_stock_level or 0):
            state_key = "low"
        else:
            state_key = "instock"

        if stock_filter == "all" or stock_filter == state_key:
            filtered_components.append(c)

    if stock_filter == "instock":
        title_parts.append("in_stock")
    elif stock_filter == "low":
        title_parts.append("low_stock")
    elif stock_filter == "out":
        title_parts.append("out_of_stock")

    rows = []
    for c in filtered_components:
        available = c.available_quantity
        rows.append(
            {
                "Name": c.name,
                "Category": c.category.name if c.category else "",
                "Lab": c.lab.name if c.lab else "",
                "Initial Quantity": c.initial_quantity or 0,
                "Quantity": c.quantity or 0,
                "Damaged Quantity": c.damaged_quantity or 0,
                "Available Quantity": available,
                "Min Stock Level": c.min_stock_level or 0,
                "Unit": c.unit or "",
                "Description": c.description or "",
                "Component Type": c.component_type or "",
            }
        )

    if not title_parts:
        title = "components_all"
    else:
        safe_parts = [p.replace(" ", "_") for p in title_parts]
        title = "components_" + "_".join(safe_parts)

    if fmt == "xlsx":
        output = io.BytesIO()
        df = pd.DataFrame(rows)
        if df.empty:
            df = pd.DataFrame(
                columns=[
                    "Name",
                    "Category",
                    "Lab",
                    "Initial Quantity",
                    "Quantity",
                    "Damaged Quantity",
                    "Available Quantity",
                    "Min Stock Level",
                    "Unit",
                    "Description",
                    "Component Type",
                ]
            )
        with pd.ExcelWriter(output, engine="openpyxl") as writer:
            df.to_excel(writer, index=False, sheet_name="Components")
        output.seek(0)
        return send_file(
            output,
            as_attachment=True,
            download_name=f"{title}.xlsx",
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
    else:
        output = io.StringIO()
        if rows:
            writer = csv.DictWriter(output, fieldnames=list(rows[0].keys()))
            writer.writeheader()
            writer.writerows(rows)
        else:
            writer = csv.writer(output)
            writer.writerow(
                [
                    "Name",
                    "Category",
                    "Lab",
                    "Initial Quantity",
                    "Quantity",
                    "Damaged Quantity",
                    "Available Quantity",
                    "Min Stock Level",
                    "Unit",
                    "Description",
                    "Component Type",
                ]
            )
        mem = io.BytesIO()
        mem.write(output.getvalue().encode("utf-8"))
        mem.seek(0)
        return send_file(
            mem,
            as_attachment=True,
            download_name=f"{title}.csv",
            mimetype="text/csv",
        )


# ---------- Transactions ---------- #
@app.route("/transactions")
@login_required
def transactions():
    if is_admin():
        transactions_list = Transaction.query.order_by(
            Transaction.issue_date.desc()
        ).all()
        status_agg = (
            db.session.query(Transaction.status, db.func.count(Transaction.id))
            .group_by(Transaction.status)
            .all()
        )
    else:
        lab_ids = get_trainer_lab_ids()
        tx_q = Transaction.query.filter(Transaction.lab_id.in_(lab_ids))
        transactions_list = tx_q.order_by(Transaction.issue_date.desc()).all()
        status_agg = (
            tx_q.with_entities(Transaction.status, db.func.count(Transaction.id))
            .group_by(Transaction.status)
            .all()
        )

    status_counts = {item[0] or "Unknown": item[1] for item in status_agg}
    return render_template(
        "transactions.html",
        transactions=transactions_list,
        status_counts=status_counts,
    )


@app.route("/transactions/add", methods=["GET", "POST"])
@login_required
def add_transaction():
    if is_admin():
        components = (
            Component.query.options(
                db.joinedload(Component.category),
                db.joinedload(Component.lab),
            )
            .order_by(Component.name)
            .all()
        )
        labs = Lab.query.order_by(Lab.name).all()
    else:
        lab_ids = get_trainer_lab_ids()
        components = (
            Component.query.options(
                db.joinedload(Component.category),
                db.joinedload(Component.lab),
            )
            .filter(Component.lab_id.in_(lab_ids))
            .order_by(Component.name)
            .all()
        )
        labs = Lab.query.filter(Lab.id.in_(lab_ids)).order_by(Lab.name).all()

    for c in components:
        c.lab_id_str = str(c.lab_id) if c.lab_id else ""

    preselected_component_id = request.args.get("component_id")
    preselected_type = request.args.get("transaction_type") or "issue"
    preselected_lab_id = None
    if preselected_component_id:
        comp = Component.query.get(int(preselected_component_id))
        if comp and comp.lab_id:
            preselected_lab_id = str(comp.lab_id)

    if request.method == "POST":
        transaction_type = request.form.get("transaction_type")
        component_id = request.form.get("component_id")
        lab_id = request.form.get("from_lab_id") or None
        campus = request.form.get("from_campus", "").strip() or None
        person_name = request.form.get("person_name", "").strip()
        purpose = request.form.get("purpose", "").strip()
        notes = request.form.get("notes", "").strip()
        transaction_quantity_raw = request.form.get("transaction_quantity") or "0"

        preselected_component_id = component_id
        preselected_lab_id = lab_id
        preselected_type = transaction_type

        def render_add_tx_error(msg):
            flash(msg, "danger")
            return render_template(
                "add_transaction.html",
                components=components,
                labs=labs,
                preselected_component_id=preselected_component_id,
                preselected_type=preselected_type,
                preselected_lab_id=preselected_lab_id,
            )

        try:
            qty = int(transaction_quantity_raw)
        except ValueError:
            return render_add_tx_error("Quantity must be a valid number.")
        if qty <= 0:
            return render_add_tx_error("Quantity must be greater than zero.")
        if not lab_id:
            return render_add_tx_error("Please select a lab first.")
        if not component_id:
            return render_add_tx_error("Please select a component.")
        if not person_name or not purpose:
            return render_add_tx_error("Person and Purpose are required.")

        lab_oid = int(lab_id)
        if is_trainer() and lab_oid not in get_trainer_lab_ids():
            return render_add_tx_error("You can only record transactions for your assigned labs.")

        component = Component.query.get(int(component_id))
        if not component:
            return render_add_tx_error("Component not found.")

        if is_trainer() and component.lab_id not in get_trainer_lab_ids():
            return render_add_tx_error("You are not allowed to use this component.")

        try:
            if transaction_type == "issue":
                current_stock = component.quantity or 0
                damaged = component.damaged_quantity or 0
                available = max(current_stock - damaged, 0)

                if qty > available:
                    raise ValueError(
                        f"Cannot issue {qty} units. Only {available} available in stock (after damaged items)."
                    )

                quantity_after_physical = current_stock - qty
                campus_val = campus or None

                existing = Transaction.query.filter(
                    Transaction.component_id == component.id,
                    Transaction.lab_id == lab_oid,
                    Transaction.campus == campus_val,
                    Transaction.person_name == person_name,
                    Transaction.purpose == purpose,
                    Transaction.status.in_(["Issued", "Partially Returned"]),
                ).first()

                available_before = available
                available_after = max(quantity_after_physical - damaged, 0)

                if existing:
                    new_issued = (existing.qty_issued or 0) + qty
                    qty_returned = existing.qty_returned or 0
                    pending = new_issued - qty_returned
                    status = (
                        "Issued"
                        if qty_returned == 0
                        else ("Completed" if pending <= 0 else "Partially Returned")
                    )
                    existing.qty_issued = new_issued
                    existing.pending_qty = pending
                    existing.status = status
                    existing.quantity_before = available_before
                    existing.quantity_after = available_after
                    existing.transaction_quantity = qty
                    existing.last_action = "issue"
                    existing.date = datetime.now(IST)
                    existing.last_updated = datetime.now(IST)
                    existing.notes = notes or existing.notes
                    db.session.commit()
                else:
                    doc = Transaction(
                        component_id=component.id,
                        lab_id=lab_oid,
                        campus=campus_val,
                        person_name=person_name,
                        purpose=purpose,
                        qty_issued=qty,
                        qty_returned=0,
                        pending_qty=qty,
                        status="Issued",
                        issue_date=datetime.now(IST),
                        date=datetime.now(IST),
                        quantity_before=available_before,
                        quantity_after=available_after,
                        transaction_quantity=qty,
                        last_action="issue",
                        notes=notes,
                        last_updated=datetime.now(IST),
                    )
                    db.session.add(doc)
                    db.session.commit()

                component.quantity = quantity_after_physical
                component.last_updated = datetime.now(IST)
                db.session.commit()

            elif transaction_type == "return":
                current_stock = component.quantity or 0
                damaged = component.damaged_quantity or 0
                campus_val = campus or None

                existing = Transaction.query.filter(
                    Transaction.component_id == component.id,
                    Transaction.lab_id == lab_oid,
                    Transaction.campus == campus_val,
                    Transaction.person_name == person_name,
                    Transaction.purpose == purpose,
                    Transaction.status.in_(["Issued", "Partially Returned"]),
                ).first()
                if not existing:
                    raise ValueError(
                        "No matching issued transaction found to return against "
                        "(check Component / Lab / Campus / Person / Purpose)."
                    )

                qty_issued = existing.qty_issued or 0
                qty_returned = existing.qty_returned or 0
                pending = qty_issued - qty_returned

                if pending <= 0:
                    raise ValueError(
                        "No pending quantity left to return for this transaction."
                    )
                if qty > pending:
                    raise ValueError(
                        f"Return quantity ({qty}) cannot exceed pending quantity ({pending})."
                    )

                new_returned = qty_returned + qty
                new_pending = qty_issued - new_returned
                status = "Completed" if new_pending <= 0 else "Partially Returned"
                quantity_after_physical = current_stock + qty

                available_before = max(current_stock - damaged, 0)
                available_after = max(quantity_after_physical - damaged, 0)

                existing.qty_returned = new_returned
                existing.pending_qty = new_pending
                existing.status = status
                existing.quantity_before = available_before
                existing.quantity_after = available_after
                existing.transaction_quantity = qty
                existing.last_action = "return"
                existing.date = datetime.now(IST)
                existing.last_updated = datetime.now(IST)
                existing.notes = (existing.notes or "") + (
                    f"\nReturn: {notes}" if notes else ""
                )
                db.session.commit()

                component.quantity = quantity_after_physical
                component.last_updated = datetime.now(IST)
                db.session.commit()
            else:
                return render_add_tx_error("Invalid transaction type.")
        except ValueError as e:
            return render_add_tx_error(str(e))

        flash("Transaction recorded successfully.", "success")
        return redirect(url_for("transactions"))

    return render_template(
        "add_transaction.html",
        components=components,
        labs=labs,
        preselected_component_id=preselected_component_id,
        preselected_type=preselected_type,
        preselected_lab_id=preselected_lab_id,
    )


@app.route("/transactions/<int:transaction_id>/edit", methods=["GET", "POST"])
@login_required
def edit_transaction(transaction_id):
    txn = Transaction.query.get(transaction_id)
    if not txn:
        flash("Transaction not found.", "danger")
        return redirect(url_for("transactions"))

    if is_trainer() and txn.lab_id not in get_trainer_lab_ids():
        flash("You are not allowed to edit this transaction.", "danger")
        return redirect(url_for("transactions"))

    component = Component.query.get(txn.component_id)
    lab = Lab.query.get(txn.lab_id) if txn.lab_id else None
    qty_issued = int(txn.qty_issued or 0)
    qty_returned = int(txn.qty_returned or 0)
    pending = int(txn.pending_qty or (qty_issued - qty_returned))

    if request.method == "POST":
        return_now_raw = request.form.get("return_now") or "0"
        notes = request.form.get("notes", "").strip()
        try:
            return_now = int(return_now_raw)
        except ValueError:
            flash("Return quantity must be a valid number.", "danger")
            return redirect(url_for("edit_transaction", transaction_id=transaction_id))
        if return_now <= 0:
            flash("No changes made (return quantity must be > 0).", "info")
            return redirect(url_for("edit_transaction", transaction_id=transaction_id))
        try:
            current_stock = component.quantity or 0
            damaged = component.damaged_quantity or 0
            lab_oid = txn.lab_id
            campus = txn.campus
            person_name = txn.person_name
            purpose = txn.purpose

            existing = Transaction.query.filter(
                Transaction.component_id == component.id,
                Transaction.lab_id == lab_oid,
                Transaction.campus == campus,
                Transaction.person_name == person_name,
                Transaction.purpose == purpose,
                Transaction.status.in_(["Issued", "Partially Returned"]),
            ).first()
            if not existing:
                raise ValueError(
                    "No matching issued transaction found to return against "
                    "(check Component / Lab / Campus / Person / Purpose)."
                )

            qty_issued = existing.qty_issued or 0
            qty_returned = existing.qty_returned or 0
            pending = qty_issued - qty_returned

            if pending <= 0:
                raise ValueError(
                    "No pending quantity left to return for this transaction."
                )
            if return_now > pending:
                raise ValueError(
                    f"Return quantity ({return_now}) cannot exceed pending quantity ({pending})."
                )

            new_returned = qty_returned + return_now
            new_pending = qty_issued - new_returned
            status = "Completed" if new_pending <= 0 else "Partially Returned"
            quantity_after_physical = current_stock + return_now

            available_before = max(current_stock - damaged, 0)
            available_after = max(quantity_after_physical - damaged, 0)

            existing.qty_returned = new_returned
            existing.pending_qty = new_pending
            existing.status = status
            existing.quantity_before = available_before
            existing.quantity_after = available_after
            existing.transaction_quantity = return_now
            existing.last_action = "return"
            existing.date = datetime.now(IST)
            existing.last_updated = datetime.now(IST)
            existing.notes = (existing.notes or "") + (
                f"\nReturn: {notes}" if notes else ""
            )
            db.session.commit()

            component.quantity = quantity_after_physical
            component.last_updated = datetime.now(IST)
            db.session.commit()

            flash("Return transaction recorded successfully.", "success")
            return redirect(url_for("edit_transaction", transaction_id=transaction_id))
        except ValueError as e:
            flash(str(e), "danger")
            return redirect(url_for("edit_transaction", transaction_id=transaction_id))

    return render_template(
        "edit_transaction.html",
        txn=txn,
        component=component,
        lab=lab,
        qty_issued=qty_issued,
        qty_returned=qty_returned,
        pending=pending,
    )


@app.route("/transactions/<int:transaction_id>/delete", methods=["POST"])
@login_required
def delete_transaction(transaction_id):
    txn = Transaction.query.get(transaction_id)
    if not txn:
        flash("Transaction not found.", "danger")
        return redirect(url_for("transactions"))

    if is_trainer() and txn.lab_id not in get_trainer_lab_ids():
        flash("You are not allowed to delete this transaction.", "danger")
        return redirect(url_for("transactions"))

    db.session.delete(txn)
    db.session.commit()
    flash("Transaction deleted.", "info")
    return redirect(url_for("transactions"))


@app.route("/transactions/<int:transaction_id>/view")
@login_required
def view_transaction(transaction_id):
    return redirect(url_for("edit_transaction", transaction_id=transaction_id))


# ---------- Trainers (Admin Only) ---------- #
@app.route("/trainers", methods=["GET"])
@login_required
def trainers():
    if not is_admin():
        flash("Only admin can view trainers.", "danger")
        return redirect(url_for("index"))

    trainers_list = Trainer.query.options(db.joinedload(Trainer.labs)).order_by(
        Trainer.name
    ).all()
    return render_template("trainers.html", trainers=trainers_list, labs=Lab.query.all())


@app.route("/trainers/add", methods=["GET", "POST"])
@login_required
def add_trainer():
    if not is_admin():
        flash("Only admin can create trainers.", "danger")
        return redirect(url_for("trainers"))

    labs = Lab.query.order_by(Lab.name).all()

    if request.method == "POST":
        name = request.form.get("name", "").strip()
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "").strip()
        phone = request.form.get("phone", "").strip()
        email = request.form.get("email", "").strip()
        lab_ids = request.form.getlist("lab_ids")

        if not (name and username and password):
            flash("Name, username and password are required.", "danger")
            return render_template("add_trainer.html", labs=labs)

        existing = Trainer.query.filter_by(username=username).first()
        if existing:
            flash("Username already exists. Choose another.", "danger")
            return render_template("add_trainer.html", labs=labs)

        trainer = Trainer(
            name=name,
            username=username,
            password=password,
            phone_number=phone or None,
            email=email or None,
        )

        # assign labs
        for lab_id in lab_ids:
            try:
                lab_obj = Lab.query.get(int(lab_id))
                if lab_obj:
                    trainer.labs.append(lab_obj)
            except ValueError:
                continue

        db.session.add(trainer)
        db.session.commit()
        flash("Trainer created successfully.", "success")
        return redirect(url_for("trainers"))

    return render_template("add_trainer.html", labs=labs)


@app.route("/trainers/<int:trainer_id>/edit", methods=["GET", "POST"])
@login_required
def edit_trainer(trainer_id):
    if not is_admin():
        flash("Only admin can edit trainers.", "danger")
        return redirect(url_for("trainers"))

    trainer = Trainer.query.options(db.joinedload(Trainer.labs)).get(trainer_id)
    if not trainer:
        flash("Trainer not found.", "danger")
        return redirect(url_for("trainers"))

    labs = Lab.query.order_by(Lab.name).all()
    assigned_lab_ids = [lab.id for lab in trainer.labs]

    if request.method == "POST":
        name = request.form.get("name", "").strip()
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "").strip()
        phone = request.form.get("phone", "").strip()
        email = request.form.get("email", "").strip()
        lab_ids = request.form.getlist("lab_ids")

        if not (name and username):
            flash("Name and username are required.", "danger")
            return render_template(
                "edit_trainer.html",
                trainer=trainer,
                labs=labs,
                assigned_lab_ids=assigned_lab_ids,
            )

        existing = Trainer.query.filter(
            Trainer.username == username, Trainer.id != trainer.id
        ).first()
        if existing:
            flash("Username already taken by another trainer.", "danger")
            return render_template(
                "edit_trainer.html",
                trainer=trainer,
                labs=labs,
                assigned_lab_ids=assigned_lab_ids,
            )

        trainer.name = name
        trainer.username = username
        if password:
            trainer.password = password  # plain; you may hash this later

        trainer.phone_number = phone or None
        trainer.email = email or None

        # update labs
        trainer.labs.clear()
        for lab_id in lab_ids:
            try:
                lab_obj = Lab.query.get(int(lab_id))
                if lab_obj:
                    trainer.labs.append(lab_obj)
            except ValueError:
                continue

        db.session.commit()
        flash("Trainer updated successfully.", "success")
        return redirect(url_for("trainers"))

    return render_template(
        "edit_trainer.html",
        trainer=trainer,
        labs=labs,
        assigned_lab_ids=assigned_lab_ids,
    )


@app.route("/trainers/<int:trainer_id>/delete", methods=["POST"])
@login_required
def delete_trainer(trainer_id):
    if not is_admin():
        flash("Only admin can delete trainers.", "danger")
        return redirect(url_for("trainers"))

    trainer = Trainer.query.get(trainer_id)
    if not trainer:
        flash("Trainer not found.", "danger")
        return redirect(url_for("trainers"))

    db.session.delete(trainer)
    db.session.commit()
    flash("Trainer deleted.", "info")
    return redirect(url_for("trainers"))


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=True)
