#!/usr/bin/env python3
"""Casino Dorado: casino local con fichas ficticias.

Ejecuta:  python casino.py [puerto]
Abre:     http://127.0.08000.1:

Sin dependencias externas. Cuentas, sesiones, saldos, historial y órdenes se guardan en SQLite
en `DB_FILE` (por defecto `casino_data.db`) para sobrevivir a un reinicio
del servidor. El estado global antiguo sigue en `STATE_FILE`.
"""
from __future__ import annotations

import base64
import datetime as _dt
import hashlib
import hmac
import json
import math
import os
import random
import re
import secrets
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request
from contextlib import closing
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

R = random.SystemRandom()
HERE = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.environ.get("STATE_FILE") or os.path.join(HERE, "casino_state.json")
_STATE_DIR = os.path.dirname(os.path.abspath(STATE_FILE))
os.makedirs(_STATE_DIR, exist_ok=True)
LOCK = threading.RLock()

START_BALANCE = 0.0
RELOAD_AMOUNT = 1_000.0
MAX_BET = 100_000.0
MAX_BALANCE = 10_000_000.0
HISTORY_LIMIT = 80
BETS_LIMIT = 60

CHIP_PACKS = {
    "500": {"chips": 500, "price": 20.0},
    "1000": {"chips": 1000, "price": 35.0},
    "2000": {"chips": 2000, "price": 50.0},
    "5000": {"chips": 5000, "price": 100.0},
}

DB_FILE = os.environ.get("DB_FILE") or os.path.join(HERE, "casino_data.db")
SESSION_COOKIE = "casino_session"
SESSION_SECONDS = 7 * 24 * 60 * 60
MIN_PASSWORD_LENGTH = 8

MP_ACCESS_TOKEN = os.environ.get("MP_ACCESS_TOKEN", "").strip()
MP_WEBHOOK_SECRET = os.environ.get("MP_WEBHOOK_SECRET", "").strip()
PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "").strip().rstrip("/")
MP_API_BASE = os.environ.get("MP_API_BASE", "https://api.mercadopago.com").rstrip("/")
MP_STATEMENT_DESCRIPTOR = os.environ.get("MP_STATEMENT_DESCRIPTOR", "CASINODORADO")[:25]
MP_ITEM_DESCRIPTION = os.environ.get("MP_ITEM_DESCRIPTION", "Compra de fichas para Casino Dorado")

# ---------------------------------------------------------------- utilidades
def now_iso() -> str:
    return _dt.datetime.now().astimezone().isoformat(timespec="seconds")


def _num(value, label="valor") -> float:
    try:
        x = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{label} no válido.")
    if not math.isfinite(x):
        raise ValueError(f"{label} no válido.")
    return x


def _bet(value) -> float:
    x = round(_num(value, "La apuesta"), 2)
    if x <= 0:
        raise ValueError("La apuesta debe ser mayor que 0.")
    if x > MAX_BET:
        raise ValueError(f"Máximo {MAX_BET:,.0f} fichas por apuesta.")
    if x > S["balance"]:
        raise ValueError("Saldo insuficiente.")
    return x


def take(value) -> float:
    bet = _bet(value)
    S["balance"] = round(S["balance"] - bet, 2)
    return bet


def pay(amount: float) -> None:
    S["balance"] = round(min(S["balance"] + max(0.0, amount), MAX_BALANCE), 2)


def add_history(game: str, bet: float, win: float, detail: str, kind: str = "apuesta") -> None:
    S["history"].append({
        "ts": now_iso(),
        "game": game,
        "bet": round(float(bet), 2),
        "win": round(float(win), 2),
        "profit": round(float(win) - float(bet), 2),
        "detail": detail,
        "kind": kind,
    })
    if len(S["history"]) > HISTORY_LIMIT:
        del S["history"][:-HISTORY_LIMIT]


def trim_bets() -> None:
    if len(S["bets"]) > BETS_LIMIT:
        del S["bets"][:-BETS_LIMIT]


def blank_state() -> dict:
    return {
        "balance": START_BALANCE,
        "bj": None,
        "matches": [],
        "bets": [],
        "results": [],
        "history": [],
        "seq": 0,
    }


S = blank_state()


def save_state() -> None:
    tmp = STATE_FILE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(S, f, ensure_ascii=False, indent=2)
        os.replace(tmp, STATE_FILE)
    except OSError as exc:
        print(f"(aviso) no se pudo guardar el estado: {exc}", file=sys.stderr)


