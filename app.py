from __future__ import annotations

import io
import os
import secrets
import urllib.request
from datetime import datetime
from functools import wraps
from pathlib import Path
from openpyxl import load_workbook
from typing import Any
from zoneinfo import ZoneInfo
from supabase import create_client

import boto3
import cloudinary
import cloudinary.uploader
import psycopg
from PIL import Image, ImageOps
from pillow_heif import register_heif_opener

register_heif_opener()
from psycopg.rows import dict_row
from flask import (
    Flask,
    flash,
    g,
    redirect,
    render_template,
    request,
    send_file,
    send_from_directory,
    session,
    url_for,
)
from reportlab.lib.pagesizes import A4
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename


# =========================
# CONFIG
# =========================

DATABASE_URL = os.environ.get("DATABASE_URL")
if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL non configurata")

app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "cambia-questa-secret-key")
app.config["MAX_CONTENT_LENGTH"] = 30 * 1024 * 1024

SUPABASE_URL = os.environ.get("SUPABASE_URL")
SUPABASE_SERVICE_KEY = os.environ.get("SUPABASE_SERVICE_KEY")
SUPABASE_BUCKET = os.environ.get("SUPABASE_BUCKET", "furgoni-foto")

supabase = create_client(
    SUPABASE_URL,
    SUPABASE_SERVICE_KEY
)


cloudinary.config(secure=True)

DEFAULT_ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "admin12345")

DEFAULT_APPALTI = [
    "AmazonDPI3",
    "AmazonDLO7",
    "TORTONA TABACCHI",
    "VIAREGGIO TABACCHI",
    "SAN MAURO TABACCHI",
    "GENOVA TABACCHI",
    "Sapiopiacenza",
]

PHOTO_LABELS = {
    "pickup_front": "Presa in carico - Anteriore",
    "pickup_rear": "Presa in carico - Posteriore",
    "pickup_right": "Presa in carico - Lato destro",
    "pickup_left": "Presa in carico - Lato sinistro",
    "pickup_inside": "Presa in carico - Interno",
    "return_front": "Riconsegna - Anteriore",
    "return_rear": "Riconsegna - Posteriore",
    "return_right": "Riconsegna - Lato destro",
    "return_left": "Riconsegna - Lato sinistro",
    "return_inside": "Riconsegna - Interno",
}

MAX_IMAGE_SIZE = (1280, 1280)
JPEG_QUALITY = 70


# =========================
# HELPERS
# =========================

def now_dt() -> datetime:
    return datetime.now(ZoneInfo("Europe/Rome"))


def now_iso() -> str:
    return now_dt().strftime("%Y-%m-%d %H:%M:%S")


def today_start_iso() -> str:
    return now_dt().strftime("%Y-%m-%d") + " 00:00:00"


def format_date(value: str | None) -> str:
    if not value:
        return ""
    try:
        dt = datetime.strptime(str(value), "%Y-%m-%d %H:%M:%S")
        return dt.strftime("%d/%m/%Y %H:%M")
    except ValueError:
        return str(value)


def only_date(value: str | None) -> str:
    if not value:
        return ""
    try:
        dt = datetime.strptime(str(value), "%Y-%m-%d %H:%M:%S")
        return dt.strftime("%d/%m/%Y")
    except ValueError:
        return str(value)


def slugify_username(text: str) -> str:
    cleaned = (
        text.lower()
        .replace(" ", "_")
        .replace("-", "_")
        .replace("/", "_")
        .replace(".", "_")
    )
    while "__" in cleaned:
        cleaned = cleaned.replace("__", "_")
    return cleaned.strip("_")


def get_db():
    if "db" not in g:
        g.db = psycopg.connect(DATABASE_URL, row_factory=dict_row)
    return g.db


