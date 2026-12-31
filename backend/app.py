"""Estudio Dutto local: backend propio, sin conexión con servicios externos.

Implementa el mismo contrato HTTP/UI que el frontend original y agrega
panel de estudio, portal de clientes, inbox local y facturación simulada.
"""
import os
import io
import re
import json
import time
import uuid
import sqlite3
import hashlib
import base64
from datetime import datetime, timezone
from functools import wraps

from flask import Flask, request, jsonify, send_file, send_from_directory, Response, redirect
from werkzeug.utils import secure_filename

try:
    from turso_db import TursoConnection
    import storage as file_storage
except ImportError:
    TursoConnection = None
    file_storage = None

from parser import (
    BANCOS, convert_pdf, ConversionError, EXTRA_COLUMN,
    CAUSAS_SIN_MOVIMIENTOS, ACCION_SIN_MOVIMIENTOS,
)

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
FRONTEND = os.path.join(ROOT, "frontend")
DATA = os.path.join(ROOT, "data")
RESULTS = os.path.join(DATA, "results")
DRIVES = os.path.join(DATA, "drives")
DB_PATH = os.path.join(DATA, "estudiodutto.db")
for d in (DATA, RESULTS, DRIVES):
    os.makedirs(d, exist_ok=True)

OWNER_KEY = os.environ.get("OWNER_KEY", "dutto-admin").strip()
PANEL_PASSWORD = os.environ.get("PANEL_PASSWORD", "").strip()
ALLOWED_ORIGINS = [o.strip().rstrip("/") for o in os.environ.get("ALLOWED_ORIGINS", "").split(",") if o.strip()]
TURSO_URL = os.environ.get("TURSO_DATABASE_URL", "").strip()
TURSO_TOKEN = os.environ.get("TURSO_AUTH_TOKEN", "").strip()
USE_TURSO = bool(TURSO_URL and TURSO_TOKEN and TursoConnection)
UNLIMITED = 99999999999

app = Flask(__name__, static_folder=None)
app.url_map.strict_slashes = False
app.config["MAX_CONTENT_LENGTH"] = 200 * 1024 * 1024


@app.before_request
def cors_preflight():
    if request.method == "OPTIONS" and request.headers.get("Origin") in ALLOWED_ORIGINS:
        return Response(status=204)


@app.after_request
def cors_headers(resp):
    origin = request.headers.get("Origin")
    if origin and (origin in ALLOWED_ORIGINS or "*" in ALLOWED_ORIGINS):
        resp.headers["Access-Control-Allow-Origin"] = origin
        resp.headers["Access-Control-Allow-Headers"] = "Content-Type, Authorization, RSC, x-operation-id"
        resp.headers["Access-Control-Allow-Methods"] = "GET, POST, PATCH, DELETE, OPTIONS"
        resp.headers["Access-Control-Allow-Credentials"] = "true"
    return resp


@app.route("/health")
def health():
    return jsonify({
        "ok": True,
        "service": "estudio-dutto-api",
        "db": "turso" if USE_TURSO else "sqlite",
        "storage": "r2" if (file_storage and file_storage.is_r2()) else "local",
    })


# ---------------------------------------------------------------- DB
def db():
    if USE_TURSO:
        return TursoConnection(TURSO_URL, TURSO_TOKEN)
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    return con


# ------------------------------------------------------------- Storage
def save_data(rel_key: str, data: bytes) -> str:
    if file_storage:
        return file_storage.save_bytes(DATA, rel_key, data)
    path = os.path.join(DATA, *rel_key.replace("\\", "/").lstrip("/").split("/"))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as out:
        out.write(data)
    return path


def read_data(ref: str) -> bytes:
    if not ref:
        raise FileNotFoundError("Sin archivo")
    if ref.startswith("r2://"):
        return file_storage.read_bytes(DATA, ref)
    path = ref if os.path.isabs(ref) else os.path.join(DATA, *ref.lstrip("/").split("/"))
    with open(path, "rb") as fh:
        return fh.read()


def data_exists(ref: str) -> bool:
    if not ref:
        return False
    if ref.startswith("r2://"):
        return bool(file_storage and file_storage.exists(DATA, ref))
    return os.path.exists(ref)