def load_state() -> None:
    if not os.path.exists(STATE_FILE):
        return
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError("formato inesperado")
        base = blank_state()
        base.update(data)
        base["balance"] = round(max(0.0, min(MAX_BALANCE, float(base.get("balance", START_BALANCE)))), 2)
        base["history"] = [h for h in base.get("history", []) if isinstance(h, dict)][-HISTORY_LIMIT:]
        base["bets"] = [b for b in base.get("bets", []) if isinstance(b, dict)][-BETS_LIMIT:]
        matches = [m for m in base.get("matches", []) if isinstance(m, dict)]
        # Una jornada vieja sin probabilidades no se puede resolver: se reinicia.
        if not all("p" in m and "odds" in m for m in matches):
            matches = []
        base["matches"] = matches
        if "seq" not in base or not isinstance(base.get("seq"), int):
            base["seq"] = 0
        S.clear()
        S.update(base)
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        print(f"(aviso) no se pudo leer el estado anterior: {exc}", file=sys.stderr)


# ---------------------------------------------------------------- cuentas y sesiones
def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_FILE)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with closing(db()) as conn, conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                email TEXT,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sessions (
                token_hash TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                expires_at REAL NOT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS user_state (
                user_id INTEGER PRIMARY KEY,
                data TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS orders (
                id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                pack TEXT NOT NULL,
                chips INTEGER NOT NULL,
                price REAL NOT NULL,
                currency TEXT NOT NULL,
                status TEXT NOT NULL,
                mp_preference_id TEXT,
                mp_payment_id TEXT,
                checkout_url TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                paid_at TEXT
            );
            """
            )
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(users)").fetchall()}
        if "email" not in columns:
            conn.execute("ALTER TABLE users ADD COLUMN email TEXT")


def mp_request(method: str, path: str, payload: dict | None = None) -> dict:
    if not MP_ACCESS_TOKEN:
        raise ValueError("Mercado Pago no está configurado: falta MP_ACCESS_TOKEN.")
    url = MP_API_BASE + path
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    headers["Authorization"] = f"Bearer {MP_ACCESS_TOKEN}"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise ValueError(f"Mercado Pago respondió {exc.code}: {detail}")
    except urllib.error.URLError as exc:
        raise ValueError(f"No pude conectar con Mercado Pago: {exc.reason}")


def mp_get_payment(payment_id: str) -> dict:
    return mp_request("GET", f"/v1/payments/{payment_id}")


def verify_mp_signature(x_signature: str, x_request_id: str, data_id: str, secret: str) -> bool:
    if not secret or not x_signature or not x_request_id or not data_id:
        return False
    parts: dict[str, str] = {}
    for item in x_signature.split(","):
        if "=" in item:
            key, value = item.strip().split("=", 1)
            parts[key] = value
    ts = parts.get("ts", "")
    signature = parts.get("v1", "")
    if not ts or not signature:
        return False
    plain = f"id:{data_id.lower()};request-id:{x_request_id};ts:{ts};"
    digest = hmac.new(secret.encode("utf-8"), plain.encode("utf-8"), hashlib.sha256).hexdigest()
    return hmac.compare_digest(digest, signature)


def credit_order(order_id: str, payment_id: str) -> bool:
    with LOCK:
        with closing(db()) as conn, conn:
            row = conn.execute(
                "SELECT user_id, chips, status FROM orders WHERE id = ?",
                (order_id,),
            ).fetchone()
            if not row:
                return False
            if row["status"] == "paid":
                return False
            if row["status"] != "pending":
                return False
            cursor = conn.execute(
                "UPDATE orders SET status = 'paid', mp_payment_id = ?, paid_at = ?, updated_at = ? "
                "WHERE id = ? AND status = 'pending'",
                (payment_id, now_iso(), now_iso(), order_id),
            )
            if cursor.rowcount != 1:
                return False
            uid = int(row["user_id"])
            chips = int(row["chips"])
        load_user_state(uid)
        S["balance"] = round(min(S["balance"] + float(chips), MAX_BALANCE), 2)
        add_history(
            "Recarga",
            0.0,
            float(chips),
            f'Pago Mercado Pago aprobado · {chips} fichas',
            kind="recarga",
        )
        save_user_state(uid)
        return True


def mark_order_status(order_id: str, status: str, payment_id: str) -> None:
    with LOCK:
        with closing(db()) as conn, conn:
            conn.execute(
                "UPDATE orders SET status = ?, mp_payment_id = COALESCE(?, mp_payment_id), updated_at = ? "
                "WHERE id = ?",
                (status, payment_id or None, now_iso(), order_id),
            )


def create_checkout(d: dict, uid: int) -> dict:
    if not MP_ACCESS_TOKEN:
        raise ValueError("Falta MP_ACCESS_TOKEN; configura credenciales sandbox de Mercado Pago.")
    if not PUBLIC_BASE_URL.startswith("https://"):
        raise ValueError("Configura PUBLIC_BASE_URL con https://... para generar URLs de checkout/webhook.")
    pack = str(d.get("pack", ""))
    if pack not in CHIP_PACKS:
        raise ValueError("Paquete no válido.")
    p = CHIP_PACKS[pack]
    email = get_user_email(uid)
    payer = {"email": email} if email else None
    order_id = "ord_" + secrets.token_hex(8)
    created = now_iso()
    with closing(db()) as conn, conn:
        conn.execute(
            "INSERT INTO orders (id, user_id, pack, chips, price, currency, status, "
            "mp_preference_id, mp_payment_id, checkout_url, created_at, updated_at, paid_at) "
            "VALUES (?, ?, ?, ?, ?, ?, 'pending', NULL, NULL, NULL, ?, ?, NULL)",
            (order_id, uid, pack, int(p["chips"]), float(p["price"]), "MXN", created, created),
        )
    notification = os.environ.get("MP_NOTIFICATION_URL", "").strip() or (
        PUBLIC_BASE_URL + "/api/webhooks/mercadopago"
    )
    if not notification.startswith("https://"):
        raise ValueError("La notification_url debe ser HTTPS y pública.")
    preference = {
        "items": [
            {
                "title": f"{int(p['chips'])} fichas",
                "description": MP_ITEM_DESCRIPTION,
                "quantity": 1,
                "currency_id": "MXN",
                "unit_price": float(p["price"]),
            }
        ],
        "statement_descriptor": MP_STATEMENT_DESCRIPTOR,
        "external_reference": order_id,
        "notification_url": notification,
        "back_urls": {
            "success": f"{PUBLIC_BASE_URL}/?payment=success&order={order_id}",
            "pending": f"{PUBLIC_BASE_URL}/?payment=pending&order={order_id}",
            "failure": f"{PUBLIC_BASE_URL}/?payment=failure&order={order_id}",
        },
    }
    if payer:
        preference["payer"] = payer
    try:
        response = mp_request("POST", "/checkout/preferences", preference)
    except ValueError:
        with closing(db()) as conn, conn:
            conn.execute("UPDATE orders SET status = 'error', updated_at = ? WHERE id = ?", (now_iso(), order_id))
        raise
    preference_id = str(response.get("id") or "")
    checkout_url = str(response.get("init_point") or response.get("sandbox_init_point") or "")
    if not preference_id or not checkout_url:
        with closing(db()) as conn, conn:
            conn.execute("UPDATE orders SET status = 'error', updated_at = ? WHERE id = ?", (now_iso(), order_id))
        raise ValueError("Mercado Pago no devolvió una preferencia válida.")
    with closing(db()) as conn, conn:
        conn.execute(
            "UPDATE orders SET mp_preference_id = ?, checkout_url = ?, updated_at = ? WHERE id = ?",
            (preference_id, checkout_url, now_iso(), order_id),
        )
    return {"checkout_url": checkout_url, "order_id": order_id}


def _b64e(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def _b64d(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return f"scrypt${_b64e(salt)}${_b64e(digest)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, salt, expected = stored.split("$")
        if algo != "scrypt":
            return False
        salt_bytes = _b64d(salt)
        expected_bytes = _b64d(expected)
        digest = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt_bytes,
            n=2**14,
            r=8,
            p=1,
            dklen=len(expected_bytes),
        )
        return hmac.compare_digest(digest, expected_bytes)
    except (ValueError, TypeError):
        return False


def valid_username(username: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z0-9_]{3,24}", username))


def valid_email(email: str) -> bool:
    return bool(email) and len(email) <= 120 and bool(re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email))


def create_user(username: str, password: str, email: str = "") -> tuple[int, str]:
    username = str(username).strip()
    password = str(password)
    email = str(email).strip().lower()
    if not valid_username(username):
        raise ValueError("El usuario debe tener 3 a 24 caracteres: letras, números o _.")
    if len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"La contraseña debe tener al menos {MIN_PASSWORD_LENGTH} caracteres.")
    if email and not valid_email(email):
        raise ValueError("El email no es válido.")
    with closing(db()) as conn, conn:
        exists = conn.execute("SELECT id FROM users WHERE username = ?", (username,)).fetchone()
        if exists:
            raise ValueError("Ese usuario ya existe.")
        cur = conn.execute(
            "INSERT INTO users (username, password_hash, email, created_at) VALUES (?, ?, ?, ?)",
            (username, hash_password(password), email or None, now_iso()),
        )
        if cur.lastrowid is None:
            raise ValueError("No se pudo crear la cuenta.")
        uid = int(cur.lastrowid)
        S.clear()
        S.update(blank_state())
        new_round()
        conn.execute(
            "INSERT INTO user_state (user_id, data, updated_at) VALUES (?, ?, ?)",
            (uid, json.dumps(S, ensure_ascii=False), now_iso()),
        )
    return uid, username


def login_user(username: str, password: str) -> tuple[int, str]:
    username = str(username).strip()
    with closing(db()) as conn:
        row = conn.execute(
            "SELECT id, username, password_hash FROM users WHERE username = ?",
            (username,),
        ).fetchone()
    if not row or not verify_password(str(password), row["password_hash"]):
        raise ValueError("Usuario o contraseña incorrectos.")
    return int(row["id"]), str(row["username"])


def get_user_email(uid: int) -> str:
    with closing(db()) as conn:
        row = conn.execute("SELECT email FROM users WHERE id = ?", (int(uid),)).fetchone()
    return str(row["email"] or "").strip() if row else ""


def load_user_state(uid: int) -> None:
    with closing(db()) as conn:
        row = conn.execute("SELECT data FROM user_state WHERE user_id = ?", (uid,)).fetchone()
    if not row:
        S.clear()
        S.update(blank_state())
        new_round()
        save_user_state(uid)
        return
    try:
        data = json.loads(row["data"])
        if not isinstance(data, dict):
            raise ValueError("estado")
        S.clear()
        S.update(data)
        S["balance"] = round(max(0.0, min(MAX_BALANCE, float(S.get("balance", START_BALANCE)))), 2)
        if not isinstance(S.get("history"), list):
            S["history"] = []
        if not isinstance(S.get("bets"), list):
            S["bets"] = []
        if not isinstance(S.get("matches"), list):
            S["matches"] = []
    except (ValueError, TypeError, json.JSONDecodeError):
        S.clear()
        S.update(blank_state())
        new_round()
        save_user_state(uid)


def save_user_state(uid: int) -> None:
    with closing(db()) as conn, conn:
        conn.execute(
            "INSERT INTO user_state (user_id, data, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET data = excluded.data, updated_at = excluded.updated_at",
            (uid, json.dumps(S, ensure_ascii=False), now_iso()),
        )


def create_session(uid: int) -> str:
    token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    with closing(db()) as conn, conn:
        conn.execute(
            "INSERT INTO sessions (token_hash, user_id, expires_at, created_at) VALUES (?, ?, ?, ?)",
            (token_hash, uid, time.time() + SESSION_SECONDS, now_iso()),
        )
    return token


def get_user_for_token(token: str) -> tuple[int | None, str | None]:
    if not token:
        return None, None
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    with closing(db()) as conn:
        row = conn.execute(
            "SELECT u.id, u.username, s.expires_at FROM sessions s "
            "JOIN users u ON u.id = s.user_id WHERE s.token_hash = ?",
            (token_hash,),
        ).fetchone()
    if not row or float(row["expires_at"]) < time.time():
        return None, None
    return int(row["id"]), str(row["username"])


def current_user(handler: BaseHTTPRequestHandler) -> tuple[int | None, str | None]:
    cookie = SimpleCookie()
    try:
        cookie.load(handler.headers.get("Cookie") or "")
    except Exception:
        return None, None
    jar = cookie.get(SESSION_COOKIE)
    if not jar:
        return None, None
    return get_user_for_token(jar.value)


# ---------------------------------------------------------------- tragamonedas
SYM = ["🍒", "🍋", "🔔", "⭐", "7️⃣"]
# Tres iguales: paga la apuesta por este factor (incluye la apuesta).
# Dos iguales: devuelve la apuesta. RTP teórica: 91,2 % (la casa se queda 8,8 %).
MULT = dict(zip(SYM, [3, 5, 8, 12, 26]))


def slots(d: dict) -> dict:
    bet = take(d.get("bet", 0))
    reels = [R.choice(SYM) for _ in range(3)]
    if len(set(reels)) == 1:
        win = round(bet * MULT[reels[0]], 2)
    elif len(set(reels)) == 2:
        win = bet
    else:
        win = 0.0
    pay(win)
    add_history("Tragamonedas", bet, win, " · ".join(reels))
    return {"reels": reels, "win": round(win, 2), "profit": round(win - bet, 2)}


# ---------------------------------------------------------------- ruleta
RED = {1, 3, 5, 7, 9, 12, 14, 16, 18, 19, 21, 23, 25, 27, 30, 32, 34, 36}
POCKETS = list(range(37)) + ["00"]


def _roulette_key(t: str, v):
    if t == "numero":
        if v == "00":
            return "00"
        try:
            n = int(v)
        except (TypeError, ValueError):
            raise ValueError("Número no válido.")
        if not 0 <= n <= 36:
            raise ValueError("Número entre 0 y 36.")
        return n
    if t in ("color", "paridad", "rango"):
        if v not in ("rojo", "negro", "par", "impar", "bajo", "alto"):
            raise ValueError("Apuesta no válida.")
        return v
    raise ValueError("Apuesta no válida.")


def _roulette_result(pocket) -> str:
    if pocket == "00" or pocket == 0:
        return "verde"
    return "rojo" if pocket in RED else "negro"


def roulette(d: dict) -> dict:
    t = str(d.get("type", ""))
    v = d.get("value")
    key = _roulette_key(t, v)
    bet = take(d.get("bet", 0))
    pocket = R.choice(POCKETS)
    color = _roulette_result(pocket)

    if t == "numero":
        ok = str(pocket) == str(key)
        mult = 36
    elif t == "color":
        ok = color == key
        mult = 2
    elif t == "paridad":
        if isinstance(pocket, int) and pocket != 0:
            ok = (pocket % 2 == 0) == (key == "par")
        else:
            ok = False
        mult = 2
    else:  # rango
        if isinstance(pocket, int) and 1 <= pocket <= 18:
            ok = key == "bajo"
        elif isinstance(pocket, int) and 19 <= pocket <= 36:
            ok = key == "alto"
        else:
            ok = False
        mult = 2

    win = round(bet * mult, 2) if ok else 0.0
    pay(win)
    add_history(
        "Ruleta", bet, win,
        f'{str(pocket).upper()} · {color} · {t}' + (f' {key}' if t != "numero" else ""),
    )
    return {
        "number": pocket,
        "color": color,
        "win": round(win, 2),
        "profit": round(win - bet, 2),
        "payout": mult,
    }


# ---------------------------------------------------------------- dados
def dice(d: dict) -> dict:
    mode = str(d.get("mode", ""))
    if mode not in ("over", "under"):
        raise ValueError("Modo no válido.")
    try:
        target = int(d.get("target"))
    except (TypeError, ValueError):
        raise ValueError("Objetivo no válido.")
    if not 10 <= target <= 90:
        raise ValueError("Objetivo entre 10 y 90.")

    bet = take(d.get("bet", 0))
    chance = (100 - target) if mode == "over" else (target - 1)
    # paga 95 / probabilidad: RTP teórica 95 %
    mult = 95 / chance
    roll = R.randint(1, 100)
    ok = (roll > target) if mode == "over" else (roll < target)
    win = round(bet * mult, 2) if ok else 0.0
    pay(win)
    add_history(
        "Dados", bet, win,
        f'{"Mayor" if mode == "over" else "Menor"} que {target} · {roll}',
    )
    return {
        "roll": roll,
        "win": round(win, 2),
        "profit": round(win - bet, 2),
        "chance": chance,
        "mult": round(mult, 4),
    }


# ---------------------------------------------------------------- blackjack
def value(hand) -> int:
    v = sum(10 if c in "JQK" else 11 if c == "A" else int(c) for c in hand)
    a = hand.count("A")
    while v > 21 and a:
        v -= 10
        a -= 1
    return v


def draw() -> str:
    return R.choice(["A", "2", "3", "4", "5", "6", "7", "8", "9", "10", "J", "Q", "K"])


def fmt_hand(hand) -> str:
    return " ".join(str(c) for c in hand)


def bj_view() -> dict | None:
    g = S["bj"]
    if not g:
        return None
    hide = g["active"]
    return {
        "player": g["p"],
        "dealer": [g["d"][0], "?"] if hide else g["d"],
        "pv": value(g["p"]),
        "dv": None if hide else value(g["d"]),
        "active": g["active"],
        "msg": g["msg"],
        "bet": g["bet"],
        "doubled": g.get("doubled", False),
    }


def bj_end(msg: str, mult: float) -> None:
    g = S["bj"]
    g["active"] = False
    g["msg"] = msg
    payout = round(g["bet"] * mult, 2)
    pay(payout)
    add_history(
        "Blackjack", g["bet"], payout,
        f'{fmt_hand(g["p"])} vs {fmt_hand(g["d"])}' + (" · doblado" if g.get("doubled") else ""),
    )


def _dealer_turn() -> None:
    g = S["bj"]
    while value(g["d"]) < 17:
        g["d"].append(draw())
    p, c = value(g["p"]), value(g["d"])
    if c > 21 or p > c:
        bj_end("¡Ganas!", 2.0)
    elif p == c:
        bj_end("Empate: se devuelve la apuesta.", 1.0)
    else:
        bj_end("Gana la casa.", 0.0)


def bj_start(d: dict) -> dict:
    if S["bj"] and S["bj"]["active"]:
        raise ValueError("Ya hay una mano en juego. Termínala primero.")
    bet = take(d.get("bet", 0))
    S["bj"] = {
        "p": [draw()],
        "d": [draw(), draw()],
        "bet": bet,
        "active": True,
        "msg": "",
        "doubled": False,
    }
    if value(S["bj"]["p"]) == 21:
        if value(S["bj"]["d"]) == 21:
            bj_end("Empate: blackjack doble.", 1.0)
        else:
            bj_end("¡Blackjack! Paga 6:5.", 2.2)
    return {"bj": bj_view()}


def bj_hit(d: dict) -> dict:
    g = S["bj"]
    if not g or not g["active"]:
        raise ValueError("No hay mano activa.")
    g["p"].append(draw())
    if value(g["p"]) > 21:
        bj_end("Te pasaste de 21.", 0.0)
    return {"bj": bj_view()}


def bj_stand(d: dict) -> dict:
    g = S["bj"]
    if not g or not g["active"]:
        raise ValueError("No hay mano activa.")
    _dealer_turn()
    return {"bj": bj_view()}


def bj_double(d: dict) -> dict:
    g = S["bj"]
    if not g or not g["active"]:
        raise ValueError("No hay mano activa.")
    if len(g["p"]) != 2:
        raise ValueError("Solo puedes doblar con dos cartas.")
    if value(g["p"]) not in (9, 10, 11):
        raise ValueError("Solo puedes doblar con 9, 10 u 11.")
    if round(g["bet"], 2) > S["balance"]:
        raise ValueError("Saldo insuficiente para doblar.")
    take(g["bet"])
    g["bet"] = round(g["bet"] * 2, 2)
    g["doubled"] = True
    g["p"].append(draw())
    if value(g["p"]) > 21:
        bj_end("Te pasaste de 21.", 0.0)
    else:
        _dealer_turn()
    return {"bj": bj_view()}


# ---------------------------------------------------------------- apuestas deportivas
TEAMS = [
    "Halcones", "Titanes", "Real Costa", "Atlético Sur", "Deportivo Norte", "Furia FC",
    "Unión Valle", "Racing Bahía", "Leones", "Estrella Roja", "Volcanes", "Marea Azul",
]


def _make_score(result: str) -> tuple[int, int]:
    if result == "X":
        g = R.randint(0, 4)
        return g, g
    if result == "1":
        gh = R.randint(1, 5)
        ga = R.randint(0, max(0, gh - 1))
        return gh, ga
    ga = R.randint(1, 5)
    gh = R.randint(0, max(0, ga - 1))
    return gh, ga


def new_round() -> None:
    names = R.sample(TEAMS, 12)
    S["matches"] = []
    S["results"] = []
    for i in range(6):
        home, away = names[2 * i], names[2 * i + 1]
        sh, sa = R.randint(1, 6), R.randint(1, 6)
        pd = 0.26
        ph = (1 - pd) * sh / (sh + sa)
        pa = 1 - pd - ph
        raw = {"1": ph, "X": pd, "2": pa}
        odds = {k: max(1.05, round(1 / (p * 1.10), 2)) for k, p in raw.items()}
        S["matches"].append({
            "id": i,
            "home": home,
            "away": away,
            "odds": odds,
            "p": [ph, pd, pa],
            "status": "vigente",
            "score": None,
            "result": None,
        })


def _match(idx: int) -> dict:
    if not 0 <= idx < len(S["matches"]):
        raise ValueError("Partido no válido.")
    return S["matches"][idx]


def sport_bet(d: dict) -> dict:
    try:
        idx = int(d.get("match", -1))
    except (TypeError, ValueError):
        raise ValueError("Partido no válido.")
    pick = str(d.get("pick", ""))
    if pick not in ("1", "X", "2"):
        raise ValueError("Selección no válida.")
    m = _match(idx)
    if m["status"] != "vigente":
        raise ValueError("Esa jornada ya se jugó. Crea una nueva para seguir apuntando.")
    stake = _bet(d.get("stake", 0))
    take(stake)
    S["seq"] += 1
    S["bets"].append({
        "id": S["seq"],
        "match": m["id"],
        "label": f'{m["home"]} - {m["away"]}',
        "pick": pick,
        "stake": stake,
        "odds": m["odds"][pick],
        "status": "pendiente",
        "payout": None,
        "profit": None,
        "ts": now_iso(),
    })
    trim_bets()
    return {}


def _resolve_matches() -> None:
    for m in S["matches"]:
        if m["status"] == "completada":
            continue
        result = R.choices("1X2", weights=m["p"])[0]
        gh, ga = _make_score(result)
        m["result"] = result
        m["score"] = [gh, ga]
        m["status"] = "completada"


def sport_play(d: dict) -> dict:
    _resolve_matches()
    for b in S["bets"]:
        if b["status"] != "pendiente":
            continue
        m = next((x for x in S["matches"] if x["id"] == b["match"]), None)
        if m and b["pick"] == m["result"]:
            b["status"] = "ganada"
            b["payout"] = round(b["stake"] * b["odds"], 2)
            b["profit"] = round(b["payout"] - b["stake"], 2)
            pay(b["payout"])
            add_history("Deportes", b["stake"], b["payout"], f'{b["label"]} · {b["pick"]}')
        else:
            b["status"] = "perdida"
            b["payout"] = 0.0
            b["profit"] = round(-b["stake"], 2)
            add_history("Deportes", b["stake"], 0.0, f'{b["label"]} · {b["pick"]}')
    S["results"] = [{"home": m["home"], "away": m["away"], "score": m["score"], "result": m["result"]} for m in S["matches"]]
    trim_bets()
    return {}


def sports_cancel(d: dict) -> dict:
    pending = [b for b in S["bets"] if b["status"] == "pendiente"]
    if not pending:
        raise ValueError("No tienes apuestas pendientes.")
    for b in pending:
        pay(b["stake"])
        b["status"] = "cancelada"
        b["payout"] = 0.0
        b["profit"] = 0.0
    return {}


def sports_new(d: dict) -> dict:
    if any(b["status"] == "pendiente" for b in S["bets"]):
        raise ValueError("Tienes apuestas pendientes. Cancela esas apuestas o revela la jornada primero.")
    new_round()
    return {}


# ---------------------------------------------------------------- recarga / reinicio
def reload_fichas(d: dict) -> dict:
    if S["balance"] >= MAX_BALANCE:
        raise ValueError("Límite de saldo alcanzado.")
    S["balance"] = round(min(S["balance"] + RELOAD_AMOUNT, MAX_BALANCE), 2)
    add_history("Recarga", 0.0, RELOAD_AMOUNT, "Fichas recargadas", kind="recarga")
    return {}


def buy_chips(d: dict) -> dict:
    pack = str(d.get("pack", ""))
    if pack not in CHIP_PACKS:
        raise ValueError("Paquete no válido.")
    p = CHIP_PACKS[pack]
    if S["balance"] >= MAX_BALANCE:
        raise ValueError("Límite de saldo alcanzado.")
    S["balance"] = round(min(S["balance"] + float(p["chips"]), MAX_BALANCE), 2)
    add_history(
        "Recarga",
        0.0,
        float(p["chips"]),
        f'Paquete {p["chips"]} fichas (${p["price"]:.2f} MXN)',
        kind="recarga",
    )
    return {}


def reset_session(d: dict) -> dict:
    S.clear()
    S.update(blank_state())
    new_round()
    return {}


# ---------------------------------------------------------------- estado público
def state() -> dict:
    wagered = sum(h["bet"] for h in S["history"] if h.get("kind") != "recarga")
    returned = sum(h["win"] for h in S["history"] if h.get("kind") != "recarga")
    return {
        "balance": S["balance"],
        "paytable": [{"symbol": s, "mult": MULT[s]} for s in SYM],
        "bj": bj_view(),
        "matches": [
            {k: m.get(k) for k in ("id", "home", "away", "odds", "status", "score")}
            for m in S["matches"]
        ],
        "bets": list(reversed(S["bets"][-BETS_LIMIT:])),
        "history": list(reversed(S["history"][-HISTORY_LIMIT:])),
        "results": S["results"],
        "stats": {
            "wagered": round(wagered, 2),
            "returned": round(returned, 2),
            "net": round(returned - wagered, 2),
            "count": sum(1 for h in S["history"] if h.get("kind") != "recarga"),
        },
    }


ROUTES = {
    "slots": slots,
    "roulette": roulette,
    "dice": dice,
    "bj/start": bj_start,
    "bj/hit": bj_hit,
    "bj/stand": bj_stand,
    "bj/double": bj_double,
    "sports/bet": sport_bet,
    "sports/play": sport_play,
    "sports/cancel": sports_cancel,
    "sports/new": sports_new,
    "reset": reset_session,
}


# ---------------------------------------------------------------- servidor
class Handler(BaseHTTPRequestHandler):
    server_version = "CasinoDorado/2.0"

    def _send(self, code: int, body, ctype: str = "application/json; charset=utf-8", headers: dict[str, str] | None = None) -> None:
        raw = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        if headers:
            for key, value in headers.items():
                self.send_header(key, value)
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return
        if path == "/api/state":
            uid, username = current_user(self)
            if not uid:
                self._send(401, {"error": "Inicia sesión."})
                return
            with LOCK:
                load_user_state(uid)
                self._send(200, {**state(), "user": {"username": username}})
            return
        if path in ("/", "/index.html"):
            try:
                with open(os.path.join(HERE, "index.html"), "rb") as f:
                    self._send(200, f.read(), "text/html; charset=utf-8")
            except OSError:
                self._send(500, {"error": "index.html no encontrado."})
            return
        self._send(404, {"error": "Ruta no encontrada."})

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        key = path[len("/api/"):] if path.startswith("/api/") else ""
        try:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            data = json.loads(raw or b"{}")
            if not isinstance(data, dict):
                raise ValueError("Datos no válidos.")

            if path == "/api/webhooks/mercadopago":
                try:
                    query = parse_qs(urlparse(self.path).query)
                    data_id = str(
                        (data.get("data") or {}).get("id")
                        or (query.get("data.id") or [""])[0]
                    )
                    if not verify_mp_signature(
                        self.headers.get("x-signature", ""),
                        self.headers.get("x-request-id", ""),
                        data_id,
                        MP_WEBHOOK_SECRET,
                    ):
                        self._send(401, {"error": "Firma inválida."})
                        return
                    payment = mp_get_payment(data_id)
                    external = str(payment.get("external_reference") or "")
                    status = str(payment.get("status") or "")
                    if external:
                        if status == "approved":
                            credit_order(external, data_id)
                        elif status in ("pending", "in_process"):
                            pass
                        else:
                            mark_order_status(external, status, data_id)
                    self._send(200, {"ok": True, "status": status})
                except ValueError as exc:
                    self._send(500, {"error": str(exc)})
                except (KeyError, TypeError, json.JSONDecodeError):
                    self._send(400, {"error": "Webhook no válido."})
                return

            if key == "logout":
                cookie = SimpleCookie()
                try:
                    cookie.load(self.headers.get("Cookie") or "")
                except Exception:
                    pass
                jar = cookie.get(SESSION_COOKIE)
                if jar:
                    token_hash = hashlib.sha256(jar.value.encode("utf-8")).hexdigest()
                    with closing(db()) as conn, conn:
                        conn.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))
                self._send(
                    200,
                    {"ok": True},
                    headers={"Set-Cookie": f"{SESSION_COOKIE}=; HttpOnly; SameSite=Lax; Path=/; Max-Age=0"},
                )
                return

            if key in ("login", "register"):
                try:
                    if key == "register":
                        uid, username = create_user(
                            data.get("username", ""),
                            data.get("password", ""),
                            data.get("email", ""),
                        )
                    else:
                        uid, username = login_user(data.get("username", ""), data.get("password", ""))
                except (ValueError, TypeError) as exc:
                    self._send(400, {"error": str(exc) or "Datos no válidos."})
                    return
                token = create_session(uid)
                load_user_state(uid)
                self._send(
                    200,
                    {"ok": True, "user": {"username": username}, "state": state()},
                    headers={
                        "Set-Cookie": (
                            f"{SESSION_COOKIE}={token}; HttpOnly; SameSite=Lax; Path=/; "
                            f"Max-Age={SESSION_SECONDS}"
                        )
                    },
                )
                return

            if key == "create_checkout":
                uid, username = current_user(self)
                if not uid:
                    self._send(401, {"error": "Inicia sesión."})
                    return
                with LOCK:
                    out = create_checkout(data, uid)
                    self._send(200, {**out, "user": {"username": username}})
                return

            if key not in ROUTES:
                self._send(400, {"error": "Ruta no válida."})
                return
            uid, username = current_user(self)
            if not uid:
                self._send(401, {"error": "Inicia sesión."})
                return
            with LOCK:
                load_user_state(uid)
                out = ROUTES[key](data)
                save_user_state(uid)
                self._send(200, {**out, "state": state(), "user": {"username": username}})
        except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
            self._send(400, {"error": str(exc) or "Datos no válidos."})
        except sqlite3.Error as exc:
            self._send(500, {"error": f"Error de base de datos: {exc}"})

    def log_message(self, *args) -> None:
        pass


def main() -> None:
    init_db()
    port = int(os.environ.get("PORT") or (sys.argv[1] if len(sys.argv) > 1 else 8000))
    print("Casino Dorado en http://127.0.0.1:%d  (Ctrl+C para salir)" % port)
    print(f"Cuentas y sesiones en {DB_FILE}")
    try:
        ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
    except KeyboardInterrupt:
        print("\nSesión cerrada.")


if __name__ == "__main__":
    main()