@app.teardown_appcontext
def close_db(exception=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def current_appalto_id() -> int | None:
    return session.get("appalto_id")


def current_appalto_nome() -> str | None:
    return session.get("appalto_nome")


def optimize_image(file_obj) -> io.BytesIO:
    img = Image.open(file_obj.stream)
    img = ImageOps.exif_transpose(img)

    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    elif img.mode == "L":
        img = img.convert("RGB")

    img.thumbnail(MAX_IMAGE_SIZE)

    output = io.BytesIO()
    img.save(
        output,
        format="JPEG",
        quality=JPEG_QUALITY,
        optimize=True,
    )
    output.seek(0)
    return output


def save_single_photo(file_obj, assignment_id: int, stage: str) -> None:
    if not file_obj or not file_obj.filename:
        return

    db = get_db()

    safe_name = secure_filename(file_obj.filename)
    base_name = Path(safe_name).stem or "foto"

    optimized_file = optimize_image(file_obj)
    file_bytes = optimized_file.read()

    r2_bucket = os.environ.get("R2_BUCKET")
    r2_endpoint = os.environ.get("R2_ENDPOINT")
    r2_access_key = os.environ.get("R2_ACCESS_KEY_ID")
    r2_secret_key = os.environ.get("R2_SECRET_ACCESS_KEY")
    r2_public_url = os.environ.get("R2_PUBLIC_URL")

    s3_client = boto3.client(
        "s3",
        endpoint_url=r2_endpoint,
        aws_access_key_id=r2_access_key,
        aws_secret_access_key=r2_secret_key,
    )

    filename = f"{assignment_id}_{stage}_{secrets.token_hex(4)}_{base_name}.jpg"

    s3_client.put_object(
        Bucket=r2_bucket,
        Key=filename,
        Body=file_bytes,
        ContentType="image/jpeg",
    )

    image_url = f"{r2_public_url}/{filename}"

    with db.cursor() as cur:
        cur.execute(
            """
            INSERT INTO photos (assignment_id, stage, filename, uploaded_at)
            VALUES (%s, %s, %s, %s)
            """,
            (assignment_id, stage, image_url, now_iso()),
        )

    db.commit()


def get_assignment_photos(assignment_id: int):
    db = get_db()
    with db.cursor() as cur:
        cur.execute(
            """
            SELECT *
            FROM photos
            WHERE assignment_id = %s
            ORDER BY id ASC
            """,
            (assignment_id,),
        )
        rows = cur.fetchall()

    photos_by_stage = {key: None for key in PHOTO_LABELS.keys()}
    for row in rows:
        photos_by_stage[row["stage"]] = row

    return rows, photos_by_stage


def admin_required(view_func):
    @wraps(view_func)
    def wrapped_view(*args, **kwargs):
        if not session.get("admin_logged_in"):
            return redirect(url_for("login"))
        return view_func(*args, **kwargs)

    return wrapped_view



def release_stale_vans(appalto_id: int | None) -> None:
    if not appalto_id:
        return

    db = get_db()
    stale_cutoff = today_start_iso()

    with db.cursor() as cur:

        cur.execute(
            """
            UPDATE assignments
            SET status = 'Scaduto non riconsegnato'
            WHERE appalto_id = %s
              AND status IN ('Assegnato', 'Preso in carico')
              AND created_at < %s
            """,
            (appalto_id, stale_cutoff),
        )

        cur.execute(
            """
            SELECT id
            FROM vans
            WHERE appalto_id = %s
              AND status IN ('In uso', 'Assegnato')
            ORDER BY id
            FOR UPDATE
            """,
            (appalto_id,),
        )

        locked_ids = [row["id"] for row in cur.fetchall()]

        if locked_ids:
            cur.execute(
                """
                UPDATE vans AS v
                SET status = 'Disponibile'
                WHERE v.appalto_id = %s
                  AND v.id = ANY(%s)
                  AND v.status IN ('In uso', 'Assegnato')
                  AND NOT EXISTS (
                      SELECT 1
                      FROM assignments AS a
                      WHERE a.van_id = v.id
                        AND a.status IN (
                            'Assegnato',
                            'Preso in carico'
                        )
                  )
                """,
                (appalto_id, locked_ids),
            )

    db.commit()




# =========================
# DB INIT
# =========================

def init_db() -> None:
    with psycopg.connect(DATABASE_URL, row_factory=dict_row) as db:
        with db.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS appalti (
                    id SERIAL PRIMARY KEY,
                    nome TEXT NOT NULL UNIQUE
                );
            """)

            cur.execute("""
                CREATE TABLE IF NOT EXISTS admin_users (
                    id SERIAL PRIMARY KEY,
                    username TEXT NOT NULL UNIQUE,
                    password_hash TEXT NOT NULL,
                    appalto_id INTEGER REFERENCES appalti(id),
                    created_at TEXT NOT NULL
                );
            """)

            cur.execute("""
                ALTER TABLE admin_users
                ADD COLUMN IF NOT EXISTS appalto_id INTEGER;
            """)

            cur.execute("""
                CREATE TABLE IF NOT EXISTS drivers (
                    id SERIAL PRIMARY KEY,
                    full_name TEXT NOT NULL,
                    phone TEXT,
                    email TEXT,
                    pin TEXT,
                    appalto_id INTEGER REFERENCES appalti(id)
                );
            """)

            cur.execute("""
                ALTER TABLE drivers
                ADD COLUMN IF NOT EXISTS pin TEXT;
            """)

            cur.execute("""
                ALTER TABLE drivers
                ADD COLUMN IF NOT EXISTS appalto_id INTEGER;
            """)

            cur.execute("""
              ALTER TABLE drivers
              ADD COLUMN IF NOT EXISTS excel_ref TEXT;
           """)

            cur.execute("""
                CREATE TABLE IF NOT EXISTS vans (
                    id SERIAL PRIMARY KEY,
                    plate TEXT NOT NULL,
                    model TEXT NOT NULL,
                    current_km INTEGER DEFAULT 0,
                    status TEXT DEFAULT 'Disponibile',
                    appalto_id INTEGER REFERENCES appalti(id)
                );
            """)

            cur.execute("""
                ALTER TABLE vans
                ADD COLUMN IF NOT EXISTS appalto_id INTEGER;
            """)

            cur.execute("""
                ALTER TABLE vans
                DROP CONSTRAINT IF EXISTS vans_plate_key;
            """)

            cur.execute("""
                DROP INDEX IF EXISTS idx_vans_plate_appalto_unique;
            """)

            cur.execute("""
                CREATE TABLE IF NOT EXISTS assignments (
                    id SERIAL PRIMARY KEY,
                    driver_id INTEGER NOT NULL REFERENCES drivers(id) ON DELETE CASCADE,
                    van_id INTEGER NOT NULL REFERENCES vans(id) ON DELETE CASCADE,
                    token TEXT NOT NULL UNIQUE,
                    status TEXT NOT NULL DEFAULT 'Assegnato',
                    created_at TEXT NOT NULL,
                    pickup_at TEXT,
                    return_at TEXT,
                    pickup_km INTEGER,
                    pickup_fuel TEXT,
                    pickup_notes TEXT,
                    pickup_signature TEXT,
                    return_km INTEGER,
                    return_fuel TEXT,
                    return_notes TEXT,
                    return_signature TEXT,
                    body_ok INTEGER DEFAULT 0,
                    tyres_ok INTEGER DEFAULT 0,
                    docs_ok INTEGER DEFAULT 0,
                    lights_ok INTEGER DEFAULT 0,
                    appalto_id INTEGER REFERENCES appalti(id)
                );
            """)

            cur.execute("""
                ALTER TABLE assignments
                ADD COLUMN IF NOT EXISTS appalto_id INTEGER;
            """)

            cur.execute("""
                CREATE TABLE IF NOT EXISTS photos (
                    id SERIAL PRIMARY KEY,
                    assignment_id INTEGER NOT NULL REFERENCES assignments(id) ON DELETE CASCADE,
                    stage TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    uploaded_at TEXT NOT NULL
                );
            """)

            for nome in DEFAULT_APPALTI:
                cur.execute(
                    """
                    INSERT INTO appalti (nome)
                    VALUES (%s)
                    ON CONFLICT (nome) DO NOTHING
                    """,
                    (nome,),
                )

            cur.execute("SELECT id, nome FROM appalti ORDER BY nome")
            appalti = cur.fetchall()

            password_hash = generate_password_hash(DEFAULT_ADMIN_PASSWORD)

            for appalto in appalti:
                username = f"admin_{slugify_username(appalto['nome'])}"
                cur.execute(
                    """
                    INSERT INTO admin_users (username, password_hash, appalto_id, created_at)
                    VALUES (%s, %s, %s, %s)
                    ON CONFLICT (username) DO NOTHING
                    """,
                    (username, password_hash, appalto["id"], now_iso()),
                )

        db.commit()


# =========================
# DASHBOARD DATA
# =========================

def fetch_dashboard_data(filter_date_raw: str = "") -> dict[str, Any]:
    db = get_db()
    appalto_id = current_appalto_id()

    release_stale_vans(appalto_id)

    # Se non viene scelta una data, mostra solo oggi
    if filter_date_raw:
        try:
            selected_date = datetime.strptime(
                filter_date_raw,
                "%Y-%m-%d"
            ).strftime("%Y-%m-%d")
        except ValueError:
            selected_date = now_dt().strftime("%Y-%m-%d")
    else:
        selected_date = now_dt().strftime("%Y-%m-%d")

    day_start = selected_date + " 00:00:00"
    day_end = selected_date + " 23:59:59"

    with db.cursor() as cur:

        # AUTISTI
        cur.execute(
            """
            SELECT *
            FROM drivers
            WHERE appalto_id = %s
            ORDER BY full_name
            """,
            (appalto_id,),
        )
        drivers = cur.fetchall()

        # FURGONI
        cur.execute(
            """
            SELECT *
            FROM vans
            WHERE appalto_id = %s
            ORDER BY plate
            """,
            (appalto_id,),
        )
        vans = cur.fetchall()

        # SOLO LE PRATICHE DEL GIORNO RICHIESTO
        cur.execute(
            """
            SELECT
                a.*,
                d.full_name AS driver_name,
                d.pin AS driver_pin,
                v.plate,
                v.model,
                (
                    SELECT COUNT(*)
                    FROM photos p
                    WHERE p.assignment_id = a.id
                ) AS photo_count,
                (
                    SELECT p.filename
                    FROM photos p
                    WHERE p.assignment_id = a.id
                    ORDER BY p.id ASC
                    LIMIT 1
                ) AS first_photo
            FROM assignments a
            JOIN drivers d ON d.id = a.driver_id
            JOIN vans v ON v.id = a.van_id
            WHERE a.appalto_id = %s
              AND a.created_at >= %s
              AND a.created_at <= %s
            ORDER BY a.created_at DESC, a.id DESC
            """,
            (appalto_id, day_start, day_end),
        )

        assignments = cur.fetchall()

        # FOTO SOLO DELLE PRATICHE VISUALIZZATE
        assignment_ids = [a["id"] for a in assignments]
        photos_by_assignment = {}

        if assignment_ids:
            cur.execute(
                """
                SELECT *
                FROM photos
                WHERE assignment_id = ANY(%s)
                ORDER BY assignment_id, id ASC
                """,
                (assignment_ids,),
            )

            all_photos = cur.fetchall()

            for photo in all_photos:
                photos_by_assignment.setdefault(
                    photo["assignment_id"],
                    []
                ).append(photo)

        # CONTATORI GENERALI
        cur.execute(
            """
            SELECT COUNT(*) AS count
            FROM assignments
            WHERE appalto_id = %s
              AND status IN ('Assegnato', 'Preso in carico')
            """,
            (appalto_id,),
        )
        active_count = cur.fetchone()["count"]

        cur.execute(
            """
            SELECT COUNT(*) AS count
            FROM assignments
            WHERE appalto_id = %s
              AND status = 'Riconsegnato'
            """,
            (appalto_id,),
        )
        completed_count = cur.fetchone()["count"]

    grouped_assignments = {}
    daily_counts = {}

    for a in assignments:
        day_key = only_date(a["created_at"])
        grouped_assignments.setdefault(day_key, []).append(a)

    for day_key, items in grouped_assignments.items():
        unique_plates = {item["plate"] for item in items}
        daily_counts[day_key] = len(unique_plates)

    return {
        "drivers": drivers,
        "vans": vans,
        "assignments": assignments,
        "grouped_assignments": grouped_assignments,
        "daily_counts": daily_counts,
        "active_count": active_count,
        "completed_count": completed_count,
        "appalto_nome": current_appalto_nome(),
        "photos_by_assignment": photos_by_assignment,
        "photo_labels": PHOTO_LABELS,
    }

# =========================
# AUTH
# =========================

@app.route("/")
def home():
    if session.get("admin_logged_in"):
        return redirect(url_for("dashboard"))
    return redirect(url_for("login"))


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "").strip()

        db = get_db()
        with db.cursor() as cur:
            cur.execute(
                """
                SELECT au.*, a.nome AS appalto_nome
                FROM admin_users au
                LEFT JOIN appalti a ON a.id = au.appalto_id
                WHERE au.username = %s
                """,
                (username,),
            )
            user = cur.fetchone()

        if user and check_password_hash(user["password_hash"], password):
            session["admin_logged_in"] = True
            session["admin_username"] = username
            session["appalto_id"] = user["appalto_id"]
            session["appalto_nome"] = user["appalto_nome"]
            flash("Login effettuato correttamente.", "success")
            return redirect(url_for("dashboard"))

        flash("Credenziali non valide.", "error")

    return render_template("login.html")


@app.route("/logout")
def logout():
    session.clear()
    flash("Logout eseguito.", "success")
    return redirect(url_for("login"))


# =========================
# ADMIN ROUTES
# =========================

@app.route("/dashboard")
@admin_required
def dashboard():

    sort_mode = request.args.get("sort", "date")
    filter_date_raw = request.args.get("filter_date", "").strip()

    if not filter_date_raw:
        filter_date_raw = now_dt().strftime("%Y-%m-%d")

    try:
        selected_date = datetime.strptime(
            filter_date_raw, "%Y-%m-%d"
        ).date()
    except ValueError:
        selected_date = now_dt().date()
        filter_date_raw = selected_date.isoformat()

    data = fetch_dashboard_data(filter_date_raw)

    if sort_mode == "alpha":
        for day in data["grouped_assignments"]:
            data["grouped_assignments"][day] = sorted(
                data["grouped_assignments"][day],
                key=lambda x: x["driver_name"].split()[-1].lower()
            )

    db = get_db()
    appalto_id = current_appalto_id()

    with db.cursor() as cur:
        cur.execute(
            """
            SELECT
                dva.id,
                dva.assignment_date,
                dva.driver_id,
                dva.van_id,
                d.full_name AS driver_name,
                d.excel_ref,
                v.plate,
                v.model,
                v.status AS van_status
            FROM daily_van_assignments dva
            JOIN drivers d ON d.id = dva.driver_id
            JOIN vans v ON v.id = dva.van_id
            WHERE dva.appalto_id = %s
              AND dva.assignment_date = %s
              AND d.appalto_id = %s
              AND v.appalto_id = %s
            ORDER BY d.full_name
            """,
            (
                appalto_id,
                selected_date,
                appalto_id,
                appalto_id,
            ),
        )

        daily_assignments = cur.fetchall()

    data["daily_assignments"] = daily_assignments
    data["daily_assignment_count"] = len(daily_assignments)
    data["sort_mode"] = sort_mode
    data["filter_date_raw"] = filter_date_raw

    return render_template("dashboard.html", **data)
    

@app.route("/admin/manage", methods=["GET", "POST"])
@admin_required
def manage_admin():
    db = get_db()

    if request.method == "POST":
        action = request.form.get("action", "").strip()

        if action == "create":
            username = request.form.get("username", "").strip()
            password = request.form.get("password", "").strip()
            appalto_id = request.form.get("appalto_id", "").strip()

            if not username or not password or not appalto_id:
                flash("Username, password e appalto sono obbligatori.", "error")
                return redirect(url_for("manage_admin"))

            try:
                password_hash = generate_password_hash(password)

                with db.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO admin_users (username, password_hash, appalto_id, created_at)
                        VALUES (%s, %s, %s, %s)
                        """,
                        (username, password_hash, int(appalto_id), now_iso()),
                    )
                db.commit()
                flash("Admin creato correttamente.", "success")
            except psycopg.errors.UniqueViolation:
                db.rollback()
                flash("Username già esistente.", "error")
            except Exception:
                db.rollback()
                flash("Errore durante la creazione dell'admin.", "error")

            return redirect(url_for("manage_admin"))

        if action == "change_password":
            user_id = request.form.get("user_id", "").strip()
            new_password = request.form.get("new_password", "").strip()

            if not user_id or not new_password:
                flash("Nuova password mancante.", "error")
                return redirect(url_for("manage_admin"))

            try:
                password_hash = generate_password_hash(new_password)

                with db.cursor() as cur:
                    cur.execute(
                        """
                        UPDATE admin_users
                        SET password_hash = %s
                        WHERE id = %s
                        """,
                        (password_hash, int(user_id)),
                    )
                db.commit()
                flash("Password aggiornata correttamente.", "success")
            except Exception:
                db.rollback()
                flash("Errore durante l'aggiornamento della password.", "error")

            return redirect(url_for("manage_admin"))

        if action == "delete":
            user_id = request.form.get("user_id", "").strip()

            if not user_id:
                flash("Admin non valido.", "error")
                return redirect(url_for("manage_admin"))

            try:
                with db.cursor() as cur:
                    cur.execute(
                        """
                        DELETE FROM admin_users
                        WHERE id = %s
                        """,
                        (int(user_id),),
                    )
                db.commit()
                flash("Admin eliminato correttamente.", "success")
            except Exception:
                db.rollback()
                flash("Errore durante l'eliminazione dell'admin.", "error")

            return redirect(url_for("manage_admin"))

    with db.cursor() as cur:
        cur.execute(
            """
            SELECT
                au.id,
                au.username,
                au.appalto_id,
                a.nome AS appalto_nome
            FROM admin_users au
            LEFT JOIN appalti a ON a.id = au.appalto_id
            ORDER BY au.username
            """
        )
        admins = cur.fetchall()

        cur.execute(
            """
            SELECT id, nome
            FROM appalti
            ORDER BY nome
            """
        )
        appalti = cur.fetchall()

    return render_template(
        "manage_admin.html",
        admins=admins,
        appalti=appalti,
        appalto_nome=current_appalto_nome(),
    )