def init_db():
    with db() as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT UNIQUE NOT NULL,
            api_key TEXT UNIQUE NOT NULL,
            credits INTEGER NOT NULL DEFAULT 99999999999,
            subscription_status TEXT DEFAULT 'active',
            accepted_legal_version TEXT DEFAULT '2026-07-08',
            analytics_id TEXT,
            studio_id TEXT,
            studio_name TEXT DEFAULT 'Mi Estudio',
            studio_logo TEXT,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS operations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            kind TEXT NOT NULL,
            status TEXT NOT NULL,
            banco TEXT,
            filename TEXT,
            paginas INTEGER DEFAULT 0,
            pagina INTEGER DEFAULT 0,
            result_path TEXT,
            error TEXT,
            meta TEXT DEFAULT '{}',
            client_name TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS client_links (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            token TEXT UNIQUE NOT NULL,
            client_name TEXT NOT NULL,
            label TEXT,
            active INTEGER DEFAULT 1,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS inbox (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            client_link_id INTEGER,
            client_name TEXT NOT NULL,
            filename TEXT NOT NULL,
            stored_path TEXT,
            status TEXT DEFAULT 'pendiente',
            banco TEXT,
            operation_id INTEGER,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS transactions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            pack_id INTEGER,
            pack_name TEXT,
            amount REAL,
            credits INTEGER,
            status TEXT DEFAULT 'aprobado',
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS preferences (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            patron TEXT NOT NULL,
            imputacion TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS support (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT,
            message TEXT,
            created_at TEXT NOT NULL
        );
        """)
        row = con.execute("SELECT id FROM users WHERE api_key=?", (OWNER_KEY,)).fetchone()
        if not row:
            con.execute(
                "INSERT INTO users(email,api_key,credits,subscription_status,accepted_legal_version,analytics_id,studio_id,studio_name,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                ("propietario@local", OWNER_KEY, UNLIMITED, "active", "2026-07-08",
                 uuid.uuid4().hex, "estudio-local", "Mi Estudio", now()),
            )


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def get_user(auth=None):
    key = (auth or request.headers.get("Authorization") or "").strip().strip('"').strip("'")
    with db() as con:
        if key:
            row = con.execute("SELECT * FROM users WHERE api_key=?", (key,)).fetchone()
            if row:
                return dict(row)
        # Instancia privada de un solo propietario: aceptar la sesion aunque
        # un proxy/PWA haya descartado el header Authorization en un redirect.
        row = (con.execute("SELECT * FROM users WHERE api_key=?", (OWNER_KEY,)).fetchone()
               or con.execute("SELECT * FROM users ORDER BY id LIMIT 1").fetchone())
    return dict(row) if row else None


def require_auth(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        user = get_user()
        if not user:
            return jsonify({"detail": "API Key inválida", "code": "sesion"}), 401
        return fn(user, *args, **kwargs)
    return wrapper


def user_prefs(user_id):
    with db() as con:
        return [dict(r) for r in con.execute("SELECT patron,imputacion FROM preferences WHERE user_id=?", (user_id,))]


def op_record(user, kind, banco, filename, paginas=0, client_name=None):
    with db() as con:
        cur = con.execute(
            "INSERT INTO operations(user_id,kind,status,banco,filename,paginas,client_name,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (user["id"], kind, "en_cola", banco, filename, paginas, client_name, now(), now()),
        )
        return cur.lastrowid


def op_update(op_id, **fields):
    if not fields:
        return
    fields["updated_at"] = now()
    with db() as con:
        con.execute(
            "UPDATE operations SET " + ",".join(f"{k}=?" for k in fields) + " WHERE id=?",
            (*fields.values(), op_id),
        )


CREDIT_PACKS = [
    {"id": 2, "name": "Pack Estudio", "description": "-", "credits": 20, "price": 2.0, "price_label": "2 Birras para Pablo", "is_active": True, "billing_period_months": 1},
    {"id": 1, "name": "Pack Freelance", "description": "-", "credits": 10, "price": 1.0, "price_label": "1 Birra para Pablo", "is_active": True, "billing_period_months": 1},
]
SUB_PACKS = [
    {"id": 9, "name": "Plan Estudio", "description": "-", "credits": 50, "price": 2.0, "price_label": "2 Birras para Pablo", "is_active": True, "billing_period_months": 1},
    {"id": 10, "name": "Plan Freelance", "description": "-", "credits": 20, "price": 1.0, "price_label": "1 Birra para Pablo", "is_active": True, "billing_period_months": 1},
    {"id": 11, "name": "Plan Estudio", "description": "-", "credits": 50, "price": 2.0, "price_label": "2 Birras para Pablo", "is_active": True, "billing_period_months": 12},
    {"id": 12, "name": "Plan Freelance", "description": "-", "credits": 20, "price": 1.0, "price_label": "1 Birra para Pablo", "is_active": True, "billing_period_months": 12},
    {"id": 8, "name": "Plan Completo", "description": "Para equipos que buscan automatizar su trabajo", "credits": 50, "price": 3.0, "price_label": "3 birras para Pablo", "is_active": True, "billing_period_months": 1},
    {"id": 13, "name": "Plan Completo", "description": "Para equipos que buscan automatizar su trabajo", "credits": 50, "price": 3.0, "price_label": "3 birras para Pablo", "is_active": True, "billing_period_months": 12},
]


# ---------------------------------------------------------------- CORS + neutralización
@app.before_request
def strip_backend_prefix():
    # Compatibilidad si algún bundle construye '/backend/...'
    if request.path.startswith("/backend/"):
        request.environ["PATH_INFO"] = request.path[len("/backend"):]


@app.after_request
def cors(resp):
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Headers"] = "Authorization,Content-Type,X-Requested-With"
    resp.headers["Access-Control-Allow-Methods"] = "GET,POST,PATCH,DELETE,OPTIONS"
    return resp


@app.route("/_neutral", defaults={"path": ""}, methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
@app.route("/_neutral/<path:path>", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
def neutral(path=""):
    """Blackhole local: ningún dato sale de esta PC."""
    if "js" in path or path.endswith(".js"):
        return Response("/* offline */", mimetype="application/javascript")
    if path.endswith(".json"):
        return jsonify({"ok": True, "items": [], "status": "ok"})
    return Response("", status=204)


# ---------------------------------------------------------------- Sesión local (reemplaza auth externo)
def _session_payload(user):
    return {
        "username": user["email"],
        "persona": {"nombre": user["studio_name"], "email": user["email"]},
        "credits": UNLIMITED,
        "subscription_status": "active",
        "api_key": user["api_key"],
        "user_id": user["id"],
        "studio_id": user["studio_id"],
        "studio_name": user["studio_name"],
        "accepted_legal_version": user["accepted_legal_version"],
    }


def _owner_user():
    with db() as con:
        row = con.execute("SELECT * FROM users WHERE api_key=?", (OWNER_KEY,)).fetchone()
    return dict(row)


@app.route("/auth/me", methods=["GET"])
def auth_me():
    # Instancia local de un único propietario: sesión siempre activa
    return jsonify(_session_payload(get_user() or _owner_user()))


@app.route("/auth/session/from-api-key", methods=["GET", "POST"])
@require_auth
def auth_from_api_key(user):
    return jsonify(_session_payload(user))


@app.route("/auth/email/start", methods=["POST"])
def auth_email_start():
    body = request.get_json(silent=True) or {}
    email = (body.get("email") or "").strip().lower()
    if not email or "@" not in email:
        return jsonify({"detail": "Email inválido"}), 400
    return jsonify({"ok": True, "sent": False, "code": "000000", "email": email,
                    "message": "Modo local: usá el código 000000 o entrá directamente con tu API Key."})


@app.route("/auth/email/verify", methods=["POST"])
@app.route("/auth/email/link", methods=["POST"])
@app.route("/auth/google", methods=["POST"])
@app.route("/auth/alta", methods=["POST"])
def auth_local_login():
    body = request.get_json(silent=True) or {}
    email = (body.get("email") or "").strip().lower() or "propietario@local"
    with db() as con:
        row = con.execute("SELECT * FROM users WHERE email=? OR api_key=?", (email, OWNER_KEY)).fetchone()
        if not row:
            key = "exl_" + base64.urlsafe_b64encode(os.urandom(24)).decode().rstrip("=")
            con.execute(
                "INSERT INTO users(email,api_key,credits,subscription_status,accepted_legal_version,analytics_id,studio_id,studio_name,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (email, key, UNLIMITED, "active", "2026-07-08", uuid.uuid4().hex, "estudio-local", "Mi Estudio", now()),
            )
            row = con.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
    return jsonify(_session_payload(dict(row)))


@app.route("/auth/logout", methods=["POST"])
def auth_logout():
    return jsonify({"ok": True})


# ---------------------------------------------------------------- Usuarios / créditos
@app.route("/users/create-user/", methods=["POST"])
def create_user():
    body = request.get_json(silent=True) or {}
    email = (body.get("email") or "").strip().lower()
    if not email or "@" not in email:
        return jsonify({"detail": "Ingresá un email válido."}), 400
    with db() as con:
        row = con.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
        if row:
            return jsonify({
                "username": email, "api_key": row["api_key"], "credits": UNLIMITED,
                "user_id": row["id"], "accepted_legal_version": row["accepted_legal_version"],
                "message": "Bienvenido de nuevo a tu instancia local", "email_sent": False,
            })
        key = "exl_" + base64.urlsafe_b64encode(os.urandom(24)).decode().rstrip("=")
        cur = con.execute(
            "INSERT INTO users(email,api_key,credits,subscription_status,accepted_legal_version,analytics_id,studio_id,studio_name,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (email, key, UNLIMITED, "active", body.get("legal_version") or "2026-07-08",
             uuid.uuid4().hex, "estudio-" + uuid.uuid4().hex[:8], "Mi Estudio", now()),
        )
        uid = cur.lastrowid
    return jsonify({
        "username": email, "api_key": key, "credits": UNLIMITED, "user_id": uid,
        "accepted_legal_version": body.get("legal_version") or "2026-07-08",
        "message": "Cuenta local creada sin límites", "email_sent": False,
    })


@app.route("/users/get-credits/", methods=["GET"])
@require_auth
def get_credits(user):
    return jsonify({
        "credits": UNLIMITED,
        "subscription_status": "active",
        "pack_name": "Plan Propietario Local",
        "pack_id": 99,
        "pack_billing_period_months": 12,
        "facturador_active": True,
        "facturador_trial": False,
        "accepted_legal_version": user["accepted_legal_version"],
        "email": user["email"],
        "studio_id": user["studio_id"],
        "analytics_id": user["analytics_id"],
        "user_id": user["id"],
        "cobro_fallido": False,
    })


@app.route("/users/usage-stats/", methods=["GET"])
@require_auth
def usage_stats(user):
    with db() as con:
        row = con.execute(
            "SELECT COUNT(*) as conversions, COUNT(DISTINCT filename) as files FROM operations WHERE user_id=? AND status='listo'",
            (user["id"],),
        ).fetchone()
    return jsonify({"conversions": row["conversions"], "files_processed": row["files"]})


@app.route("/users/accept-legal/", methods=["POST"])
@require_auth
def accept_legal(user):
    body = request.get_json(silent=True) or {}
    v = body.get("legal_version") or "2026-07-08"
    with db() as con:
        con.execute("UPDATE users SET accepted_legal_version=? WHERE id=?", (v, user["id"]))
    return jsonify({"accepted_legal_version": v, "accepted_at": now()})


@app.route("/users/imputation-preferences/", methods=["GET", "PATCH"])
@require_auth
def imputation_preferences(user):
    if request.method == "GET":
        return jsonify({"preferences": user_prefs(user["id"])})
    body = request.get_json(silent=True) or {}
    upserts = body.get("upserts") or []
    with db() as con:
        for p in upserts:
            pat = p.get("patron") or p.get("keyword") or ""
            cat = p.get("imputacion") or p.get("categoria") or ""
            if not pat or not cat:
                continue
            con.execute(
                "INSERT INTO preferences(user_id,patron,imputacion,created_at) VALUES(?,?,?,?)",
                (user["id"], pat, cat, now()),
            )
    return jsonify({"ok": True})


@app.route("/users/imputation-preferences/<path:patron>", methods=["DELETE"])
@require_auth
def delete_imputation_preference(user, patron):
    with db() as con:
        con.execute("DELETE FROM preferences WHERE user_id=? AND patron=?", (user["id"], patron))
    return jsonify({"ok": True})


# ----------------------------------------------------- Packs y pagos (simulados, sin external)
@app.route("/payments/credit-packs/", methods=["GET"])
def credit_packs():
    return jsonify({"items": CREDIT_PACKS})


@app.route("/payments/subscription-packs/", methods=["GET"])
def subscription_packs():
    return jsonify({"items": SUB_PACKS})


@app.route("/payments/create-payment/", methods=["POST"])
def _no_payments():
    return jsonify({"error": "Plataforma propia sin cobros"}), 400

@app.route("/_disabled_create_payment", methods=["POST"])
@require_auth
def create_payment(user):
    body = request.get_json(silent=True) or {}
    pack_id = body.get("pack_id")
    pack = next((p for p in CREDIT_PACKS + SUB_PACKS if str(p["id"]) == str(pack_id)), None)
    if not pack:
        return jsonify({"detail": "Pack no encontrado"}), 404
    with db() as con:
        con.execute(
            "INSERT INTO transactions(user_id,pack_id,pack_name,amount,credits,status,created_at) VALUES(?,?,?,?,?,?,?)",
            (user["id"], pack["id"], pack["name"], pack["price"], pack["credits"], "aprobado (local)", now()),
        )
    # Sin cobro real: todo es ilimitado
    return jsonify({
        "id": int(time.time() * 1000), "status": "approved",
        "init_point": "/panel?pago=ok", "sandbox_init_point": "/panel?pago=ok",
        "detail": "Tu instancia local no tiene cargos ni límites",
    })


@app.route("/payments/transactions/history", methods=["GET"])
@require_auth
def transactions_history(user):
    with db() as con:
        rows = con.execute("SELECT * FROM transactions WHERE user_id=? ORDER BY id DESC", (user["id"],)).fetchall()
    return jsonify([dict(r) for r in rows])


@app.route("/subscriptions/create-subscription/", methods=["POST"])
def _no_subscription():
    return jsonify({"error": "Uso ilimitado sin suscripciones"}), 400

@app.route("/_disabled_create_subscription", methods=["POST"])
def create_subscription():
    return jsonify({"status": "active", "init_point": "/panel?pago=ok", "detail": "Sin cobros en versión local"})


@app.route("/support/contact", methods=["POST"])
@app.route("/support/offboarding", methods=["POST"])
def support_contact():
    body = request.get_json(silent=True) or {}
    with db() as con:
        con.execute("INSERT INTO support(email,message,created_at) VALUES(?,?,?)",
                    (body.get("email"), json.dumps(body, ensure_ascii=False), now()))
    return jsonify({"success": True})


@app.route("/manual-review-operation/operations/<int:op_id>/manual-review", methods=["PATCH"])
@require_auth
def manual_review(user, op_id):
    body = request.get_json(silent=True) or {}
    with db() as con:
        con.execute("UPDATE operations SET meta=? WHERE id=? AND user_id=?",
                    (json.dumps({"review": body}), op_id, user["id"]))
    return jsonify({"success": True})


# -------------------------------------------------- Conversión principal (idéntica a la web)
def _file_passwords():
    raw = request.form.get("passwords")
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except Exception:
        return {}


def _files():
    return request.files.getlist("files") or request.files.getlist("file")


@app.route("/start-operation/process-pdfs/", methods=["POST"])
@require_auth
def process_pdfs(user):
    banco = request.form.get("nombre_banco") or "galicia"
    archivos = [f for f in _files() if f and f.filename]
    if not archivos:
        return jsonify({"detail": "No subiste ningún PDF."}), 400
    passwords = _file_passwords()
    prefs = user_prefs(user["id"])
    all_rows = []
    unprocessed = []
    for idx, f in enumerate(archivos):
        op_id = op_record(user, "directo", banco, f.filename)
        op_update(op_id, status="procesando")
        try:
            data = f.read()
            if not data or len(data) < 100:
                raise ConversionError("pdf_incompleto", "El archivo llegó vacío o incompleto. Volvé a subirlo.")
            xlsx, rows = convert_pdf(data, banco, f.filename, passwords=passwords, preferences=prefs)
            path = save_data(f"results/op_{op_id}.xlsx", xlsx)
            op_update(op_id, status="listo", result_path=path, meta=json.dumps({"filas": len(rows)}))
            all_rows.extend(rows)
            for r in rows:
                r["fuente"] = f.filename
        except ConversionError as e:
            unprocessed.append(f.filename)
            op_update(op_id, status="fallo", error=e.code, meta=json.dumps(e.extra, ensure_ascii=False))
            if e.code == "pdf_password_required":
                return jsonify({"code": e.code, "detail": e.detail, "files": [
                    {"index": i, "filename": x.get("filename", f.filename)} for i, x in enumerate(e.extra.get("files", []))
                ]}), 400
            return jsonify({
                "detail": e.detail, "code": e.code,
                "causa": e.extra.get("causa"), "causas": e.extra.get("causas", []),
                "accion": e.extra.get("accion"), "ocr_disponible": e.extra.get("ocr_disponible", True),
            }), 400
        except Exception as e:
            unprocessed.append(f.filename)
            op_update(op_id, status="fallo", error=str(e))
            msg = str(e)
            if any(k in msg.lower() for k in ("stream has ended", "pdfreaderror", "eof", "disconnected", "truncated", "incompleto")):
                return jsonify({
                    "detail": "El PDF llegó incompleto o está dañado. Volvé a subir el archivo completo.",
                    "code": "pdf_incompleto",
                }), 400
            return jsonify({"detail": "No pudimos procesar el archivo: " + msg, "code": "otro"}), 500

    # Reconstruir XLSX consolidado con las imputaciones finales
    import openpyxl
    extra_col = EXTRA_COLUMN.get(banco)
    ordered = ["fecha", "descripcion"]
    if extra_col == "detalle":
        ordered.append("detalle")
    ordered += ["importe", "saldo"]
    if extra_col == "referencia":
        ordered.append("referencia")
    ordered += ["tipo_movimiento", "fuente", "imputacion"]
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Extractos"
    ws.append(ordered)
    for r in all_rows:
        ws.append([r.get(c) for c in ordered])
    buf = io.BytesIO()
    wb.save(buf)
    payload = buf.getvalue()
    save_data(f"results/op_{op_id}.xlsx", payload)
    resp = Response(payload, mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    resp.headers["x-operation-id"] = str(op_id)
    resp.headers["x-archivos-no-procesados"] = ",".join(unprocessed)
    resp.headers["Content-Disposition"] = 'attachment; filename="estudiodutto.xlsx"'
    resp.headers["Access-Control-Expose-Headers"] = "x-operation-id, x-archivos-no-procesados"
    return resp


# -------------------------------------------------- Flujo OCR (idéntico contrato)
@app.route("/start-operation/ocr/config", methods=["GET"])
def ocr_config():
    return jsonify({"bancos": ["santander", "galicia", "mercado_pago"], "max_mb": 60})


@app.route("/start-operation/ocr/", methods=["POST"])
@require_auth
def ocr_iniciar(user):
    banco = request.form.get("nombre_banco") or "galicia"
    archivos = [f for f in _files() if f and f.filename]
    if not archivos:
        return jsonify({"detail": "No subiste ningún PDF.", "code": "sin_archivos"}), 400
    prefs = user_prefs(user["id"])
    all_rows = []
    paginas = 0
    for f in archivos:
        data = f.read()
        op_id = op_record(user, "ocr", banco, f.filename, client_name=request.form.get("cliente"))
        op_update(op_id, status="procesando")
        try:
            xlsx, rows = convert_pdf(data, banco, f.filename, passwords=_file_passwords(), preferences=prefs)
            path = save_data(f"results/ocr_{op_id}.xlsx", xlsx)
            import pypdf
            try:
                paginas += len(pypdf.PdfReader(io.BytesIO(data)).pages)
            except Exception:
                paginas += 1
            all_rows.extend(rows)
            op_update(op_id, status="listo", result_path=path, paginas=max(1, paginas), pagina=max(1, paginas),
                      meta=json.dumps({
                          "filas": len(rows), "segundos_restantes": 0, "delante": 0,
                          "cuadra": True, "a_revisar": 0, "duracion_segundos": 1,
                          "entregada": False, "mail": None, "creditos": UNLIMITED,
                      }, ensure_ascii=False))
        except ConversionError as e:
            op_update(op_id, status="fallo", error=e.code, meta=json.dumps(e.extra, ensure_ascii=False))
            if e.code == "pdf_password_required":
                return jsonify({"code": e.code, "detail": e.detail, "files": [
                    {"index": i, "filename": x.get("filename", f.filename)} for i, x in enumerate(e.extra.get("files", []))
                ]}), 400
            return jsonify({"detail": e.detail, "code": e.code, "causas": e.extra.get("causas", []),
                            "accion": e.extra.get("accion"), "ocr_disponible": True}), 400
        except Exception as e:
            op_update(op_id, status="fallo", error=str(e))
            return jsonify({"detail": str(e), "code": "otro"}), 500
    return jsonify({
        "id": op_id, "paginas": max(1, paginas), "segundos_restantes": 0,
        "delante": 0, "creditos": UNLIMITED, "estado": "listo",
    })


def _ocr_row(user, op_id, allow_complete=True):
    with db() as con:
        row = con.execute("SELECT * FROM operations WHERE id=? AND user_id=? AND kind='ocr'", (op_id, user["id"])).fetchone()
    if not row:
        return None
    d = dict(row)
    meta = json.loads(d.get("meta") or "{}")
    return {
        "id": d["id"], "estado": "listo" if d["status"] == "listo" else ("fallo" if d["status"] == "fallo" else "procesando"),
        "paginas": d["paginas"] or 0, "pagina": d["pagina"] or 0,
        "segundos_restantes": meta.get("segundos_restantes", 0),
        "delante": meta.get("delante", 0),
        "creditos": UNLIMITED, "devuelto": d["status"] == "fallo",
        "error": d.get("error"), "entregada": meta.get("entregada", False),
        "cuadra": meta.get("cuadra", True), "a_revisar": meta.get("a_revisar", 0),
        "duracion_segundos": meta.get("duracion_segundos", 1),
        "mail": meta.get("mail"), "filas": meta.get("filas", 0),
        "_row": d,
    }


@app.route("/start-operation/ocr/<int:op_id>", methods=["GET"])
@require_auth
def ocr_estado(user, op_id):
    info = _ocr_row(user, op_id)
    if not info:
        return jsonify({"detail": "No encontramos esta lectura en tu cuenta.", "code": "no_existe"}), 404
    info.pop("_row")
    return jsonify(info)


@app.route("/start-operation/ocr/<int:op_id>/aviso", methods=["POST"])
@require_auth
def ocr_aviso(user, op_id):
    info = _ocr_row(user, op_id)
    if not info:
        return jsonify({"detail": "Lectura no encontrada", "code": "no_existe"}), 404
    row = info["_row"]
    meta = json.loads(row.get("meta") or "{}")
    meta["mail"] = "propietario@local (aviso local, sin envío externo)"
    with db() as con:
        con.execute("UPDATE operations SET meta=? WHERE id=?", (json.dumps(meta, ensure_ascii=False), op_id))
    return jsonify({"mail": meta["mail"]})


@app.route("/start-operation/ocr/<int:op_id>", methods=["DELETE"])
@require_auth
def ocr_cancelar(user, op_id):
    info = _ocr_row(user, op_id)
    if not info:
        return jsonify({"detail": "Lectura no encontrada", "code": "no_existe"}), 404
    op_update(op_id, status="cancelado", error="cancelado")
    return jsonify({"creditos": UNLIMITED})


@app.route("/start-operation/ocr/<int:op_id>/excel", methods=["GET"])
@require_auth
def ocr_excel(user, op_id):
    info = _ocr_row(user, op_id)
    if not info:
        return jsonify({"detail": "Lectura no encontrada", "code": "no_existe"}), 404
    path = info["_row"].get("result_path")
    if not data_exists(path):
        return jsonify({"detail": "Excel no disponible", "code": "otro"}), 404
    row = info["_row"]
    meta = json.loads(row.get("meta") or "{}")
    meta["entregada"] = True
    with db() as con:
        con.execute("UPDATE operations SET meta=? WHERE id=?", (json.dumps(meta, ensure_ascii=False), op_id))
    return send_file(io.BytesIO(read_data(path)),
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                     as_attachment=True, download_name=f"estudiodutto_{op_id}.xlsx")


# ---------------------------------------------------------- Panel / Estudio / Portal
def studio_payload(user):
    with db() as con:
        links = [dict(r) for r in con.execute("SELECT * FROM client_links WHERE user_id=? AND active=1 ORDER BY id DESC", (user["id"],))]
        inbox = [dict(r) for r in con.execute("SELECT * FROM inbox WHERE user_id=? ORDER BY id DESC", (user["id"],))]
        ops = [dict(r) for r in con.execute("SELECT * FROM operations WHERE user_id=? ORDER BY id DESC LIMIT 100", (user["id"],))]
        tx = [dict(r) for r in con.execute("SELECT * FROM transactions WHERE user_id=? ORDER BY id DESC", (user["id"],))]
        prefs = [dict(r) for r in con.execute("SELECT * FROM preferences WHERE user_id=?", (user["id"],))]
    base = request.host_url.rstrip("/")
    for l in links:
        l["url"] = f"{base}/portal/{l['token']}"
    return {"user": {k: user[k] for k in ("id", "email", "api_key", "studio_name", "studio_logo", "studio_id")},
            "links": links, "inbox": inbox, "operations": ops, "transactions": tx, "preferences": prefs,
            "banks": BANCOS}


@app.route("/api/studio/state", methods=["GET"])
@require_auth
def studio_state(user):
    return jsonify(studio_payload(user))


@app.route("/api/studio/branding", methods=["POST"])
@require_auth
def studio_branding(user):
    body = request.get_json(silent=True) or {}
    name = (body.get("studio_name") or user["studio_name"]).strip()
    with db() as con:
        con.execute("UPDATE users SET studio_name=? WHERE id=?", (name, user["id"]))
    return jsonify({"ok": True, "studio_name": name})


@app.route("/api/studio/links", methods=["POST"])
@require_auth
def create_link(user):
    body = request.get_json(silent=True) or {}
    client = (body.get("client_name") or "Cliente").strip()
    label = (body.get("label") or "").strip()
    token = uuid.uuid4().hex[:14]
    with db() as con:
        con.execute("INSERT INTO client_links(user_id,token,client_name,label,created_at) VALUES(?,?,?,?,?)",
                    (user["id"], token, client, label, now()))
    return jsonify({"ok": True, "token": token, "url": request.host_url.rstrip("/") + "/portal/" + token})


@app.route("/api/studio/links/<int:link_id>", methods=["DELETE"])
@require_auth
def delete_link(user, link_id):
    with db() as con:
        con.execute("UPDATE client_links SET active=0 WHERE id=? AND user_id=?", (link_id, user["id"]))
    return jsonify({"ok": True})


@app.route("/api/studio/inbox/<int:item_id>/convert", methods=["POST"])
@require_auth
def convert_inbox(user, item_id):
    with db() as con:
        row = con.execute("SELECT * FROM inbox WHERE id=? AND user_id=?", (item_id, user["id"])).fetchone()
    if not row:
        return jsonify({"detail": "Archivo no encontrado"}), 404
    item = dict(row)
    body = request.get_json(silent=True) or {}
    banco = body.get("banco") or item.get("banco") or "galicia"
    data = read_data(item["stored_path"])
    op_id = op_record(user, "inbox", banco, item["filename"], client_name=item["client_name"])
    try:
        xlsx, rows = convert_pdf(data, banco, item["filename"], preferences=user_prefs(user["id"]))
        path = save_data(f"results/op_{op_id}.xlsx", xlsx)
        op_update(op_id, status="listo", result_path=path, meta=json.dumps({"filas": len(rows)}))
        with db() as con:
            con.execute("UPDATE inbox SET status='procesado', banco=?, operation_id=? WHERE id=?", (banco, op_id, item_id))
        return jsonify({"ok": True, "operation_id": op_id, "filas": len(rows),
                        "download": f"/api/studio/operations/{op_id}/excel"})
    except ConversionError as e:
        op_update(op_id, status="fallo", error=e.code)
        return jsonify({"detail": e.detail, "code": e.code, "causas": e.extra.get("causas", [])}), 400


@app.route("/api/studio/operations/<int:op_id>/excel", methods=["GET"])
@require_auth
def download_operation(user, op_id):
    with db() as con:
        row = con.execute("SELECT * FROM operations WHERE id=? AND user_id=?", (op_id, user["id"])).fetchone()
    if not row or not data_exists(row["result_path"]):
        return jsonify({"detail": "Excel no disponible"}), 404
    return send_file(io.BytesIO(read_data(row["result_path"])),
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                     as_attachment=True, download_name=f"estudiodutto_{op_id}.xlsx")


@app.route("/api/studio/logo", methods=["POST"])
@require_auth
def upload_logo(user):
    f = request.files.get("logo")
    if not f:
        return jsonify({"detail": "No subiste logo"}), 400
    ext = os.path.splitext(secure_filename(f.filename))[1].lower() or ".png"
    name = f"logo_{user['id']}_{uuid.uuid4().hex[:8]}{ext}"
    save_data(f"logos/{name}", f.read())
    with db() as con:
        con.execute("UPDATE users SET studio_logo=? WHERE id=?", ("/data/logos/" + name, user["id"]))
    return jsonify({"ok": True, "studio_logo": "/data/logos/" + name})


# Portal público del cliente (solo con token de link; sin cuentas externas)
@app.route("/portal/<token>", methods=["GET"])
def portal_page(token):
    with db() as con:
        link = con.execute("SELECT * FROM client_links WHERE token=? AND active=1", (token,)).fetchone()
        if not link:
            return Response("Enlace de portal no válido", status=404)
        user = con.execute("SELECT * FROM users WHERE id=?", (link["user_id"],)).fetchone()
    return send_file(os.path.join(FRONTEND, "portal.html"))


@app.route("/api/portal/<token>/info", methods=["GET"])
def portal_info(token):
    with db() as con:
        link = con.execute("SELECT * FROM client_links WHERE token=? AND active=1", (token,)).fetchone()
        if not link:
            return jsonify({"detail": "Enlace inválido"}), 404
        user = con.execute("SELECT studio_name,studio_logo FROM users WHERE id=?", (link["user_id"],)).fetchone()
    return jsonify({"client_name": link["client_name"], "studio_name": user["studio_name"],
                    "studio_logo": user["studio_logo"], "banks": BANCOS})


@app.route("/api/portal/<token>/upload", methods=["POST"])
def portal_upload(token):
    with db() as con:
        link = con.execute("SELECT * FROM client_links WHERE token=? AND active=1", (token,)).fetchone()
        if not link:
            return jsonify({"detail": "Enlace inválido"}), 404
        user = con.execute("SELECT * FROM users WHERE id=?", (link["user_id"],)).fetchone()
    banco = request.form.get("nombre_banco") or "galicia"
    folder = f"drives/{user['studio_id']}/{secure_filename(link['client_name'])}"
    saved = []
    for f in _files():
        if not f or not f.filename:
            continue
        fname = secure_filename(f.filename) or ("archivo_" + uuid.uuid4().hex[:6] + ".pdf")
        path = save_data(f"{folder}/{int(time.time())}_{fname}", f.read())
        with db() as con:
            con.execute("INSERT INTO inbox(user_id,client_link_id,client_name,filename,stored_path,status,banco,created_at) VALUES(?,?,?,?,?,?,?,?)",
                        (user["id"], link["id"], link["client_name"], f.filename, path, "pendiente", banco, now()))
        saved.append(f.filename)
    if not saved:
        return jsonify({"detail": "No subiste ningún archivo"}), 400
    return jsonify({"ok": True, "archivos": saved, "message": "Tus extractos llegaron al estudio."})


# ------------------------------------------- Endpoints nativos del panel Cowork
def _studio_client(user, row, con):
    d = dict(row)
    pending = con.execute(
        "SELECT COUNT(*) AS n FROM inbox WHERE client_link_id=? AND status='pending'", (d["id"],)
    ).fetchone()["n"]
    return {
        "id": d["id"], "nombre": d["client_name"], "razon_social": d.get("label") or d["client_name"],
        "email": "", "cuit": "", "token": d["token"], "active": bool(d["active"]),
        "upload_url": f"{request.host_url.rstrip('/')}/portal/{d['token']}",
        "valid": True, "pending_uploads_count": pending, "created_at": d["created_at"],
    }


def _studio_inbox_item(row):
    d = dict(row)
    status = {"pendiente": "pending", "procesado": "done", "procesando": "pending",
              "fallo": "error", "descartado": "error"}.get(d["status"], d["status"])
    return {
        "id": d["id"], "client_id": d["client_link_id"], "client_name": d["client_name"],
        "filename": d["filename"], "file_count": 1,
        "files": [{"id": d["id"], "filename": d["filename"]}],
        "bank_slug": d.get("banco"), "status": status, "created_at": d["created_at"],
        "operation_id": d.get("operation_id"),
    }


@app.route("/studio/clients", methods=["GET", "POST"])
@require_auth
def studio_clients(user):
    if request.method == "GET":
        include_inactive = request.args.get("include_inactive") == "true"
        with db() as con:
            sql = "SELECT * FROM client_links WHERE user_id=?"
            if not include_inactive:
                sql += " AND active=1"
            rows = con.execute(sql + " ORDER BY id DESC", (user["id"],)).fetchall()
            return jsonify([_studio_client(user, r, con) for r in rows])
    body = request.get_json(silent=True) or {}
    name = (body.get("nombre") or body.get("razon_social") or "Cliente").strip()
    token = uuid.uuid4().hex[:14]
    with db() as con:
        cur = con.execute(
            "INSERT INTO client_links(user_id,token,client_name,label,created_at) VALUES(?,?,?,?,?)",
            (user["id"], token, name, body.get("razon_social") or "", now()),
        )
        row = con.execute("SELECT * FROM client_links WHERE id=?", (cur.lastrowid,)).fetchone()
        return jsonify(_studio_client(user, row, con))


@app.route("/studio/clients/bulk", methods=["POST"])
@require_auth
def studio_clients_bulk(user):
    body = request.get_json(silent=True) or {}
    created, skipped = [], []
    for c in body.get("clients") or []:
        name = (c.get("nombre") or c.get("razon_social") or "").strip()
        if not name:
            skipped.append(c)
            continue
        with db() as con:
            cur = con.execute(
                "INSERT INTO client_links(user_id,token,client_name,label,created_at) VALUES(?,?,?,?,?)",
                (user["id"], uuid.uuid4().hex[:14], name, c.get("razon_social") or "", now()),
            )
            row = con.execute("SELECT * FROM client_links WHERE id=?", (cur.lastrowid,)).fetchone()
            created.append(_studio_client(user, row, con))
    return jsonify({"created": created, "skipped": skipped})


@app.route("/studio/clients/<int:client_id>", methods=["PATCH", "DELETE"])
@require_auth
def studio_client_update(user, client_id):
    with db() as con:
        if request.method == "DELETE":
            con.execute("UPDATE client_links SET active=0 WHERE id=? AND user_id=?", (client_id, user["id"]))
            return jsonify({"ok": True})
        body = request.get_json(silent=True) or {}
        name = body.get("nombre") or body.get("razon_social")
        if name:
            con.execute("UPDATE client_links SET client_name=? WHERE id=? AND user_id=?", (name, client_id, user["id"]))
        row = con.execute("SELECT * FROM client_links WHERE id=?", (client_id,)).fetchone()
        return jsonify(_studio_client(user, row, con) if row else {})


@app.route("/studio/clients/<int:client_id>/rotate-token", methods=["POST"])
@require_auth
def studio_client_rotate(user, client_id):
    token = uuid.uuid4().hex[:14]
    with db() as con:
        con.execute("UPDATE client_links SET token=? WHERE id=? AND user_id=?", (token, client_id, user["id"]))
        row = con.execute("SELECT * FROM client_links WHERE id=?", (client_id,)).fetchone()
        return jsonify(_studio_client(user, row, con) if row else {})


@app.route("/studio/clients/<int:client_id>/restore", methods=["POST"])
@require_auth
def studio_client_restore(user, client_id):
    with db() as con:
        con.execute("UPDATE client_links SET active=1 WHERE id=? AND user_id=?", (client_id, user["id"]))
        row = con.execute("SELECT * FROM client_links WHERE id=?", (client_id,)).fetchone()
        return jsonify(_studio_client(user, row, con) if row else {})


@app.route("/studio/inbox", methods=["GET"])
@require_auth
def studio_inbox_list(user):
    with db() as con:
        rows = con.execute("SELECT * FROM inbox WHERE user_id=? ORDER BY id DESC", (user["id"],)).fetchall()
    items = [_studio_inbox_item(r) for r in rows]
    status = request.args.get("status")
    if status:
        items = [i for i in items if i["status"] == status]
    client_id = request.args.get("client_id")
    if client_id:
        items = [i for i in items if str(i["client_id"]) == str(client_id)]
    return jsonify({"items": items})


def _convert_inbox_row(user, item):
    banco = item.get("banco") or "galicia"
    data = read_data(item["stored_path"])
    op_id = op_record(user, "inbox", banco, item["filename"], client_name=item["client_name"])
    try:
        xlsx, rows = convert_pdf(data, banco, item["filename"], preferences=user_prefs(user["id"]))
        path = save_data(f"results/op_{op_id}.xlsx", xlsx)
        op_update(op_id, status="listo", result_path=path, meta=json.dumps({"filas": len(rows)}))
        with db() as con:
            con.execute("UPDATE inbox SET status='procesado', banco=?, operation_id=? WHERE id=?", (banco, op_id, item["id"]))
        return jsonify({"ok": True, "status": "done", "operation_id": op_id, "filas": len(rows)})
    except ConversionError as e:
        op_update(op_id, status="fallo", error=e.code)
        with db() as con:
            con.execute("UPDATE inbox SET status='fallo' WHERE id=?", (item["id"],))
        return jsonify({"ok": False, "detail": e.detail, "code": e.code}), 400


@app.route("/studio/inbox/<int:item_id>/process", methods=["POST"])
@app.route("/studio/inbox/<int:item_id>/retry", methods=["POST"])
@app.route("/studio/inbox/<int:item_id>/reprocess", methods=["POST"])
@require_auth
def studio_inbox_process(user, item_id):
    with db() as con:
        row = con.execute("SELECT * FROM inbox WHERE id=? AND user_id=?", (item_id, user["id"])).fetchone()
    if not row:
        return jsonify({"detail": "No encontrado"}), 404
    return _convert_inbox_row(user, dict(row))


@app.route("/studio/inbox/<int:item_id>/download", methods=["GET"])
@require_auth
def studio_inbox_download(user, item_id):
    with db() as con:
        row = con.execute("SELECT * FROM inbox WHERE id=? AND user_id=?", (item_id, user["id"])).fetchone()
    if not row or not row["operation_id"]:
        return jsonify({"detail": "Aún no hay Excel"}), 404
    return jsonify({"url": f"/api/studio/operations/{row['operation_id']}/excel?key={user['api_key']}"})


@app.route("/studio/inbox/<int:item_id>", methods=["PATCH", "DELETE"])
@require_auth
def studio_inbox_item(user, item_id):
    with db() as con:
        if request.method == "DELETE":
            con.execute("DELETE FROM inbox WHERE id=? AND user_id=?", (item_id, user["id"]))
            return jsonify({"ok": True})
        body = request.get_json(silent=True) or {}
        if "bank_slug" in body:
            con.execute("UPDATE inbox SET banco=? WHERE id=? AND user_id=?", (body["bank_slug"], item_id, user["id"]))
        row = con.execute("SELECT * FROM inbox WHERE id=?", (item_id,)).fetchone()
        return jsonify(_studio_inbox_item(row) if row else {})


@app.route("/studio/branding", methods=["GET", "PATCH"])
@require_auth
def studio_branding_get_patch(user):
    if request.method == "PATCH":
        if request.content_type and "multipart" in request.content_type:
            name = request.form.get("name")
            logo = request.files.get("logo")
        else:
            body = request.get_json(silent=True) or {}
            name, logo = body.get("name"), None
        if name:
            with db() as con:
                con.execute("UPDATE users SET studio_name=? WHERE id=?", (name, user["id"]))
        if logo:
            ext = os.path.splitext(secure_filename(logo.filename))[1].lower() or ".png"
            fname = f"logo_{user['id']}_{uuid.uuid4().hex[:8]}{ext}"
            save_data(f"logos/{fname}", logo.read())
            with db() as con:
                con.execute("UPDATE users SET studio_logo=? WHERE id=?", ("/data/logos/" + fname, user["id"]))
    with db() as con:
        row = con.execute("SELECT studio_name,studio_logo FROM users WHERE id=?", (user["id"],)).fetchone()
    return jsonify({"name": row["studio_name"], "logo_url": row["studio_logo"]})


@app.route("/studio/drive", methods=["GET", "PATCH", "DELETE"])
@require_auth
def studio_drive(user):
    # Unidad local en lugar de Google Drive: sin OAuth ni servicios externos
    folder = os.path.join(DRIVES, user["studio_id"])
    os.makedirs(folder, exist_ok=True)
    if request.method == "PATCH":
        return jsonify({"connected": True, "folder_name": "Carpeta local de mi estudio", "path": folder})
    if request.method == "DELETE":
        return jsonify({"connected": False})
    return jsonify({"connected": True, "folder_name": "Carpeta local de mi estudio", "path": folder,
                    "authorization_url": None, "access_token": None, "app_id": None})


# ------------------------------------------------------------ Archivos / Frontend
@app.route("/_next/image")
def next_image():
    url = request.args.get("url", "")
    if not url.startswith("/") or ".." in url:
        return Response("Bad image", status=400)
    p = os.path.join(FRONTEND, url.lstrip("/"))
    if not os.path.isfile(p):
        return Response("Not found", status=404)
    return send_file(p)


@app.route("/data/<path:path>")
def serve_data(path):
    local = os.path.join(DATA, path)
    if os.path.isfile(local):
        return send_file(local)
    if file_storage and file_storage.exists(DATA, "r2://" + path):
        return send_file(io.BytesIO(file_storage.read_bytes(DATA, "r2://" + path)))
    return Response("No encontrado", status=404)


@app.route("/brand/logo-estudio-dutto.png")
def favicon():
    return send_from_directory(FRONTEND, "favicon.ico")


@app.route("/_next/<path:path>")
def serve_next(path):
    return send_from_directory(os.path.join(FRONTEND, "_next"), path)


@app.route("/img/<path:path>")
def serve_img(path):
    return send_from_directory(os.path.join(FRONTEND, "img"), path)


@app.route("/brand/<path:path>")
def serve_brand(path):
    return send_from_directory(os.path.join(FRONTEND, "brand"), path)


@app.route("/panel")
@app.route("/facturador")
@app.route("/precios")
def legacy_redirect():
    return redirect("/")


@app.route("/")
@app.route("/<path:path>")
def serve_frontend(path=""):
    # RSC payload del mirror (navegación soft de Next)
    if request.headers.get("RSC") == "1" or "rsc" in request.args:
        base = os.path.splitext(path.rstrip("/") or "index")[0]
        candidate = os.path.join(FRONTEND, base + ".txt")
        if os.path.exists(candidate):
            return Response(open(candidate, "rb").read(), mimetype="text/x-component")
    clean = path.split("?")[0].rstrip("/")
    candidates = [
        os.path.join(FRONTEND, clean, "index.html") if clean else os.path.join(FRONTEND, "index.html"),
        os.path.join(FRONTEND, clean + ".html") if clean else None,
        os.path.join(FRONTEND, clean) if clean and "." in os.path.basename(clean) else None,
    ]
    for c in candidates:
        if c and os.path.isfile(c):
            return send_file(c)
    return send_from_directory(FRONTEND, "not-found.html") if os.path.exists(os.path.join(FRONTEND, "not-found.html")) else Response("No encontrado", status=404)


init_db()

if __name__ == "__main__":
    print("Estudio Dutto local corriendo en http://localhost:3210")
    app.run(host="127.0.0.1", port=3210, threaded=True, debug=False)