@app.post("/assignments/import-excel")
@admin_required
def import_daily_assignments():
    excel_file = request.files.get("excel_file")
    appalto_id = current_appalto_id()

    if not excel_file or not excel_file.filename:
        flash("Seleziona un file Excel.", "error")
        return redirect(url_for("dashboard"))

    if not excel_file.filename.lower().endswith((".xlsx", ".xlsm")):
        flash("Formato Excel non valido.", "error")
        return redirect(url_for("dashboard"))

    try:
        workbook = load_workbook(
            excel_file.stream,
            data_only=True,
            read_only=True,
        )

        try:
            if "ASSEGNAZIONE_GIORNO" not in workbook.sheetnames:
                flash("Foglio ASSEGNAZIONE_GIORNO non trovato.", "error")
                return redirect(url_for("dashboard"))

            sheet = workbook["ASSEGNAZIONE_GIORNO"]
            sheet.reset_dimensions()
            assignment_date = sheet["A1"].value

            if not isinstance(assignment_date, datetime):
                flash("Data Excel non valida.", "error")
                return redirect(url_for("dashboard"))

            assignment_date = assignment_date.date()
            rows = []

            for row in sheet.iter_rows(
                min_row=3,
                max_col=4,
                values_only=True,
            ):
                plate, model, status, driver_ref = row

                plate = str(plate or "").strip().upper()
                status = str(status or "").strip().upper()
                driver_ref = str(driver_ref or "").strip().upper()

                if plate in ("", "0"):
                    continue

                if driver_ref in ("", "0"):
                    continue

                if status != "OPERATIONAL":
                    continue

                rows.append((plate, driver_ref))

        finally:
            workbook.close()

    except Exception:
        flash("Impossibile leggere il file Excel.", "error")
        return redirect(url_for("dashboard"))

    if not rows:
        flash("Nessuna assegnazione valida nel file.", "error")
        return redirect(url_for("dashboard"))

    today = now_dt().date()

    if assignment_date < today:
        flash("Non puoi modificare una giornata passata.", "error")
        return redirect(url_for("dashboard"))

    db = None
    errors = []
    added = 0
    updated = 0
    unchanged = 0

    try:
        db = get_db()

        with db.cursor() as cur:

            cur.execute(
                "SELECT pg_advisory_xact_lock(%s, %s)",
                (appalto_id, assignment_date.toordinal()),
            )

            cur.execute(
                """
                SELECT id, UPPER(TRIM(excel_ref)) AS excel_ref
                FROM drivers
                WHERE appalto_id = %s
                ORDER BY id
                FOR UPDATE
                """,
                (appalto_id,),
            )

            drivers_map = {}

            for driver in cur.fetchall():
                ref = driver["excel_ref"]

                if ref:
                    drivers_map.setdefault(ref, []).append(
                        driver["id"]
                    )

            cur.execute(
                """
                SELECT id, driver_id, van_id
                FROM daily_van_assignments
                WHERE appalto_id = %s
                AND assignment_date = %s
                ORDER BY id
                FOR UPDATE
                """,
                (appalto_id, assignment_date),
            )

            existing = {
                row["driver_id"]: row
                for row in cur.fetchall()
            }

            cur.execute(
                """
                SELECT id, UPPER(TRIM(plate)) AS plate, status
                FROM vans
                WHERE appalto_id = %s
                ORDER BY id
                FOR UPDATE
                """,
                (appalto_id,),
            )

            vans_map = {}

            for van in cur.fetchall():
                vans_map.setdefault(
                    van["plate"], []
                ).append(van)

            active_by_driver = {}
            active_by_van = {}

            if assignment_date == today:

                cur.execute(
                    """
                    SELECT driver_id, van_id
                    FROM assignments
                    WHERE appalto_id = %s
                    AND status IN (
                        'Assegnato',
                        'Preso in carico'
                    )
                    """,
                    (appalto_id,),
                )

                for item in cur.fetchall():

                    active_by_driver.setdefault(
                        item["driver_id"], set()
                    ).add(item["van_id"])

                    active_by_van.setdefault(
                        item["van_id"], set()
                    ).add(item["driver_id"])

            driver_counts = {}
            van_counts = {}
            candidates = []

            for plate, driver_ref in rows:

                matched_drivers = drivers_map.get(
                    driver_ref, []
                )

                matched_vans = vans_map.get(plate, [])

                if len(matched_drivers) != 1:
                    errors.append(
                        f"{driver_ref}: autista non riconosciuto o ambiguo."
                    )
                    continue

                if len(matched_vans) != 1:
                    errors.append(
                        f"{plate}: targa non riconosciuta o ambigua."
                    )
                    continue

                driver_id = matched_drivers[0]
                van = matched_vans[0]
                van_id = van["id"]

                driver_counts[driver_id] = (
                    driver_counts.get(driver_id, 0) + 1
                )

                van_counts[van_id] = (
                    van_counts.get(van_id, 0) + 1
                )

                candidates.append(
                    (driver_id, van, driver_ref, plate)
                )

            changes = {}

            for driver_id, van, driver_ref, plate in candidates:

                van_id = van["id"]
                old = existing.get(driver_id)

                if driver_counts[driver_id] > 1:
                    errors.append(
                        f"{driver_ref}: autista duplicato nel file."
                    )
                    continue

                if van_counts[van_id] > 1:
                    errors.append(
                        f"{plate}: furgone duplicato nel file."
                    )
                    continue

                if old and old["van_id"] == van_id:
                    unchanged += 1
                    continue

                if assignment_date == today:

                    active_vans = active_by_driver.get(
                        driver_id, set()
                    )

                    active_drivers = active_by_van.get(
                        van_id, set()
                    )

                    if active_vans - {van_id}:
                        errors.append(
                            f"{driver_ref}: pratica attiva su un altro furgone."
                        )
                        continue

                    if active_drivers - {driver_id}:
                        errors.append(
                            f"{plate}: furgone in uso da un altro autista."
                        )
                        continue

                    if (
                        van["status"] != "Disponibile"
                        and van_id not in active_vans
                    ):
                        errors.append(
                            f"{plate}: furgone non disponibile."
                        )
                        continue

                changes[driver_id] = (
                    van_id, driver_ref, plate
                )

            while True:

                final_assignments = {
                    driver_id: row["van_id"]
                    for driver_id, row in existing.items()
                }

                for driver_id, change in changes.items():
                    final_assignments[driver_id] = change[0]

                owners = {}

                for driver_id, van_id in final_assignments.items():
                    owners.setdefault(
                        van_id, []
                    ).append(driver_id)

                rejected = set()

                for van_id, driver_ids in owners.items():

                    if len(driver_ids) > 1:

                        for driver_id in driver_ids:

                            if driver_id in changes:
                                rejected.add(driver_id)

                if not rejected:
                    break

                for driver_id in rejected:

                    van_id, driver_ref, plate = changes.pop(
                        driver_id
                    )

                    errors.append(
                        f"{driver_ref} - {plate}: "
                        "furgone gia riservato a un altro autista."
                    )

            old_ids = [
                existing[driver_id]["id"]
                for driver_id in changes
                if driver_id in existing
            ]

            if old_ids:

                cur.execute(
                    """
                    DELETE FROM daily_van_assignments
                    WHERE appalto_id = %s
                    AND assignment_date = %s
                    AND id = ANY(%s)
                    """,
                    (
                        appalto_id,
                        assignment_date,
                        old_ids,
                    ),
                )

            new_rows = []

            for driver_id, change in changes.items():

                van_id = change[0]

                new_rows.append(
                    (
                        assignment_date,
                        driver_id,
                        van_id,
                        appalto_id,
                    )
                )

                if driver_id in existing:
                    updated += 1
                else:
                    added += 1

            if new_rows:

                cur.executemany(
                    """
                    INSERT INTO daily_van_assignments (
                        assignment_date,
                        driver_id,
                        van_id,
                        appalto_id
                    )
                    VALUES (%s, %s, %s, %s)
                    """,
                    new_rows,
                )

            total = len(final_assignments)

        db.commit()

    except Exception:

        if db is not None:
            try:
                db.rollback()
            except Exception:
                pass

        app.logger.exception(
            "Errore importazione assegnazioni Excel"
        )

        flash(
            "Importazione non riuscita. "
            "Controllare la connessione al database e riprovare.",
            "error",
        )

        return redirect(url_for("dashboard"))

    flash(
        f"Data: {assignment_date.strftime('%d/%m/%Y')} - "
        f"Nuove: {added} - "
        f"Aggiornate: {updated} - "
        f"Invariate: {unchanged} - "
        f"Segnalazioni: {len(errors)} - "
        f"Totale assegnazioni: {total}",
        "success",
    )

    for error in errors:
        flash(error, "error")

    return redirect(url_for(
        "dashboard",
        filter_date=assignment_date.isoformat(),
    ))

@app.post("/daily-assignments/<int:assignment_id>/edit")
@admin_required
def edit_daily_assignment(assignment_id):
    appalto_id = current_appalto_id()
    van_id = request.form.get("van_id", type=int)

    if not van_id:
        flash("Seleziona un furgone.", "error")
        return redirect(url_for("dashboard"))

    db = get_db()

    try:
        with db.cursor() as cur:
            cur.execute(
                """
                SELECT *
                FROM daily_van_assignments
                WHERE id = %s AND appalto_id = %s
                FOR UPDATE
                """,
                (assignment_id, appalto_id),
            )

            assignment = cur.fetchone()

            if not assignment:
                flash("Assegnazione non trovata.", "error")
                return redirect(url_for("dashboard"))

            assignment_date = assignment["assignment_date"]

            if assignment_date < now_dt().date():
                flash("Non puoi modificare una giornata passata.", "error")
                return redirect(url_for("dashboard"))

            cur.execute(
                """
                SELECT id, status FROM vans
                WHERE id = %s AND appalto_id = %s
                FOR UPDATE
                """,
                (van_id, appalto_id),
            )

            van = cur.fetchone()

            if not van:
                flash("Furgone non valido.", "error")
                return redirect(url_for("dashboard"))

            if (
                assignment_date == now_dt().date()
                and van_id != assignment["van_id"]
                and van["status"] != "Disponibile"
            ):
                flash("Furgone attualmente non disponibile.", "error")
                return redirect(url_for(
                    "dashboard",
                    filter_date=assignment_date.isoformat(),
                ))

            cur.execute(
                """
                SELECT id FROM daily_van_assignments
                WHERE assignment_date = %s
                AND appalto_id = %s
                AND van_id = %s
                AND id != %s
                """,
                (assignment_date, appalto_id, van_id, assignment_id),
            )

            if cur.fetchone():
                flash("Furgone gia assegnato a un altro autista.", "error")
                return redirect(url_for(
                    "dashboard",
                    filter_date=assignment_date.isoformat(),
                ))

            cur.execute(
                """
                UPDATE daily_van_assignments
                SET van_id = %s
                WHERE id = %s AND appalto_id = %s
                """,
                (van_id, assignment_id, appalto_id),
            )

        db.commit()

        flash("Assegnazione modificata correttamente.", "success")

        return redirect(url_for(
            "dashboard",
            filter_date=assignment_date.isoformat(),
        ))

    except Exception:
        db.rollback()
        app.logger.exception("Errore modifica assegnazione")
        flash("Modifica non riuscita.", "error")
        return redirect(url_for("dashboard"))
        
 
@app.post("/drivers/bulk-edit")
@admin_required
def bulk_edit_drivers():
    db = get_db()
    scope = current_appalto_id()

    try:
        with db.cursor() as cur:
            cur.execute(
                """
                SELECT id, full_name, excel_ref
                FROM drivers
                WHERE appalto_id = %s
                ORDER BY id
                FOR UPDATE
                """,
                (scope,),
            )

            rows = {r["id"]: r for r in cur.fetchall()}
            changes = []

            for key in request.form:
                if not key.startswith("name_"):
                    continue

                i = int(key[5:])
                r = rows.get(i)

                if not r:
                    raise ValueError("Autista non trovato.")

                name = request.form[key].strip()
                ref = request.form.get(
                    f"ref_{i}", ""
                ).strip().upper() or None

                if not name:
                    raise ValueError("Nome obbligatorio.")

                old_ref = (
                    str(r["excel_ref"] or "").strip().upper()
                    or None
                )

                if name != r["full_name"] or ref != old_ref:
                    changes.append((name, ref, i, scope))
                    r["excel_ref"] = ref

            refs = [
                str(r["excel_ref"]).strip().upper()
                for r in rows.values()
                if r["excel_ref"]
            ]

            if len(refs) != len(set(refs)):
                raise ValueError("Riferimenti Excel duplicati.")

            if changes:
                cur.executemany(
                    """
                    UPDATE drivers
                    SET full_name = %s, excel_ref = %s
                    WHERE id = %s AND appalto_id = %s
                    """,
                    changes,
                )

        db.commit()

        flash(
            f"Autisti aggiornati: {len(changes)}",
            "success",
        )

    except ValueError as e:
        db.rollback()
        flash(str(e), "error")

    except Exception:
        db.rollback()
        app.logger.exception("Salvataggio autisti")
        flash("Salvataggio annullato.", "error")

    return redirect(url_for(
        "dashboard",
        filter_date=request.form.get("filter_date", ""),
    ))


@app.post("/daily-assignments/bulk-edit")
@admin_required
def bulk_edit_daily_assignments():
    db = get_db()
    scope = current_appalto_id()
    date_raw = request.form.get("filter_date", "")

    try:
        day = datetime.strptime(
            date_raw, "%Y-%m-%d"
        ).date()

        today = now_dt().date()

        if day < today:
            raise ValueError(
                "Non puoi modificare una giornata passata."
            )

        with db.cursor() as cur:
            cur.execute(
                "SELECT pg_advisory_xact_lock(%s, %s)",
                (scope, day.toordinal()),
            )

            cur.execute(
                """
                SELECT id FROM drivers
                WHERE appalto_id = %s
                ORDER BY id
                FOR UPDATE
                """,
                (scope,),
            )

            cur.fetchall()

            cur.execute(
                """
                SELECT id, driver_id, van_id
                FROM daily_van_assignments
                WHERE appalto_id = %s
                AND assignment_date = %s
                ORDER BY id
                FOR UPDATE
                """,
                (scope, day),
            )

            rows = {
                r["id"]: r for r in cur.fetchall()
            }

            cur.execute(
                """
                SELECT id, status FROM vans
                WHERE appalto_id = %s
                ORDER BY id
                FOR UPDATE
                """,
                (scope,),
            )

            vans = {
                r["id"]: r for r in cur.fetchall()
            }

            active = []

            if day == today:
                cur.execute(
                    """
                    SELECT driver_id, van_id
                    FROM assignments
                    WHERE appalto_id = %s
                    AND status IN (
                        'Assegnato',
                        'Preso in carico'
                    )
                    """,
                    (scope,),
                )

                active = cur.fetchall()

            reserved = {
                r["van_id"]: i
                for i, r in rows.items()
            }

            changes = []
            targets = set()

            for key in request.form:
                if not key.startswith("van_"):
                    continue

                i = int(key[4:])
                v = int(request.form[key])
                r = rows.get(i)

                if not r or v not in vans:
                    raise ValueError(
                        "Assegnazione non valida. "
                        "Aggiorna la pagina."
                    )

                if v == r["van_id"]:
                    continue

                if v in reserved or v in targets:
                    raise ValueError(
                        "Furgone gia riservato "
                        "o selezionato due volte."
                    )

                if day == today and (
                    vans[v]["status"] != "Disponibile"
                    or any(
                        x["driver_id"] == r["driver_id"]
                        or x["van_id"] == v
                        for x in active
                    )
                ):
                    raise ValueError(
                        "Pratica attiva o "
                        "furgone non disponibile."
                    )

                targets.add(v)
                changes.append((v, i, scope))

            if changes:
                cur.executemany(
                    """
                    UPDATE daily_van_assignments
                    SET van_id = %s
                    WHERE id = %s AND appalto_id = %s
                    """,
                    changes,
                )

        db.commit()

        flash(
            f"Assegnazioni aggiornate: {len(changes)}",
            "success",
        )

    except ValueError as e:
        db.rollback()
        flash(str(e), "error")

    except Exception:
        db.rollback()
        app.logger.exception("Salvataggio assegnazioni")
        flash("Salvataggio annullato.", "error")

    return redirect(url_for(
        "dashboard",
        filter_date=date_raw,
    ))

       
@app.post("/drivers/create")
@admin_required
def create_driver():
    full_name = request.form.get("full_name", "").strip()
    phone = request.form.get("phone", "").strip()
    email = request.form.get("email", "").strip()
    pin = request.form.get("pin", "").strip()
    appalto_id = current_appalto_id()

    if not full_name or not pin:
        flash("Nome e PIN sono obbligatori.", "error")
        return redirect(url_for("dashboard"))

    db = get_db()

    try:
        with db.cursor() as cur:
            cur.execute(
                "SELECT pg_advisory_xact_lock(726401)"
            )

            cur.execute(
                """
                SELECT id FROM drivers
                WHERE TRIM(pin) = %s
                LIMIT 1
                """,
                (pin,),
            )

            if cur.fetchone():
                db.rollback()
                flash(
                    "PIN gia in uso. Scegli un altro PIN.",
                    "error",
                )
                return redirect(url_for("dashboard"))

            cur.execute(
                """
                INSERT INTO drivers
                (full_name, phone, email, pin, appalto_id)
                VALUES (%s, %s, %s, %s, %s)
                """,
                (full_name, phone, email, pin, appalto_id),
            )

        db.commit()
        flash("Autista creato correttamente.", "success")

    except psycopg.errors.UniqueViolation:
        db.rollback()
        flash("PIN gia in uso.", "error")

    except Exception:
        db.rollback()
        app.logger.exception("Errore creazione autista")
        flash("Errore durante la creazione dell'autista.", "error")

    return redirect(url_for("dashboard"))
    
@app.post("/drivers/<int:driver_id>/edit")
@admin_required
def edit_driver(driver_id):
    full_name = request.form.get("full_name", "").strip()
    excel_ref = request.form.get("excel_ref")
    appalto_id = current_appalto_id()

    if not full_name:
        flash("Il nome è obbligatorio.", "error")
        return redirect(url_for("dashboard"))

    if excel_ref is not None:
        excel_ref = excel_ref.strip().upper() or None

    db = get_db()

    with db.cursor() as cur:
        if excel_ref:
            cur.execute(
                """
                SELECT id FROM drivers
                WHERE appalto_id = %s
                AND UPPER(TRIM(excel_ref)) = %s
                AND id <> %s
                """,
                (appalto_id, excel_ref, driver_id),
            )

            if cur.fetchone():
                flash("Riferimento Excel già utilizzato da un altro autista.", "error")
                return redirect(url_for("dashboard"))

        if "excel_ref" in request.form:
            cur.execute(
                """
                UPDATE drivers
                SET full_name = %s,
                    excel_ref = %s
                WHERE id = %s AND appalto_id = %s
                """,
                (full_name, excel_ref, driver_id, appalto_id),
            )
        else:
            cur.execute(
                """
                UPDATE drivers
                SET full_name = %s
                WHERE id = %s AND appalto_id = %s
                """,
                (full_name, driver_id, appalto_id),
            )

        updated = cur.rowcount

    db.commit()

    if updated:
        flash("Autista modificato correttamente.", "success")
    else:
        flash("Autista non trovato.", "error")

    return redirect(url_for("dashboard"))


@app.post("/drivers/delete/<int:driver_id>")
@admin_required
def delete_driver(driver_id: int):
    db = get_db()
    appalto_id = current_appalto_id()

    try:
        with db.cursor() as cur:
            cur.execute(
                """
                DELETE FROM drivers
                WHERE id = %s
                  AND appalto_id = %s
                """,
                (driver_id, appalto_id),
            )
        db.commit()
        flash("Autista eliminato correttamente.", "success")
    except Exception:
        db.rollback()
        flash("Impossibile eliminare l'autista. Potrebbe avere pratiche collegate.", "error")

    return redirect(url_for("dashboard"))


@app.post("/vans/create")
@admin_required
def create_van():
    plate = request.form.get("plate", "").strip().upper()
    model = request.form.get("model", "").strip()
    current_km = request.form.get("current_km", "0").strip()
    appalto_id = current_appalto_id()

    if not plate or not model:
        flash("Targa e modello sono obbligatori.", "error")
        return redirect(url_for("dashboard"))

    db = get_db()
    try:
        with db.cursor() as cur:
            cur.execute(
                """
                INSERT INTO vans (plate, model, current_km, status, appalto_id)
                VALUES (%s, %s, %s, %s, %s)
                """,
                (plate, model, int(current_km or 0), "Disponibile", appalto_id),
            )
        db.commit()
        flash("Furgone creato correttamente.", "success")
    except Exception:
        db.rollback()
        flash("Errore durante la creazione del furgone.", "error")

    return redirect(url_for("dashboard"))


@app.post("/vans/delete/<int:van_id>")
@admin_required
def delete_van(van_id: int):
    db = get_db()
    appalto_id = current_appalto_id()

    try:
        with db.cursor() as cur:
            cur.execute(
                """
                DELETE FROM vans
                WHERE id = %s
                  AND appalto_id = %s
                """,
                (van_id, appalto_id),
            )
        db.commit()
        flash("Furgone eliminato correttamente.", "success")
    except Exception:
        db.rollback()
        flash("Impossibile eliminare il furgone. Potrebbe avere pratiche collegate.", "error")

    return redirect(url_for("dashboard"))



@app.post("/vans/release/<int:van_id>")
@admin_required
def release_van(van_id: int):
    db = get_db()
    appalto_id = current_appalto_id()

    try:
        with db.cursor() as cur:
            cur.execute(
                """
                SELECT id, status
                FROM vans
                WHERE id = %s
                AND appalto_id = %s
                FOR UPDATE
                """,
                (van_id, appalto_id),
            )

            van = cur.fetchone()

            if not van:
                raise ValueError("Furgone non trovato.")

            cur.execute(
                """
                SELECT id
                FROM assignments
                WHERE van_id = %s
                AND status IN (
                    'Assegnato',
                    'Preso in carico'
                )
                LIMIT 1
                """,
                (van_id,),
            )

            if cur.fetchone():
                raise ValueError(
                    "Impossibile sbloccare: "
                    "esiste una pratica attiva."
                )

            if van["status"] not in (
                "In uso", "Assegnato", "Disponibile"
            ):
                raise ValueError(
                    "Stato del furgone non compatibile."
                )

            cur.execute(
                """
                UPDATE vans
                SET status = 'Disponibile'
                WHERE id = %s
                AND appalto_id = %s
                """,
                (van_id, appalto_id),
            )

        db.commit()

        flash(
            "Furgone sbloccato correttamente.",
            "success",
        )

    except ValueError as e:
        db.rollback()
        flash(str(e), "error")

    except Exception:
        db.rollback()
        app.logger.exception("Errore sblocco furgone")
        flash("Errore nello sblocco del furgone.", "error")

    return redirect(url_for("dashboard"))



# =========================
# DRIVER ROUTES
# =========================

@app.route("/driver", methods=["GET", "POST"])
def driver_select():
    db = get_db()

    driver = None
    available_vans = []
    alternative_vans = []
    assignments = []
    daily_assignment = None

    if request.method == "POST":
        action = request.form.get("action")
        pin = request.form.get("pin", "").strip()

        try:
            with db.cursor() as cur:
                cur.execute(
                    "SELECT * FROM drivers WHERE TRIM(pin) = %s",
                    (pin,),
                )

                matched_drivers = cur.fetchall()

                if len(matched_drivers) != 1 or not pin:
                    if len(matched_drivers) > 1:
                        flash(
                            "PIN gia in uso da piu autisti. "
                            "Contatta il responsabile.",
                            "error",
                        )
                    else:
                        flash("PIN non valido.", "error")

                    return redirect(url_for("driver_select"))

                driver = matched_drivers[0]
                appalto_id = driver["appalto_id"]
                today = now_dt().date()

                release_stale_vans(appalto_id)

                cur.execute(
                    "SELECT pg_advisory_xact_lock(%s, %s)",
                    (appalto_id, today.toordinal()),
                )

                cur.execute(
                    """
                    SELECT * FROM drivers
                    WHERE id = %s
                    AND TRIM(pin) = %s
                    AND appalto_id = %s
                    FOR UPDATE
                    """,
                    (driver["id"], pin, appalto_id),
                )

                driver = cur.fetchone()

                if not driver:
                    db.rollback()
                    flash("PIN non valido.", "error")
                    return redirect(url_for("driver_select"))

                cur.execute(
                    """
                    SELECT
                        a.id,
                        a.token,
                        a.status,
                        v.plate,
                        v.model
                    FROM assignments a
                    JOIN vans v ON v.id = a.van_id
                    WHERE a.driver_id = %s
                      AND a.appalto_id = %s
                      AND a.status IN (
                          'Assegnato',
                          'Preso in carico'
                      )
                    ORDER BY a.id DESC
                    """,
                    (driver["id"], appalto_id),
                )

                assignments = cur.fetchall()

                cur.execute(
                    """
                    SELECT van_id
                    FROM daily_van_assignments
                    WHERE driver_id = %s
                      AND appalto_id = %s
                      AND assignment_date = %s
                    FOR UPDATE
                    """,
                    (driver["id"], appalto_id, today),
                )

                daily_assignment = cur.fetchone()

                if not assignments:

                    cur.execute(
                        """
                        SELECT v.*
                        FROM vans v
                        WHERE v.status = 'Disponibile'
                          AND v.appalto_id = %s
                          AND NOT EXISTS (
                              SELECT 1
                              FROM daily_van_assignments dva
                              WHERE dva.van_id = v.id
                                AND dva.appalto_id = %s
                                AND dva.assignment_date = %s
                          )
                          AND NOT EXISTS (
                              SELECT 1
                              FROM assignments a
                              WHERE a.van_id = v.id
                                AND a.status IN (
                                    'Assegnato',
                                    'Preso in carico'
                                )
                          )
                        ORDER BY v.plate
                        """,
                        (appalto_id, appalto_id, today),
                    )

                    free_vans = cur.fetchall()

                    if daily_assignment:

                        alternative_vans = free_vans

                        cur.execute(
                            """
                            SELECT v.*
                            FROM vans v
                            WHERE v.id = %s
                              AND v.appalto_id = %s
                              AND v.status = 'Disponibile'
                              AND NOT EXISTS (
                                  SELECT 1
                                  FROM assignments a
                                  WHERE a.van_id = v.id
                                    AND a.status IN (
                                        'Assegnato',
                                        'Preso in carico'
                                    )
                              )
                            """,
                            (
                                daily_assignment["van_id"],
                                appalto_id,
                            ),
                        )

                        available_vans = cur.fetchall()

                        if not available_vans:
                            flash(
                                "Il furgone assegnato non e disponibile. "
                                "Puoi scegliere un furgone alternativo.",
                                "error",
                            )

                    else:
                        available_vans = free_vans

                if action in (
                    "select_van",
                    "select_alternative_van",
                ):

                    van_id = request.form.get(
                        "van_id",
                        type=int,
                    )

                    if action == "select_alternative_van":
                        allowed_ids = [
                            v["id"] for v in alternative_vans
                        ]
                    else:
                        allowed_ids = [
                            v["id"] for v in available_vans
                        ]

                    if assignments:
                        flash(
                            "Hai gia una presa in carico attiva.",
                            "error",
                        )

                    elif van_id not in allowed_ids:
                        flash(
                            "Furgone non autorizzato o non disponibile.",
                            "error",
                        )

                    else:
                        cur.execute(
                            """
                            SELECT *
                            FROM vans
                            WHERE id = %s
                              AND appalto_id = %s
                            FOR UPDATE
                            """,
                            (van_id, appalto_id),
                        )

                        van = cur.fetchone()

                        if not van or van["status"] != "Disponibile":
                            flash(
                                "Furgone non disponibile.",
                                "error",
                            )

                        else:
                            cur.execute(
                                """
                                SELECT id
                                FROM daily_van_assignments
                                WHERE van_id = %s
                                  AND appalto_id = %s
                                  AND assignment_date = %s
                                  AND driver_id != %s
                                """,
                                (
                                    van_id,
                                    appalto_id,
                                    today,
                                    driver["id"],
                                ),
                            )

                            reserved = cur.fetchone()

                            cur.execute(
                                """
                                SELECT id
                                FROM assignments
                                WHERE van_id = %s
                                  AND status IN (
                                      'Assegnato',
                                      'Preso in carico'
                                  )
                                LIMIT 1
                                """,
                                (van_id,),
                            )

                            active = cur.fetchone()

                            if reserved or active:
                                flash(
                                    "Furgone gia riservato "
                                    "o utilizzato da un altro autista.",
                                    "error",
                                )

                            else:
                                token = secrets.token_urlsafe(16)

                                cur.execute(
                                    """
                                    INSERT INTO assignments (
                                        driver_id,
                                        van_id,
                                        token,
                                        created_at,
                                        status,
                                        appalto_id
                                    )
                                    VALUES (%s, %s, %s, %s, %s, %s)
                                    """,
                                    (
                                        driver["id"],
                                        van_id,
                                        token,
                                        now_iso(),
                                        "Assegnato",
                                        appalto_id,
                                    ),
                                )

                                cur.execute(
                                    """
                                    UPDATE vans
                                    SET status = 'Assegnato'
                                    WHERE id = %s
                                      AND appalto_id = %s
                                    """,
                                    (van_id, appalto_id),
                                )

                                db.commit()

                                return redirect(
                                    url_for(
                                        "driver_portal",
                                        token=token,
                                    )
                                )

            db.commit()

        except Exception:
            db.rollback()
            app.logger.exception("Errore selezione furgone")

            flash(
                "Operazione non riuscita. Riprova.",
                "error",
            )

            return redirect(url_for("driver_select"))

    return render_template(
        "driver_select.html",
        driver=driver,
        assignments=assignments,
        available_vans=available_vans,
        alternative_vans=alternative_vans,
        daily_assignment=daily_assignment,
    )
    

@app.post("/driver/change-pin")
def driver_change_pin():
    current_pin = request.form.get("current_pin", "").strip()
    new_pin = request.form.get("new_pin", "").strip()
    confirm_pin = request.form.get("confirm_pin", "").strip()

    if not current_pin or not new_pin or not confirm_pin:
        flash("Compila tutti i campi per cambiare PIN.", "error")
        return redirect(url_for("driver_select"))

    if len(new_pin) < 4:
        flash("Il nuovo PIN deve avere almeno 4 caratteri.", "error")
        return redirect(url_for("driver_select"))

    if new_pin != confirm_pin:
        flash("Il nuovo PIN e la conferma non coincidono.", "error")
        return redirect(url_for("driver_select"))

    db = get_db()

    with db.cursor() as cur:

        cur.execute(
            """
            SELECT *
            FROM drivers
            WHERE pin = %s
            """,
            (current_pin,),
        )

        driver = cur.fetchone()

        if not driver:
            flash("PIN attuale non valido.", "error")
            return redirect(url_for("driver_select"))

        cur.execute(
        """
       SELECT id
       FROM drivers
       WHERE pin = %s
       AND id != %s
       """,
       (new_pin, driver["id"]),
       )

        existing = cur.fetchone()

        if existing:
            flash(
                "Questo PIN è già usato da un altro autista.",
                "error",
            )
            return redirect(url_for("driver_select"))

        cur.execute(
            """
            UPDATE drivers
            SET pin = %s
            WHERE id = %s
            """,
            (new_pin, driver["id"]),
        )

    db.commit()

    flash("PIN aggiornato correttamente.", "success")

    return redirect(url_for("driver_select"))


@app.route("/driver/<token>", methods=["GET", "POST"])
def driver_portal(token: str):
    db = get_db()

    with db.cursor() as cur:
        cur.execute(
            """
            SELECT
                a.*,
                d.full_name AS driver_name,
                v.plate,
                v.model,
                v.current_km
            FROM assignments a
            JOIN drivers d ON d.id = a.driver_id
            JOIN vans v ON v.id = a.van_id
            WHERE a.token = %s
            """,
            (token,),
        )

        assignment = cur.fetchone()

    if assignment is None:
        return "Link non valido.", 404

    _, photos_by_stage = get_assignment_photos(assignment["id"])

    if request.method == "POST":
        action = request.form.get("action")

        # =========================
        # PRESA IN CARICO
        # =========================

        if action == "pickup":

            required_pickup = [
                "pickup_front",
                "pickup_rear",
                "pickup_inside",
            ]

            missing_files = []

            for field_name in required_pickup:
                already_present = photos_by_stage.get(field_name) is not None

                new_file = request.files.get(field_name)

                if not already_present and (
                    not new_file or not new_file.filename
                ):
                    missing_files.append(PHOTO_LABELS[field_name])

            if missing_files:
                flash(
                    "Mancano foto obbligatorie: "
                    + ", ".join(missing_files),
                    "error",
                )

                all_photos, photos_by_stage = get_assignment_photos(
                    assignment["id"]
                )

                return render_template(
                    "driver.html",
                    assignment=assignment,
                    photos=all_photos,
                    photos_by_stage=photos_by_stage,
                    photo_labels=PHOTO_LABELS,
                )

            with db.cursor() as cur:
                cur.execute(
                    """
                    UPDATE assignments
                    SET status = 'Preso in carico',
                        pickup_at = %s,
                        pickup_km = %s,
                        pickup_fuel = %s,
                        pickup_notes = %s,
                        pickup_signature = %s,
                        body_ok = %s,
                        tyres_ok = %s,
                        docs_ok = %s,
                        lights_ok = %s
                    WHERE id = %s
                    """,
                    (
                        now_iso(),
                        request.form.get("pickup_km") or None,
                        request.form.get("pickup_fuel", ""),
                        request.form.get("pickup_notes", ""),
                        assignment["driver_name"],
                        1 if request.form.get("body_ok") else 0,
                        1 if request.form.get("tyres_ok") else 0,
                        1 if request.form.get("docs_ok") else 0,
                        1 if request.form.get("lights_ok") else 0,
                        assignment["id"],
                    ),
                )

                cur.execute(
                    """
                    UPDATE vans
                    SET status = 'In uso',
                        current_km = %s
                    WHERE id = %s
                    """,
                    (
                        request.form.get("pickup_km")
                        or assignment["current_km"],
                        assignment["van_id"],
                    ),
                )

            db.commit()

            pickup_fields = [
                "pickup_front",
                "pickup_rear",
                "pickup_right",
                "pickup_left",
                "pickup_inside",
            ]

            failed_photos = []

            for field_name in pickup_fields:
                try:
                    save_single_photo(
                        request.files.get(field_name),
                        assignment["id"],
                        field_name,
                    )

                except Exception:
                    failed_photos.append(PHOTO_LABELS[field_name])

            if failed_photos:
                flash(
                    "Presa in carico salvata, ma alcune foto non sono state caricate: "
                    + ", ".join(failed_photos),
                    "error",
                )

            else:
                flash("Presa in carico registrata.", "success")

            return redirect(
                url_for(
                    "driver_portal",
                    token=token,
                )
            )

        # =========================
        # RICONSEGNA
        # =========================

        if action == "return":

            with db.cursor() as cur:
                cur.execute(
                    """
                    UPDATE assignments
                    SET status = 'Riconsegnato',
                        return_at = %s,
                        return_km = %s,
                        return_fuel = %s,
                        return_notes = %s,
                        return_signature = %s
                    WHERE id = %s
                    """,
                    (
                        now_iso(),
                        request.form.get("return_km") or None,
                        request.form.get("return_fuel", ""),
                        request.form.get("return_notes", ""),
                        assignment["driver_name"],
                        assignment["id"],
                    ),
                )

                cur.execute(
                    """
                    UPDATE vans
                    SET status = 'Disponibile',
                        current_km = %s
                    WHERE id = %s
                    """,
                    (
                        request.form.get("return_km")
                        or assignment["current_km"],
                        assignment["van_id"],
                    ),
                )

            db.commit()

            return_fields = [
                "return_front",
                "return_rear",
                "return_right",
                "return_left",
                "return_inside",
            ]

            failed_photos = []

            for field_name in return_fields:
                try:
                    save_single_photo(
                        request.files.get(field_name),
                        assignment["id"],
                        field_name,
                    )

                except Exception:
                    failed_photos.append(PHOTO_LABELS[field_name])

            if failed_photos:
                flash(
                    "Riconsegna salvata, ma alcune foto non sono state caricate: "
                    + ", ".join(failed_photos),
                    "error",
                )

            else:
                flash("Riconsegna registrata.", "success")

            return redirect(
                url_for(
                    "driver_portal",
                    token=token,
                )
            )

    all_photos, photos_by_stage = get_assignment_photos(
        assignment["id"]
    )

    with db.cursor() as cur:
        cur.execute(
            """
            SELECT
                a.*,
                d.full_name AS driver_name,
                v.plate,
                v.model,
                v.current_km
            FROM assignments a
            JOIN drivers d ON d.id = a.driver_id
            JOIN vans v ON v.id = a.van_id
            WHERE a.token = %s
            """,
            (token,),
        )

        assignment = cur.fetchone()

    return render_template(
        "driver.html",
        assignment=assignment,
        photos=all_photos,
        photos_by_stage=photos_by_stage,
        photo_labels=PHOTO_LABELS,
    )


# =========================
# PDF
# =========================

@app.route("/pdf/<int:assignment_id>")
@admin_required
def genera_pdf(assignment_id: int):

    db = get_db()
    appalto_id = current_appalto_id()

    with db.cursor() as cur:

        cur.execute(
            """
            SELECT
                a.*,
                d.full_name AS driver_name,
                d.phone AS driver_phone,
                d.email AS driver_email,
                v.plate,
                v.model
            FROM assignments a
            JOIN drivers d ON d.id = a.driver_id
            JOIN vans v ON v.id = a.van_id
            WHERE a.id = %s
            AND a.appalto_id = %s
            """,
            (assignment_id, appalto_id),
        )

        assignment = cur.fetchone()

        cur.execute(
            """
            SELECT *
            FROM photos
            WHERE assignment_id = %s
            ORDER BY id ASC
            """,
            (assignment_id,),
        )

        photos = cur.fetchall()

    if not assignment:
        flash("Pratica non trovata.", "error")
        return redirect(url_for("dashboard"))

    photos_by_stage = {}

    for photo in photos:
        photos_by_stage[photo["stage"]] = photo

    buffer = io.BytesIO()

    pdf = canvas.Canvas(buffer, pagesize=A4)

    page_width, page_height = A4

    margin = 40
    y = page_height - 40

    # =========================
    # HELPERS
    # =========================

    def safe(value):
        return "" if value is None else str(value)

    def line(text="", size=11, bold=False, gap=18):

        nonlocal y

        if y < 60:
            pdf.showPage()
            y = page_height - 40

        font = "Helvetica-Bold" if bold else "Helvetica"

        pdf.setFont(font, size)
        pdf.drawString(margin, y, text)

        y -= gap

    def section(title):

        nonlocal y

        y -= 10

        pdf.setFillColorRGB(0.1, 0.25, 0.55)

        pdf.rect(margin, y, 515, 22, fill=1)

        pdf.setFillColorRGB(1, 1, 1)

        pdf.setFont("Helvetica-Bold", 12)

        pdf.drawString(margin + 10, y + 6, title)

        pdf.setFillColorRGB(0, 0, 0)

        y -= 30

    def draw_photo_grid(photo_keys):
           
        nonlocal y

        start_x = margin
        col_gap = 20

        img_width = 220
        img_height = 140

        x_positions = [
            start_x,
            start_x + img_width + col_gap,
        ]

        current_col = 0

        # Connessione privata a Cloudflare R2
        r2_bucket = os.environ.get("R2_BUCKET")
        r2_endpoint = os.environ.get("R2_ENDPOINT")
        r2_access_key = os.environ.get("R2_ACCESS_KEY_ID")
        r2_secret_key = os.environ.get("R2_SECRET_ACCESS_KEY")

        s3_client = boto3.client(
            "s3",
            endpoint_url=r2_endpoint,
            aws_access_key_id=r2_access_key,
            aws_secret_access_key=r2_secret_key,
        )

        for stage_key in photo_keys:

            photo = photos_by_stage.get(stage_key)

            if not photo:
                continue

            try:
                photo_url = photo["filename"]

                # Recupera solamente il nome del file
                # sia dai vecchi URL R2 sia dai nuovi r2.dev
                object_key = photo_url.rstrip("/").rsplit("/", 1)[-1]

                result = s3_client.get_object(
                    Bucket=r2_bucket,
                    Key=object_key,
                )

                image_bytes = result["Body"].read()

                img = ImageReader(io.BytesIO(image_bytes))

                x = x_positions[current_col]
                draw_y = y - img_height

                pdf.drawImage(
                    img,
                    x,
                    draw_y,
                    width=img_width,
                    height=img_height,
                    preserveAspectRatio=True,
                    mask="auto",
                )

                pdf.setFont("Helvetica", 9)

                pdf.drawString(
                    x,
                    draw_y - 12,
                    PHOTO_LABELS.get(stage_key, stage_key),
                )

                current_col += 1

                if current_col > 1:
                    current_col = 0
                    y -= 190

                    if y < 220:
                        pdf.showPage()
                        y = page_height - 40

            except Exception as e:

                x = x_positions[current_col]
                draw_y = y - img_height

                pdf.setFont("Helvetica", 8)

                pdf.drawString(
                    x,
                    draw_y + 70,
                    "Foto non caricabile nel PDF"
                )

                pdf.drawString(
                    x,
                    draw_y + 55,
                    str(e)[:100]
                )

                current_col += 1

                if current_col > 1:
                    current_col = 0
                    y -= 190

                    if y < 220:
                        pdf.showPage()
                        y = page_height - 40

        if current_col != 0:
            y -= 190
    

    # =========================
    # LOGO
    # =========================

    logo_path = os.path.join("static", "logo2.png")

    if os.path.exists(logo_path):

        try:
            pdf.drawImage(
                logo_path,
                margin,
                y - 50,
                width=180,
                height=50,
                preserveAspectRatio=True,
                mask="auto",
            )
        except Exception:
            pass

    y -= 70

    # =========================
    # HEADER
    # =========================

    pdf.setFont("Helvetica-Bold", 18)

    pdf.drawString(
        margin,
        y,
        "REPORT PRESA IN CARICO / RICONSEGNA MEZZO"
    )

    y -= 30

    pdf.setFont("Helvetica", 11)

    pdf.drawString(
        margin,
        y,
        f"Appalto: {current_appalto_nome() or ''}"
    )

    y -= 18

    pdf.drawString(
        margin,
        y,
        f"Generato il: {now_dt().strftime('%d/%m/%Y %H:%M')}"
    )

    y -= 30

    # =========================
    # DATI AUTISTA
    # =========================

    section("DATI AUTISTA")

    line(f"Nome: {safe(assignment['driver_name'])}")
    line(f"Telefono: {safe(assignment.get('driver_phone'))}")
    line(f"Email: {safe(assignment.get('driver_email'))}")

    # =========================
    # DATI MEZZO
    # =========================

    section("DATI MEZZO")

    line(f"Targa: {safe(assignment['plate'])}")
    line(f"Modello: {safe(assignment['model'])}")
    line(f"Data pratica: {only_date(assignment['created_at'])}")

    # =========================
    # PRESA IN CARICO
    # =========================

    section("PRESA IN CARICO")

    line(f"Data presa in carico: {safe(format_date(assignment.get('pickup_at')))}")
    line(f"KM presa in carico: {safe(assignment.get('pickup_km'))}")
    line(f"Carburante: {safe(assignment.get('pickup_fuel'))}")
    line(f"Firma: {safe(assignment.get('pickup_signature'))}")

    y -= 10

    checks = [
        ("Carrozzeria OK", assignment.get("body_ok")),
        ("Gomme OK", assignment.get("tyres_ok")),
        ("Documenti presenti", assignment.get("docs_ok")),
        ("Luci OK", assignment.get("lights_ok")),
    ]

    for label, value in checks:

        symbol = "OK" if value else "NO"

        line(f"{label}: {symbol}")

    line("")

    line("Note presa in carico:", bold=True)

    pickup_notes = assignment.get("pickup_notes") or "Nessuna"

    for txt in pickup_notes.splitlines():
        line(f"- {txt}")

    # =========================
    # RICONSEGNA
    # =========================

    section("RICONSEGNA")

    line(f"Data riconsegna: {safe(format_date(assignment.get('return_at')))}")
    line(f"KM riconsegna: {safe(assignment.get('return_km'))}")
    line(f"Carburante: {safe(assignment.get('return_fuel'))}")
    line(f"Firma: {safe(assignment.get('return_signature'))}")

    line("")

    line("Note riconsegna:", bold=True)

    return_notes = assignment.get("return_notes") or "Nessuna"

    for txt in return_notes.splitlines():
        line(f"- {txt}")

    # =========================
    # FOTO PRESA
    # =========================

    pdf.showPage()

    y = page_height - 40

    section("FOTO PRESA IN CARICO")

    draw_photo_grid([
        "pickup_front",
        "pickup_rear",
        "pickup_right",
        "pickup_left",
        "pickup_inside",
    ])

    # =========================
    # FOTO RICONSEGNA
    # =========================

    pdf.showPage()

    y = page_height - 40

    section("FOTO RICONSEGNA")

    draw_photo_grid([
        "return_front",
        "return_rear",
        "return_right",
        "return_left",
        "return_inside",
    ])

    # =========================
    # FOOTER
    # =========================

    y -= 20

    line(
        "FAR RIFERIMENTO A QUANTO DISCIPLINATO DALL'ART. 32 DEL CCNL",
        size=10,
        bold=True,
    )

    line(
        "IN VIGORE DAL 01/01/2025 OLTRE CHE AL MANUALE DELL'AUTISTA.",
        size=10,
    )

    pdf.save()

    buffer.seek(0)

    filename = (
        f"report_"
        f"{assignment['driver_name'].replace(' ', '_')}_"
        f"{assignment['plate']}_"
        f"{assignment_id}.pdf"
    )

    return send_file(
        buffer,
        as_attachment=True,
        download_name=filename,
        mimetype="application/pdf",
    )


@app.route("/uploads/<path:filename>")
def uploaded_file(filename: str):
    filepath = os.path.join(UPLOAD_FOLDER, filename)

    if not os.path.exists(filepath):
        return "Foto non trovata", 404

    return send_from_directory(UPLOAD_FOLDER, filename)


# =========================
# START APP
# =========================

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 10000))
    app.run(host="0.0.0.0", port=port)
