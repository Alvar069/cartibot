# app.py
# -------------------------------------------------------------
# IA para turistas: chat + mapa en una sola app Flask
# Versión: con verificación SMS del número "compartir"
# -------------------------------------------------------------
from __future__ import annotations
import os
import time
import random
import json
import secrets
from collections import deque
import hashlib
import re
import unicodedata
from typing import Any, Optional

import requests
from flask import Flask, request, jsonify, render_template_string, abort, g, session, redirect, url_for
from datetime import datetime, timezone
from werkzeug.security import generate_password_hash, check_password_hash
from psycopg2.extras import Json

# Importa la función de conexión que ya tienes
from db_connect import get_connection

# Twilio (se importa bajo demanda cuando se envía SMS)
try:
    from twilio.rest import Client as TwilioClient
    from twilio.base.exceptions import TwilioRestException
except Exception:
    TwilioClient = None
    TwilioRestException = Exception

app = Flask(__name__)
# Usar FLASK_SECRET en tu .env; si no existe, cambiar en producción
app.secret_key = os.getenv("FLASK_SECRET", "cámbiame_en_producción")

# Memoria temporal para compartir rutas en vivo
share_sessions: dict[str, dict] = {}

def stop_share_sessions_for_user(user_id: Optional[int]):
    """Marca como finalizadas todas las sesiones compartidas activas de un usuario."""
    if not user_id:
        return

    now_ts = int(time.time())
    for token, data in list(share_sessions.items()):
        if data.get("owner_user_id") != user_id:
            continue

        was_active = bool(data.get("active"))
        has_messages = bool(data.get("messages"))
        if was_active:
            data["active"] = False
            data["ended_at"] = now_ts
            data["last_update"] = now_ts
            data["guest_blocked"] = True

        session_db_id = data.get("session_db_id")
        if was_active and session_db_id:
            try:
                last_location_payload = data.get("last_location")
                if last_location_payload:
                    update_share_chat_last_location(
                        session_db_id,
                        last_location_payload,
                        now_ts,
                    )
            except Exception as exc:  # pragma: no cover - logging defensivo
                print("⚠️ No se pudo guardar la última ubicación antes de finalizar:", exc)
            try:
                close_share_chat_session(session_db_id, has_messages=has_messages)
            except Exception as exc:  # pragma: no cover - logging defensivo
                print("⚠️ No se pudo cerrar la sesión compartida al cerrar sesión:", exc)


def _parse_share_field(value):
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return list(value)
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return []
        try:
            parsed = json.loads(stripped)
            if isinstance(parsed, list):
                return parsed
        except json.JSONDecodeError:
            pass
        return [stripped]
    return []


def parse_share_contacts(raw_name, raw_email, raw_phone):
    names = _parse_share_field(raw_name)
    emails = _parse_share_field(raw_email)
    phones = _parse_share_field(raw_phone)
    max_len = max(len(names), len(emails), len(phones))
    contacts: list[dict[str, str | None]] = []
    for idx in range(max_len):
        name = names[idx] if idx < len(names) else None
        email = emails[idx] if idx < len(emails) else None
        phone = phones[idx] if idx < len(phones) else None
        if name is not None and not isinstance(name, str):
            name = str(name)
        if email is not None and not isinstance(email, str):
            email = str(email)
        if phone is not None and not isinstance(phone, str):
            phone = str(phone)
        name = (name or "").strip() or None
        email = (email or "").strip() or None
        phone = (phone or "").strip()
        if not phone:
            continue
        contacts.append({"name": name, "email": email, "phone": phone})
    return contacts


def encode_share_fields(contacts: list[dict[str, str | None]]):
    if not contacts:
        return None, None, None

    def clean(values):
        cleaned = []
        for value in values:
            if value is None:
                cleaned.append("")
            else:
                cleaned.append(str(value).strip())
        return cleaned

    names = clean([c.get("name") for c in contacts])
    emails = clean([c.get("email") for c in contacts])
    phones = clean([c.get("phone") for c in contacts])

    def encode(values):
        if not any(v for v in values):
            return None
        return json.dumps(values, ensure_ascii=False)

    return encode(names), encode(emails), encode(phones)


def save_share_contacts(user_id: int, contacts: list[dict[str, str | None]]):
    names, emails, phones = encode_share_fields(contacts)
    conn = get_connection()
    if not conn:
        raise RuntimeError("No se pudo conectar a la base de datos.")
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE users
                    SET share_name = %s,
                        share_email = %s,
                        share_phone = %s
                    WHERE id = %s
                    """,
                    (names, emails, phones, user_id),
                )
    finally:
        try:
            conn.close()
        except Exception:
            pass


CATEGORY_KEYWORDS: list[tuple[str, set[str]]]=[
    ("bares", {"bar", "bares", "cantina", "coctel", "cocteles", "cocktail", "pub"}),
    ("restaurantes", {"restaurante", "restaurantes", "comida", "food", "gastronom", "cocina", "dinner", "almuerzo"}),
    ("cafes", {"cafe", "cafes", "cafeteria", "coffee", "espresso"}),
    ("postres", {"postre", "postres", "dulce", "dulces", "helado", "heladeria", "pasteleria", "reposteria"}),
    ("playas", {"playa", "playas", "beach", "mar"}),
    ("museos", {"museo", "museos", "museum", "arte", "galeria"}),
    ("historia", {"histori", "fortaleza", "muralla", "monumento", "patrimonio"}),
    ("compras", {"compra", "compras", "shopping", "tienda", "mercado", "souvenir", "boutique"}),
    ("parques", {"parque", "parques", "park", "jardin", "jardines", "verde", "naturaleza"}),
    ("miradores", {"mirador", "miradores", "vista", "panorama"}),
    ("noche", {"noche", "nocturna", "nightlife", "discoteca", "club", "fiesta"}),
    ("aventura", {"aventura", "aventuras", "tour", "excursion", "excursiones", "experiencia"}),
    ("cultura", {"cultura", "cultural", "teatro", "musica", "musical", "festival", "evento"}),
    ("familia", {"familia", "familiar", "ninos", "ninas", "ninos", "kids", "infantil"}),
    ("romance", {"romant", "pareja", "amor"}),
    ("bienestar", {"bienestar", "spa", "relaj", "wellness", "masaje"}),
    ("deportes", {"deporte", "deportes", "sport", "fitness", "gimnasio", "yoga"}),
    ("iglesias", {"iglesia", "iglesias", "templo", "relig"}),
    ("hoteles", {"hotel", "hoteles", "hospedaje", "alojamiento"}),
]


def _strip_accents(text: str) -> str:
    normalized = unicodedata.normalize("NFD", text)
    return "".join(ch for ch in normalized if unicodedata.category(ch) != "Mn")


def _tokenize_category_text(text: str) -> list[str]:
    cleaned = _strip_accents(text or "").lower()
    if not cleaned:
        return []
    tokens = [token for token in re.split(r"[^a-z0-9]+", cleaned) if token]
    if cleaned and cleaned not in tokens:
        tokens.append(cleaned)
    return tokens


def normalize_favorite_category(*values: Optional[str]) -> str:
    tokens: list[str] = []
    for value in values:
        if not value:
            continue
        if not isinstance(value, str):
            value = str(value)
        value_tokens = _tokenize_category_text(value.strip())
        for token in value_tokens:
            if token and token not in tokens:
                tokens.append(token)
    if not tokens:
        return "otros"
    joined = " ".join(tokens)
    for canonical, keywords in CATEGORY_KEYWORDS:
        for keyword in keywords:
            if keyword in joined:
                return canonical
    return tokens[0]


DEFAULT_CHAT_GREETING = (
    "¡Hola! Soy CartiBot. Dime qué te gustaría hacer (ej: "
    '"paseo por la Ciudad Amurallada y luego playa").'
)

_SCHEMA_INITIALIZED = False


def _format_address_line(address: Any) -> Optional[str]:
    """Construye una línea de dirección amigable a partir de los datos de Nominatim."""
    if not isinstance(address, dict):
        return None

    parts: list[str] = []
    seen: set[str] = set()

    def _add_part(value: Optional[str]):
        if not value or not isinstance(value, str):
            return
        clean = value.strip()
        if not clean:
            return
        key = clean.lower()
        if key in seen:
            return
        parts.append(clean)
        seen.add(key)

    primary = None
    for key in ("road", "pedestrian", "footway", "path", "cycleway"):
        value = address.get(key)
        if isinstance(value, str) and value.strip():
            primary = value.strip()
            break

    house_number = address.get("house_number")
    if isinstance(house_number, str):
        house_number = house_number.strip()
    else:
        house_number = None

    if primary and house_number:
        _add_part(f"{primary} {house_number}")
    elif primary:
        _add_part(primary)
    elif house_number:
        _add_part(f"No. {house_number}")

    for key in (
        "neighbourhood",
        "suburb",
        "city_district",
        "municipality",
        "city",
        "town",
        "county",
    ):
        _add_part(address.get(key))

    _add_part(address.get("state"))
    _add_part(address.get("country"))

    if not parts:
        return None
    return ", ".join(parts)


def ensure_application_tables():
    global _SCHEMA_INITIALIZED
    if _SCHEMA_INITIALIZED:
        return

    conn = get_connection()
    if not conn:
        print("⚠️ No se pudo inicializar el esquema adicional: sin conexión a la base de datos.")
        return

    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS user_chats (
                        id SERIAL PRIMARY KEY,
                        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                        title TEXT NOT NULL,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    );
                    """
                )
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS user_chat_messages (
                        id SERIAL PRIMARY KEY,
                        chat_id INTEGER NOT NULL REFERENCES user_chats(id) ON DELETE CASCADE,
                        sender VARCHAR(32) NOT NULL,
                        message TEXT NOT NULL,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    );
                    """
                )
                cur.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_user_chat_messages_chat
                        ON user_chat_messages(chat_id, created_at);
                    """
                )
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS share_chat_sessions (
                        id SERIAL PRIMARY KEY,
                        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                        token TEXT NOT NULL UNIQUE,
                        route_name TEXT NOT NULL,
                        contact_name TEXT,
                        contact_phone TEXT,
                        contact_email TEXT,
                        active BOOLEAN NOT NULL DEFAULT TRUE,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        ended_at TIMESTAMPTZ
                    );
                    """
                )
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS share_chat_messages (
                        id SERIAL PRIMARY KEY,
                        session_id INTEGER NOT NULL REFERENCES share_chat_sessions(id) ON DELETE CASCADE,
                        sender VARCHAR(32) NOT NULL,
                        display_name TEXT,
                        message TEXT NOT NULL,
                        emergency BOOLEAN NOT NULL DEFAULT FALSE,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    );
                    """
                )
                cur.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_share_chat_messages_session
                        ON share_chat_messages(session_id, created_at);
                    """
                )
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS user_sessions (
                        user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
                        session_token TEXT NOT NULL,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    );
                    """
                )
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS user_chat_snapshots (
                        chat_id INTEGER PRIMARY KEY REFERENCES user_chats(id) ON DELETE CASCADE,
                        route JSONB,
                        places JSONB,
                        intent TEXT,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    );
                    """
                )
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS user_favorite_routes (
                        id SERIAL PRIMARY KEY,
                        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                        fingerprint TEXT NOT NULL,
                        route_name TEXT NOT NULL,
                        category TEXT,
                        route_data JSONB NOT NULL,
                        place_data JSONB,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        UNIQUE (user_id, fingerprint)
                    );
                    """
                )
                cur.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS idx_user_fav_routes_user_fp ON user_favorite_routes(user_id, fingerprint);"
                )
                cur.execute(
                    "ALTER TABLE user_favorite_routes ADD COLUMN IF NOT EXISTS place_data JSONB;"
                )
                cur.execute(
                    "ALTER TABLE user_favorite_routes ADD COLUMN IF NOT EXISTS category TEXT;"
                )
                cur.execute(
                    "ALTER TABLE user_favorite_routes ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW();"
                )
                cur.execute(
                    "ALTER TABLE share_chat_sessions ADD COLUMN IF NOT EXISTS route_snapshot JSONB;"
                )
                cur.execute(
                    "ALTER TABLE share_chat_sessions ADD COLUMN IF NOT EXISTS last_location JSONB;"
                )
                cur.execute(
                    "ALTER TABLE share_chat_sessions ADD COLUMN IF NOT EXISTS last_location_at TIMESTAMPTZ;"
                )
        _SCHEMA_INITIALIZED = True
    except Exception as exc:
        print("⚠️ No se pudieron crear las tablas adicionales:", exc)
    finally:
        try:
            conn.close()
        except Exception:
            pass


def create_user_chat(
    user_id: int, *, with_greeting: bool = False
) -> tuple[dict[str, Any], Optional[dict[str, Any]]]:
    ensure_application_tables()
    conn = get_connection()
    if not conn:
        raise RuntimeError("No se pudo conectar a la base de datos.")
    now = datetime.now(timezone.utc)
    title = f"Chat {now.strftime('%Y-%m-%d %H:%M')}"
    greeting_payload: Optional[dict[str, Any]] = None
    msg_row = None
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO user_chats (user_id, title)
                    VALUES (%s, %s)
                    RETURNING id, created_at, updated_at;
                    """,
                    (user_id, title),
                )
                row = cur.fetchone()
                if not row:
                    raise RuntimeError("No se pudo crear el chat.")
                chat_id, created_at, updated_at = row
                if with_greeting:
                    cur.execute(
                        """
                        INSERT INTO user_chat_messages (chat_id, sender, message)
                        VALUES (%s, %s, %s)
                        RETURNING id, created_at;
                        """,
                        (chat_id, "bot", DEFAULT_CHAT_GREETING),
                    )
                    msg_row = cur.fetchone()
                    cur.execute(
                        "UPDATE user_chats SET updated_at = NOW() WHERE id = %s",
                        (chat_id,),
                    )
    finally:
        try:
            conn.close()
        except Exception:
            pass
    chat_payload = {
        "id": chat_id,
        "title": title,
        "created_at": created_at.isoformat() if created_at else None,
        "updated_at": updated_at.isoformat() if updated_at else None,
    }
    if msg_row:
        greeting_payload = {
            "id": msg_row[0] if msg_row else None,
            "sender": "bot",
            "text": DEFAULT_CHAT_GREETING,
            "created_at": msg_row[1].isoformat() if msg_row and msg_row[1] else None,
        }
    return chat_payload, greeting_payload


def list_user_chats(user_id: int) -> list[dict[str, Any]]:
    ensure_application_tables()
    conn = get_connection()
    if not conn:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, title, created_at, updated_at
                FROM user_chats
                WHERE user_id = %s
                  AND EXISTS (
                      SELECT 1 FROM user_chat_messages m
                      WHERE m.chat_id = user_chats.id AND m.sender = 'user'
                  )
                ORDER BY updated_at DESC
                """,
                (user_id,),
            )
            rows = cur.fetchall()
    finally:
        try:
            conn.close()
        except Exception:
            pass
    chats = []
    for row in rows or []:
        chat = {
            "id": row[0],
            "title": row[1],
            "created_at": row[2].isoformat() if row[2] else None,
            "updated_at": row[3].isoformat() if row[3] else None,
        }
        chats.append(chat)
    return chats


def _ensure_user_chat(user_id: int, chat_id: int, conn) -> tuple[int, str, datetime, datetime] | None:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT id, title, created_at, updated_at
            FROM user_chats
            WHERE id = %s AND user_id = %s
            """,
            (chat_id, user_id),
        )
        row = cur.fetchone()
    return row


def get_user_chat_messages(
    user_id: int, chat_id: int
) -> tuple[dict[str, Any], list[dict[str, Any]], Optional[dict[str, Any]]]:
    ensure_application_tables()
    conn = get_connection()
    if not conn:
        raise RuntimeError("No se pudo conectar a la base de datos.")
    snapshot_row = None
    try:
        with conn:
            row = _ensure_user_chat(user_id, chat_id, conn)
            if not row:
                raise ValueError("Chat no encontrado.")
            chat_payload = {
                "id": row[0],
                "title": row[1],
                "created_at": row[2].isoformat() if row[2] else None,
                "updated_at": row[3].isoformat() if row[3] else None,
            }
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT id, sender, message, created_at
                    FROM user_chat_messages
                    WHERE chat_id = %s
                    ORDER BY created_at ASC, id ASC
                    """,
                    (chat_id,),
                )
                rows = cur.fetchall()
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT route, places, intent, updated_at FROM user_chat_snapshots WHERE chat_id = %s",
                    (chat_id,),
                )
                snapshot_row = cur.fetchone()
    finally:
        try:
            conn.close()
        except Exception:
            pass
    messages = []
    for msg in rows or []:
        messages.append(
            {
                "id": msg[0],
                "sender": msg[1],
                "text": msg[2],
                "created_at": msg[3].isoformat() if msg[3] else None,
            }
        )
    snapshot_payload = None
    if snapshot_row:
        snapshot_payload = {
            "route": snapshot_row[0],
            "places": snapshot_row[1] if snapshot_row[1] is not None else [],
            "intent": snapshot_row[2],
            "updated_at": snapshot_row[3].isoformat() if snapshot_row[3] else None,
        }
    return chat_payload, messages, snapshot_payload


def store_user_chat_exchange(
    user_id: int, chat_id: int, user_message: str, bot_message: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    ensure_application_tables()
    conn = get_connection()
    if not conn:
        raise RuntimeError("No se pudo conectar a la base de datos.")
    try:
        with conn:
            row = _ensure_user_chat(user_id, chat_id, conn)
            if not row:
                raise ValueError("Chat no encontrado.")
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO user_chat_messages (chat_id, sender, message)
                    VALUES (%s, %s, %s)
                    RETURNING id, created_at;
                    """,
                    (chat_id, "user", user_message),
                )
                user_row = cur.fetchone()
                cur.execute(
                    """
                    INSERT INTO user_chat_messages (chat_id, sender, message)
                    VALUES (%s, %s, %s)
                    RETURNING id, created_at;
                    """,
                    (chat_id, "bot", bot_message),
                )
                bot_row = cur.fetchone()
                cur.execute(
                    "UPDATE user_chats SET updated_at = NOW() WHERE id = %s",
                    (chat_id,),
                )
    finally:
        try:
            conn.close()
        except Exception:
            pass
    user_payload = {
        "id": user_row[0] if user_row else None,
        "sender": "user",
        "text": user_message,
        "created_at": user_row[1].isoformat() if user_row and user_row[1] else None,
    }
    bot_payload = {
        "id": bot_row[0] if bot_row else None,
        "sender": "bot",
        "text": bot_message,
        "created_at": bot_row[1].isoformat() if bot_row and bot_row[1] else None,
    }
    return user_payload, bot_payload


def delete_user_chat(user_id: int, chat_id: int) -> bool:
    ensure_application_tables()
    conn = get_connection()
    if not conn:
        raise RuntimeError("No se pudo conectar a la base de datos.")
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM user_chats WHERE id = %s AND user_id = %s",
                    (chat_id, user_id),
                )
                if cur.rowcount == 0:
                    raise ValueError("Chat no encontrado.")
    finally:
        try:
            conn.close()
        except Exception:
            pass
    return True


def delete_all_user_chats(user_id: int) -> list[int]:
    ensure_application_tables()
    conn = get_connection()
    if not conn:
        raise RuntimeError("No se pudo conectar a la base de datos.")

    deleted_ids: list[int] = []
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM user_chats WHERE user_id = %s RETURNING id",
                    (user_id,),
                )
                rows = cur.fetchall()
                if rows:
                    for row in rows:
                        if row and row[0] is not None:
                            try:
                                deleted_ids.append(int(row[0]))
                            except (TypeError, ValueError):
                                continue
    finally:
        try:
            conn.close()
        except Exception:
            pass
    return deleted_ids


def upsert_user_chat_snapshot(
    user_id: int,
    chat_id: int,
    snapshot: dict[str, Any],
) -> dict[str, Any]:
    ensure_application_tables()
    conn = get_connection()
    if not conn:
        raise RuntimeError("No se pudo conectar a la base de datos.")
    try:
        with conn:
            row = _ensure_user_chat(user_id, chat_id, conn)
            if not row:
                raise ValueError("Chat no encontrado.")
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT route, places, intent FROM user_chat_snapshots WHERE chat_id = %s",
                    (chat_id,),
                )
                existing = cur.fetchone()
            existing_route = existing[0] if existing else None
            existing_places = existing[1] if existing else None
            existing_intent = existing[2] if existing else None

            merged_route = existing_route
            if "route" in snapshot:
                merged_route = normalize_route_payload(snapshot.get("route"), include_raw=True)

            merged_places = existing_places
            if "places" in snapshot:
                merged_places = normalize_places_payload(snapshot.get("places"))

            merged_intent = existing_intent
            if "intent" in snapshot:
                intent_value = snapshot.get("intent")
                if isinstance(intent_value, str):
                    intent_value = intent_value.strip() or None
                else:
                    intent_value = None if intent_value is None else str(intent_value)
                merged_intent = intent_value

            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO user_chat_snapshots (chat_id, route, places, intent)
                    VALUES (%s, %s, %s, %s)
                    ON CONFLICT (chat_id)
                    DO UPDATE SET
                        route = EXCLUDED.route,
                        places = EXCLUDED.places,
                        intent = EXCLUDED.intent,
                        updated_at = NOW()
                    RETURNING route, places, intent, updated_at;
                    """,
                    (
                        chat_id,
                        Json(merged_route) if merged_route is not None else None,
                        Json(merged_places) if merged_places is not None else None,
                        merged_intent,
                    ),
                )
                row = cur.fetchone()
    finally:
        try:
            conn.close()
        except Exception:
            pass
    return {
        "route": row[0] if row else None,
        "places": row[1] if row and row[1] is not None else [],
        "intent": row[2] if row else None,
        "updated_at": row[3].isoformat() if row and row[3] else None,
    }


def get_user_chat_snapshot(user_id: int, chat_id: int) -> Optional[dict[str, Any]]:
    ensure_application_tables()
    conn = get_connection()
    if not conn:
        raise RuntimeError("No se pudo conectar a la base de datos.")
    try:
        with conn:
            row = _ensure_user_chat(user_id, chat_id, conn)
            if not row:
                raise ValueError("Chat no encontrado.")
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT route, places, intent, updated_at FROM user_chat_snapshots WHERE chat_id = %s",
                    (chat_id,),
                )
                snapshot = cur.fetchone()
    finally:
        try:
            conn.close()
        except Exception:
            pass
    if not snapshot:
        return None
    return {
        "route": snapshot[0],
        "places": snapshot[1] if snapshot[1] is not None else [],
        "intent": snapshot[2],
        "updated_at": snapshot[3].isoformat() if snapshot[3] else None,
    }


def list_share_chats(user_id: int) -> list[dict[str, Any]]:
    ensure_application_tables()
    conn = get_connection()
    if not conn:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, route_name, contact_name, active, created_at, updated_at, ended_at, token,
                       route_snapshot, last_location, last_location_at
                FROM share_chat_sessions
                WHERE user_id = %s
                  AND (
                    active = TRUE
                    OR EXISTS (
                        SELECT 1 FROM share_chat_messages m
                        WHERE m.session_id = share_chat_sessions.id
                    )
                  )
                ORDER BY updated_at DESC
                """,
                (user_id,),
            )
            rows = cur.fetchall()
    finally:
        try:
            conn.close()
        except Exception:
            pass
    items: list[dict[str, Any]] = []
    for row in rows or []:
        items.append(
            {
                "id": row[0],
                "route_name": row[1],
                "contact_name": row[2],
                "active": bool(row[3]),
                "created_at": row[4].isoformat() if row[4] else None,
                "updated_at": row[5].isoformat() if row[5] else None,
                "ended_at": row[6].isoformat() if row[6] else None,
                "token": row[7],
                "route_snapshot": row[8],
                "last_location": row[9],
                "last_location_at": row[10].isoformat() if row[10] else None,
            }
        )
    return items


def get_share_chat_messages(
    user_id: int, session_id: int
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    ensure_application_tables()
    conn = get_connection()
    if not conn:
        raise RuntimeError("No se pudo conectar a la base de datos.")
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT id, route_name, contact_name, contact_phone, contact_email, active,
                           created_at, updated_at, ended_at, token, route_snapshot, last_location, last_location_at
                    FROM share_chat_sessions
                    WHERE id = %s AND user_id = %s
                    """,
                    (session_id, user_id),
                )
                row = cur.fetchone()
            if not row:
                raise ValueError("Chat compartido no encontrado.")
            chat_payload = {
                "id": row[0],
                "route_name": row[1],
                "contact_name": row[2],
                "contact_phone": row[3],
                "contact_email": row[4],
                "active": bool(row[5]),
                "created_at": row[6].isoformat() if row[6] else None,
                "updated_at": row[7].isoformat() if row[7] else None,
                "ended_at": row[8].isoformat() if row[8] else None,
                "token": row[9],
                "route_snapshot": row[10],
                "last_location": row[11],
                "last_location_at": row[12].isoformat() if row[12] else None,
            }
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT id, sender, display_name, message, emergency, created_at
                    FROM share_chat_messages
                    WHERE session_id = %s
                    ORDER BY created_at ASC, id ASC
                    """,
                    (session_id,),
                )
                rows = cur.fetchall()
    finally:
        try:
            conn.close()
        except Exception:
            pass
    messages = []
    for msg in rows or []:
        messages.append(
            {
                "id": msg[0],
                "sender": msg[1],
                "display_name": msg[2],
                "text": msg[3],
                "emergency": bool(msg[4]),
                "created_at": msg[5].isoformat() if msg[5] else None,
            }
        )
    return chat_payload, messages


def create_share_chat_session(
    user_id: int,
    token: str,
    route_name: str,
    contact_name: str | None,
    contact_phone: str | None,
    contact_email: str | None,
    route_snapshot: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    ensure_application_tables()
    conn = get_connection()
    if not conn:
        raise RuntimeError("No se pudo conectar a la base de datos.")
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO share_chat_sessions (
                        user_id, token, route_name, contact_name, contact_phone, contact_email, route_snapshot
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    RETURNING id, created_at, updated_at;
                    """,
                    (
                        user_id,
                        token,
                        route_name,
                        contact_name,
                        contact_phone,
                        contact_email,
                        Json(route_snapshot) if route_snapshot is not None else None,
                    ),
                )
                row = cur.fetchone()
    finally:
        try:
            conn.close()
        except Exception:
            pass
    if not row:
        raise RuntimeError("No se pudo registrar la sesión compartida.")
    return {
        "id": row[0],
        "created_at": row[1].isoformat() if row[1] else None,
        "updated_at": row[2].isoformat() if row[2] else None,
    }


def record_share_chat_message(
    session_id: int,
    sender: str,
    display_name: str | None,
    text: str,
    emergency: bool,
):
    ensure_application_tables()
    conn = get_connection()
    if not conn:
        raise RuntimeError("No se pudo conectar a la base de datos.")
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO share_chat_messages (session_id, sender, display_name, message, emergency)
                    VALUES (%s, %s, %s, %s, %s)
                    RETURNING id, created_at;
                    """,
                    (session_id, sender, display_name, text, emergency),
                )
                cur.fetchone()
                cur.execute(
                    "UPDATE share_chat_sessions SET updated_at = NOW() WHERE id = %s",
                    (session_id,),
                )
    finally:
        try:
            conn.close()
        except Exception:
            pass


def update_share_chat_route_snapshot(session_id: int, route: Optional[dict[str, Any]]):
    ensure_application_tables()
    conn = get_connection()
    if not conn:
        raise RuntimeError("No se pudo conectar a la base de datos.")
    normalized_route = normalize_route_payload(route, include_raw=False)
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE share_chat_sessions
                    SET route_snapshot = %s, updated_at = NOW()
                    WHERE id = %s
                    """,
                    (
                        Json(normalized_route) if normalized_route is not None else None,
                        session_id,
                    ),
                )
    finally:
        try:
            conn.close()
        except Exception:
            pass


def update_share_chat_last_location(
    session_id: int,
    location: Optional[dict[str, Any]],
    last_update_ts: Optional[int] = None,
):
    normalized_location = normalize_location_payload(location)
    if normalized_location is None:
        return False

    ensure_application_tables()
    conn = get_connection()
    if not conn:
        raise RuntimeError("No se pudo conectar a la base de datos.")

    ts_value = None
    if last_update_ts is not None:
        try:
            ts_value = datetime.fromtimestamp(int(last_update_ts), tz=timezone.utc)
        except (TypeError, ValueError, OSError, OverflowError):
            ts_value = datetime.now(timezone.utc)
    else:
        ts_value = datetime.now(timezone.utc)

    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE share_chat_sessions
                    SET last_location = %s,
                        last_location_at = %s,
                        updated_at = NOW()
                    WHERE id = %s
                    """,
                    (
                        Json(normalized_location),
                        ts_value,
                        session_id,
                    ),
                )
    finally:
        try:
            conn.close()
        except Exception:
            pass

    return True


def close_share_chat_session(session_id: int, has_messages: Optional[bool] = None) -> bool:
    """Finaliza la sesión y la elimina si nunca se enviaron mensajes.

    Devuelve ``True`` si la sesión fue eliminada (sin mensajes), ``False`` si sólo se
    marcó como finalizada. Si ``has_messages`` es ``None`` se consulta la base de datos.
    """

    ensure_application_tables()
    conn = get_connection()
    if not conn:
        raise RuntimeError("No se pudo conectar a la base de datos.")

    deleted = False
    try:
        with conn:
            with conn.cursor() as cur:
                if has_messages is None or not has_messages:
                    cur.execute(
                        "SELECT EXISTS (SELECT 1 FROM share_chat_messages WHERE session_id = %s)",
                        (session_id,),
                    )
                    exists_row = cur.fetchone()
                    has_messages_db = bool(exists_row[0]) if exists_row else False
                    if has_messages is None:
                        has_messages = has_messages_db
                    elif not has_messages and has_messages_db:
                        has_messages = True

                if has_messages:
                    cur.execute(
                        """
                        UPDATE share_chat_sessions
                        SET active = FALSE, ended_at = NOW(), updated_at = NOW()
                        WHERE id = %s
                        """,
                        (session_id,),
                    )
                else:
                    cur.execute(
                        "DELETE FROM share_chat_sessions WHERE id = %s",
                        (session_id,),
                    )
                    deleted = cur.rowcount > 0
    finally:
        try:
            conn.close()
        except Exception:
            pass

    return deleted


def delete_share_chat_session(session_id: int):
    ensure_application_tables()
    conn = get_connection()
    if not conn:
        return
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM share_chat_sessions WHERE id = %s",
                    (session_id,),
                )
    finally:
        try:
            conn.close()
        except Exception:
            pass


def delete_share_chat_for_user(user_id: int, session_id: int) -> bool:
    ensure_application_tables()
    conn = get_connection()
    if not conn:
        raise RuntimeError("No se pudo conectar a la base de datos.")
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM share_chat_sessions WHERE id = %s AND user_id = %s",
                    (session_id, user_id),
                )
                if cur.rowcount == 0:
                    raise ValueError("Chat compartido no encontrado.")
    finally:
        try:
            conn.close()
        except Exception:
            pass
    return True


def delete_all_share_chats(user_id: int) -> dict[str, list]:
    ensure_application_tables()
    stop_share_sessions_for_user(user_id)
    conn = get_connection()
    if not conn:
        raise RuntimeError("No se pudo conectar a la base de datos.")

    deleted_ids: list[int] = []
    deleted_tokens: list[str] = []
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id, token FROM share_chat_sessions WHERE user_id = %s",
                    (user_id,),
                )
                rows = cur.fetchall()
                if rows:
                    for row in rows:
                        if not row:
                            continue
                        session_id = row[0]
                        token = row[1]
                        try:
                            deleted_ids.append(int(session_id))
                        except (TypeError, ValueError):
                            pass
                        if isinstance(token, str) and token:
                            deleted_tokens.append(token)
                    cur.execute(
                        "DELETE FROM share_chat_sessions WHERE user_id = %s",
                        (user_id,),
                    )
    finally:
        try:
            conn.close()
        except Exception:
            pass

    for token in deleted_tokens:
        share_sessions.pop(token, None)

    return {"session_ids": deleted_ids, "tokens": deleted_tokens}


def delete_user_account(user_id: int) -> None:
    ensure_application_tables()
    conn = get_connection()
    if not conn:
        raise RuntimeError("No se pudo conectar a la base de datos.")
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM users WHERE id = %s", (user_id,))
                if cur.rowcount == 0:
                    raise ValueError("Usuario no encontrado.")
    finally:
        try:
            conn.close()
        except Exception:
            pass


# Asegurar que las tablas necesarias existan al importar la app
ensure_application_tables()

# -------------------------- Configuración de IA y geocodificación --------------------------
CATEGORIES = ["museos", "parques", "gastronomía", "vida nocturna", "barrios", "miradores", "playa"]

PHONE_COUNTRY_CODES = [
    {"abbr": "COL", "name": "Colombia", "code": "+57"},
    {"abbr": "USA", "name": "Estados Unidos", "code": "+1"},
    {"abbr": "MEX", "name": "México", "code": "+52"},
    {"abbr": "CAN", "name": "Canadá", "code": "+1"},
    {"abbr": "ESP", "name": "España", "code": "+34"},
    {"abbr": "ARG", "name": "Argentina", "code": "+54"},
    {"abbr": "CHL", "name": "Chile", "code": "+56"},
    {"abbr": "BRA", "name": "Brasil", "code": "+55"},
    {"abbr": "PER", "name": "Perú", "code": "+51"},
    {"abbr": "ECU", "name": "Ecuador", "code": "+593"},
    {"abbr": "PAN", "name": "Panamá", "code": "+507"},
    {"abbr": "VEN", "name": "Venezuela", "code": "+58"},
    {"abbr": "GBR", "name": "Reino Unido", "code": "+44"},
    {"abbr": "FRA", "name": "Francia", "code": "+33"},
    {"abbr": "DEU", "name": "Alemania", "code": "+49"},
    {"abbr": "ITA", "name": "Italia", "code": "+39"},
]

PHONE_CODE_DEFAULT = "+57"

CARTAGENA_BOUNDS = {
    "min_lat": 10.307,
    "max_lat": 10.525,
    "min_lng": -75.622,
    "max_lng": -75.455,
}

DISALLOWED_CITY_KEYWORDS = {
    "bogota",
    "bogotá",
    "medellin",
    "medellín",
    "barranquilla",
    "cali",
    "santa marta",
    "santamarta",
    "pereira",
    "bucaramanga",
    "manizales",
    "armenia",
    "cartago",
    "cucuta",
    "cúcuta",
    "villavicencio",
    "ibague",
    "ibagué",
    "soledad",
    "neiva",
}

CARTAGENA_ONLY_MESSAGE = (
    "Por ahora solo puedo sugerir lugares y rutas dentro de Cartagena de Indias, Colombia."
)

def _is_within_cartagena(lat: float, lng: float) -> bool:
    return (
        CARTAGENA_BOUNDS["min_lat"] <= lat <= CARTAGENA_BOUNDS["max_lat"]
        and CARTAGENA_BOUNDS["min_lng"] <= lng <= CARTAGENA_BOUNDS["max_lng"]
    )

def _mentions_outside_cartagena(message: str) -> bool:
    if not message:
        return False
    text = message.lower()
    return any(keyword in text for keyword in DISALLOWED_CITY_KEYWORDS)

OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
OPENAI_ENDPOINT = os.getenv("OPENAI_ENDPOINT", "https://api.openai.com/v1/chat/completions")
OPENAI_TIMEOUT = float(os.getenv("OPENAI_TIMEOUT", "45"))

NOMINATIM_ENDPOINT = os.getenv(
    "NOMINATIM_ENDPOINT",
    "https://nominatim.openstreetmap.org/search",
)
NOMINATIM_TIMEOUT = float(os.getenv("NOMINATIM_TIMEOUT", "25"))


def call_openai_for_places(message: str, category: str | None) -> dict[str, Any]:
    api_key = os.getenv("OPENAI_API_KEY")
    if not api_key:
        raise RuntimeError("OPENAI_API_KEY no está configurada en el entorno.")

    system_prompt = (
        "Eres un asistente turístico experto en Cartagena, Colombia. "
        "Analiza la solicitud del viajero y devuelve únicamente JSON con esta forma: "
        "{\n"
        "  \"intent\": \"single_place\" | \"multi_recommendations\",\n"
        "  \"assistant_message\": \"frase para el chat en español\",\n"
        "  \"places\": [\n"
        "    {\n"
        "      \"name\": \"nombre del lugar\",\n"
        "      \"description\": \"resumen cálido del lugar\",\n"
        "      \"category\": \"tipo o temática\",\n"
        "      \"neighborhood\": \"barrio o zona\",\n"
        "      \"best_time\": \"momento recomendado para ir\",\n"
        "      \"highlights\": [\"lista de tres atractivos clave\"],\n"
        "      \"tips\": \"consejo práctico\",\n"
        "      \"keywords\": [\"palabras clave para ubicarlo\"],\n"
        "      \"why\": \"breve justificación de la recomendación\"\n"
        "    }\n"
        "  ]\n"
        "}.\n"
        "Devuelve exactamente un lugar si el viajero pide un sitio concreto. "
        "Devuelve exactamente tres lugares variados cuando pida sugerencias generales. "
        "Si la solicitud menciona otra ciudad distinta a Cartagena de Indias, responde que solo puedes ayudar allí. "
        "Si preferred_category indica una temática concreta distinta de 'sin preferencia', todas las recomendaciones "
        "deben pertenecer a esa temática (usa sinónimos cercanos si ayuda). "
        "Nunca incluyas comentarios fuera del JSON."
    )

    user_prompt = {
        "message": message,
        "preferred_category": category or "sin preferencia",
        "city": "Cartagena, Colombia",
    }

    payload: dict[str, Any] = {
        "model": OPENAI_MODEL,
        "messages": [
            {"role": "system", "content": system_prompt},
            {
                "role": "user",
                "content": (
                    "Analiza esta petición y responde con JSON válido. "
                    "Datos de la consulta: " + json.dumps(user_prompt, ensure_ascii=False)
                ),
            },
        ],
        "temperature": 0.6,
        "max_tokens": 800,
        "response_format": {"type": "json_object"},
    }

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    resp = requests.post(
        OPENAI_ENDPOINT,
        headers=headers,
        json=payload,
        timeout=OPENAI_TIMEOUT,
    )
    if resp.status_code >= 400:
        raise RuntimeError(
            f"Error al llamar a OpenAI ({resp.status_code}): {resp.text.strip()[:400]}"
        )

    data = resp.json()
    try:
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        raise RuntimeError("Respuesta inesperada del modelo de OpenAI")

    try:
        parsed = json.loads(content)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"El modelo devolvió un JSON inválido: {exc}")

    return parsed


def geocode_place(name: str, keywords: Optional[list[str]] = None) -> Optional[dict[str, Any]]:
    if not name:
        return None

    name_lower = name.lower()
    normalized_keywords = []
    if keywords:
        for kw in keywords:
            if kw and isinstance(kw, str):
                stripped = kw.strip()
                if stripped and stripped.lower() not in {name_lower}:
                    normalized_keywords.append(stripped)

    headers = {"User-Agent": "IATC-TourGuide/1.0"}

    def nominatim_request(query: str, bounded: bool = True) -> list[dict[str, Any]]:
        params = {
            "q": query,
            "format": "jsonv2",
            "addressdetails": 1,
            "limit": 5,
            "accept-language": "es",
            "countrycodes": "co",
        }
        if bounded:
            params["viewbox"] = "-75.622,10.525,-75.455,10.307"
            params["bounded"] = 1
        try:
            resp = requests.get(
                NOMINATIM_ENDPOINT,
                params=params,
                headers=headers,
                timeout=NOMINATIM_TIMEOUT,
            )
        except requests.RequestException:
            return []

        if resp.status_code != 200:
            return []

        try:
            data = resp.json()
        except json.JSONDecodeError:
            return []

        if isinstance(data, dict):
            return []
        return data

    attempts: list[str] = []
    base = [name]
    extended = [name, *normalized_keywords]

    def append_attempt(parts: list[str]):
        attempt = ", ".join([p for p in parts if p])
        if attempt and attempt not in attempts:
            attempts.append(attempt)

    if normalized_keywords:
        append_attempt([*extended, "Cartagena", "Bolívar", "Colombia"])
    append_attempt([*base, "Cartagena", "Bolívar", "Colombia"])
    for kw in normalized_keywords:
        append_attempt([name, kw, "Cartagena", "Colombia"])
    if normalized_keywords:
        append_attempt([*extended])
    append_attempt(base)

    def score_result(result: dict[str, Any]) -> float:
        score = 0.0
        address = result.get("address") or {}
        if isinstance(address, dict):
            city_fields = ("city", "town", "village", "municipality", "county")
            if any(
                isinstance(address.get(field), str)
                and address[field].lower().startswith("cartagena")
                for field in city_fields
            ):
                score += 6.0
            state = address.get("state")
            if isinstance(state, str) and "bolívar" in state.lower():
                score += 2.5
            if address.get("country_code") == "co":
                score += 1.5
        try:
            score += float(result.get("importance") or 0)
        except (TypeError, ValueError):
            pass
        return score

    best_result: Optional[dict[str, Any]] = None
    best_score = float("-inf")

    for query in attempts:
        results = nominatim_request(query, bounded=True)
        if not results:
            continue
        for res in results:
            if not isinstance(res, dict):
                continue
            try:
                lat = float(res.get("lat"))
                lon = float(res.get("lon"))
            except (TypeError, ValueError):
                continue
            if not _is_within_cartagena(lat, lon):
                continue
            address_line = _format_address_line(res.get("address"))
            current_score = score_result(res)
            if best_result is None or current_score > best_score:
                best_result = {
                    "lat": lat,
                    "lng": lon,
                    "display_name": res.get("display_name"),
                    "importance": res.get("importance"),
                    "approximate": False,
                    "address_line": address_line,
                }
                best_score = current_score
        if best_result is not None:
            break

    if best_result is None:
        fallback_queries = [name]
        if normalized_keywords:
            fallback_queries.append(", ".join([name, normalized_keywords[0], "Cartagena"]))
        for fallback_query in fallback_queries:
            fallback_results = nominatim_request(fallback_query, bounded=False)
            if not fallback_results:
                continue
            for res in fallback_results:
                if not isinstance(res, dict):
                    continue
                try:
                    lat = float(res.get("lat"))
                    lon = float(res.get("lon"))
                except (TypeError, ValueError):
                    continue
                if not _is_within_cartagena(lat, lon):
                    continue
                address_line = _format_address_line(res.get("address"))
                best_result = {
                    "lat": lat,
                    "lng": lon,
                    "display_name": res.get("display_name"),
                    "importance": res.get("importance"),
                    "approximate": True,
                    "address_line": address_line,
                }
                break
            if best_result is not None:
                break

    return best_result


def build_place_payload(raw: dict[str, Any]) -> Optional[dict[str, Any]]:
    if not raw:
        return None

    name = (raw.get("name") or "").strip()
    if not name:
        return None

    keywords = raw.get("keywords")
    if isinstance(keywords, list):
        keywords_list = [kw for kw in keywords if isinstance(kw, str)]
    else:
        keywords_list = []

    geo = geocode_place(name, keywords_list)

    payload: dict[str, Any] = {
        "name": name,
        "description": raw.get("description") or "",
        "category": raw.get("category") or None,
        "neighborhood": raw.get("neighborhood") or None,
        "best_time": raw.get("best_time") or None,
        "highlights": [
            h for h in (raw.get("highlights") or []) if isinstance(h, str) and h.strip()
        ],
        "tips": raw.get("tips") or None,
        "why": raw.get("why") or None,
        "lat": None,
        "lng": None,
        "address": None,
        "approximate": True,
    }

    if geo:
        address_value = geo.get("address_line") or geo.get("display_name")
        payload.update(
            {
                "lat": geo["lat"],
                "lng": geo["lng"],
                "address": address_value,
                "approximate": bool(geo.get("approximate")),
            }
        )

    return payload


def normalize_places_payload(raw_places: Any) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    if not raw_places:
        return normalized
    if not isinstance(raw_places, list):
        return normalized
    for item in raw_places:
        if not isinstance(item, dict):
            continue
        name = (item.get("name") or "").strip()
        if not name:
            continue
        place: dict[str, Any] = {"name": name}
        description = item.get("description")
        if isinstance(description, str) and description.strip():
            place["description"] = description.strip()
        for key in ("category", "neighborhood", "best_time", "tips", "why"):
            value = item.get(key)
            if isinstance(value, str):
                value = value.strip()
            place[key] = value or None
        highlights = item.get("highlights")
        if isinstance(highlights, list):
            filtered = []
            for h in highlights:
                if isinstance(h, str) and h.strip():
                    filtered.append(h.strip())
            if filtered:
                place["highlights"] = filtered
        lat = item.get("lat")
        lng = item.get("lng")
        try:
            place_lat = float(lat) if lat is not None else None
        except (TypeError, ValueError):
            place_lat = None
        try:
            place_lng = float(lng) if lng is not None else None
        except (TypeError, ValueError):
            place_lng = None
        place["lat"] = place_lat
        place["lng"] = place_lng
        address = item.get("address")
        if isinstance(address, str) and address.strip():
            place["address"] = address.strip()
        place["approximate"] = bool(item.get("approximate")) if place_lat is not None and place_lng is not None else True
        normalized.append(place)
    return normalized


def normalize_route_payload(route: Any, include_raw: bool = True) -> Optional[dict[str, Any]]:
    if not route or not isinstance(route, dict):
        return None

    normalized: dict[str, Any] = {}

    name = route.get("name")
    if isinstance(name, str) and name.strip():
        normalized["name"] = name.strip()

    profile = route.get("profile")
    if isinstance(profile, str) and profile.strip():
        normalized["profile"] = profile.strip()

    profile_label = route.get("profile_label") or route.get("profileLabel")
    if isinstance(profile_label, str) and profile_label.strip():
        normalized["profile_label"] = profile_label.strip()

    category_value = route.get("category")
    if isinstance(category_value, str) and category_value.strip():
        normalized["category"] = category_value.strip()

    address = route.get("address")
    if isinstance(address, str) and address.strip():
        normalized["address"] = address.strip()

    distance_value = route.get("distance_km")
    if distance_value is None:
        distance_value = route.get("distKm")
    if distance_value is not None:
        try:
            normalized["distance_km"] = float(distance_value)
        except (TypeError, ValueError):
            pass

    duration_value = route.get("duration_min")
    if duration_value is None:
        duration_value = route.get("durMin")
    if duration_value is not None:
        try:
            normalized["duration_min"] = float(duration_value)
        except (TypeError, ValueError):
            pass

    approximate_value = route.get("approximate")
    if isinstance(approximate_value, bool):
        normalized["approximate"] = approximate_value
    elif isinstance(approximate_value, str):
        normalized["approximate"] = approximate_value.strip().lower() in {
            "1",
            "true",
            "t",
            "yes",
            "y",
            "si",
            "sí",
        }
    elif approximate_value is not None:
        normalized["approximate"] = bool(approximate_value)

    mode_durations = route.get("mode_durations") or route.get("modeDurations")
    if isinstance(mode_durations, dict):
        normalized["mode_durations"] = mode_durations

    def _normalize_point(point: Any) -> Optional[dict[str, Any]]:
        if not isinstance(point, dict):
            return None
        lat = point.get("lat")
        lng = point.get("lng")
        try:
            lat_val = float(lat)
            lng_val = float(lng)
        except (TypeError, ValueError):
            return None
        payload: dict[str, Any] = {"lat": lat_val, "lng": lng_val}
        name_val = point.get("name")
        if isinstance(name_val, str) and name_val.strip():
            payload["name"] = name_val.strip()
        address_val = point.get("address")
        if isinstance(address_val, str) and address_val.strip():
            payload["address"] = address_val.strip()
        return payload

    origin = _normalize_point(route.get("from"))
    if origin:
        normalized["from"] = origin

    destination = _normalize_point(route.get("to"))
    if destination:
        normalized["to"] = destination

    coords_list: list[dict[str, float]] = []
    coords_source = route.get("coords")
    if isinstance(coords_source, list):
        for entry in coords_source:
            lat: Optional[float]
            lng: Optional[float]
            if isinstance(entry, dict):
                lat = entry.get("lat")
                lng = entry.get("lng")
            elif isinstance(entry, (list, tuple)) and len(entry) >= 2:
                lat, lng = entry[0], entry[1]
            else:
                continue
            try:
                lat_val = float(lat)
                lng_val = float(lng)
            except (TypeError, ValueError):
                continue
            coords_list.append({"lat": lat_val, "lng": lng_val})
    if coords_list:
        normalized["coords"] = coords_list

    if include_raw:
        raw = route.get("raw")
        if isinstance(raw, dict):
            normalized["raw"] = raw

    if not normalized:
        return None

    return normalized


def normalize_location_payload(location: Any) -> Optional[dict[str, float]]:
    if not isinstance(location, dict):
        return None

    lat = location.get("lat")
    lng = location.get("lng")
    try:
        lat_val = float(lat)
        lng_val = float(lng)
    except (TypeError, ValueError):
        return None

    payload: dict[str, float] = {"lat": lat_val, "lng": lng_val}

    accuracy = location.get("accuracy")
    try:
        if accuracy is not None:
            acc_val = float(accuracy)
            if acc_val >= 0:
                payload["accuracy"] = acc_val
    except (TypeError, ValueError):
        pass

    return payload


def _sanitize_single_place(place: Any) -> Optional[dict[str, Any]]:
    normalized_list = normalize_places_payload([place]) if place else []
    if normalized_list:
        return normalized_list[0]
    return None


def generate_route_fingerprint(route: dict[str, Any]) -> Optional[str]:
    if not route or not isinstance(route, dict):
        return None

    destination = route.get("to") or {}
    lat = destination.get("lat")
    lng = destination.get("lng")
    lat_val = None
    lng_val = None
    try:
        if lat is not None:
            lat_val = float(lat)
        if lng is not None:
            lng_val = float(lng)
    except (TypeError, ValueError):
        lat_val = None
        lng_val = None

    name = (route.get("name") or destination.get("name") or "").strip().lower()
    address = (route.get("address") or destination.get("address") or "").strip().lower()

    key_parts: list[str] = []
    if lat_val is not None and lng_val is not None:
        key_parts.append(f"{lat_val:.6f}")
        key_parts.append(f"{lng_val:.6f}")
    if name:
        key_parts.append(name)
    if not key_parts and address:
        key_parts.append(address)
    if not key_parts:
        return None

    raw_key = "|".join(key_parts)
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def list_user_favorite_routes(user_id: int) -> list[dict[str, Any]]:
    ensure_application_tables()
    conn = get_connection()
    if not conn:
        return []

    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, fingerprint, route_name, category, route_data, place_data, created_at, updated_at
                FROM user_favorite_routes
                WHERE user_id = %s
                ORDER BY updated_at DESC
                """,
                (user_id,),
            )
            rows = cur.fetchall() or []
    finally:
        try:
            conn.close()
        except Exception:
            pass

    favorites: list[dict[str, Any]] = []
    for row in rows:
        created_at = row[6]
        updated_at = row[7]
        raw_route = row[4] or {}
        route_payload = raw_route.copy() if isinstance(raw_route, dict) else {}
        raw_place = row[5] or None
        place_payload = raw_place.copy() if isinstance(raw_place, dict) else None
        category_value = normalize_favorite_category(
            row[3] or None,
            route_payload.get("category") if isinstance(route_payload, dict) else None,
            place_payload.get("category") if isinstance(place_payload, dict) else None,
        )
        if isinstance(route_payload, dict):
            route_payload.setdefault("category", category_value)
        if isinstance(place_payload, dict):
            place_payload.setdefault("category", category_value)
        favorites.append(
            {
                "id": row[0],
                "fingerprint": row[1],
                "name": row[2],
                "category": category_value,
                "route": route_payload,
                "place": place_payload,
                "created_at": created_at.isoformat() if created_at else None,
                "updated_at": updated_at.isoformat() if updated_at else None,
            }
        )
    return favorites


def toggle_user_favorite_route(
    user_id: int,
    route_payload: dict[str, Any],
    *,
    place_payload: Optional[dict[str, Any]] = None,
    explicit_category: Optional[str] = None,
) -> dict[str, Any]:
    ensure_application_tables()
    normalized_route = normalize_route_payload(route_payload, include_raw=True)
    if not normalized_route:
        raise ValueError("Ruta inválida.")

    normalized_place = _sanitize_single_place(place_payload)

    fingerprint = generate_route_fingerprint(normalized_route)
    if not fingerprint:
        raise ValueError("No se pudo identificar la ruta.")

    route_name = (
        normalized_route.get("name")
        or (normalized_route.get("to") or {}).get("name")
        or "Ruta favorita"
    )

    category_value = normalize_favorite_category(
        explicit_category,
        normalized_route.get("category"),
        normalized_place.get("category") if normalized_place else None,
    )
    normalized_route["category"] = category_value
    if normalized_place is not None:
        normalized_place["category"] = category_value

    conn = get_connection()
    if not conn:
        raise RuntimeError("No se pudo conectar a la base de datos.")

    inserted_row = None
    removed_id = None
    try:
        with conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id FROM user_favorite_routes WHERE user_id = %s AND fingerprint = %s",
                    (user_id, fingerprint),
                )
                existing = cur.fetchone()
                if existing:
                    cur.execute(
                        "DELETE FROM user_favorite_routes WHERE user_id = %s AND fingerprint = %s RETURNING id",
                        (user_id, fingerprint),
                    )
                    deleted = cur.fetchone()
                    removed_id = deleted[0] if deleted else existing[0]
                else:
                    cur.execute(
                        """
                        INSERT INTO user_favorite_routes (user_id, fingerprint, route_name, category, route_data, place_data)
                        VALUES (%s, %s, %s, %s, %s, %s)
                        RETURNING id, created_at, updated_at;
                        """,
                        (
                            user_id,
                            fingerprint,
                            route_name,
                            category_value,
                            Json(normalized_route),
                            Json(normalized_place) if normalized_place is not None else None,
                        ),
                    )
                    inserted_row = cur.fetchone()
    finally:
        try:
            conn.close()
        except Exception:
            pass

    if removed_id is not None:
        return {"favorited": False, "removed_id": removed_id}

    favorite_payload = {
        "id": inserted_row[0] if inserted_row else None,
        "fingerprint": fingerprint,
        "name": route_name,
        "category": category_value,
        "route": normalized_route,
        "place": normalized_place,
        "created_at": inserted_row[1].isoformat() if inserted_row and inserted_row[1] else None,
        "updated_at": inserted_row[2].isoformat() if inserted_row and inserted_row[2] else None,
    }
    return {"favorited": True, "favorite": favorite_payload}


def generate_ai_chat_response(message: str, category: str | None) -> dict[str, Any]:
    if _mentions_outside_cartagena(message):
        return {
            "reply": CARTAGENA_ONLY_MESSAGE,
            "intent": "multi_recommendations",
            "places": [],
            "source": "local",
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

    ai_data = call_openai_for_places(message, category)

    intent = ai_data.get("intent") or "multi_recommendations"
    intent = intent if intent in {"single_place", "multi_recommendations"} else "multi_recommendations"

    places_raw = ai_data.get("places") or []
    if not isinstance(places_raw, list):
        places_raw = []

    if intent == "single_place":
        places_raw = places_raw[:1]
    else:
        places_raw = places_raw[:3]
        if len(places_raw) != 3:
            intent = "single_place" if len(places_raw) <= 1 else intent

    places: list[dict[str, Any]] = []
    for raw in places_raw:
        if isinstance(raw, dict):
            payload = build_place_payload(raw)
            if payload:
                places.append(payload)

    assistant_message = ai_data.get("assistant_message") or (
        "Aquí tienes algunas ideas para explorar Cartagena."
    )

    if intent == "single_place" and not places:
        assistant_message = (
            "No pude ubicar el sitio con precisión, pero aquí tienes algunos datos útiles."
        )

    if category:
        category_norm = category.strip().lower()
        filtered_places = []
        for place in places:
            if not isinstance(place, dict):
                continue
            label = (place.get("category") or "").strip().lower()
            if not label:
                if category_norm in {"otros", "otros."}:
                    filtered_places.append(place)
                continue
            if category_norm in label:
                filtered_places.append(place)
        if filtered_places:
            places = filtered_places

    return {
        "reply": assistant_message,
        "intent": intent,
        "places": places,
        "source": "openai",
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


def get_current_user_info(include_share: bool = False):
    """Obtiene la información básica del usuario autenticado."""
    user_id = session.get("user_id")
    if not user_id:
        return None
    session_token = session.get("session_token")
    if not session_token:
        return None
    ensure_application_tables()
    conn = get_connection()
    if not conn:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT session_token FROM user_sessions WHERE user_id = %s",
                (user_id,),
            )
            row = cur.fetchone()
        if not row or not row[0] or row[0] != session_token:
            try:
                stop_share_sessions_for_user(user_id)
            except Exception:
                pass
            session.clear()
            return None
        with conn.cursor() as cur:
            if include_share:
                cur.execute(
                    "SELECT name, email, share_name, share_email, share_phone FROM users WHERE id = %s",
                    (user_id,),
                )
            else:
                cur.execute(
                    "SELECT name, email FROM users WHERE id = %s",
                    (user_id,),
                )
            row = cur.fetchone()
    finally:
        try:
            conn.close()
        except Exception:
            pass
    if not row:
        return None
    if include_share:
        name, email, share_name_raw, share_email_raw, share_phone_raw = row
        contacts = parse_share_contacts(share_name_raw, share_email_raw, share_phone_raw)
        primary = contacts[0] if contacts else {}
        return {
            "id": user_id,
            "name": name,
            "email": email,
            "share_contacts": contacts,
            "share_name": primary.get("name"),
            "share_email": primary.get("email"),
            "share_phone": primary.get("phone"),
        }
    name, email = row
    return {"id": user_id, "name": name, "email": email}


def normalize_e164_phone_number(raw_number: str) -> str:
    """Convierte un número recibido en formato libre a E.164 (+[pais][numero])."""
    if not raw_number:
        raise ValueError("número vacío")

    cleaned = []
    raw_number = str(raw_number).strip()
    for ch in raw_number:
        if ch.isdigit():
            cleaned.append(ch)
        elif ch == "+" and not cleaned:
            cleaned.append(ch)
        # caracteres como espacios, guiones o paréntesis se ignoran

    if not cleaned:
        raise ValueError("sin dígitos")

    if cleaned[0] != "+":
        digits_only = "".join(cleaned).lstrip("+")
        cleaned = ["+"] + list(digits_only)

    normalized = "".join(cleaned)
    if len(normalized) < 4:  # + y al menos código de país + número
        raise ValueError("formato incompleto")

    return normalized


def send_whatsapp_message(to_number: str, body: str):
    sid = os.getenv("TWILIO_ACCOUNT_SID")
    token = os.getenv("TWILIO_AUTH_TOKEN")
    from_number = os.getenv("TWILIO_WHATSAPP_FROM")
    messaging_service_sid = os.getenv("TWILIO_WHATSAPP_MESSAGING_SERVICE_SID")
    if not (sid and token and (from_number or messaging_service_sid)):
        raise RuntimeError(
            "Credenciales WhatsApp de Twilio no configuradas en variables de entorno."
        )
    if TwilioClient is None:
        raise RuntimeError("twilio package no disponible en el entorno.")
    if not to_number:
        raise RuntimeError("Número destino no proporcionado.")
    to_value = to_number.strip()
    if to_value.startswith("whatsapp:"):
        to_value = to_value.split(":", 1)[1]
    from_value = from_number.strip()
    if from_value.startswith("whatsapp:"):
        from_value = from_value.split(":", 1)[1]

    try:
        to_clean = normalize_e164_phone_number(to_value)
        from_clean = normalize_e164_phone_number(from_value)
    except ValueError as exc:
        raise RuntimeError(f"número inválido: {exc}") from exc

    to_formatted = f"whatsapp:{to_clean}"
    params = {"to": to_formatted}
    if messaging_service_sid:
        params["messaging_service_sid"] = messaging_service_sid.strip()
    else:
        from_formatted = f"whatsapp:{from_clean}"
        params["from_"] = from_formatted
    if body:
        params["body"] = body

    content_sid = os.getenv("TWILIO_WHATSAPP_CONTENT_SID")
    content_vars = os.getenv("TWILIO_WHATSAPP_CONTENT_VARIABLES")
    if content_sid:
        params["content_sid"] = content_sid.strip()
        if content_vars:
            params["content_variables"] = content_vars.strip()

    client = TwilioClient(sid, token)
    try:
        msg = client.messages.create(**params)
    except TwilioRestException as exc:
        raise RuntimeError(f"Error de Twilio: {exc.msg or exc}") from exc
    except Exception as exc:  # pragma: no cover - defensivo
        raise RuntimeError(f"Error de Twilio: {exc}") from exc
    return msg.sid

# -------------------------- Rutas HTTP --------------------------

@app.route("/")
def index():
    # Pasamos la hora actual al template (ISO UTC)
    user_info = get_current_user_info(include_share=True)
    return render_template_string(
        TEMPLATE,
        categories=CATEGORIES,
        now=datetime.now(timezone.utc).isoformat(),
        user_json=json.dumps(user_info, ensure_ascii=False),
        phone_codes=PHONE_COUNTRY_CODES,
        phone_code_default=PHONE_CODE_DEFAULT,
    )


@app.route("/api/chat", methods=["POST"])
def api_chat():
    user = get_current_user_info()

    data = request.get_json() or {}
    message = (data.get("message") or "").strip()
    category = (data.get("category") or "").strip() or None
    chat_id_raw = data.get("chat_id")
    chat_payload = None

    chat_id: Optional[int] = None
    if user:
        if chat_id_raw in (None, "", 0):
            chat_id = None
        else:
            try:
                chat_id = int(chat_id_raw)
            except (TypeError, ValueError):
                return jsonify({"error": "Chat inválido"}), 400
            if chat_id <= 0:
                return jsonify({"error": "Chat inválido"}), 400

    if not message:
        return jsonify({"error": "Mensaje vacío"}), 400

    try:
        payload = generate_ai_chat_response(message, category)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500

    if not user:
        response = dict(payload)
        response["chat_id"] = None
        return jsonify(response)

    if chat_id is None:
        try:
            chat_payload, _ = create_user_chat(user["id"], with_greeting=False)
        except Exception as exc:
            return jsonify({"error": f"No se pudo crear el chat: {exc}"}), 500
        chat_id = chat_payload["id"]
    else:
        chat_payload = None

    try:
        user_msg, bot_msg = store_user_chat_exchange(
            user["id"], chat_id, message, payload["reply"]
        )
    except ValueError:
        return jsonify({"error": "Chat no encontrado."}), 404
    except Exception as exc:
        return jsonify({"error": f"No se pudieron guardar los mensajes: {exc}"}), 500

    try:
        upsert_user_chat_snapshot(
            user["id"],
            chat_id,
            {"places": payload.get("places"), "intent": payload.get("intent")},
        )
    except Exception as exc:
        print("⚠️ No se pudo actualizar el estado del chat en la base de datos:", exc)

    response = dict(payload)
    response["chat_id"] = chat_id
    if chat_payload:
        response["chat"] = chat_payload
    response["user_message"] = user_msg
    response["bot_message"] = bot_msg
    return jsonify(response)


@app.route("/api/chats", methods=["POST"])
def api_create_chat():
    user = get_current_user_info()
    if not user:
        return jsonify({"error": "Debes iniciar sesión."}), 401
    try:
        chat, greeting = create_user_chat(user["id"], with_greeting=False)
    except Exception as exc:
        return jsonify({"error": f"No se pudo crear el chat: {exc}"}), 500
    messages = [greeting] if greeting else []
    return jsonify({"chat": chat, "messages": messages}), 201


@app.route("/api/chats/history", methods=["GET"])
def api_chat_history():
    user = get_current_user_info()
    if not user:
        return jsonify({"error": "Debes iniciar sesión."}), 401
    try:
        assistant = list_user_chats(user["id"])
        share_items = list_share_chats(user["id"])
    except Exception as exc:
        return jsonify({"error": f"No se pudo cargar el historial: {exc}"}), 500
    return jsonify({"assistant_chats": assistant, "share_chats": share_items})


@app.route("/api/chats/<int:chat_id>/messages", methods=["GET"])
def api_chat_messages(chat_id: int):
    user = get_current_user_info()
    if not user:
        return jsonify({"error": "Debes iniciar sesión."}), 401
    try:
        chat, messages, snapshot = get_user_chat_messages(user["id"], chat_id)
    except ValueError:
        return jsonify({"error": "Chat no encontrado."}), 404
    except Exception as exc:
        return jsonify({"error": f"No se pudo cargar el chat: {exc}"}), 500
    payload = {"chat": chat, "messages": messages}
    if snapshot:
        payload["snapshot"] = snapshot
    return jsonify(payload)


@app.route("/api/chats/<int:chat_id>", methods=["DELETE"])
def api_delete_chat(chat_id: int):
    user = get_current_user_info()
    if not user:
        return jsonify({"error": "Debes iniciar sesión."}), 401
    try:
        delete_user_chat(user["id"], chat_id)
    except ValueError:
        return jsonify({"error": "Chat no encontrado."}), 404
    except Exception as exc:
        return jsonify({"error": f"No se pudo eliminar el chat: {exc}"}), 500
    return jsonify({"ok": True, "chat_id": chat_id})


@app.route("/api/chats", methods=["DELETE"])
def api_delete_all_chats():
    user = get_current_user_info()
    if not user:
        return jsonify({"error": "Debes iniciar sesión."}), 401
    try:
        deleted_ids = delete_all_user_chats(user["id"])
    except Exception as exc:
        return jsonify({"error": f"No se pudieron eliminar los chats: {exc}"}), 500
    return jsonify({"ok": True, "deleted": len(deleted_ids), "deleted_ids": deleted_ids})


@app.route("/api/chats/<int:chat_id>/snapshot", methods=["GET", "PUT"])
def api_chat_snapshot(chat_id: int):
    user = get_current_user_info()
    if not user:
        return jsonify({"error": "Debes iniciar sesión."}), 401

    if request.method == "GET":
        try:
            snapshot = get_user_chat_snapshot(user["id"], chat_id)
        except ValueError:
            return jsonify({"error": "Chat no encontrado."}), 404
        except Exception as exc:
            return jsonify({"error": f"No se pudo cargar el estado del chat: {exc}"}), 500
        return jsonify({"snapshot": snapshot})

    data = request.get_json() or {}
    partial: dict[str, Any] = {}
    if "route" in data:
        partial["route"] = data["route"]
    if "places" in data:
        partial["places"] = data["places"]
    if "intent" in data:
        partial["intent"] = data["intent"]
    if not partial:
        return jsonify({"error": "No se proporcionaron cambios."}), 400

    try:
        snapshot = upsert_user_chat_snapshot(user["id"], chat_id, partial)
    except ValueError:
        return jsonify({"error": "Chat no encontrado."}), 404
    except Exception as exc:
        return jsonify({"error": f"No se pudo guardar el estado: {exc}"}), 500

    return jsonify({"snapshot": snapshot})


@app.route("/api/favorites", methods=["GET"])
def api_list_favorites():
    user = get_current_user_info()
    if not user:
        return jsonify({"error": "Debes iniciar sesión."}), 401
    try:
        favorites = list_user_favorite_routes(user["id"])
    except Exception as exc:
        return jsonify({"error": f"No se pudieron cargar las rutas favoritas: {exc}"}), 500
    return jsonify({"favorites": favorites})


@app.route("/api/favorites/toggle", methods=["POST"])
def api_toggle_favorite():
    user = get_current_user_info()
    if not user:
        return jsonify({"error": "Debes iniciar sesión."}), 401

    data = request.get_json() or {}
    route_payload = data.get("route")
    if not isinstance(route_payload, dict):
        return jsonify({"error": "Ruta inválida."}), 400
    place_payload = data.get("place") if isinstance(data.get("place"), dict) else None
    category = (data.get("category") or "").strip() or None

    try:
        result = toggle_user_favorite_route(
            user["id"],
            route_payload,
            place_payload=place_payload,
            explicit_category=category,
        )
        favorites = list_user_favorite_routes(user["id"])
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except Exception as exc:
        return jsonify({"error": f"No se pudo actualizar las rutas favoritas: {exc}"}), 500

    result["favorites"] = favorites
    if not result.get("favorited"):
        result.setdefault("favorite", None)
    return jsonify(result)


@app.route("/api/share/chats/<int:session_id>/messages", methods=["GET"])
def api_share_chat_messages(session_id: int):
    user = get_current_user_info()
    if not user:
        return jsonify({"error": "Debes iniciar sesión."}), 401
    try:
        chat, messages = get_share_chat_messages(user["id"], session_id)
    except ValueError:
        return jsonify({"error": "Chat compartido no encontrado."}), 404
    except Exception as exc:
        return jsonify({"error": f"No se pudo cargar el chat compartido: {exc}"}), 500
    return jsonify({"chat": chat, "messages": messages})


@app.route("/api/share/chats", methods=["DELETE"])
def api_delete_all_share_chats():
    user = get_current_user_info()
    if not user:
        return jsonify({"error": "Debes iniciar sesión."}), 401
    try:
        result = delete_all_share_chats(user["id"])
    except Exception as exc:
        return jsonify({"error": f"No se pudieron eliminar los chats compartidos: {exc}"}), 500
    deleted_ids = result.get("session_ids", []) if isinstance(result, dict) else []
    deleted_tokens = result.get("tokens", []) if isinstance(result, dict) else []
    return jsonify({
        "ok": True,
        "deleted": len(deleted_ids),
        "deleted_ids": deleted_ids,
        "deleted_tokens": deleted_tokens,
    })


@app.route("/api/share/chats/<int:session_id>", methods=["DELETE"])
def api_delete_share_chat(session_id: int):
    user = get_current_user_info()
    if not user:
        return jsonify({"error": "Debes iniciar sesión."}), 401
    try:
        delete_share_chat_for_user(user["id"], session_id)
    except ValueError:
        return jsonify({"error": "Chat compartido no encontrado."}), 404
    except Exception as exc:
        return jsonify({"error": f"No se pudo eliminar el chat compartido: {exc}"}), 500
    return jsonify({"ok": True, "session_id": session_id})


@app.route("/api/share/history", methods=["GET"])
def api_share_history():
    user = get_current_user_info()
    if not user:
        return jsonify({"error": "Debes iniciar sesión."}), 401
    try:
        share_items = list_share_chats(user["id"])
    except Exception as exc:
        return jsonify({"error": f"No se pudo cargar el historial de compartir: {exc}"}), 500
    return jsonify({"share_chats": share_items})


# -------------------------- Auth / Signup con verificación --------------------------

def generate_verification_code() -> str:
    return f"{random.randint(0, 999999):06d}"

def send_sms_via_twilio(to_number: str, body: str):
    sid = os.getenv("TWILIO_ACCOUNT_SID")
    token = os.getenv("TWILIO_AUTH_TOKEN")
    from_number = os.getenv("TWILIO_FROM_NUMBER")
    if not (sid and token and from_number):
        raise RuntimeError("Credenciales Twilio no configuradas en variables de entorno.")
    if TwilioClient is None:
        raise RuntimeError("twilio package no disponible en el entorno.")
    try:
        to_clean = normalize_e164_phone_number(to_number)
        from_clean = normalize_e164_phone_number(from_number)
    except ValueError as exc:
        raise RuntimeError(f"número inválido: {exc}") from exc

    client = TwilioClient(sid, token)
    msg = client.messages.create(from_=from_clean, body=body, to=to_clean)
    return msg.sid

@app.route("/api/send_share_code", methods=["POST"])
def api_send_share_code():
    """
    Endpoint centralizado para crear cuenta o, si se pide compartir, enviar el código
    y guardar temporalmente los datos del signup en session['pending_signup'].
    """
    data = request.get_json() or {}
    name = (data.get("name") or "").strip()
    dob = data.get("dob")
    email = (data.get("email") or "").strip().lower()
    phone = (data.get("phone") or "").strip()
    password = data.get("password") or ""
    share = data.get("share") or {}
    share_name = (share.get("name") or "").strip() or None
    share_email = (share.get("email") or "").strip() or None
    share_phone = (share.get("phone") or "").strip() or None
    share_toggle = bool(share.get("enabled"))  # front-end should send enabled: true/false

    if not name or not dob or not email or not password:
        return jsonify({"error": "Faltan campos obligatorios (name, dob, email, password)"}), 400
    if len(password) < 6:
        return jsonify({"error": "La contraseña debe tener al menos 6 caracteres."}), 400

    conn = get_connection()
    if not conn:
        return jsonify({"error": "No se pudo conectar a la base de datos."}), 500

    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM users WHERE email = %s", (email,))
            if cur.fetchone():
                return jsonify({"error": "Ya existe un usuario con ese correo."}), 400

        if not share_toggle:
            hashed = generate_password_hash(password)
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO users (name, dob, email, phone, password_hash, share_name, share_email, share_phone)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    RETURNING id, created_at;
                    """,
                    (name, dob, email, phone, hashed, None, None, None),
                )
                res = cur.fetchone()
            if not res:
                raise RuntimeError("No se pudo crear el usuario.")
            user_id = res[0]
            ensure_application_tables()
            session_token = secrets.token_urlsafe(32)
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO user_sessions (user_id, session_token)
                    VALUES (%s, %s)
                    ON CONFLICT (user_id)
                    DO UPDATE SET session_token = EXCLUDED.session_token, created_at = NOW();
                    """,
                    (user_id, session_token),
                )
            conn.commit()
            session.clear()
            session['user_id'] = user_id
            session['user_email'] = email
            session['user_name'] = name
            session['session_token'] = session_token
            return jsonify({"ok": True, "user_id": user_id}), 201

        if not share_phone:
            return jsonify({"error": "Si activas 'Compartir rutas', el teléfono del contacto es obligatorio."}), 400

        try:
            share_phone_clean = normalize_e164_phone_number(share_phone)
        except ValueError as exc:
            return jsonify({"error": f"Número de compartir inválido: {exc}"}), 400

        code = generate_verification_code()
        expires_at = int(time.time()) + 5 * 60  # 5 minutos de validez

        session['pending_signup'] = {
            "name": name,
            "dob": dob,
            "email": email,
            "phone": phone,
            "password": generate_password_hash(password),
            "share_name": share_name,
            "share_email": share_email,
            "share_phone": share_phone_clean,
            "code": code,
            "expires_at": expires_at,
        }

        sms_body = f"Tu código de verificación para compartir rutas es: {code}"
        try:
            send_sms_via_twilio(share_phone_clean, sms_body)
        except Exception as e:
            session.pop('pending_signup', None)
            return jsonify({"error": "Error enviando SMS: " + str(e)}), 500

        return jsonify({"ok": True, "requires_verification": True, "msg": "Código enviado al número de compartir."}), 200

    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        return jsonify({"error": "Error al procesar solicitud: " + str(e)}), 500
    finally:
        try:
            conn.close()
        except Exception:
            pass

@app.route("/api/verify_share_code", methods=["POST"])
def api_verify_share_code():
    """
    Verifica el código enviado al número 'share_phone' y, si es correcto,
    crea definitivamente el usuario con los campos de compartir.
    """
    data = request.get_json() or {}
    code = (data.get("code") or "").strip()
    pending = session.get('pending_signup')
    if not pending:
        return jsonify({"error": "No hay una operación de registro pendiente o expiró la sesión."}), 400

    now = int(time.time())
    if now > pending.get("expires_at", 0):
        session.pop('pending_signup', None)
        return jsonify({"error": "El código ha expirado. Vuelve a intentarlo."}), 400

    if code != pending.get("code"):
        return jsonify({"error": "Código incorrecto."}), 400

    # Crear usuario en DB usando datos guardados
    conn = get_connection()
    if not conn:
        return jsonify({"error": "No se pudo conectar a la base de datos."}), 500

    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM users WHERE email = %s", (pending['email'],))
            if cur.fetchone():
                session.pop('pending_signup', None)
                return jsonify({"error": "Ya existe un usuario con ese correo."}), 400

        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO users (name, dob, email, phone, password_hash, share_name, share_email, share_phone)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id, created_at;
                """,
                (
                    pending['name'],
                    pending['dob'],
                    pending['email'],
                    pending['phone'],
                    pending['password'],
                    pending['share_name'],
                    pending['share_email'],
                    pending['share_phone'],
                ),
            )
            res = cur.fetchone()
        if not res:
            raise RuntimeError("No se pudo crear el usuario.")
        user_id = res[0]
        ensure_application_tables()
        session_token = secrets.token_urlsafe(32)
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO user_sessions (user_id, session_token)
                VALUES (%s, %s)
                ON CONFLICT (user_id)
                DO UPDATE SET session_token = EXCLUDED.session_token, created_at = NOW();
                """,
                (user_id, session_token),
            )
        conn.commit()
        session.pop('pending_signup', None)
        session.clear()
        session['user_id'] = user_id
        session['user_email'] = pending['email']
        session['user_name'] = pending['name']
        session['session_token'] = session_token
        return jsonify({"ok": True, "user_id": user_id}), 201

    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        return jsonify({"error": "Error al crear usuario: " + str(e)}), 500
    finally:
        try:
            conn.close()
        except Exception:
            pass

# Mantengo /api/login y /api/logout igual que antes
@app.route("/api/login", methods=["POST"])
def api_login():
    data = request.get_json() or {}
    email = (data.get("email") or "").strip().lower()
    password = data.get("password") or ""
    if not email or not password:
        return jsonify({"error": "Correo y contraseña son obligatorios."}), 400

    conn = None
    try:
        conn = get_connection()
        with conn.cursor() as cur:
            cur.execute("SELECT id, password_hash, name FROM users WHERE email = %s", (email,))
            row = cur.fetchone()
            if not row:
                return jsonify({"error": "Correo o contraseña inválidos."}), 401
            user_id, password_hash, name = row
            if not check_password_hash(password_hash, password):
                return jsonify({"error": "Correo o contraseña inválidos."}), 401
            ensure_application_tables()
            session_token = secrets.token_urlsafe(32)
        with conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO user_sessions (user_id, session_token)
                    VALUES (%s, %s)
                    ON CONFLICT (user_id)
                    DO UPDATE SET session_token = EXCLUDED.session_token, created_at = NOW();
                    """,
                    (user_id, session_token),
                )
        # login ok: crear session
        session.clear()
        session['user_id'] = user_id
        session['user_email'] = email
        session['user_name'] = name
        session['session_token'] = session_token
        return jsonify({"ok": True, "user_id": user_id, "name": name, "email": email}), 200
    except Exception as e:
        return jsonify({"error": "Error al autenticar: " + str(e)}), 500
    finally:
        if conn:
            try: conn.close()
            except: pass

@app.route("/api/logout", methods=["POST"])
def api_logout():
    user_id = session.get("user_id")
    if user_id:
        try:
            stop_share_sessions_for_user(user_id)
        except Exception as exc:  # pragma: no cover - logging defensivo
            print("⚠️ No se pudieron detener las sesiones compartidas al cerrar sesión:", exc)
        ensure_application_tables()
        conn = get_connection()
        if conn:
            try:
                with conn:
                    with conn.cursor() as cur:
                        cur.execute("DELETE FROM user_sessions WHERE user_id = %s", (user_id,))
            finally:
                try:
                    conn.close()
                except Exception:
                    pass
    session.clear()
    return jsonify({"ok": True})


@app.route("/api/me", methods=["GET"])
def api_me():
    user = get_current_user_info(include_share=True)
    if not user:
        return jsonify({"authenticated": False}), 200
    payload = dict(user)
    payload["authenticated"] = True
    return jsonify(payload)


@app.route("/api/share/contacts", methods=["POST"])
def api_add_share_contact():
    user = get_current_user_info(include_share=True)
    if not user:
        return jsonify({"error": "Debes iniciar sesión para administrar tus contactos."}), 401

    contacts = list(user.get("share_contacts") or [])
    if len(contacts) >= 3:
        return jsonify({"error": "Puedes registrar hasta 3 contactos para compartir."}), 400

    data = request.get_json() or {}
    name = (data.get("name") or "").strip() or None
    email = (data.get("email") or "").strip() or None
    phone = (data.get("phone") or "").strip()
    if not phone:
        return jsonify({"error": "El teléfono es obligatorio."}), 400

    try:
        phone_clean = normalize_e164_phone_number(phone)
    except ValueError as exc:
        return jsonify({"error": f"Número de teléfono inválido: {exc}"}), 400

    contacts.append({"name": name, "email": email, "phone": phone_clean})

    try:
        save_share_contacts(user["id"], contacts)
    except Exception as exc:
        return jsonify({"error": f"No se pudo guardar el contacto: {exc}"}), 500

    updated = get_current_user_info(include_share=True)
    return jsonify({"ok": True, "contacts": updated.get("share_contacts", [])})


@app.route("/api/share/contacts/<int:index>", methods=["DELETE"])
def api_delete_share_contact(index: int):
    user = get_current_user_info(include_share=True)
    if not user:
        return jsonify({"error": "Debes iniciar sesión para administrar tus contactos."}), 401

    contacts = list(user.get("share_contacts") or [])
    if index < 0 or index >= len(contacts):
        return jsonify({"error": "Contacto no encontrado."}), 404

    contacts.pop(index)

    try:
        save_share_contacts(user["id"], contacts)
    except Exception as exc:
        return jsonify({"error": f"No se pudo eliminar el contacto: {exc}"}), 500

    updated = get_current_user_info(include_share=True)
    return jsonify({"ok": True, "contacts": updated.get("share_contacts", [])})


@app.route("/api/share/contacts/<int:index>", methods=["PUT"])
def api_update_share_contact(index: int):
    user = get_current_user_info(include_share=True)
    if not user:
        return jsonify({"error": "Debes iniciar sesión para administrar tus contactos."}), 401

    contacts = list(user.get("share_contacts") or [])
    if index < 0 or index >= len(contacts):
        return jsonify({"error": "Contacto no encontrado."}), 404

    data = request.get_json() or {}
    raw_name = data.get("name")
    if isinstance(raw_name, str):
        name = raw_name.strip() or None
    else:
        name = None

    contacts[index]["name"] = name

    try:
        save_share_contacts(user["id"], contacts)
    except Exception as exc:
        return jsonify({"error": f"No se pudo actualizar el contacto: {exc}"}), 500

    updated = get_current_user_info(include_share=True)
    return jsonify({"ok": True, "contacts": updated.get("share_contacts", [])})


@app.route("/api/account/delete", methods=["POST"])
def api_delete_account():
    user = get_current_user_info(include_share=True)
    if not user:
        return jsonify({"error": "Debes iniciar sesión para administrar tu cuenta."}), 401

    data = request.get_json() or {}
    password = (data.get("password") or "").strip()
    if not password:
        return jsonify({"error": "Debes ingresar tu contraseña."}), 400

    conn = get_connection()
    if not conn:
        return jsonify({"error": "No se pudo conectar a la base de datos."}), 500

    try:
        with conn.cursor() as cur:
            cur.execute("SELECT password_hash FROM users WHERE id = %s", (user["id"],))
            row = cur.fetchone()
    finally:
        try:
            conn.close()
        except Exception:
            pass

    if not row:
        return jsonify({"error": "Usuario no encontrado."}), 404

    password_hash = row[0]
    if not check_password_hash(password_hash, password):
        return jsonify({"error": "Contraseña incorrecta."}), 401

    try:
        stop_share_sessions_for_user(user["id"])
    except Exception as exc:  # pragma: no cover - logging defensivo
        print("⚠️ No se pudieron detener las sesiones compartidas al eliminar la cuenta:", exc)

    for token, payload in list(share_sessions.items()):
        if payload.get("owner_user_id") == user["id"]:
            share_sessions.pop(token, None)

    try:
        delete_user_account(user["id"])
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 404
    except Exception as exc:
        return jsonify({"error": f"No se pudo eliminar la cuenta: {exc}"}), 500

    session.clear()
    return jsonify({"ok": True})


def build_share_payload(session_data: dict) -> dict:
    msgs = [
        {
            "id": m["id"],
            "sender": m["sender"],
            "display_name": m["display_name"],
            "text": m["text"],
            "emergency": m.get("emergency", False),
            "ts": m["ts"],
        }
        for m in session_data.get("messages", [])
    ]
    return {
        "token": session_data["token"],
        "active": session_data.get("active", False),
        "owner_name": session_data.get("owner_name"),
        "share_name": session_data.get("share_name"),
        "share_email": session_data.get("share_email"),
        "route": session_data.get("route"),
        "last_location": session_data.get("last_location"),
        "last_update": session_data.get("last_update"),
        "messages": msgs,
    }


def build_share_payload_for_viewer(
    session_data: dict, viewer_user_id: Optional[int]
) -> tuple[dict, bool]:
    """Devuelve el payload listo para el cliente respetando la privacidad."""

    payload = build_share_payload(session_data)
    viewer_is_owner = (
        viewer_user_id is not None
        and session_data.get("owner_user_id") == viewer_user_id
    )
    payload["viewer_role"] = "owner" if viewer_is_owner else "guest"

    guest_blocked = (
        (session_data.get("guest_blocked") or not session_data.get("active"))
        and not viewer_is_owner
    )
    history_restricted = (not session_data.get("active")) and not viewer_is_owner
    payload["history_restricted"] = bool(history_restricted)
    payload["guest_blocked"] = bool(guest_blocked)
    if history_restricted:
        payload["messages"] = []
    if guest_blocked:
        payload.setdefault("ended_at", session_data.get("ended_at"))

    return payload, viewer_is_owner


def get_share_session_or_404(token: str):
    session_data = share_sessions.get(token)
    if session_data:
        return session_data

    conn = get_connection()
    if not conn:
        abort(404)
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT s.id, s.user_id, s.route_name, s.contact_name, s.contact_phone,
                       s.contact_email, s.active, s.created_at, s.updated_at, s.ended_at,
                       s.route_snapshot, s.last_location, s.last_location_at, u.name
                FROM share_chat_sessions AS s
                LEFT JOIN users AS u ON u.id = s.user_id
                WHERE s.token = %s
                """,
                (token,),
            )
            row = cur.fetchone()
        if not row:
            abort(404)

        (
            session_id,
            owner_user_id,
            route_name,
            contact_name,
            contact_phone,
            contact_email,
            active,
            created_at,
            updated_at,
            ended_at,
            route_snapshot,
            last_location,
            last_location_at,
            owner_name,
        ) = row

        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, sender, display_name, message, emergency,
                       EXTRACT(EPOCH FROM created_at)
                FROM share_chat_messages
                WHERE session_id = %s
                ORDER BY created_at ASC, id ASC
                """,
                (session_id,),
            )
            message_rows = cur.fetchall()
    finally:
        try:
            conn.close()
        except Exception:
            pass

    route_data = route_snapshot if isinstance(route_snapshot, dict) else None
    if not route_data:
        route_data = {"name": route_name, "profile": None, "coords": []}

    deque_messages: deque = deque(maxlen=200)
    last_msg_id = 0
    for msg in message_rows or []:
        msg_id = int(msg[0]) if msg[0] is not None else 0
        last_msg_id = max(last_msg_id, msg_id)
        deque_messages.append(
            {
                "id": msg_id,
                "sender": msg[1],
                "display_name": msg[2],
                "text": msg[3],
                "emergency": bool(msg[4]),
                "ts": int(msg[5]) if msg[5] is not None else None,
            }
        )

    normalized_location = normalize_location_payload(last_location)
    last_update_ts = (
        int(last_location_at.timestamp())
        if last_location_at
        else int(updated_at.timestamp()) if updated_at else None
    )

    session_data = {
        "session_db_id": session_id,
        "token": token,
        "owner_user_id": owner_user_id,
        "owner_name": owner_name,
        "share_name": contact_name,
        "share_phone": contact_phone,
        "share_email": contact_email,
        "route": route_data or {"name": route_name},
        "created_at": int(created_at.timestamp()) if created_at else None,
        "active": bool(active),
        "guest_blocked": not bool(active),
        "messages": deque_messages,
        "last_message_id": last_msg_id,
        "last_location": normalized_location,
        "last_update": last_update_ts,
        "ended_at": int(ended_at.timestamp()) if ended_at else None,
    }

    share_sessions[token] = session_data
    return session_data


@app.route("/api/share/start", methods=["POST"])
def api_share_start():
    user = get_current_user_info(include_share=True)
    if not user:
        return jsonify({"error": "Debes iniciar sesión para compartir una ruta."}), 401
    contacts = list(user.get("share_contacts") or [])
    if not contacts:
        return jsonify({"error": "No tienes configurado un contacto para compartir rutas."}), 400

    data = request.get_json() or {}
    route = data.get("route") or {}
    route_name = (route.get("name") or "").strip()
    if not route_name:
        return jsonify({"error": "Falta el nombre de la ruta para compartir."}), 400

    contact_index = data.get("contact_index")
    selected_contact = None
    if contact_index is None:
        if len(contacts) == 1:
            selected_contact = contacts[0]
        else:
            return jsonify({"error": "Selecciona un contacto para compartir esta ruta."}), 400
    else:
        try:
            idx = int(contact_index)
        except (TypeError, ValueError):
            return jsonify({"error": "Índice de contacto inválido."}), 400
        if idx < 0 or idx >= len(contacts):
            return jsonify({"error": "Contacto no encontrado."}), 404
        selected_contact = contacts[idx]

    contact_phone = (selected_contact.get("phone") or "").strip()
    if not contact_phone:
        return jsonify({"error": "El contacto seleccionado no tiene un número válido."}), 400

    try:
        contact_phone = normalize_e164_phone_number(contact_phone)
    except ValueError as exc:
        return jsonify({"error": f"El número del contacto es inválido: {exc}"}), 400

    token = secrets.token_urlsafe(16)
    now_ts = int(time.time())
    share_data = {
        "token": token,
        "owner_user_id": user["id"],
        "owner_name": user.get("name"),
        "share_name": selected_contact.get("name"),
        "share_phone": contact_phone,
        "share_email": selected_contact.get("email"),
        "route": {
            "name": route_name,
            "profile": route.get("profile"),
            "profile_label": route.get("profile_label") or route.get("profileLabel"),
            "distance_km": route.get("distance_km"),
            "duration_min": route.get("duration_min"),
            "to": route.get("to"),
            "mode_durations": route.get("mode_durations") or route.get("modeDurations"),
            "coords": route.get("coords", []),
        },
        "created_at": now_ts,
        "active": True,
        "messages": deque(maxlen=200),
        "last_message_id": 0,
        "last_location": None,
        "last_update": None,
        "guest_blocked": False,
    }

    route_snapshot_db = normalize_route_payload(share_data["route"], include_raw=False)
    if route_snapshot_db:
        share_data["route"].update(route_snapshot_db)

    try:
        session_record = create_share_chat_session(
            user["id"],
            token,
            route_name,
            selected_contact.get("name"),
            contact_phone,
            selected_contact.get("email"),
            route_snapshot_db,
        )
        share_data["session_db_id"] = session_record["id"]
    except Exception as exc:
        return jsonify({"error": f"No se pudo registrar la sesión compartida: {exc}"}), 500

    share_sessions[token] = share_data

    share_url = url_for("share_view", token=token, _external=True)
    contact_name = selected_contact.get("name") or contact_phone or "tu contacto"
    msg_body = (
        f"{user.get('name') or 'Tu contacto'} está compartiendo su ruta: {route_name}. "
        f"Sigue el recorrido y conversa en {share_url}"
    )
    try:
        send_whatsapp_message(contact_phone, msg_body)
    except Exception as exc:
        share_sessions.pop(token, None)
        session_db_id = share_data.get("session_db_id")
        if session_db_id:
            try:
                delete_share_chat_session(session_db_id)
            except Exception:
                pass
        return jsonify({"error": "No se pudo enviar el enlace por WhatsApp: " + str(exc)}), 500

    return jsonify({"ok": True, "token": token, "url": share_url, "contact": contact_name})


@app.route("/api/share/<token>/location", methods=["POST"])
def api_share_location(token):
    session_data = get_share_session_or_404(token)
    if not session_data.get("active"):
        return jsonify({"error": "La sesión de ruta ya no está activa."}), 400
    if session.get("user_id") != session_data.get("owner_user_id"):
        return jsonify({"error": "No autorizado."}), 403

    payload = request.get_json() or {}
    lat = payload.get("lat")
    lng = payload.get("lng")
    if lat is None or lng is None:
        return jsonify({"error": "Ubicación inválida."}), 400

    location_payload = {
        "lat": lat,
        "lng": lng,
        "accuracy": payload.get("accuracy"),
    }
    normalized_location = normalize_location_payload(location_payload)
    if normalized_location is None:
        return jsonify({"error": "Ubicación inválida."}), 400

    session_data["last_location"] = normalized_location
    session_data["last_update"] = int(time.time())

    route = payload.get("route") or {}
    session_db_id = session_data.get("session_db_id")
    if route:
        base_route = session_data.setdefault("route", {})
        normalized = normalize_route_payload(route, include_raw=False)
        if normalized:
            if "name" not in normalized and base_route.get("name"):
                normalized["name"] = base_route["name"]
            base_route.update(normalized)
        else:
            address_value = route.get("address")
            if isinstance(address_value, str) and address_value.strip():
                base_route["address"] = address_value.strip()
            if "approximate" in route:
                approx_val = route.get("approximate")
                base_route["approximate"] = bool(approx_val) if not isinstance(approx_val, str) else approx_val.strip().lower() in {
                    "1",
                    "true",
                    "t",
                    "yes",
                    "y",
                    "si",
                    "sí",
                }
        if session_db_id:
            try:
                update_share_chat_route_snapshot(session_db_id, session_data["route"])
            except Exception as exc:
                print("⚠️ No se pudo actualizar la ruta compartida en la base de datos:", exc)

    if session_db_id:
        try:
            update_share_chat_last_location(
                session_db_id,
                normalized_location,
                session_data.get("last_update"),
            )
        except Exception as exc:
            print("⚠️ No se pudo actualizar la última ubicación compartida:", exc)

    return jsonify({"ok": True})


@app.route("/api/share/<token>/message", methods=["POST"])
def api_share_message(token):
    session_data = get_share_session_or_404(token)
    if not session_data.get("active"):
        return jsonify({"error": "La sesión ya no está activa."}), 400

    payload = request.get_json() or {}
    text = (payload.get("text") or "").strip()
    emergency = bool(payload.get("emergency"))
    if not text:
        return jsonify({"error": "Mensaje vacío."}), 400

    if session.get("user_id") == session_data.get("owner_user_id"):
        sender = "owner"
        display_name = session_data.get("owner_name") or "Usuario"
    else:
        sender = "guest"
        display_name = session_data.get("share_name") or "Contacto"

    session_data["last_message_id"] += 1
    msg_id = session_data["last_message_id"]
    msg = {
        "id": msg_id,
        "sender": sender,
        "display_name": display_name,
        "text": text,
        "emergency": emergency,
        "ts": int(time.time()),
    }
    session_data["messages"].append(msg)

    session_db_id = session_data.get("session_db_id")
    if session_db_id:
        try:
            record_share_chat_message(
                session_db_id, sender, display_name, text, emergency
            )
        except Exception as exc:
            # revert local append on failure to persist
            try:
                session_data["messages"].pop()
                session_data["last_message_id"] -= 1
            except Exception:
                pass
            return jsonify({"error": f"No se pudo guardar el mensaje: {exc}"}), 500

    return jsonify({"ok": True, "message": msg})


@app.route("/api/share/<token>/state", methods=["GET"])
def api_share_state(token):
    session_data = get_share_session_or_404(token)
    payload, _ = build_share_payload_for_viewer(session_data, session.get("user_id"))
    if payload.get("guest_blocked") and payload.get("viewer_role") != "owner":
        return jsonify(payload), 410
    return jsonify(payload)


@app.route("/api/share/<token>/stop", methods=["POST"])
def api_share_stop(token):
    session_data = get_share_session_or_404(token)
    viewer_user_id = session.get("user_id")
    owner_id = session_data.get("owner_user_id")
    viewer_role = "owner" if viewer_user_id and viewer_user_id == owner_id else "guest"
    session_data["active"] = False
    ended_ts = int(time.time())
    session_data["ended_at"] = ended_ts
    session_data["last_update"] = ended_ts
    session_data["guest_blocked"] = True
    session_data["ended_by"] = viewer_role
    session_db_id = session_data.get("session_db_id")
    if session_db_id:
        try:
            last_location_payload = session_data.get("last_location")
            if last_location_payload:
                update_share_chat_last_location(
                    session_db_id,
                    last_location_payload,
                    ended_ts,
                )
        except Exception as exc:
            print("⚠️ No se pudo guardar la última ubicación al finalizar la ruta:", exc)
        has_messages = bool(session_data.get("messages"))
        try:
            close_share_chat_session(session_db_id, has_messages=has_messages)
        except Exception:
            pass
    return jsonify({"ok": True, "ended_by": viewer_role})

# ------------------------------ UI (TEMPLATE sin compartir) ------------------------------
# Nota: modifiqué el JS del modal signup para usar /api/send_share_code y /api/verify_share_code
# Añadí un modal pequeño para ingresar el código de verificación.

TEMPLATE = r"""
<!doctype html>
<html lang="es">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>CartiBot</title>
  <script src="https://cdn.tailwindcss.com"></script>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap" rel="stylesheet">
  <link href="https://unpkg.com/boxicons@2.1.4/css/boxicons.min.css" rel="stylesheet">
  <link rel="icon" type="image/png" sizes="96x96" href="{{ url_for('static', filename='IAPC.png') }}">
  <link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css" />
  <script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
  <style>
    html { font-family: Inter, system-ui, -apple-system, Segoe UI, Roboto, "Helvetica Neue", Arial; }
    .glass { background: rgba(255,255,255,0.82); backdrop-filter: blur(12px); }
    .fade-in { animation: fade .25s ease-in; }
    @keyframes fade { from { opacity: 0; transform: translateY(4px);} to { opacity: 1; transform: translateY(0);} }
    .chat-panel { display: flex; flex-direction: column; min-height: 60vh; max-height: 74vh; overflow: hidden; position: relative; }
    @media (min-width: 1024px) {
      .chat-panel { min-height: 64vh; max-height: 78vh; }
    }
    .chat-wrapper { flex: 1; display: flex; position: relative; min-height: 0; }
    .chat-sidebar { position: fixed; top: 0; left: 0; height: 100vh; width: 290px; max-width: 88vw; background: rgba(255,255,255,0.95); border-right: 1px solid rgba(148,163,184,0.25); box-shadow: 0 28px 56px rgba(15, 118, 110, 0.24); padding: 22px 18px; display: flex; flex-direction: column; gap: 14px; transform: translateX(-112%); transition: transform .24s ease, box-shadow .24s ease; z-index: 3000; overflow-y: auto; }
    .chat-sidebar[data-open="1"] { transform: translateX(0); }
    .chat-sidebar-backdrop { position: fixed; inset: 0; background: rgba(15, 23, 42, 0.45); opacity: 0; pointer-events: none; transition: opacity .24s ease; z-index: 2990; }
    .chat-sidebar-backdrop[data-visible="1"] { opacity: 1; pointer-events: auto; }
    .chat-sidebar-header { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
    .chat-sidebar-title { font-size: 0.9rem; font-weight: 600; color: #0f172a; }
    .chat-sidebar-close { border: 1px solid rgba(148,163,184,0.25); background: rgba(248,250,252,0.9); border-radius: 9999px; padding: 4px 8px; font-size: 0.8rem; color: #475569; transition: background .2s ease; }
    .chat-sidebar-close:hover { background: rgba(226,232,240,0.9); }
    .chat-sidebar-tabs { display: flex; gap: 8px; }
    .chat-tab { flex: 1; border-radius: 9999px; padding: 6px 10px; font-size: 0.75rem; font-weight: 600; border: 1px solid transparent; background: rgba(241,245,249,0.8); color: #475569; transition: all .2s ease; }
    .chat-tab:hover { background: rgba(226,232,240,0.9); }
    .chat-tab-active { color: #0f172a; border-color: #10b981; background: rgba(16,185,129,0.18); box-shadow: 0 12px 24px rgba(16,185,129,0.18); }
    .chat-sidebar-actions { display: flex; }
    .chat-new-btn { width: 100%; border-radius: 9999px; padding: 9px 16px; font-size: 0.8rem; font-weight: 600; color: white; background: linear-gradient(135deg, #10b981, #0ea5e9); border: none; box-shadow: 0 16px 28px rgba(16, 185, 129, 0.32); transition: transform .18s ease, box-shadow .18s ease; }
    .chat-new-btn:hover { transform: translateY(-1px); box-shadow: 0 20px 34px rgba(16, 185, 129, 0.42); }
    .chat-sidebar-list { flex: 1; display: flex; flex-direction: column; gap: 8px; overflow-y: auto; padding-right: 4px; min-height: 0; }
    .chat-sidebar-item { display: flex; align-items: center; gap: 8px; border-radius: 14px; padding: 8px 10px; background: rgba(255,255,255,0.85); border: 1px solid rgba(148,163,184,0.18); color: #1e293b; text-align: left; font-size: 0.82rem; transition: all .18s ease; }
    .chat-sidebar-item:hover { border-color: rgba(16,185,129,0.35); box-shadow: 0 12px 26px rgba(16,185,129,0.18); }
    .chat-sidebar-item[data-active="1"] { border-color: #10b981; box-shadow: 0 16px 36px rgba(16,185,129,0.28); background: rgba(236,253,245,0.95); }
    .chat-sidebar-item-main { flex: 1; display: flex; flex-direction: column; align-items: flex-start; gap: 4px; background: transparent; border: none; padding: 4px 0; text-align: left; cursor: pointer; }
    .chat-sidebar-item-main:focus { outline: none; }
    .chat-sidebar-item-main:hover { color: #0f172a; }
    .chat-sidebar-item-title { font-weight: 600; }
    .chat-sidebar-item-sub { font-size: 0.7rem; color: #64748b; }
    .chat-delete-btn { width: 32px; height: 32px; border-radius: 9999px; border: 1px solid rgba(148,163,184,0.25); background: rgba(248,250,252,0.85); color: #475569; display: inline-flex; align-items: center; justify-content: center; font-size: 0.85rem; transition: background .18s ease, transform .18s ease; }
    .chat-delete-btn:hover { background: rgba(254,226,226,0.9); color: #b91c1c; transform: translateY(-1px); }
    .chat-delete-btn:focus { outline: none; box-shadow: 0 0 0 2px rgba(239,68,68,0.25); }
    .chat-sidebar-empty { font-size: 0.75rem; color: #64748b; text-align: center; padding: 12px 4px; }
    .chat-main { flex: 1; display: flex; flex-direction: column; background: transparent; min-height: 0; }
    .chat-main-header { display: flex; align-items: center; gap: 12px; padding: 16px 20px; border-bottom: 1px solid rgba(148,163,184,0.18); background: rgba(255,255,255,0.78); }
    .chat-main-headings { flex: 1; min-width: 0; }
    .chat-main-headings h2 { font-size: 1.05rem; font-weight: 600; color: #0f172a; }
    .chat-main-headings p { color: #64748b; font-size: 0.74rem; margin-top: 2px; }
    .chat-sidebar-toggle { width: 46px; height: 46px; border-radius: 9999px; background: rgba(255,255,255,0.92); border: 1px solid rgba(148,163,184,0.35); color: #0f172a; font-size: 1.15rem; box-shadow: 0 16px 32px rgba(15,118,110,0.22); transition: transform .2s ease, box-shadow .2s ease, background .2s ease; display: inline-flex; align-items: center; justify-content: center; }
    .chat-sidebar-toggle:hover { background: rgba(226,232,240,0.95); transform: translateY(-1px); box-shadow: 0 20px 36px rgba(15,118,110,0.3); }
    .chat-sidebar-toggle:focus { outline: none; box-shadow: 0 0 0 3px rgba(16,185,129,0.3); }
    .chat-thread { display: flex; flex-direction: column; gap: 12px; min-height: 0; }
    .chat-row { display: flex; align-items: flex-end; gap: 10px; }
    .chat-row.user { justify-content: flex-end; }
    .chat-avatar { width: 34px; height: 34px; border-radius: 9999px; background: rgba(14,165,233,0.18); display: flex; align-items: center; justify-content: center; font-size: 18px; color: #0f172a; overflow: hidden; }
    .chat-avatar img { width: 100%; height: 100%; object-fit: contain; border-radius: 9999px; }
    .chat-row.user .chat-avatar { background: rgba(16,185,129,0.18); color: #065f46; }
    .chat-bubble { border-radius: 22px; padding: 12px 16px; max-width: 78%; box-shadow: 0 10px 20px rgba(15, 23, 42, 0.08); font-size: 0.95rem; line-height: 1.45; background: white; color: #0f172a; border: 1px solid rgba(148, 163, 184, 0.22); }
    .chat-bubble.user { background: #ffffff; color: #0f172a; border: 2px solid #22c55e; border-bottom-right-radius: 10px; }
    .chat-bubble.bot { background: white; color: #0f172a; border-bottom-left-radius: 10px; border: 1px solid rgba(148, 163, 184, 0.2); }
    .chat-bubble.emergency { border-color: #ef4444; background: rgba(254, 226, 226, 0.9); }
    .chat-bubble-label { display: block; font-size: 0.7rem; font-weight: 600; color: #64748b; margin-bottom: 4px; }
    .chat-panel #chat { overflow-y: auto; scrollbar-width: thin; }
    .chat-composer { display: flex; align-items: center; gap: 10px; }
    .chat-composer-field { flex: 1; display: flex; align-items: center; gap: 10px; padding: 10px 14px; border-radius: 9999px; background: white; border: 2px solid #22c55e; box-shadow: 0 12px 30px rgba(16, 185, 129, 0.18); }
    .chat-composer-field input { flex: 1; background: transparent; border: none; outline: none; font-size: 0.95rem; color: #0f172a; }
    .chat-composer-field input::placeholder { color: #94a3b8; }
    .chat-send { width: 44px; height: 44px; border-radius: 9999px; border: none; background: #10b981; color: white; display: flex; align-items: center; justify-content: center; font-size: 1.1rem; box-shadow: 0 14px 24px rgba(16, 185, 129, 0.35); transition: transform .15s ease, box-shadow .15s ease; }
    .chat-send:hover { transform: translateY(-1px); box-shadow: 0 18px 32px rgba(16, 185, 129, 0.45); }
    .chat-send:focus { outline: none; box-shadow: 0 0 0 3px rgba(16, 185, 129, 0.35); }
    .chat-send:disabled { opacity: 0.6; pointer-events: none; box-shadow: none; }
    .chat-voice { width: 44px; height: 44px; border-radius: 9999px; border: 1px solid #dbeafe; background: white; color: #0ea5e9; display: flex; align-items: center; justify-content: center; font-size: 1.1rem; box-shadow: 0 10px 22px rgba(14, 165, 233, 0.18); transition: transform .15s ease, box-shadow .15s ease; }
    .chat-voice:hover { transform: translateY(-1px); box-shadow: 0 16px 28px rgba(14, 165, 233, 0.28); }
    .chat-voice:focus { outline: none; box-shadow: 0 0 0 3px rgba(125, 211, 252, 0.45); }
    .chat-voice.recording { background: #0ea5e9; color: white; border-color: #0ea5e9; box-shadow: 0 14px 32px rgba(14, 165, 233, 0.35); }
    .chat-voice.disabled,
    .chat-voice:disabled { opacity: 0.5; pointer-events: none; box-shadow: none; }
    .map-action-group { position: absolute; right: 16px; bottom: 16px; z-index: 1000; display: flex; flex-direction: column; gap: 10px; }
    .map-action-btn {
      background: linear-gradient(135deg, #0ea5e9, #10b981);
      border-radius: 9999px; padding: 12px 18px; box-shadow: 0 10px 24px rgba(14, 165, 233, 0.25);
      font-weight: 600; cursor: pointer; color: white; display: inline-flex; align-items: center; gap: 8px; transition: transform .2s ease, box-shadow .2s ease;
    }
    .map-action-btn:hover { transform: translateY(-2px); box-shadow: 0 16px 30px rgba(14, 165, 233, 0.32); }
    .map-action-btn.active { box-shadow: 0 0 0 4px rgba(14,165,233,0.25); }
    .map-popup-route-btn {
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 6px;
      background: linear-gradient(135deg, #22d3ee, #0ea5e9);
      color: white;
      font-weight: 600;
      border-radius: 9999px;
      padding: 8px 14px;
      box-shadow: 0 16px 32px rgba(14, 165, 233, 0.32);
      border: none;
      cursor: pointer;
      font-size: 0.78rem;
      transition: transform .2s ease, box-shadow .2s ease;
    }
    .map-popup-route-btn:hover { transform: translateY(-1px); box-shadow: 0 20px 36px rgba(14, 165, 233, 0.4); }
    .map-popup-route-btn:focus { outline: none; box-shadow: 0 0 0 3px rgba(125, 211, 252, 0.45); }
    .option-grid { display: grid; gap: 10px; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); }
    .option-card { border-radius: 18px; border: 1px solid rgba(148,163,184,0.24); background: rgba(255,255,255,0.86); padding: 14px; text-align: left; cursor: pointer; transition: border-color .2s ease, box-shadow .2s ease, transform .2s ease; display: flex; flex-direction: column; gap: 6px; }
    .option-card span { display: block; }
    .option-card-label { font-size: 0.95rem; font-weight: 600; color: #0f172a; display: flex; align-items: center; gap: 8px; }
    .option-card-desc { font-size: 0.78rem; color: #64748b; }
    .option-card:hover { border-color: rgba(16,185,129,0.45); box-shadow: 0 18px 32px rgba(16,185,129,0.18); transform: translateY(-2px); }
    .option-card-active { border-color: #0ea5e9; box-shadow: 0 20px 36px rgba(14,165,233,0.22); background: rgba(236,254,255,0.96); }
    .category-chip-group { display: flex; flex-wrap: wrap; gap: 8px; }
    .category-chip { border-radius: 9999px; padding: 8px 14px; font-size: 0.78rem; font-weight: 600; border: 1px solid rgba(148,163,184,0.3); background: rgba(255,255,255,0.88); color: #334155; cursor: pointer; transition: background .2s ease, border-color .2s ease, color .2s ease; }
    .category-chip:hover { border-color: rgba(14,165,233,0.45); color: #0f172a; }
    .category-chip-active { border-color: #10b981; color: #065f46; background: rgba(236,253,245,0.95); box-shadow: 0 14px 24px rgba(16,185,129,0.16); }
    .category-filter { display: flex; flex-direction: column; gap: 14px; align-items: stretch; position: relative; z-index: 5000; }
    .category-filter-info { display: flex; flex-direction: column; gap: 6px; }
    .category-select-wrapper { display: inline-flex; flex-direction: column; gap: 8px; min-width: 200px; }
    .category-select { border-radius: 9999px; border: 1px solid rgba(16, 185, 129, 0.35); padding: 10px 18px; background: linear-gradient(135deg, #ffffff, #ecfeff); color: #0f172a; font-size: 0.9rem; font-weight: 600; box-shadow: 0 12px 24px rgba(14, 165, 233, 0.18); cursor: pointer; transition: box-shadow .15s ease, border-color .15s ease; }
    .category-select:hover { box-shadow: 0 16px 30px rgba(14, 165, 233, 0.24); border-color: rgba(16, 185, 129, 0.45); }
    .category-select:focus { outline: none; border-color: rgba(16, 185, 129, 0.6); box-shadow: 0 0 0 3px rgba(16, 185, 129, 0.25); }
    @media (max-width: 640px) {
      .category-select-wrapper { width: 100%; }
      .category-select { width: 100%; }
    }
    @media (max-width: 640px) {
      .category-filter { align-items: flex-start; }
    }
    @media (min-width: 641px) {
      .category-filter { flex-direction: row; align-items: center; justify-content: space-between; }
      .category-filter-info { flex: 1; }
    }
    .mode-duration-chips { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 10px; }
    .mode-chip { border-radius: 12px; padding: 8px 12px; font-size: 0.78rem; font-weight: 600; background: rgba(226, 232, 240, 0.6); color: #0f172a; border: 1px solid rgba(148, 163, 184, 0.35); display: flex; align-items: center; gap: 6px; }
    .mode-chip span { display: inline-flex; align-items: center; }
    .favorite-route-btn { border-radius: 9999px; border: 1px solid rgba(251, 191, 36, 0.6); background: rgba(255, 255, 255, 0.92); color: #b45309; font-size: 0.78rem; font-weight: 600; padding: 6px 14px; display: inline-flex; align-items: center; gap: 6px; box-shadow: 0 10px 18px rgba(251, 191, 36, 0.2); transition: transform .18s ease, box-shadow .18s ease, background .18s ease; }
    .favorite-route-btn:hover { transform: translateY(-1px); box-shadow: 0 14px 26px rgba(251, 191, 36, 0.3); }
    .favorite-route-btn:focus { outline: none; box-shadow: 0 0 0 3px rgba(251, 191, 36, 0.35); }
    .favorite-route-btn.active { background: linear-gradient(135deg, #fde68a, #fcd34d); color: #7c2d12; border-color: rgba(245, 158, 11, 0.9); }
    .favorite-route-btn.disabled, .favorite-route-btn:disabled { opacity: 0.5; pointer-events: none; box-shadow: none; }
    .sr-only { position: absolute; width: 1px; height: 1px; padding: 0; margin: -1px; overflow: hidden; clip: rect(0, 0, 0, 0); white-space: nowrap; border: 0; }
    #voiceBtn.recording { animation: pulse 1.4s ease-in-out infinite; }
    @keyframes pulse { 0% { box-shadow: 0 0 0 0 rgba(14, 165, 233, 0.45); } 70% { box-shadow: 0 0 0 14px rgba(14, 165, 233, 0); } 100% { box-shadow: 0 0 0 0 rgba(14, 165, 233, 0); } }
    .app-header { display:flex; flex-direction:column; gap:16px; margin-bottom: 1.5rem; }
    @media (min-width: 768px) {
      .app-header { flex-direction:row; align-items:center; justify-content:space-between; gap:20px; margin-bottom: 1.75rem; }
    }
    .app-brand { display:flex; align-items:center; gap:16px; }
    .brand-icon { width:54px; height:54px; object-fit:contain; border-radius:16px; background:rgba(255,255,255,0.92); box-shadow:0 12px 28px rgba(14,165,233,0.22); padding:6px; }
    .brand-text { display:flex; flex-direction:column; gap:4px; }
    .brand-name { font-size:clamp(1.9rem, 4vw, 2.6rem); font-weight:800; letter-spacing:0.03em; color:#0f172a; background:linear-gradient(135deg,#0ea5e9,#22d3ee,#10b981); -webkit-background-clip:text; -webkit-text-fill-color: transparent; color:transparent; text-shadow:0 8px 18px rgba(14,165,233,0.22); }
    .brand-tagline { font-size:0.78rem; text-transform:uppercase; letter-spacing:0.16em; font-weight:600; color:rgba(15,23,42,0.6); }
    @media (min-width:768px) { .brand-tagline { font-size:0.82rem; } }
    .app-actions { display:flex; flex-direction:column; align-items:stretch; gap:10px; width:100%; max-width:280px; margin-left:auto; }
    @media (min-width:768px) { .app-actions { flex-direction:row; align-items:center; justify-content:flex-end; width:auto; max-width:none; gap:12px; } }
    .app-user-menu { position:relative; display:flex; }
    .app-user-menu #userMenu {
      position: absolute;
      top: calc(100% + 10px);
      right: 0;
      min-width: 220px;
    }
    /* Login button in header */
    #loginBtnHeader {
      background: white; border-radius: 9999px; padding: 10px 16px; box-shadow: 0 6px 18px rgba(0,0,0,0.06); cursor:pointer;
      display:flex; align-items:center; gap:10px; border: 1px solid #e2e8f0; font-weight:600; font-size:0.9rem; color:#0f172a;
    }
    .app-actions #loginBtnHeader { width:100%; justify-content:space-between; }
    @media (min-width:768px) { .app-actions #loginBtnHeader { width:auto; } }
    .favorite-header-btn {
      border-radius: 9999px;
      padding: 8px 18px;
      font-size: 0.82rem;
      font-weight: 700;
      color: #7c2d12;
      background: linear-gradient(135deg, #fef08a, #facc15);
      border: 1px solid rgba(245, 158, 11, 0.7);
      box-shadow: 0 16px 30px rgba(217, 119, 6, 0.28);
      transition: transform .18s ease, box-shadow .18s ease, filter .18s ease;
      display: inline-flex;
      align-items: center;
      gap: 6px;
    }
    .favorite-header-btn:hover { transform: translateY(-1px); box-shadow: 0 20px 40px rgba(217, 119, 6, 0.35); }
    .favorite-header-btn:focus { outline: none; box-shadow: 0 0 0 3px rgba(245, 158, 11, 0.35); }
    .favorite-header-btn.disabled, .favorite-header-btn:disabled {
      opacity: 0.5;
      pointer-events: none;
      box-shadow: none;
    }
    .favorite-header-btn-icon { display: inline-flex; }
    .app-actions .favorite-header-btn { width:100%; justify-content:center; }
    @media (min-width:768px) { .app-actions .favorite-header-btn { width:auto; } }
    @media (max-width: 640px) {
      .favorite-header-btn { padding: 10px 16px; min-width: 0; justify-content: center; }
      .favorite-header-btn-label { display: inline; font-size: 0.78rem; }
      .favorite-header-btn-icon { font-size: 1rem; }
    }
    #userMenu { min-width: 220px; }
    .modal-close-btn {
      border: none;
      border-radius: 9999px;
      background: transparent;
      color: #1f2937;
      font-size: 1rem;
      line-height: 1;
      padding: 6px 8px;
      cursor: pointer;
      transition: background .2s ease, color .2s ease, transform .2s ease;
    }
    .modal-close-btn:hover {
      background: rgba(15, 23, 42, 0.08);
      color: #0f172a;
      transform: translateY(-1px);
    }
    .modal-close-btn:focus-visible {
      outline: 2px solid rgba(56, 189, 248, 0.6);
      outline-offset: 2px;
    }
    .modal-backdrop { position: fixed; inset: 0; background: rgba(0,0,0,0.35); display: none; align-items: center; justify-content: center; z-index: 2000; }
    .modal { width: 92%; max-width: 680px; background: white; border-radius: 14px; box-shadow: 0 24px 60px rgba(2,6,23,0.18); overflow: hidden; }
    .modal-form-sm { max-width: 420px; }
    .modal-form-md { max-width: 520px; }
    .modal-header { padding: 12px 16px; border-bottom: 1px solid rgba(148, 163, 184, 0.18); display:flex; align-items:center; justify-content:space-between; background: linear-gradient(180deg, rgba(255,255,255,0.98), rgba(241,245,249,0.9)); }
    .modal-body { max-height: 50vh; overflow-y: auto; padding: 12px 16px; background: linear-gradient(180deg, rgba(255,255,255,0.96), rgba(248,250,252,0.94)); }
    .modal-footer { padding: 12px 16px; border-top: 1px solid rgba(148, 163, 184, 0.18); display:flex; gap:8px; justify-content:flex-end; background: linear-gradient(180deg, rgba(248,250,252,0.94), rgba(241,245,249,0.9)); }
    #signupModal .modal-body { max-height: none; overflow-y: visible; }
    .btn-soft {
      border-radius: 14px;
      padding: 10px 18px;
      font-weight: 600;
      background: linear-gradient(135deg, #ffffff, #f8fafc);
      border: 1px solid rgba(148, 163, 184, 0.4);
      color: #0f172a;
      box-shadow: 0 12px 28px rgba(15, 23, 42, 0.12);
      transition: transform .18s ease, box-shadow .18s ease, color .18s ease;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 8px;
    }
    .btn-soft:hover {
      transform: translateY(-1px);
      box-shadow: 0 18px 36px rgba(15, 23, 42, 0.16);
    }
    .btn-soft:focus-visible {
      outline: 2px solid rgba(59, 130, 246, 0.35);
      outline-offset: 2px;
      box-shadow: 0 0 0 4px rgba(59, 130, 246, 0.15);
    }
    .btn-soft:disabled {
      opacity: 0.55;
      pointer-events: none;
      box-shadow: none;
      transform: none;
    }
    .btn-soft-muted {
      border-color: rgba(148, 163, 184, 0.45);
      color: #475569;
      box-shadow: 0 12px 26px rgba(148, 163, 184, 0.18);
    }
    .btn-soft-muted:hover {
      box-shadow: 0 18px 36px rgba(148, 163, 184, 0.22);
    }
    .btn-soft-primary {
      border-color: rgba(16, 185, 129, 0.45);
      color: #047857;
      box-shadow: 0 16px 34px rgba(16, 185, 129, 0.22);
    }
    .btn-soft-primary:hover {
      box-shadow: 0 22px 44px rgba(16, 185, 129, 0.28);
    }
    .btn-soft-primary:focus-visible {
      outline: 2px solid rgba(16, 185, 129, 0.35);
      outline-offset: 2px;
    }
    #favoritesModal .modal {
      max-width: 1000px;
      background: linear-gradient(135deg, #fff9db, #fef3c7);
      border: 1px solid rgba(245, 158, 11, 0.4);
      box-shadow: 0 28px 60px rgba(217, 119, 6, 0.22);
    }
    #favoritesModal .modal-header {
      background: linear-gradient(135deg, rgba(250, 204, 21, 0.25), rgba(251, 191, 36, 0.45));
      color: #78350f;
      border-bottom: 1px solid rgba(251, 191, 36, 0.4);
      padding: 24px 28px;
      display:flex;
      align-items:flex-start;
      gap:16px;
      justify-content:space-between;
    }
    #favoritesModal .modal-header .font-semibold { font-size: 1.15rem; letter-spacing: 0.02em; }
    .favorite-modal-header { gap: 16px; }
    .favorite-header-main { display:flex; flex-direction:column; gap:8px; }
    .favorite-header-row { display:flex; align-items:center; flex-wrap:wrap; gap:12px; }
    .favorite-header-title { font-size: 1.15rem; font-weight: 700; color: #7c2d12; letter-spacing: 0.03em; }
    .favorite-header-filter { display:flex; align-items:center; gap:8px; }
    .favorite-header-filter label { font-size: 0.75rem; text-transform: uppercase; letter-spacing: 0.08em; color: rgba(120, 53, 15, 0.7); }
    .favorite-meta { font-size: 0.78rem; font-weight: 600; color: rgba(120, 53, 15, 0.7); }
    .favorite-modal-body {
      max-height: 72vh;
      display: flex;
      flex-direction: column;
      gap: 18px;
      overflow-y: auto;
      padding: 26px 28px;
      background: linear-gradient(180deg, rgba(255, 250, 235, 0.92), rgba(255, 247, 222, 0.92));
    }
    .favorite-modal-content { display: flex; flex-direction: column; gap: 18px; }
    .favorite-filter-select {
      border-radius: 9999px;
      border: 1px solid rgba(251, 191, 36, 0.65);
      background: linear-gradient(135deg, rgba(255, 248, 225, 0.95), rgba(253, 224, 71, 0.85));
      padding: 10px 18px;
      font-size: 0.85rem;
      font-weight: 700;
      color: #92400e;
      box-shadow: 0 12px 24px rgba(217, 119, 6, 0.2);
      min-width: 180px;
    }
    .favorite-filter-select option { color: #7c2d12; }
    .favorite-filter-select:focus {
      outline: none;
      border-color: rgba(217, 119, 6, 0.9);
      box-shadow: 0 0 0 3px rgba(245, 158, 11, 0.35);
    }
    .favorite-grid-container { flex: 1; min-height: 0; overflow: visible; padding-right: 0; }
    .favorite-grid { display: grid; grid-template-columns: repeat(1, minmax(0, 1fr)); gap: 16px; align-items: stretch; }
    @media (min-width: 768px) {
      .favorite-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    }
    .favorite-grid[role="list"] { list-style: none; margin: 0; padding: 0; }
    .favorite-card {
      position: relative;
      border: 1px solid rgba(251, 191, 36, 0.35);
      border-radius: 20px;
      background: linear-gradient(135deg, rgba(255, 251, 235, 0.96), rgba(254, 240, 138, 0.85));
      padding: 18px;
      box-shadow: 0 18px 36px rgba(217, 119, 6, 0.18);
      display: flex;
      flex-direction: column;
      gap: 12px;
      min-height: 0;
      overflow: hidden;
      isolation: isolate;
    }
    .favorite-card-header { display: flex; flex-direction: column; gap: 12px; z-index: 1; }
    .favorite-card-title-row { display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; }
    .favorite-card-title { font-weight: 700; color: #78350f; font-size: 1.02rem; letter-spacing: 0.02em; }
    .favorite-card-chip {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      padding: 6px 12px;
      border-radius: 9999px;
      border: 1px solid rgba(217, 119, 6, 0.45);
      background: rgba(253, 224, 71, 0.2);
      font-size: 0.68rem;
      font-weight: 700;
      color: #92400e;
      letter-spacing: 0.08em;
      text-transform: uppercase;
    }
    .favorite-card-meta { display: flex; flex-wrap: wrap; gap: 6px; font-size: 0.72rem; color: #7c2d12; letter-spacing: 0.04em; text-transform: uppercase; }
    .favorite-card-meta span { padding: 4px 8px; border-radius: 9999px; background: rgba(251, 191, 36, 0.25); color: #92400e; font-weight: 600; }
    .favorite-card-body { flex: 1; font-size: 0.85rem; color: #6b3b0f; display: flex; flex-direction: column; gap: 8px; z-index: 1; line-height: 1.55; }
    .favorite-card-body .favorite-address { font-size: 0.74rem; letter-spacing: 0.03em; text-transform: uppercase; color: rgba(120, 53, 15, 0.6); }
    .favorite-card-note { font-size: 0.78rem; color: #7c2d12; background: rgba(252, 211, 77, 0.22); border-left: 3px solid rgba(217, 119, 6, 0.35); padding: 8px 12px; border-radius: 12px; }
    .favorite-card-footer { display: flex; align-items: center; justify-content: flex-end; gap: 12px; flex-wrap: wrap; z-index: 1; margin-top: auto; }
    .favorite-card-action-buttons { display: flex; gap: 10px; flex-wrap: wrap; justify-content: flex-end; }
    .favorite-start-btn {
      border-radius: 9999px;
      padding: 10px 20px;
      border: 1px solid rgba(245, 158, 11, 0.55);
      background: linear-gradient(135deg, rgba(253, 224, 71, 0.95), rgba(249, 168, 37, 0.95));
      color: #7c2d12;
      font-weight: 700;
      font-size: 0.82rem;
      letter-spacing: 0.02em;
      transition: transform .18s ease, box-shadow .18s ease;
      box-shadow: 0 18px 36px rgba(217, 119, 6, 0.26);
    }
    .favorite-start-btn:hover { transform: translateY(-1px); box-shadow: 0 22px 44px rgba(217, 119, 6, 0.3); }
    .favorite-remove-btn {
      border-radius: 9999px;
      padding: 10px 18px;
      border: 1px solid rgba(248, 113, 113, 0.6);
      background: linear-gradient(135deg, rgba(254, 226, 226, 0.95), rgba(248, 113, 113, 0.92));
      color: #7f1d1d;
      font-weight: 700;
      font-size: 0.8rem;
      letter-spacing: 0.02em;
      transition: transform .18s ease, box-shadow .18s ease;
      box-shadow: 0 18px 34px rgba(248, 113, 113, 0.28);
    }
    .favorite-remove-btn:hover { transform: translateY(-1px); box-shadow: 0 22px 38px rgba(248, 113, 113, 0.32); }
    .favorite-indicator {
      display: inline-flex;
      align-items: center;
      gap: 4px;
      font-size: 0.78rem;
      font-weight: 700;
      color: #92400e;
      background: linear-gradient(135deg, #fef08a, #facc15);
      border: 1px solid rgba(251, 191, 36, 0.7);
      border-radius: 9999px;
      padding: 6px 12px;
      letter-spacing: 0.08em;
      text-transform: uppercase;
      box-shadow: 0 8px 18px rgba(251, 191, 36, 0.28);
    }
    .favorite-indicator[data-state="off"] { opacity: 0.32; }
    #confirmModalCard { border: 1px solid rgba(226, 232, 240, 0.7); transition: transform .2s ease, box-shadow .2s ease; }
    #confirmModalCard[data-tone="default"] #confirmTitle { color: #1f2937; }
    #confirmModalCard[data-tone="default"] #confirmMessage { color: #475569; }
    .confirm-btn {
      border-radius: 9999px;
      padding: 10px 18px;
      font-size: 0.88rem;
      font-weight: 600;
      transition: transform .15s ease, box-shadow .15s ease, background .15s ease;
    }
    .confirm-btn:focus { outline: none; box-shadow: 0 0 0 3px rgba(148, 163, 184, 0.35); }
    .confirm-btn-cancel {
      color: #475569;
      background: #ffffff;
      border: 1px solid rgba(203, 213, 225, 0.9);
      box-shadow: 0 8px 18px rgba(148, 163, 184, 0.22);
    }
    .confirm-btn-cancel:hover { background: #f1f5f9; transform: translateY(-1px); }
    .confirm-btn-accept {
      color: #ffffff;
      border: 1px solid rgba(16, 185, 129, 0.75);
      background: linear-gradient(135deg, #34d399, #059669);
      box-shadow: 0 16px 32px rgba(5, 150, 105, 0.35);
    }
    .confirm-btn-accept:hover { transform: translateY(-1px); box-shadow: 0 20px 40px rgba(5, 150, 105, 0.45); }
    #confirmModalCard[data-tone="danger"] {
      background: linear-gradient(135deg, rgba(254, 226, 226, 0.98), rgba(248, 113, 113, 0.92));
      border: 1px solid rgba(248, 113, 113, 0.6);
      box-shadow: 0 28px 56px rgba(220, 38, 38, 0.38);
    }
    #confirmModalCard[data-tone="danger"] #confirmTitle { color: #7f1d1d; }
    #confirmModalCard[data-tone="danger"] #confirmMessage { color: #7f1d1d; }
    #confirmModalCard[data-tone="danger"] .confirm-btn-cancel {
      color: #7f1d1d;
      background: rgba(254, 226, 226, 0.9);
      border-color: rgba(248, 113, 113, 0.55);
      box-shadow: 0 12px 26px rgba(248, 113, 113, 0.35);
    }
    #confirmModalCard[data-tone="danger"] .confirm-btn-cancel:hover { background: rgba(254, 202, 202, 0.95); }
    #confirmModalCard[data-tone="danger"] .confirm-btn-accept {
      background: linear-gradient(135deg, #ef4444, #dc2626);
      border-color: rgba(220, 38, 38, 0.7);
      box-shadow: 0 18px 38px rgba(220, 38, 38, 0.45);
    }
    #confirmModalCard[data-tone="danger"] .confirm-btn-accept:hover { box-shadow: 0 24px 48px rgba(220, 38, 38, 0.5); }
    .step-item { padding:8px; border-radius:8px; border:1px solid #f1f5f9; margin-bottom:8px; }
    .max-list-height { max-height: 32vh; overflow-y:auto; }
    .hidden { display: none; }
    .guest-hidden { display: none !important; }
    .form-section { display: flex; flex-direction: column; gap: 14px; }
    .form-field { display: flex; flex-direction: column; gap: 6px; }
    .form-label { font-size: 0.75rem; font-weight: 600; text-transform: uppercase; color: #475569; letter-spacing: 0.08em; }
    .form-input, input.readonly { border-radius: 14px; border: 1px solid rgba(148, 163, 184, 0.35); background: linear-gradient(135deg, #f8fafc, #ffffff); padding: 10px 14px; font-size: 0.9rem; color: #0f172a; transition: border .2s ease, box-shadow .2s ease, background .2s ease; width: 100%; }
    .form-input:focus, input.readonly:focus { outline: none; border-color: rgba(14, 165, 233, 0.6); box-shadow: 0 0 0 3px rgba(14, 165, 233, 0.18); background: #ffffff; }
    .form-input-error { border-color: rgba(248, 113, 113, 0.8) !important; box-shadow: 0 0 0 3px rgba(248, 113, 113, 0.2) !important; background: #fff1f2 !important; }
    .password-field { position: relative; display: flex; align-items: center; }
    .password-field .form-input { padding-right: 46px; }
    .password-toggle { position: absolute; right: 10px; border: none; background: rgba(148, 163, 184, 0.12); color: #475569; width: 32px; height: 32px; border-radius: 9999px; display: inline-flex; align-items: center; justify-content: center; cursor: pointer; transition: background .2s ease, color .2s ease, transform .2s ease; }
    .password-toggle:hover { background: rgba(148, 163, 184, 0.24); color: #0f172a; transform: translateY(-1px); }
    .password-toggle:focus { outline: none; box-shadow: 0 0 0 2px rgba(14, 165, 233, 0.35); }
    .password-toggle i { font-size: 1.15rem; line-height: 1; }
    .form-hint { font-size: 0.72rem; color: #64748b; line-height: 1.4; }
    .phone-input { display: flex; gap: 8px; align-items: stretch; }
    .phone-input-select { min-width: 110px; border-radius: 12px; border: 1px solid rgba(148, 163, 184, 0.35); background: #ffffff; padding: 6px 10px; font-size: 0.78rem; font-weight: 600; color: #0f172a; box-shadow: 0 12px 24px rgba(14, 165, 233, 0.18); }
    .phone-input-select:focus { outline: none; border-color: rgba(16, 185, 129, 0.6); box-shadow: 0 0 0 3px rgba(16, 185, 129, 0.2); }
    .phone-input .form-input, .phone-input input.readonly { width: 100%; }
    .phone-input-field { flex: 1; }
    @media (max-width: 640px) {
      .phone-input { flex-direction: column; }
      .phone-input-select { width: 100%; }
    }
    .live-on { background: #d1fae5; color: #065f46; border: 1px solid #10b981; }
    .live-off { background: #fef3c7; color: #92400e; border: 1px solid #f59e0b; }
    #profileModal { padding: 24px; }
    #profileModal .modal { width: 960px; max-width: 960px; height: 640px; max-height: 85vh; background: #ffffff; border: 1px solid #e2e8f0; border-radius: 20px; display: flex; flex-direction: column; overflow: hidden; }
    .profile-modal-header { padding: 24px 28px; border-bottom: 1px solid rgba(148, 163, 184, 0.18); background: linear-gradient(180deg, rgba(255,255,255,0.98), rgba(241,245,249,0.9)); display: flex; align-items: flex-start; justify-content: space-between; gap: 16px; }
    .profile-modal-heading { display: flex; flex-direction: column; gap: 6px; }
    .profile-modal-title { font-size: 1.35rem; font-weight: 700; color: #0f172a; letter-spacing: 0.01em; }
    .profile-modal-description { font-size: 0.9rem; color: #475569; line-height: 1.5; }
    .profile-modal-body { flex: 1; display: flex; background: #f8fafc; min-height: 0; }
    .profile-shell { flex: 1; display: flex; min-height: 0; }
    .profile-nav { width: 260px; flex-shrink: 0; display: flex; flex-direction: column; gap: 16px; padding: 28px 24px; background: #f1f5f9; border-right: 1px solid #e2e8f0; overflow-y: auto; }
    .profile-nav-list { display: flex; flex-direction: column; gap: 10px; }
    .profile-tab { display: flex; align-items: center; gap: 12px; padding: 12px 16px; border-radius: 14px; border: 1px solid transparent; background: transparent; font-size: 0.86rem; font-weight: 600; color: #0f172a; cursor: pointer; text-align: left; transition: background .2s ease, color .2s ease, border .2s ease, box-shadow .2s ease; }
    .profile-tab:hover { background: rgba(255, 255, 255, 0.92); border-color: rgba(148, 163, 184, 0.45); }
    .profile-tab.profile-tab-active { background: #ffffff; border-color: rgba(14, 165, 233, 0.45); color: #0f172a; box-shadow: 0 12px 22px rgba(14, 165, 233, 0.16); }
    .profile-tab-icon { width: 36px; height: 36px; border-radius: 12px; display: inline-flex; align-items: center; justify-content: center; background: rgba(14, 165, 233, 0.12); color: #0284c7; font-size: 1rem; }
    .profile-tab-title { font-weight: 600; letter-spacing: 0.01em; }
    .profile-content { flex: 1; min-width: 0; display: flex; flex-direction: column; background: #ffffff; overflow: hidden; }
    .profile-pane { flex: 1; display: flex; flex-direction: column; min-height: 0; }
    .profile-pane.hidden { display: none; }
    .profile-pane-header { padding: 24px 28px; border-bottom: 1px solid rgba(148, 163, 184, 0.16); background: linear-gradient(180deg, rgba(255,255,255,0.97), rgba(244,247,250,0.92)); display: flex; align-items: flex-start; justify-content: space-between; gap: 16px; }
    .profile-pane-heading { display: flex; flex-direction: column; gap: 6px; }
    .profile-pane-title { font-size: 1.15rem; font-weight: 600; color: #0f172a; letter-spacing: 0.01em; }
    .profile-pane-description { font-size: 0.88rem; color: #475569; line-height: 1.45; max-width: 520px; }
    .profile-pane-meta { font-size: 0.75rem; letter-spacing: 0.08em; text-transform: uppercase; color: #64748b; align-self: center; }
    .profile-pane-body { flex: 1; padding: 24px 28px; background: #ffffff; overflow-y: auto; display: flex; flex-direction: column; gap: 18px; }
    .profile-tiles { display: flex; flex-direction: column; gap: 14px; }
    .profile-tile { display: flex; align-items: center; gap: 16px; justify-content: space-between; padding: 16px 18px; border-radius: 18px; border: 1px solid #e2e8f0; background: #f8fafc; box-shadow: none; }
    .profile-tile-info { display: flex; flex-direction: column; gap: 6px; color: #0f172a; }
    .profile-tile-title { font-weight: 600; font-size: 0.95rem; letter-spacing: 0.01em; }
    .profile-tile-description { font-size: 0.82rem; color: #475569; line-height: 1.4; max-width: 520px; }
    .profile-tile-actions { display: flex; gap: 10px; flex-wrap: wrap; }
    .profile-button { border-radius: 9999px; padding: 9px 18px; font-size: 0.8rem; font-weight: 600; letter-spacing: 0.01em; transition: transform .18s ease, box-shadow .18s ease, filter .18s ease; cursor: pointer; border: 1px solid transparent; }
    .profile-button:hover { transform: translateY(-1px); filter: brightness(1.02); }
    .profile-button:disabled { opacity: 0.6; cursor: not-allowed; box-shadow: none; transform: none; }
    .profile-button-danger { background: #dc2626; color: #fef2f2; border-color: #b91c1c; box-shadow: 0 14px 28px rgba(220, 38, 38, 0.25); }
    .profile-button-danger:hover { filter: brightness(1.05); }
    .profile-button-primary { background: #0f766e; color: #ecfdf5; border-color: #0d9488; box-shadow: 0 14px 28px rgba(13, 148, 136, 0.28); }
    .profile-button-primary:hover { filter: brightness(1.05); }
    .profile-info-note { font-size: 0.78rem; color: #64748b; background: rgba(226, 232, 240, 0.5); border-radius: 14px; padding: 10px 14px; }
    .profile-feedback { font-size: 0.78rem; padding: 10px 12px; border-radius: 12px; border: 1px solid transparent; background: rgba(241, 245, 249, 0.7); }
    .profile-feedback.hidden { display: none; }
    @media (max-width: 960px) {
      #profileModal { align-items: flex-start; padding: 16px; }
      #profileModal .modal { width: 100%; max-width: 100%; height: auto; max-height: calc(100vh - 32px); }
      .profile-modal-body { flex-direction: column; }
      .profile-shell { flex-direction: column; }
      .profile-nav { width: 100%; border-right: none; border-bottom: 1px solid #e2e8f0; padding: 18px 16px; flex-direction: row; flex-wrap: nowrap; gap: 10px; overflow-x: auto; overflow-y: hidden; }
      .profile-nav::-webkit-scrollbar { display: none; }
      .profile-nav-list { flex-direction: row; flex-wrap: nowrap; gap: 10px; width: auto; }
      .profile-tab { flex: 0 0 auto; }
      .profile-pane-header { padding: 20px 18px; }
      .profile-pane-body { padding: 20px 18px; }
    }
    @media (max-width: 768px) {
      #profileModal .modal { max-height: calc(100vh - 24px); }
      .profile-modal-header { padding: 20px 18px; flex-direction: column; align-items: stretch; gap: 12px; }
      .profile-modal-header .modal-close-btn { align-self: flex-end; }
      .profile-pane-header { padding: 18px 16px; }
      .profile-pane-body { padding: 18px 16px; }
      .profile-pane-description { max-width: none; }
    }
    @media (max-width: 640px) {
      #profileModal { padding: 0; }
      #profileModal .modal { border-radius: 0; max-height: 100vh; height: 100vh; }
      .profile-modal-body { background: #ffffff; }
      .profile-nav { padding: 16px 14px; border-bottom: 1px solid #e2e8f0; }
      .profile-content { flex: 1; }
      .profile-pane-body { padding-bottom: 24px; }
    }
    .share-contact-list { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 14px; }
    .share-contact-item { display: flex; flex-direction: column; gap: 12px; }
    .share-contact-card { display: flex; align-items: center; gap: 16px; border-radius: 18px; border: 1px solid rgba(148, 163, 184, 0.2); background: linear-gradient(135deg, rgba(240, 249, 255, 0.92), rgba(224, 242, 254, 0.92)); padding: 14px 16px; box-shadow: 0 16px 30px rgba(148, 163, 184, 0.18); }
    .share-contact-avatar { width: 46px; height: 46px; border-radius: 14px; display: inline-flex; align-items: center; justify-content: center; background: linear-gradient(135deg, #22d3ee, #0ea5e9); color: white; font-weight: 700; font-size: 1.1rem; letter-spacing: 0.03em; }
    .share-contact-info { flex: 1; display: flex; flex-direction: column; gap: 4px; }
    .share-contact-name { font-size: 0.95rem; font-weight: 600; color: #0f172a; }
    .share-contact-meta { font-size: 0.78rem; color: #475569; display: flex; flex-wrap: wrap; gap: 8px; }
    .share-contact-meta span { display: inline-flex; align-items: center; gap: 4px; padding: 4px 8px; border-radius: 9999px; background: rgba(15, 118, 110, 0.1); color: #0f766e; font-weight: 600; font-size: 0.7rem; letter-spacing: 0.06em; text-transform: uppercase; }
    .share-contact-email { font-size: 0.78rem; color: #64748b; word-break: break-word; }
    .share-contact-actions { display: flex; align-items: center; gap: 10px; }
    .share-contact-action { border-radius: 9999px; padding: 8px 14px; font-size: 0.75rem; font-weight: 600; border: 1px solid rgba(59, 130, 246, 0.35); background: rgba(191, 219, 254, 0.7); color: #1d4ed8; cursor: pointer; transition: transform .18s ease, box-shadow .18s ease; }
    .share-contact-action:hover { transform: translateY(-1px); box-shadow: 0 12px 22px rgba(59, 130, 246, 0.25); }
    .share-contact-remove { border-radius: 9999px; padding: 8px 14px; font-size: 0.75rem; font-weight: 600; border: 1px solid rgba(248, 113, 113, 0.45); background: rgba(254, 226, 226, 0.85); color: #b91c1c; cursor: pointer; transition: transform .18s ease, box-shadow .18s ease; }
    .share-contact-remove:hover { transform: translateY(-1px); box-shadow: 0 12px 22px rgba(248, 113, 113, 0.25); }
    .share-contact-edit { border: 1px dashed rgba(148, 163, 184, 0.5); border-radius: 16px; background: rgba(248, 250, 252, 0.9); padding: 14px 16px; display: flex; flex-direction: column; gap: 12px; }
    .share-contact-edit.hidden { display: none; }
    .share-contact-edit label { font-size: 0.75rem; font-weight: 600; text-transform: uppercase; color: #475569; letter-spacing: 0.06em; }
    .share-contact-edit-input { border-radius: 12px; border: 1px solid rgba(148, 163, 184, 0.4); padding: 10px 14px; font-size: 0.9rem; color: #0f172a; background: white; }
    .share-contact-edit-input:focus { outline: none; border-color: rgba(59, 130, 246, 0.55); box-shadow: 0 0 0 3px rgba(59, 130, 246, 0.15); }
    .share-contact-edit-actions { display: flex; justify-content: flex-end; gap: 10px; }
    .share-contact-save { border-radius: 9999px; padding: 8px 16px; font-size: 0.78rem; font-weight: 600; background: linear-gradient(135deg, #bbf7d0, #86efac); color: #14532d; border: 1px solid rgba(34, 197, 94, 0.45); cursor: pointer; box-shadow: 0 12px 22px rgba(34, 197, 94, 0.22); }
    .share-contact-cancel { border-radius: 9999px; padding: 8px 16px; font-size: 0.78rem; font-weight: 600; background: rgba(226, 232, 240, 0.7); color: #475569; border: 1px solid rgba(148, 163, 184, 0.3); cursor: pointer; }
    .share-contact-save:disabled { opacity: 0.6; cursor: not-allowed; box-shadow: none; }
    .share-history-list { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 16px; }
    .share-history-card { border-radius: 20px; border: 1px solid rgba(148, 163, 184, 0.2); background: linear-gradient(135deg, rgba(248, 250, 252, 0.96), rgba(224, 242, 254, 0.92)); padding: 18px 20px; box-shadow: 0 18px 36px rgba(15, 23, 42, 0.12); display: flex; flex-direction: column; gap: 12px; }
    .share-history-title { font-size: 0.95rem; font-weight: 600; color: #0f172a; letter-spacing: 0.01em; }
    .share-history-meta { display: flex; flex-direction: column; gap: 6px; font-size: 0.78rem; color: #475569; }
    .share-history-meta span { display: inline-flex; align-items: center; gap: 6px; padding: 4px 10px; border-radius: 9999px; background: rgba(59, 130, 246, 0.12); color: #1d4ed8; font-weight: 600; letter-spacing: 0.03em; text-transform: none; width: fit-content; }
    .share-history-updated { font-size: 0.78rem; color: #475569; }
    .share-history-actions { display: flex; flex-wrap: wrap; gap: 10px; }
    .share-history-open { border-radius: 9999px; padding: 8px 16px; font-size: 0.75rem; font-weight: 600; background: linear-gradient(135deg, #34d399, #10b981); color: #064e3b; border: 1px solid rgba(34, 197, 94, 0.4); box-shadow: 0 14px 26px rgba(16, 185, 129, 0.28); }
    .share-history-delete { border-radius: 9999px; padding: 8px 16px; font-size: 0.75rem; font-weight: 600; background: rgba(254, 226, 226, 0.85); color: #991b1b; border: 1px solid rgba(248, 113, 113, 0.45); }
    .share-history-warning { font-size: 0.72rem; color: #b45309; letter-spacing: 0.04em; }
    .share-contacts-feedback { font-size: 0.8rem; border-radius: 14px; padding: 10px 14px; border: 1px solid rgba(59, 130, 246, 0.28); background: rgba(191, 219, 254, 0.45); color: #1e3a8a; }
    .share-contacts-feedback.hidden { display: none; }
    .share-contacts-feedback[data-tone="error"] { border-color: rgba(248, 113, 113, 0.45); background: rgba(254, 226, 226, 0.85); color: #991b1b; }
    .share-contacts-feedback[data-tone="success"] { border-color: rgba(16, 185, 129, 0.45); background: rgba(209, 250, 229, 0.7); color: #047857; }
    #shareContactModal .modal { max-width: 420px; border: 1px solid #e2e8f0; background: #ffffff; }
    #shareContactModal .modal-header { background: #ffffff; color: #0f172a; border-bottom: 1px solid #e2e8f0; }
    #shareContactModal .modal-body { background: #ffffff; }
    #accountDeleteModal .modal { max-width: 520px; border: 1px solid #fee2e2; background: #ffffff; color: #0f172a; border-radius: 20px; overflow: hidden; }
    #accountDeleteModal .modal-header { background: transparent; border-bottom: 1px solid #fee2e2; }
    #accountDeleteModal .modal-body { background: transparent; padding: 24px; display: flex; flex-direction: column; gap: 18px; }
    .account-delete-step { display: flex; flex-direction: column; gap: 18px; }
    .account-delete-step.hidden { display: none; }
    .account-delete-summary { font-size: 0.9rem; line-height: 1.6; color: #475569; }
    .account-delete-actions { display: flex; justify-content: flex-end; gap: 10px; flex-wrap: wrap; }
    .account-delete-error { font-size: 0.78rem; color: #b91c1c; background: rgba(248, 113, 113, 0.15); border-radius: 12px; padding: 8px 12px; border: 1px solid rgba(248, 113, 113, 0.35); }
    .account-delete-btn { border-radius: 9999px; padding: 9px 18px; font-size: 0.8rem; font-weight: 600; letter-spacing: 0.01em; border: 1px solid #e2e8f0; background: #ffffff; color: #1f2937; cursor: pointer; transition: transform .18s ease, box-shadow .18s ease, background .18s ease; }
    .account-delete-btn:hover { transform: translateY(-1px); background: #f8fafc; }
    .account-delete-btn-primary { border-color: rgba(248, 113, 113, 0.6); background: linear-gradient(135deg, #fecaca, #f87171); color: #7f1d1d; box-shadow: 0 16px 34px rgba(248, 113, 113, 0.28); }
    .account-delete-btn-light { border-color: rgba(148, 163, 184, 0.45); background: #ffffff; color: #1f2937; box-shadow: none; }
    .account-delete-btn-danger { border-color: rgba(239, 68, 68, 0.65); background: linear-gradient(135deg, #ef4444, #dc2626); color: #fef2f2; box-shadow: 0 18px 36px rgba(239, 68, 68, 0.28); }
  </style>
  <script>
    window.APP_USER = {{ user_json|default('null')|safe }};
  </script>
</head>
<body class="min-h-screen bg-gradient-to-br from-sky-50 via-white to-emerald-50" data-phone-default-code="{{ phone_code_default }}">
  <div id="chatSidebarBackdrop" class="chat-sidebar-backdrop" aria-hidden="true"></div>
  <div id="chatSidebar" class="chat-sidebar" aria-hidden="true" data-open="0">
    <div class="chat-sidebar-header">
      <div class="chat-sidebar-title">Historial</div>
      <button id="chatSidebarClose" type="button" class="chat-sidebar-close" aria-label="Cerrar historial">✕</button>
    </div>
    <div class="chat-sidebar-tabs">
    </div>
    <div class="chat-sidebar-actions">
      <button type="button" class="chat-new-btn" data-new-chat="sidebar">Nuevo chat</button>
    </div>
    <div id="chatListAssistant" class="chat-sidebar-list" data-list="assistant"></div>
    <div id="chatSidebarEmpty" class="chat-sidebar-empty hidden">Inicia sesión para guardar tus conversaciones.</div>
  </div>
  <div class="max-w-7xl mx-auto p-4 md:p-6">
    <header class="app-header">
      <div class="app-brand">
        <button id="chatSidebarToggle" type="button" class="chat-sidebar-toggle" aria-label="Abrir historial">☰</button>
        <img src="{{ url_for('static', filename='IAPC.png') }}" alt="CartiBot" class="brand-icon" />
        <div class="brand-text">
          <h1 class="brand-name">CartiBot</h1>
          <p class="brand-tagline">Tu compañero inteligente en Cartagena</p>
        </div>
      </div>
      <div class="app-actions">
        <button id="favoritesHeaderBtn" type="button" class="favorite-header-btn hidden" aria-label="Mis rutas favoritas">
          <span class="favorite-header-btn-label">Mis rutas favoritas</span>
          <span class="favorite-header-btn-icon" aria-hidden="true">⭐</span>
        </button>
        <div class="app-user-menu">
          <button id="loginBtnHeader" type="button" aria-haspopup="true" aria-expanded="false">
            <span id="loginBtnLabel">Iniciar sesión</span>
            <svg id="userMenuCaret" class="hidden w-4 h-4 text-slate-400" viewBox="0 0 20 20" fill="currentColor" aria-hidden="true">
              <path fill-rule="evenodd" d="M5.23 7.21a.75.75 0 011.06.02L10 11.207l3.71-3.976a.75.75 0 111.08 1.04l-4.24 4.54a.75.75 0 01-1.08 0l-4.24-4.54a.75.75 0 01.02-1.06z" clip-rule="evenodd" />
            </svg>
          </button>
          <div id="userMenu" class="hidden w-60 rounded-xl border border-slate-200 bg-white shadow-xl overflow-hidden z-[2001]">
            <div class="px-4 py-3 border-b border-slate-100">
              <div id="userMenuGreeting" class="text-sm font-semibold text-slate-700">Hola</div>
              <div id="userMenuEmail" class="text-xs text-slate-400 mt-1"></div>
            </div>
            <a id="profileLink" href="#" class="block px-4 py-2 text-sm text-slate-600 hover:bg-slate-50">Perfil</a>
            <button id="logoutBtn" type="button" class="w-full text-left px-4 py-2 text-sm text-red-600 hover:bg-red-50 border-t border-slate-100">Cerrar sesión</button>
          </div>
        </div>
      </div>
    </header>

    <div class="grid gap-4 lg:grid-cols-[1.6fr,1fr] xl:grid-cols-[1.8fr,1fr]">
      <section class="space-y-4">
        <div class="glass rounded-3xl shadow px-5 py-4">
          <div class="category-filter">
            <div class="category-filter-info">
              <label class="block text-xs font-semibold uppercase tracking-wide text-slate-500" for="category">Categoría</label>
              <p class="text-xs text-slate-500">Filtra las sugerencias por temática específica en Cartagena.</p>
            </div>
            <div class="category-select-wrapper">
              <select id="category" class="category-select">
                <option value="">Todas</option>
                {% for cat in categories %}
                <option value="{{cat}}">{{ cat|capitalize }}</option>
                {% endfor %}
              </select>
            </div>
          </div>
        </div>

        <div class="glass rounded-3xl shadow relative overflow-hidden h-[58vh] md:h-[66vh]">
          <div class="absolute inset-0">
            <div id="map" class="h-full w-full"></div>
          </div>
          <div class="map-action-group">
            <button id="locateBtn" type="button" class="map-action-btn">
              <span>📍</span>
              <span class="hidden sm:inline">Mi ubicación</span>
            </button>
            <button id="destinationBtn" type="button" class="map-action-btn hidden">
              <span>🎯</span>
              <span class="hidden sm:inline">Destino</span>
            </button>
          </div>
        </div>

        <div id="myRouteCard" class="glass rounded-3xl shadow p-5 hidden">
          <div class="flex flex-col md:flex-row md:items-start md:justify-between gap-4">
            <div>
              <div class="text-xs font-semibold uppercase tracking-wide text-slate-500">Mi ruta</div>
              <div id="routeTitle" class="text-lg font-semibold text-slate-700">--</div>
              <div id="routeSummarySmall" class="text-xs text-slate-500 mt-1">--</div>
              <div id="routeDurations" class="mode-duration-chips hidden"></div>
            </div>
            <div class="flex flex-wrap gap-2 items-center">
              <button id="liveToggleBtn" type="button" class="rounded-full px-4 py-1.5 text-xs font-semibold live-on">Live: On</button>
              <button id="favoriteRouteBtn" type="button" class="favorite-route-btn hidden" aria-pressed="false">☆ Favorito</button>
              <button id="shareRouteBtn" type="button" class="rounded-full px-4 py-1.5 border border-emerald-300 text-emerald-600 text-xs hidden">Compartir</button>
              <button id="viewRouteBtn" type="button" class="rounded-full px-4 py-1.5 border border-slate-200 bg-white text-xs">Ver ruta</button>
              <button id="cancelRouteCardBtn" type="button" class="rounded-full px-4 py-1.5 border border-red-200 text-red-600 text-xs">Cancelar</button>
            </div>
            <div id="shareStatus" class="text-[11px] text-emerald-700 mt-1 hidden"></div>
          </div>
        </div>
      </section>

      <aside class="flex flex-col gap-4">
        <div class="glass rounded-3xl shadow chat-panel">
          <div class="chat-wrapper">
            <div class="chat-main">
              <div class="chat-main-header">
                <div class="chat-main-headings">
                  <h2 id="chatTitle" class="text-lg font-semibold text-slate-700">Chat inteligente</h2>
                  <p id="chatSubtitle" class="text-xs text-slate-500">Conversación estilo mensajería para planear tu ruta.</p>
                </div>
                <button type="button" class="chat-new-btn hidden md:inline-flex md:w-auto md:px-4 md:py-2 md:text-xs" data-new-chat="header">Nuevo chat</button>
              </div>
              <div id="chat" class="chat-thread flex-1 overflow-y-auto px-5 py-4 bg-white/55" data-context="assistant"></div>
              <div class="px-4 py-3 border-t border-slate-100/70 bg-white/70">
                <form id="form" class="chat-composer">
                  <div class="chat-composer-field">
                    <input id="msg" class="flex-1" placeholder="Escribe tu mensaje..." autocomplete="off" />
                    <button type="submit" class="chat-send" aria-label="Enviar mensaje">➤</button>
                  </div>
                  <button type="button" id="voiceBtn" class="chat-voice" aria-label="Mensaje por voz">🎤</button>
                </form>
              </div>
            </div>
          </div>
        </div>

        <div class="glass rounded-3xl shadow p-5">
          <div class="flex items-center justify-between mb-2">
            <h2 class="text-lg font-semibold text-slate-700">Sugerencias</h2>
            <span class="text-xs text-slate-400">Actualizadas con cada consulta</span>
          </div>
          <ul id="list" class="space-y-3 text-sm max-list-height"></ul>
        </div>

      </aside>
    </div>
  </div>

  <!-- Modal: Login -->
  <div id="loginModal" class="modal-backdrop" aria-hidden="true">
    <div class="modal modal-form-sm">
      <div class="modal-header">
        <div class="font-semibold">Iniciar sesión</div>
        <button id="closeLoginX" type="button" class="modal-close-btn" aria-label="Cerrar">✕</button>
      </div>
      <div class="modal-body">
        <div id="loginError" class="text-sm text-red-600 hidden"></div>
        <div class="form-section">
          <div class="form-field">
            <label class="form-label" for="loginEmail">Correo</label>
            <input id="loginEmail" class="form-input" type="email" autocomplete="email" placeholder="correo@ejemplo.com" />
          </div>
          <div class="form-field">
            <label class="form-label" for="loginPassword">Contraseña</label>
            <div class="password-field">
              <input id="loginPassword" type="password" class="form-input" autocomplete="current-password" placeholder="••••••••" />
              <button id="loginPasswordToggle" type="button" class="password-toggle" aria-label="Mostrar contraseña" aria-pressed="false"><i class="bx bx-show" aria-hidden="true"></i></button>
            </div>
          </div>
        </div>
        <div class="mt-4 text-sm">
          ¿No tienes cuenta? <a href="#" id="toSignupLink" class="text-emerald-600">Crear cuenta</a>
        </div>
      </div>
      <div class="modal-footer">
        <button id="loginSubmitBtn" type="button" class="btn-soft btn-soft-primary">Entrar</button>
      </div>
    </div>
  </div>

  <!-- Modal: Signup (2 pasos) -->
  <div id="signupModal" class="modal-backdrop" aria-hidden="true">
    <div class="modal modal-form-md">
      <div class="modal-header">
        <div id="signupTitle" class="font-semibold">Crear cuenta</div>
        <button id="closeSignupX" type="button" class="modal-close-btn" aria-label="Cerrar">✕</button>
      </div>
      <div class="modal-body">
        <div id="signupError" class="text-sm text-red-600 hidden"></div>

        <div id="signupStep1" class="form-section">
          <div class="form-field">
            <label class="form-label" for="su_name">Nombre completo</label>
            <input id="su_name" class="form-input" placeholder="Ej: Juan Pérez" autocomplete="off" spellcheck="false" />
          </div>
          <div class="form-field">
            <label class="form-label" for="su_dob">Fecha de nacimiento</label>
            <input id="su_dob" type="date" class="form-input" autocomplete="off" />
          </div>
          <div class="form-field">
            <label class="form-label" for="su_email">Correo</label>
            <input id="su_email" class="form-input" autocomplete="off" autocapitalize="none" spellcheck="false" placeholder="correo@ejemplo.com" />
          </div>
          <div class="form-field">
            <label class="form-label" for="su_phone">Teléfono</label>
            <div class="phone-input">
              <select id="su_phone_code" class="phone-input-select" data-default-code="{{ phone_code_default }}">
                {% for item in phone_codes %}
                <option value="{{ item.code }}" {% if item.code == phone_code_default %}selected{% endif %}>{{ item.abbr }} {{ item.code }}</option>
                {% endfor %}
              </select>
              <input id="su_phone" class="form-input phone-input-field" placeholder="300 123 4567" inputmode="tel" autocomplete="off" autocapitalize="off" spellcheck="false" data-phone-code-select="su_phone_code" />
          </div>
        </div>
        <div class="form-field">
          <label class="form-label" for="su_password">Contraseña</label>
          <div class="password-field">
              <input id="su_password" type="password" class="form-input" autocomplete="new-password" placeholder="Mínimo 8 caracteres" />
              <button id="signupPasswordToggle" type="button" class="password-toggle" aria-label="Mostrar contraseña" aria-pressed="false"><i class="bx bx-show" aria-hidden="true"></i></button>
            </div>
            <p class="form-hint">Debe incluir mayúsculas, minúsculas y números para mayor seguridad.</p>
          </div>
        </div>

        <div id="signupStep2" class="form-section hidden">
          <div class="text-sm text-slate-600">¿Deseas compartir tus rutas con alguien?</div>
          <label class="flex items-center gap-3 text-sm text-slate-700">
            <input id="su_share_toggle" type="checkbox" class="h-4 w-4" />
            <span>Compartir rutas (opcional)</span>
          </label>

          <div id="su_share_fields" class="form-section hidden">
            <div class="form-field">
              <label class="form-label" for="su_share_name">Nombre del contacto</label>
              <input id="su_share_name" class="form-input" autocomplete="off" spellcheck="false" placeholder="Ej: Mamá" />
            </div>
            <div class="form-field">
              <label class="form-label" for="su_share_email">Correo (opcional)</label>
              <input id="su_share_email" class="form-input" autocomplete="off" autocapitalize="none" spellcheck="false" placeholder="correo@ejemplo.com" />
            </div>
            <div class="form-field">
              <label class="form-label" for="su_share_phone">Teléfono (obligatorio si compartes)</label>
              <div class="phone-input">
                <select id="su_share_phone_code" class="phone-input-select" data-default-code="{{ phone_code_default }}">
                  {% for item in phone_codes %}
                  <option value="{{ item.code }}" {% if item.code == phone_code_default %}selected{% endif %}>{{ item.abbr }} {{ item.code }}</option>
                  {% endfor %}
                </select>
                <input id="su_share_phone" class="form-input phone-input-field" placeholder="300 123 4567" inputmode="tel" autocomplete="off" autocapitalize="off" spellcheck="false" data-phone-code-select="su_share_phone_code" />
              </div>
            </div>
            <p class="form-hint">Al activar compartir, enviaremos un código de 6 dígitos al teléfono proporcionado para verificarlo.</p>
          </div>
        </div>
      </div>
      <div class="modal-footer">
        <button id="signupBackBtn" type="button" class="btn-soft btn-soft-muted">Atrás</button>
        <button id="signupNextBtn" type="button" class="btn-soft btn-soft-primary">Siguiente</button>
      </div>
    </div>
  </div>

  <!-- Modal: Verify share code -->
  <div id="verifyModal" class="modal-backdrop" aria-hidden="true">
    <div class="modal">
      <div class="modal-header">
        <div class="font-semibold">Verificar número de compartir</div>
        <button id="closeVerifyX" type="button" class="modal-close-btn" aria-label="Cerrar">✕</button>
      </div>
      <div class="modal-body">
        <div id="verifyError" class="text-sm text-red-600 hidden"></div>
        <p class="text-sm text-slate-700">Hemos enviado un código de 6 dígitos al número del contacto. Introdúcelo aquí para finalizar la creación de la cuenta.</p>
        <div class="form-field mt-3">
          <label class="form-label" for="verifyCodeInput">Código (6 dígitos)</label>
          <input id="verifyCodeInput" class="form-input" maxlength="6" inputmode="numeric" autocomplete="one-time-code" placeholder="000000" />
        </div>
      </div>
      <div class="modal-footer">
        <button id="resendCodeBtn" type="button" class="btn-soft btn-soft-muted">Reenviar código</button>
        <button id="verifySubmitBtn" type="button" class="btn-soft btn-soft-primary">Verificar</button>
      </div>
    </div>
  </div>

  <!-- Modal: Perfil de usuario -->
  <div id="profileModal" class="modal-backdrop" aria-hidden="true">
    <div class="modal profile-modal">
      <header class="profile-modal-header">
        <div class="profile-modal-heading">
          <h2 class="profile-modal-title">Perfil y preferencias</h2>
        </div>
        <button id="closeProfileX" type="button" class="modal-close-btn" aria-label="Cerrar">✕</button>
      </header>
      <div class="profile-modal-body">
        <div class="profile-shell">
          <nav class="profile-nav" role="tablist" aria-label="Secciones de perfil">
            <div class="profile-nav-list">
              <button type="button" class="profile-tab profile-tab-active" data-tab="general">
                <span class="profile-tab-icon">⚙️</span>
                <span class="profile-tab-title">General</span>
              </button>
              <button type="button" class="profile-tab" data-tab="share">
                <span class="profile-tab-icon">🤝</span>
                <span class="profile-tab-title">Compartir</span>
              </button>
              <button type="button" class="profile-tab" data-tab="history">
                <span class="profile-tab-icon">🗂️</span>
                <span class="profile-tab-title">Historial</span>
              </button>
              <button type="button" class="profile-tab" data-tab="account">
                <span class="profile-tab-icon">👤</span>
                <span class="profile-tab-title">Cuenta</span>
              </button>
            </div>
          </nav>
          <div class="profile-content">
            <section id="profileTabGeneral" class="profile-pane">
              <header class="profile-pane-header">
                <div class="profile-pane-heading">
                  <h3 class="profile-pane-title">General</h3>
                </div>
              </header>
              <div class="profile-pane-body">
                <div class="profile-tiles">
                  <article class="profile-tile">
                    <div class="profile-tile-info">
                      <h4 class="profile-tile-title">Borrar chat</h4>
                      <p class="profile-tile-description">Elimina todas tus conversaciones guardadas.</p>
                    </div>
                    <div class="profile-tile-actions">
                      <button id="deleteAllChatsBtn" type="button" class="profile-button profile-button-danger">Eliminar todo</button>
                    </div>
                  </article>
                  <article class="profile-tile">
                    <div class="profile-tile-info">
                      <h4 class="profile-tile-title">Borrar chat · rutas compartidas</h4>
                      <p class="profile-tile-description">Cierra las rutas compartidas y elimina sus mensajes.</p>
                    </div>
                    <div class="profile-tile-actions">
                      <button id="deleteAllShareChatsBtn" type="button" class="profile-button profile-button-danger">Eliminar todo</button>
                    </div>
                  </article>
                </div>
                <div id="profileGeneralFeedback" class="profile-feedback text-slate-500 hidden"></div>
              </div>
            </section>
            <section id="profileTabShare" class="profile-pane hidden">
              <header class="profile-pane-header">
                <div class="profile-pane-heading">
                  <h3 class="profile-pane-title">Compartir</h3>
                  <p class="profile-pane-description">Puedes registrar mas contactos para compartir tus rutas en tiempo real.</p>
                </div>
                <div class="profile-pane-meta">Máximo 3 contactos</div>
              </header>
              <div class="profile-pane-body">
                <div id="shareContactsFeedback" class="share-contacts-feedback hidden"></div>
                <div id="shareContactsEmpty" class="profile-info-note hidden">Aún no agregas contactos para compartir tus recorridos.</div>
                <ul id="shareContactsList" class="share-contact-list"></ul>
                <div class="profile-tile-actions">
                  <button id="addShareContactBtn" type="button" class="profile-button profile-button-primary">Agregar contacto</button>
                </div>
              </div>
            </section>
            <section id="profileTabHistory" class="profile-pane hidden">
              <header class="profile-pane-header">
                <div class="profile-pane-heading">
                  <h3 class="profile-pane-title">Historial</h3>
                  <p class="profile-pane-description">Historial de las conversaciones de Rutas Compartidas.</p>
                </div>
              </header>
              <div class="profile-pane-body">
                <div id="shareHistoryEmpty" class="profile-info-note hidden">Aún no compartes rutas.</div>
                <ul id="shareHistoryList" class="share-history-list"></ul>
              </div>
            </section>
            <section id="profileTabAccount" class="profile-pane hidden">
              <header class="profile-pane-header">
                <div class="profile-pane-heading">
                  <h3 class="profile-pane-title">Cuenta</h3>
                </div>
              </header>
              <div class="profile-pane-body">
                <div class="profile-tiles">
                  <article class="profile-tile">
                    <div class="profile-tile-info">
                      <h4 class="profile-tile-title">Eliminar cuenta</h4>
                      <p class="profile-tile-description">Borra todos tus datos guardados en CartiBot.</p>
                    </div>
                    <div class="profile-tile-actions">
                      <button id="deleteAccountBtn" type="button" class="profile-button profile-button-danger">Borrar cuenta</button>
                    </div>
                  </article>
                </div>
              </div>
            </section>
          </div>
        </div>
      </div>
    </div>
  </div>
  <!-- Modal: Rutas favoritas -->
  <div id="favoritesModal" class="modal-backdrop" aria-hidden="true">
    <div class="modal favorite-modal">
      <div class="modal-header favorite-modal-header">
        <div class="favorite-header-main">
          <div class="favorite-header-row">
            <div class="favorite-header-title">Mis rutas favoritas</div>
            <div id="favoritesMeta" class="favorite-meta"></div>
            <div class="favorite-header-filter">
              <label for="favoritesFilter" class="sr-only">Filtrar por categoría</label>
              <select id="favoritesFilter" class="favorite-filter-select" aria-label="Filtrar favoritos por categoría">
                <option value="">Todas</option>
              </select>
            </div>
          </div>
        </div>
        <button id="closeFavoritesX" type="button" class="modal-close-btn" aria-label="Cerrar">✕</button>
      </div>
      <div class="modal-body favorite-modal-body">
        <div class="favorite-modal-content">
          <div id="favoritesEmpty" class="text-sm text-slate-500 hidden">Aún no has marcado rutas como favoritas.</div>
          <div id="favoritesListWrapper" class="favorite-grid-container hidden">
            <div id="favoritesList" class="favorite-grid" role="list"></div>
          </div>
        </div>
      </div>
    </div>
  </div>

  <!-- Modal: Agregar contacto de compartir -->
  <div id="shareContactModal" class="modal-backdrop" aria-hidden="true">
    <div class="modal modal-form-sm">
      <div class="modal-header">
        <div class="font-semibold">Nuevo contacto</div>
        <button id="closeShareContactX" type="button" class="modal-close-btn" aria-label="Cerrar">✕</button>
      </div>
      <div class="modal-body">
        <div id="shareContactError" class="text-sm text-red-600 hidden"></div>
        <div class="form-section">
          <div class="form-field">
            <label class="form-label" for="shareContactName">Nombre</label>
            <input id="shareContactName" class="form-input" placeholder="Ej: Mamá" autocomplete="off" spellcheck="false" />
          </div>
          <div class="form-field">
            <label class="form-label" for="shareContactEmail">Correo (opcional)</label>
            <input id="shareContactEmail" class="form-input" placeholder="correo@ejemplo.com" autocomplete="off" autocapitalize="none" spellcheck="false" />
          </div>
          <div class="form-field">
            <label class="form-label" for="shareContactPhone">Teléfono (obligatorio)</label>
            <div class="phone-input">
              <select id="shareContactPhoneCode" class="phone-input-select" data-default-code="{{ phone_code_default }}">
                {% for item in phone_codes %}
                <option value="{{ item.code }}" {% if item.code == phone_code_default %}selected{% endif %}>{{ item.abbr }} {{ item.code }}</option>
                {% endfor %}
              </select>
              <input id="shareContactPhone" class="form-input phone-input-field" placeholder="300 123 4567" inputmode="tel" autocomplete="off" autocapitalize="off" spellcheck="false" data-phone-code-select="shareContactPhoneCode" />
            </div>
          </div>
        </div>
      </div>
      <div class="modal-footer">
        <button id="cancelShareContactBtn" type="button" class="btn-soft btn-soft-muted">Cancelar</button>
        <button id="saveShareContactBtn" type="button" class="btn-soft btn-soft-primary">Guardar</button>
      </div>
    </div>
  </div>

  <!-- Modal: Seleccionar contacto para compartir -->
  <div id="shareSelectModal" class="modal-backdrop" aria-hidden="true">
    <div class="modal">
      <div class="modal-header">
        <div class="font-semibold">Elegir contacto</div>
        <button id="closeShareSelectX" type="button" class="modal-close-btn" aria-label="Cerrar">✕</button>
      </div>
      <div class="modal-body">
        <p class="text-sm text-slate-600">Selecciona a quién deseas enviar esta ruta.</p>
        <div id="shareSelectList" class="space-y-2 mt-3"></div>
      </div>
      <div class="modal-footer">
        <button id="cancelShareSelectBtn" type="button" class="btn-soft btn-soft-muted">Cancelar</button>
      </div>
    </div>
  </div>

  <div id="accountDeleteModal" class="modal-backdrop" aria-hidden="true">
    <div class="modal account-delete-modal">
      <div class="modal-header">
        <div class="font-semibold">Eliminar cuenta</div>
        <button id="closeAccountDeleteX" type="button" class="modal-close-btn" aria-label="Cerrar">✕</button>
      </div>
      <div class="modal-body">
        <div id="accountDeleteStep1" class="account-delete-step">
          <p class="account-delete-summary">Estás a punto de borrar tu cuenta y toda la información asociada: chats personales, rutas favoritas, contactos, historial compartido y sesiones activas. Esta acción no se puede deshacer.</p>
          <div class="form-field">
            <label class="form-label" for="accountDeletePassword">Confirma tu contraseña</label>
            <div class="password-field">
              <input id="accountDeletePassword" type="password" class="form-input" placeholder="Ingresa tu contraseña" autocomplete="current-password" />
              <button id="accountDeletePasswordToggle" type="button" class="password-toggle" aria-label="Mostrar contraseña" aria-pressed="false"><i class="bx bx-show" aria-hidden="true"></i></button>
            </div>
            <p class="form-hint">Por seguridad necesitamos verificar que eres el propietario de la cuenta.</p>
          </div>
          <div class="account-delete-actions">
            <button id="accountDeleteCancel" type="button" class="account-delete-btn account-delete-btn-light">Cancelar</button>
            <button id="accountDeleteContinue" type="button" class="account-delete-btn account-delete-btn-primary">Eliminar cuenta</button>
          </div>
        </div>
        <div id="accountDeleteError" class="account-delete-error hidden"></div>
      </div>
    </div>
  </div>


  <!-- Modal A: resultado de "Ir aquí" (nuevo cálculo) -->
  <div id="routeModalNew" class="modal-backdrop" aria-hidden="true">
    <div class="modal">
      <div class="modal-header">
        <div style="display:flex;align-items:center;gap:8px;">
          <div id="modalNewTitle" class="font-semibold">Ruta</div>
          <div id="modalNewSmallSummary" class="text-xs text-slate-500"></div>
        </div>
        <div style="display:flex;gap:8px;align-items:center;">
          <button id="closeModalNewX" type="button" class="modal-close-btn" aria-label="Cerrar">✕</button>
        </div>
      </div>
      <div class="modal-body">
        <div id="modalNewSummary" class="mb-3 text-sm text-slate-700">Calculando...</div>
        <div id="modalNewSteps" class="space-y-2"></div>
      </div>
      <div class="modal-footer">
        <button id="cancelRoutePreviewBtn" type="button" class="rounded-xl px-4 py-2 border">Cancelar</button>
        <button id="startRouteBtn" type="button" class="rounded-xl px-4 py-2 bg-emerald-500 text-white">Iniciar ruta</button>
      </div>
    </div>
  </div>

  <!-- Modal B: "Ver ruta" (visualizar ruta guardada) -->
  <div id="routeModalView" class="modal-backdrop">
    <div class="modal">
      <div class="modal-header">
        <div style="display:flex;align-items:center;gap:8px;">
          <div id="modalViewTitle" class="font-semibold">Mi ruta</div>
          <div id="modalViewSmallSummary" class="text-xs text-slate-500"></div>
        </div>
        <div style="display:flex;gap:8px;align-items:center;">
          <button id="closeModalViewX" type="button" class="modal-close-btn" aria-label="Cerrar">✕</button>
        </div>
      </div>
      <div class="modal-body">
        <div id="modalViewSummary" class="mb-3 text-sm text-slate-700">—</div>
        <div id="modalViewSteps" class="space-y-2"></div>
      </div>
    </div>
  </div>

  <div id="confirmModal" class="fixed inset-0 z-[4000] hidden" role="dialog" aria-modal="true" aria-labelledby="confirmMessage">
    <div class="absolute inset-0 bg-slate-900/60 backdrop-blur-sm"></div>
    <div class="relative flex min-h-screen items-center justify-center px-4">
      <div id="confirmModalCard" class="w-full max-w-sm rounded-2xl bg-white p-6 shadow-2xl space-y-4" data-tone="default">
        <h3 id="confirmTitle" class="text-lg font-semibold text-slate-800">Confirma tu acción</h3>
        <p id="confirmMessage" class="text-sm text-slate-600"></p>
        <div class="flex justify-end gap-3 pt-1">
          <button id="confirmCancel" type="button" class="confirm-btn confirm-btn-cancel">Cancelar</button>
          <button id="confirmAccept" type="button" class="confirm-btn confirm-btn-accept">Aceptar</button>
        </div>
      </div>
    </div>
  </div>
  <script>
    /* ---------- Variables y selectores ---------- */
    const loginBtnHeader = document.getElementById('loginBtnHeader');
    const loginBtnLabel = document.getElementById('loginBtnLabel');
    const userMenuCaret = document.getElementById('userMenuCaret');
    const userMenu = document.getElementById('userMenu');
    const userMenuGreeting = document.getElementById('userMenuGreeting');
    const userMenuEmail = document.getElementById('userMenuEmail');
    const logoutBtn = document.getElementById('logoutBtn');
    const profileLink = document.getElementById('profileLink');
    const loginModal = document.getElementById('loginModal');
    const closeLoginX = document.getElementById('closeLoginX');
    const loginSubmitBtn = document.getElementById('loginSubmitBtn');
    const loginEmail = document.getElementById('loginEmail');
    const loginPassword = document.getElementById('loginPassword');
    const loginPasswordToggle = document.getElementById('loginPasswordToggle');
    const toSignupLink = document.getElementById('toSignupLink');
    const loginError = document.getElementById('loginError');
    const favoritesHeaderBtn = document.getElementById('favoritesHeaderBtn');
    const favoritesModal = document.getElementById('favoritesModal');
    const closeFavoritesX = document.getElementById('closeFavoritesX');
    const favoritesList = document.getElementById('favoritesList');
    const favoritesListWrapper = document.getElementById('favoritesListWrapper');
    const favoritesEmpty = document.getElementById('favoritesEmpty');
    const favoritesFilter = document.getElementById('favoritesFilter');
    const favoritesMeta = document.getElementById('favoritesMeta');

    const confirmModal = document.getElementById('confirmModal');
    const confirmModalCard = document.getElementById('confirmModalCard');
    const confirmTitleEl = document.getElementById('confirmTitle');
    const confirmMessageEl = document.getElementById('confirmMessage');
    const confirmAcceptBtn = document.getElementById('confirmAccept');
    const confirmCancelBtn = document.getElementById('confirmCancel');

    const profileModal = document.getElementById('profileModal');
    const closeProfileX = document.getElementById('closeProfileX');
    const profileTabs = Array.from(document.querySelectorAll('#profileModal .profile-tab'));
    const profileTabGeneral = document.getElementById('profileTabGeneral');
    const profileTabShare = document.getElementById('profileTabShare');
    const profileTabHistory = document.getElementById('profileTabHistory');
    const profileTabAccount = document.getElementById('profileTabAccount');
    const profileGeneralFeedback = document.getElementById('profileGeneralFeedback');
    const shareContactsList = document.getElementById('shareContactsList');
    const shareContactsEmpty = document.getElementById('shareContactsEmpty');
    const shareContactsFeedback = document.getElementById('shareContactsFeedback');
    const shareHistoryList = document.getElementById('shareHistoryList');
    const shareHistoryEmpty = document.getElementById('shareHistoryEmpty');
    const addShareContactBtn = document.getElementById('addShareContactBtn');
    const shareContactModal = document.getElementById('shareContactModal');
    const closeShareContactX = document.getElementById('closeShareContactX');
    const cancelShareContactBtn = document.getElementById('cancelShareContactBtn');
    const saveShareContactBtn = document.getElementById('saveShareContactBtn');
    const shareContactNameInput = document.getElementById('shareContactName');
    const shareContactEmailInput = document.getElementById('shareContactEmail');
    const shareContactPhoneInput = document.getElementById('shareContactPhone');
    const shareContactPhoneCodeSelect = document.getElementById('shareContactPhoneCode');
    const shareContactError = document.getElementById('shareContactError');
    const shareSelectModal = document.getElementById('shareSelectModal');
    const closeShareSelectX = document.getElementById('closeShareSelectX');
    const cancelShareSelectBtn = document.getElementById('cancelShareSelectBtn');
    const shareSelectList = document.getElementById('shareSelectList');
    const deleteAllChatsBtn = document.getElementById('deleteAllChatsBtn');
    const deleteAllShareChatsBtn = document.getElementById('deleteAllShareChatsBtn');
    const deleteAccountBtn = document.getElementById('deleteAccountBtn');
    const accountDeleteModal = document.getElementById('accountDeleteModal');
    const closeAccountDeleteX = document.getElementById('closeAccountDeleteX');
    const accountDeletePasswordInput = document.getElementById('accountDeletePassword');
    const accountDeletePasswordToggle = document.getElementById('accountDeletePasswordToggle');
    const accountDeleteStep1 = document.getElementById('accountDeleteStep1');
    const accountDeleteError = document.getElementById('accountDeleteError');
    const accountDeleteCancelBtn = document.getElementById('accountDeleteCancel');
    const accountDeleteContinueBtn = document.getElementById('accountDeleteContinue');

    const signupModal = document.getElementById('signupModal');
    const closeSignupX = document.getElementById('closeSignupX');
    const signupNextBtn = document.getElementById('signupNextBtn');
    const signupBackBtn = document.getElementById('signupBackBtn');
    const signupStep1 = document.getElementById('signupStep1');
    const signupStep2 = document.getElementById('signupStep2');
    const signupError = document.getElementById('signupError');
    const su_name = document.getElementById('su_name');
    const su_dob = document.getElementById('su_dob');
    const su_email = document.getElementById('su_email');
    const su_phone = document.getElementById('su_phone');
    const su_phone_code = document.getElementById('su_phone_code');
    const su_password = document.getElementById('su_password');
    const signupPasswordToggle = document.getElementById('signupPasswordToggle');
    const su_share_toggle = document.getElementById('su_share_toggle');
    const su_share_fields = document.getElementById('su_share_fields');
    const su_share_name = document.getElementById('su_share_name');
    const su_share_email = document.getElementById('su_share_email');
    const su_share_phone = document.getElementById('su_share_phone');
    const su_share_phone_code = document.getElementById('su_share_phone_code');

    const verifyModal = document.getElementById('verifyModal');
    const closeVerifyX = document.getElementById('closeVerifyX');
    const verifySubmitBtn = document.getElementById('verifySubmitBtn');
    const verifyCodeInput = document.getElementById('verifyCodeInput');
    const verifyError = document.getElementById('verifyError');
    const resendCodeBtn = document.getElementById('resendCodeBtn');

    const form = document.getElementById('form');
    const input = document.getElementById('msg');
    const chat = document.getElementById('chat');
    const chatTitleEl = document.getElementById('chatTitle');
    const chatSubtitleEl = document.getElementById('chatSubtitle');
    const chatSidebar = document.getElementById('chatSidebar');
    const chatSidebarBackdrop = document.getElementById('chatSidebarBackdrop');
    const chatSidebarToggle = document.getElementById('chatSidebarToggle');
    const chatSidebarClose = document.getElementById('chatSidebarClose');
    const chatSidebarEmpty = document.getElementById('chatSidebarEmpty');
    const chatListAssistant = document.getElementById('chatListAssistant');
    const chatTabButtons = Array.from(document.querySelectorAll('[data-chat-tab]'));
    const newChatButtons = Array.from(document.querySelectorAll('[data-new-chat]'));
    const list = document.getElementById('list');
    const catSel = document.getElementById('category');
    const locateBtn = document.getElementById('locateBtn');
    const destinationBtn = document.getElementById('destinationBtn');
    const voiceBtn = document.getElementById('voiceBtn');

    // Route card elements
    const myRouteCard = document.getElementById('myRouteCard');
    const routeTitle = document.getElementById('routeTitle');
    const routeSummarySmall = document.getElementById('routeSummarySmall');
    const routeDurations = document.getElementById('routeDurations');
    const viewRouteBtn = document.getElementById('viewRouteBtn');
    const cancelRouteCardBtn = document.getElementById('cancelRouteCardBtn');
    const liveToggleBtn = document.getElementById('liveToggleBtn');
    const favoriteRouteBtn = document.getElementById('favoriteRouteBtn');
    const shareRouteBtn = document.getElementById('shareRouteBtn');
    const shareStatus = document.getElementById('shareStatus');
    if (shareStatus) { shareStatus.dataset.state = 'idle'; }

    const PROFILE_CONFIG = {
      driving: { label: 'Automóvil', summary: 'En automóvil', icon: '🚗', osrmProfile: 'driving' },
      walking: { label: 'Caminando', summary: 'Caminando', icon: '🚶', osrmProfile: 'walking' },
    };
    const MODE_DISPLAY_ORDER = ['driving', 'walking'];
    const LAST_ASSISTANT_CHAT_STORAGE_KEY = 'assistant:lastChatByUser';
    const ACTIVE_CHAT_STATE_STORAGE_KEY = 'assistant:lastActiveChatState';
    const LAST_CHAT_TAB_STORAGE_KEY = 'assistant:lastChatTab';

    let appUser = window.APP_USER || null;
    if (appUser) {
      appUser.authenticated = true;
    }
    let activeShareContactEditor = null;

    const PHONE_CODE_DEFAULT = (document.body && document.body.dataset && document.body.dataset.phoneDefaultCode)
      ? document.body.dataset.phoneDefaultCode
      : '+57';

    const FAVORITE_CATEGORY_KEYWORDS = [
      { value: 'bares', keywords: ['bar', 'bares', 'cantina', 'coctel', 'cocteles', 'cocktail', 'pub'] },
      { value: 'restaurantes', keywords: ['restaurante', 'restaurantes', 'comida', 'food', 'gastronom', 'cocina', 'dinner', 'almuerzo'] },
      { value: 'cafes', keywords: ['cafe', 'cafes', 'cafeteria', 'coffee', 'espresso'] },
      { value: 'postres', keywords: ['postre', 'postres', 'dulce', 'dulces', 'helado', 'heladeria', 'pasteleria', 'reposteria'] },
      { value: 'playas', keywords: ['playa', 'playas', 'beach', 'mar'] },
      { value: 'museos', keywords: ['museo', 'museos', 'museum', 'arte', 'galeria'] },
      { value: 'historia', keywords: ['histori', 'fortaleza', 'muralla', 'monumento', 'patrimonio'] },
      { value: 'compras', keywords: ['compra', 'compras', 'shopping', 'tienda', 'mercado', 'souvenir', 'boutique'] },
      { value: 'parques', keywords: ['parque', 'parques', 'park', 'jardin', 'jardines', 'verde', 'naturaleza'] },
      { value: 'miradores', keywords: ['mirador', 'miradores', 'vista', 'panorama'] },
      { value: 'noche', keywords: ['noche', 'nocturna', 'nightlife', 'discoteca', 'club', 'fiesta'] },
      { value: 'aventura', keywords: ['aventura', 'aventuras', 'tour', 'excursion', 'excursiones', 'experiencia'] },
      { value: 'cultura', keywords: ['cultura', 'cultural', 'teatro', 'musica', 'musical', 'festival', 'evento'] },
      { value: 'familia', keywords: ['familia', 'familiar', 'nino', 'nina', 'ninos', 'ninas', 'kids', 'infantil'] },
      { value: 'romance', keywords: ['romant', 'pareja', 'amor'] },
      { value: 'bienestar', keywords: ['bienestar', 'spa', 'relaj', 'wellness', 'masaje'] },
      { value: 'deportes', keywords: ['deporte', 'deportes', 'sport', 'fitness', 'gimnasio', 'yoga'] },
      { value: 'iglesias', keywords: ['iglesia', 'iglesias', 'templo', 'relig'] },
      { value: 'hoteles', keywords: ['hotel', 'hoteles', 'hospedaje', 'alojamiento'] },
    ];

    function stripAccentsSafe(text) {
      if (!text) return '';
      try {
        return text.normalize('NFD').replace(/[\u0300-\u036f]/g, '');
      } catch (err) {
        return text;
      }
    }

    function tokenizeFavoriteCategory(value) {
      if (value === null || value === undefined) return [];
      const raw = String(value).trim();
      if (!raw) return [];
      const normalized = stripAccentsSafe(raw.toLowerCase());
      if (!normalized) return [];
      return normalized.split(/[^a-z0-9]+/).filter(Boolean);
    }

    function normalizeFavoriteCategoryValue(...values) {
      const tokens = [];
      values.forEach((value) => {
        tokenizeFavoriteCategory(value).forEach((token) => {
          if (!tokens.includes(token)) {
            tokens.push(token);
          }
        });
      });
      if (!tokens.length) {
        return 'otros';
      }
      const joined = tokens.join(' ');
      for (const entry of FAVORITE_CATEGORY_KEYWORDS) {
        if (entry.keywords.some((keyword) => joined.includes(keyword))) {
          return entry.value;
        }
      }
      return tokens[0];
    }

    function normalizePhoneDigits(value) {
      return (value || '').replace(/[^0-9]/g, '');
    }

    function normalizePhoneCode(value) {
      const digits = normalizePhoneDigits(value);
      if (!digits) return '';
      return `+${digits}`;
    }

    function buildPhoneValue(selectEl, inputEl) {
      if (!inputEl) return '';
      const digits = normalizePhoneDigits(inputEl.value);
      if (!digits) {
        return '';
      }
      const source = selectEl && selectEl.value ? selectEl.value : PHONE_CODE_DEFAULT;
      const code = normalizePhoneCode(source);
      return `${code}${digits}`;
    }

    function resetPhoneField(selectEl, inputEl) {
      if (inputEl) {
        inputEl.value = '';
      }
      if (selectEl) {
        const defaultSource = (selectEl.dataset && selectEl.dataset.defaultCode)
          ? selectEl.dataset.defaultCode
          : PHONE_CODE_DEFAULT;
        const normalized = normalizePhoneCode(defaultSource) || defaultSource;
        selectEl.value = normalized;
      }
    }

    function getShareContactItem(index) {
      if (!shareContactsList) return null;
      return shareContactsList.querySelector(`[data-contact-index="${index}"]`);
    }

    function closeAllShareContactEditors() {
      if (!shareContactsList) return;
      shareContactsList.querySelectorAll('.share-contact-edit').forEach((panel) => {
        panel.classList.add('hidden');
      });
      activeShareContactEditor = null;
    }

    function openShareContactEditor(index) {
      if (!shareContactsList) return;
      const item = getShareContactItem(index);
      if (!item) return;
      const panel = item.querySelector('.share-contact-edit');
      if (!panel) return;
      closeAllShareContactEditors();
      panel.classList.remove('hidden');
      activeShareContactEditor = index;
      const input = panel.querySelector('.share-contact-edit-input');
      if (input) {
        try {
          input.focus();
          input.select();
        } catch (err) {
          // ignorar errores de foco
        }
      }
    }

    async function handleRenameShareContact(index, newName, triggerBtn) {
      if (!appUser) {
        addMessage('bot', 'Necesitas iniciar sesión para actualizar tus contactos.');
        return;
      }
      const item = getShareContactItem(index);
      const input = item ? item.querySelector('.share-contact-edit-input') : null;
      if (input) input.disabled = true;
      if (triggerBtn) triggerBtn.disabled = true;
      try {
        const res = await fetch(`/api/share/contacts/${index}`, {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ name: newName || null }),
        });
        const data = await res.json();
        if (!res.ok) {
          throw new Error(data.error || 'No se pudo actualizar el contacto.');
        }
        await refreshAppUser();
        setActiveProfileTab('share');
        addMessage('bot', 'Nombre del contacto actualizado.');
      } catch (err) {
        if (shareContactsFeedback) {
          shareContactsFeedback.textContent = err.message || 'No se pudo actualizar el contacto.';
          shareContactsFeedback.dataset.tone = 'error';
          shareContactsFeedback.classList.remove('hidden');
        }
      } finally {
        if (triggerBtn) triggerBtn.disabled = false;
        if (input) input.disabled = false;
      }
    }

    function resetAccountDeleteModal() {
      if (accountDeletePasswordInput) {
        accountDeletePasswordInput.value = '';
        accountDeletePasswordInput.setAttribute('type', 'password');
      }
      if (accountDeletePasswordToggle) {
        accountDeletePasswordToggle.setAttribute('aria-pressed', 'false');
        accountDeletePasswordToggle.setAttribute('aria-label', 'Mostrar contraseña');
        accountDeletePasswordToggle.innerHTML = '<i class="bx bx-show" aria-hidden="true"></i>';
      }
      if (accountDeleteError) {
        accountDeleteError.textContent = '';
        accountDeleteError.classList.add('hidden');
      }
      if (accountDeleteStep1) accountDeleteStep1.classList.remove('hidden');
      if (accountDeleteCancelBtn) accountDeleteCancelBtn.disabled = false;
      if (accountDeleteContinueBtn) accountDeleteContinueBtn.disabled = false;
    }

    function openAccountDeleteModal() {
      if (!accountDeleteModal) return;
      if (!appUser) {
        addMessage('bot', 'Inicia sesión para administrar tu cuenta.');
        return;
      }
      resetAccountDeleteModal();
      showModal(accountDeleteModal);
    }

    function closeAccountDeleteModal() {
      if (!accountDeleteModal) return;
      hideModal(accountDeleteModal);
      resetAccountDeleteModal();
    }

    async function performAccountDeletion(password) {
      const normalizedPassword = (password || '').trim();
      if (!normalizedPassword) {
        if (accountDeleteError) {
          accountDeleteError.textContent = 'Ingresa tu contraseña para eliminar la cuenta.';
          accountDeleteError.classList.remove('hidden');
        }
        if (accountDeletePasswordInput) {
          try {
            accountDeletePasswordInput.focus();
          } catch (err) {
            // ignore
          }
        }
        return false;
      }
      if (accountDeleteError) {
        accountDeleteError.textContent = '';
        accountDeleteError.classList.add('hidden');
      }
      try {
        const res = await fetch('/api/account/delete', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ password: normalizedPassword }),
        });
        const data = await res.json();
        if (!res.ok) {
          throw new Error(data.error || 'No se pudo eliminar la cuenta.');
        }
        closeAccountDeleteModal();
        if (profileModal) hideModal(profileModal);
        await refreshAppUser();
        addMessage('bot', 'Tu cuenta fue eliminada correctamente. ¡Gracias por acompañarnos!');
        return true;
      } catch (err) {
        if (accountDeleteError) {
          accountDeleteError.textContent = err.message || 'No se pudo eliminar la cuenta.';
          accountDeleteError.classList.remove('hidden');
        }
        if (accountDeletePasswordInput) {
          accountDeletePasswordInput.value = '';
          try {
            accountDeletePasswordInput.focus();
          } catch (focusErr) {
            // ignore
          }
        }
        return false;
      }
    }

    async function handleAccountDeleteContinue() {
      if (!accountDeletePasswordInput) return;
      const password = accountDeletePasswordInput.value;
      if (!password || !password.trim()) {
        if (accountDeleteError) {
          accountDeleteError.textContent = 'Debes ingresar tu contraseña para continuar.';
          accountDeleteError.classList.remove('hidden');
        }
        try { accountDeletePasswordInput.focus(); } catch (err) { /* ignore */ }
        return;
      }
      if (accountDeleteError) {
        accountDeleteError.textContent = '';
        accountDeleteError.classList.add('hidden');
      }
      if (accountDeleteContinueBtn) accountDeleteContinueBtn.disabled = true;
      const confirmed = await showConfirm(
        '¿Está seguro de eliminar la cuenta? Esta acción no se puede deshacer y se borrarán todos tus datos.',
        {
          acceptText: 'Eliminar definitivamente',
          cancelText: 'Cancelar',
          tone: 'danger',
          title: 'Eliminar cuenta',
        },
      );
      if (!confirmed) {
        if (accountDeleteContinueBtn) accountDeleteContinueBtn.disabled = false;
        return;
      }
      await performAccountDeletion(password);
      if (accountDeleteContinueBtn) accountDeleteContinueBtn.disabled = false;
    }

    function getStoredLastAssistantChatId(userId) {
      if (!userId || typeof window === 'undefined' || !window.localStorage) return null;
      try {
        const raw = window.localStorage.getItem(LAST_ASSISTANT_CHAT_STORAGE_KEY);
        if (!raw) return null;
        const parsed = JSON.parse(raw);
        const key = String(userId);
        if (parsed && Object.prototype.hasOwnProperty.call(parsed, key)) {
          const value = Number(parsed[key]);
          return Number.isFinite(value) ? value : null;
        }
      } catch (err) {
        return null;
      }
      return null;
    }

    function getStoredLastChatTab() {
      if (typeof window === 'undefined' || !window.localStorage) return null;
      try {
        const value = window.localStorage.getItem(LAST_CHAT_TAB_STORAGE_KEY);
        if (!value) return null;
        return value === 'assistant' ? 'assistant' : value;
      } catch (err) {
        return null;
      }
    }

    function storeLastAssistantChatId(userId, chatId) {
      if (!userId || !chatId || typeof window === 'undefined' || !window.localStorage) return;
      try {
        const key = String(userId);
        const raw = window.localStorage.getItem(LAST_ASSISTANT_CHAT_STORAGE_KEY);
        const parsed = raw ? JSON.parse(raw) : {};
        parsed[key] = Number(chatId);
        window.localStorage.setItem(LAST_ASSISTANT_CHAT_STORAGE_KEY, JSON.stringify(parsed));
      } catch (err) {
        // ignore persistence errors
      }
    }

    function clearStoredLastAssistantChatId(userId, chatId) {
      if (!userId || typeof window === 'undefined' || !window.localStorage) return;
      try {
        const raw = window.localStorage.getItem(LAST_ASSISTANT_CHAT_STORAGE_KEY);
        if (!raw) return;
        const parsed = JSON.parse(raw);
        const key = String(userId);
        if (!parsed || !Object.prototype.hasOwnProperty.call(parsed, key)) return;
        if (!chatId || Number(parsed[key]) === Number(chatId)) {
          delete parsed[key];
          if (Object.keys(parsed).length) {
            window.localStorage.setItem(LAST_ASSISTANT_CHAT_STORAGE_KEY, JSON.stringify(parsed));
          } else {
            window.localStorage.removeItem(LAST_ASSISTANT_CHAT_STORAGE_KEY);
          }
        }
      } catch (err) {
        // ignore persistence errors
      }
    }

    function storeLastChatTab(tab) {
      if (!tab || typeof window === 'undefined' || !window.localStorage) return;
      try {
        window.localStorage.setItem(LAST_CHAT_TAB_STORAGE_KEY, tab);
      } catch (err) {
        // ignore persistence errors
      }
    }

    function getActiveChatStateStorageKey(userId) {
      if (userId === null || userId === undefined) {
        return '__guest__';
      }
      return String(userId);
    }

    function getStoredActiveChatState(userId) {
      if (typeof window === 'undefined' || !window.localStorage) return null;
      try {
        const raw = window.localStorage.getItem(ACTIVE_CHAT_STATE_STORAGE_KEY);
        if (!raw) return null;
        const parsed = JSON.parse(raw);
        if (!parsed || typeof parsed !== 'object') return null;
        const key = getActiveChatStateStorageKey(userId);
        const entry = parsed[key];
        if (!entry || typeof entry !== 'object') return null;
        const type = entry.type === 'assistant' ? 'assistant' : entry.type;
        const id = Number(entry.id);
        return {
          type,
          id: Number.isFinite(id) ? id : null,
        };
      } catch (err) {
        return null;
      }
    }

    function storeActiveChatState(userId, type, id) {
      if (!type || !id || typeof window === 'undefined' || !window.localStorage) return;
      try {
        const raw = window.localStorage.getItem(ACTIVE_CHAT_STATE_STORAGE_KEY);
        const parsed = raw ? JSON.parse(raw) : {};
        const key = getActiveChatStateStorageKey(userId);
        parsed[key] = { type, id: Number(id) };
        window.localStorage.setItem(ACTIVE_CHAT_STATE_STORAGE_KEY, JSON.stringify(parsed));
      } catch (err) {
        // ignore persistence errors
      }
    }

    function clearStoredActiveChatState(userId, chatId) {
      if (typeof window === 'undefined' || !window.localStorage) return;
      try {
        const raw = window.localStorage.getItem(ACTIVE_CHAT_STATE_STORAGE_KEY);
        if (!raw) return;
        const parsed = JSON.parse(raw);
        if (!parsed || typeof parsed !== 'object') return;
        const key = getActiveChatStateStorageKey(userId);
        if (!Object.prototype.hasOwnProperty.call(parsed, key)) return;
        const entry = parsed[key];
        if (!chatId || (entry && Number(entry.id) === Number(chatId))) {
          delete parsed[key];
          if (Object.keys(parsed).length) {
            window.localStorage.setItem(ACTIVE_CHAT_STATE_STORAGE_KEY, JSON.stringify(parsed));
          } else {
            window.localStorage.removeItem(ACTIVE_CHAT_STATE_STORAGE_KEY);
          }
        }
      } catch (err) {
        // ignore persistence errors
      }
    }

    function validateEmail(value) {
      if (!value) return false;
      const normalized = String(value).trim();
      if (!normalized) return false;
      const emailPattern = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;
      return emailPattern.test(normalized.toLowerCase());
    }

    function validateStrongPassword(value) {
      if (!value) return false;
      const password = String(value);
      if (password.length < 8) return false;
      const hasUpper = /[A-ZÁÉÍÓÚÜÑ]/.test(password);
      const hasLower = /[a-záéíóúüñ]/.test(password);
      const hasNumber = /[0-9]/.test(password);
      return hasUpper && hasLower && hasNumber;
    }

    function getAgeFromDate(value) {
      if (!value) return NaN;
      const birth = new Date(value);
      if (Number.isNaN(birth.getTime())) return NaN;
      const today = new Date();
      let age = today.getFullYear() - birth.getFullYear();
      const monthDiff = today.getMonth() - birth.getMonth();
      if (monthDiff < 0 || (monthDiff === 0 && today.getDate() < birth.getDate())) {
        age -= 1;
      }
      return age;
    }

    function markInputError(input, hasError) {
      if (!input) return;
      if (hasError) {
        input.classList.add('form-input-error');
        input.setAttribute('aria-invalid', 'true');
      } else {
        input.classList.remove('form-input-error');
        input.removeAttribute('aria-invalid');
      }
    }

    const BOT_ICON_URL = "{{ url_for('static', filename='IAC.png') }}";
    const CHAT_GREETING = '¡Hola! Soy CartiBot. Dime qué te gustaría hacer (ej: "paseo por la Ciudad Amurallada y luego playa").';
    let chatSidebarOpen = false;
    let chatActiveTab = getStoredLastChatTab() || 'assistant';
    let assistantChats = [];
    let shareChats = [];
    let activeChatId = null;
    let activeChatType = 'assistant';
    let activeChatMeta = null;
    let isFetchingChat = false;
    let activeChatIsDraft = false;
    let activeChatHasUserMessages = false;

    renderChatLists();
    renderChatMessages([], 'assistant');
    if (appUser) {
      setChatComposerEnabled(false, 'Cargando historial...');
    } else {
      setChatComposerEnabled(false, 'Inicia sesión para chatear.');
    }
    setChatSidebarOpen(false);
    setActiveChatTab(chatActiveTab || 'assistant');

    function setCategoryValue(value, options = {}) {
      if (!catSel) return;
      const normalized = value || '';
      if (catSel.value !== normalized) {
        catSel.value = normalized;
      }
      if (!options.silent) {
        persistCurrentRoute();
      }
    }

    if (catSel) {
      catSel.addEventListener('change', () => {
        setCategoryValue(catSel.value);
      });
    }

    const initialCategoryValue = catSel ? catSel.value || '' : '';
    setCategoryValue(initialCategoryValue, { silent: true });

    // Modal NEW (Ir aquí)
    const routeModalNew = document.getElementById('routeModalNew');
    const modalNewTitle = document.getElementById('modalNewTitle');
    const modalNewSmallSummary = document.getElementById('modalNewSmallSummary');
    const modalNewSummary = document.getElementById('modalNewSummary');
    const modalNewSteps = document.getElementById('modalNewSteps');
    const closeModalNewX = document.getElementById('closeModalNewX');
    const startRouteBtn = document.getElementById('startRouteBtn');
    const cancelRoutePreviewBtn = document.getElementById('cancelRoutePreviewBtn');

    // Modal VIEW (Ver ruta)
    const routeModalView = document.getElementById('routeModalView');
    const modalViewTitle = document.getElementById('modalViewTitle');
    const modalViewSmallSummary = document.getElementById('modalViewSmallSummary');
    const modalViewSummary = document.getElementById('modalViewSummary');
    const modalViewSteps = document.getElementById('modalViewSteps');
    const closeModalViewX = document.getElementById('closeModalViewX');

    // Leaflet Map
    const DEFAULT_CENTER = [10.423999, -75.549297];
    const map = L.map('map').setView(DEFAULT_CENTER, 13);
    L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
      maxZoom: 19,
      attribution: '&copy; OpenStreetMap'
    }).addTo(map);
    map.on('dragstart', () => setFollowUser(false));
    map.on('zoomstart', () => setFollowUser(false));
    let markers = [];
    let userMarker = null;
    let accuracyCircle = null;
    let lastKnownLocation = null;
    let destMarker = null;
    let routeLayer = null; // polyline
    let routeSteps = []; // markers for steps
    let currentRouteInfo = null; // objeto con info de la ruta activa
    const ASSISTANT_SNAPSHOT_STORAGE_KEY = 'iat.assistantSnapshots.v1';
    let assistantSnapshots = loadAssistantSnapshots();
    const snapshotSyncTimers = new Map();
    let lastRenderedPlaces = [];
    let lastRenderedIntent = null;
    let suppressRoutePersistence = false;

    let shareToken = null;
    let shareLastLocationSentAt = 0;
    let shareCoordsSent = false;
    let shareCoordsSignature = null;
    let shareActiveContactName = null;
    let shareStopNoticeSent = false;
    const SHARE_LOCATION_MIN_MS = 1000;
    let followUser = false;
    const ROUTE_PROGRESS_REFRESH_MS = 5000;
    let routeProgressTimer = null;

    let favoriteRoutes = [];
    let favoriteLookup = new Map();
    let favoritesLoaded = false;
    updateFavoriteToggleUI();

    const MAIN_TAB_HEARTBEAT_KEY = 'iat.mainTab.heartbeat.v1';
    const SHARE_ENDED_BROADCAST_KEY = 'iat.shareRouteEnded.v1';
    const SHARE_END_ACK_KEY = 'iat.shareRouteEndedAck.v1';
    let lastProcessedShareEndTs = 0;
    let mainTabHeartbeatTimer = null;

    function sendMainTabHeartbeat() {
      try {
        const payload = JSON.stringify({ ts: Date.now() });
        localStorage.setItem(MAIN_TAB_HEARTBEAT_KEY, payload);
      } catch (err) {
        // Ignoramos errores de almacenamiento (modo incógnito, etc.).
      }
    }

    function startMainTabHeartbeat() {
      if (mainTabHeartbeatTimer) return;
      sendMainTabHeartbeat();
      mainTabHeartbeatTimer = setInterval(() => {
        if (!document.hidden) {
          sendMainTabHeartbeat();
        }
      }, 5000);
      document.addEventListener('visibilitychange', () => {
        if (!document.hidden) {
          sendMainTabHeartbeat();
        }
      });
    }

    function sendShareEndAck(ackId) {
      if (!ackId) return;
      try {
        const payload = JSON.stringify({ ack_id: ackId, ts: Date.now() });
        localStorage.setItem(SHARE_END_ACK_KEY, payload);
      } catch (err) {
        console.warn('No se pudo enviar acuse de recibido del fin de la ruta:', err);
      }
    }

    function handleShareEndedBroadcast(rawValue) {
      if (!rawValue) return;
      let data = null;
      try {
        data = JSON.parse(rawValue);
      } catch (err) {
        return;
      }
      const ts = Number(data && data.ts);
      if (ts && ts <= lastProcessedShareEndTs) {
        return;
      }
      if (ts && Date.now() - ts > 60000) {
        return;
      }
      lastProcessedShareEndTs = ts || Date.now();
      const ackId = data && typeof data.ack_id === 'string' ? data.ack_id : null;
      const message =
        data && typeof data.message === 'string' && data.message
          ? data.message
          : 'Ruta compartida finalizada.';
      stopSharingRoute(false, message)
        .catch(() => {})
        .then(() => {
          try {
            const refreshPromise = loadChatHistory({ skipActiveReload: true });
            if (refreshPromise && typeof refreshPromise.catch === 'function') {
              refreshPromise.catch((err) => {
                console.warn('No se pudo refrescar el historial tras notificación externa.', err);
              });
            }
          } catch (err) {
            console.warn('No se pudo refrescar el historial tras notificación externa.', err);
          }
        })
        .finally(() => {
          sendShareEndAck(ackId);
          try {
            sendMainTabHeartbeat();
          } catch (err) {
            // ignorar errores del latido
          }
        });
    }

    startMainTabHeartbeat();
    window.addEventListener('storage', (event) => {
      if (event && event.key === SHARE_ENDED_BROADCAST_KEY) {
        handleShareEndedBroadcast(event.newValue);
      }
    });
    try {
      const pendingShareEnd = localStorage.getItem(SHARE_ENDED_BROADCAST_KEY);
      if (pendingShareEnd) {
        handleShareEndedBroadcast(pendingShareEnd);
      }
    } catch (err) {
      // ignorar
    }

    let speechRecognition = null;
    let speechListening = false;
    let speechUnsupportedNotified = false;
    let voiceManualStop = false;

    // Live watch / reroute variables
    let watchId = null;
    let lastRecalcAt = 0;
    const RECALC_MIN_MS = 3000; // mínimo 3s entre recalculos automáticos
    let liveRerouteEnabled = true;

    let userMenuOpen = false;
    let confirmResolver = null;

    // Permission & messaging throttles
    let permissionStateCached = null;
    let permissionQuerySupported = !!(navigator.permissions && navigator.permissions.query);
    let permissionMessageShown = false;

    /* ---------- Funciones utilitarias UI ---------- */
    function formatMinutesToLabel(totalMinutes) {
      const minutes = Number(totalMinutes);
      if (!Number.isFinite(minutes)) return '';
      const safe = Math.max(1, Math.round(minutes));
      const hours = Math.floor(safe / 60);
      const mins = safe % 60;
      if (hours > 0 && mins > 0) return `${hours}h ${mins}m`;
      if (hours > 0) return `${hours}h`;
      return `${mins}m`;
    }

    function formatDistanceKm(value) {
      const distance = Number(value);
      if (!Number.isFinite(distance)) return '';
      const rounded = Math.round(distance * 100) / 100;
      if (rounded >= 100) return `${Math.round(rounded)} km`;
      if (rounded >= 10) return `${rounded.toFixed(1)} km`;
      return `${rounded.toFixed(2)} km`;
    }

    function escapeHtml(value) {
      if (value === null || value === undefined) return '';
      return String(value)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
    }

    function isSameDestination(a, b) {
      if (!a || !b) return false;
      const latA = Number(a.lat);
      const lngA = Number(a.lng);
      const latB = Number(b.lat);
      const lngB = Number(b.lng);
      if (![latA, lngA, latB, lngB].every(Number.isFinite)) return false;
      const EPSILON = 1e-5;
      return Math.abs(latA - latB) < EPSILON && Math.abs(lngA - lngB) < EPSILON;
    }

    function showModal(el){ el.style.display = 'flex'; el.setAttribute('aria-hidden','false'); }
    function hideModal(el){ el.style.display = 'none'; el.setAttribute('aria-hidden','true'); }

    function getProfileConfig(profile) {
      return PROFILE_CONFIG[profile] || PROFILE_CONFIG.driving;
    }

    function getProfileDisplay(profile) {
      return getProfileConfig(profile).summary;
    }

    function getProfileLabel(profile) {
      return getProfileConfig(profile).label;
    }

    function getOsrmProfile(profile) {
      const config = getProfileConfig(profile);
      return config.osrmProfile || 'driving';
    }

    function toRad(value) {
      return (Number(value) || 0) * Math.PI / 180;
    }

    function haversineMeters(lat1, lng1, lat2, lng2) {
      const R = 6371000; // radio de la Tierra en metros
      const φ1 = toRad(lat1);
      const φ2 = toRad(lat2);
      const Δφ = toRad(lat2 - lat1);
      const Δλ = toRad(lng2 - lng1);
      const a = Math.sin(Δφ / 2) * Math.sin(Δφ / 2)
        + Math.cos(φ1) * Math.cos(φ2) * Math.sin(Δλ / 2) * Math.sin(Δλ / 2);
      const c = 2 * Math.atan2(Math.sqrt(a), Math.sqrt(1 - a));
      return R * c;
    }

    function latLngToMercatorPoint(lat, lng) {
      const x = toRad(lng);
      const sinLat = Math.sin(toRad(lat));
      const y = 0.5 * Math.log((1 + sinLat) / (1 - sinLat));
      return { x, y };
    }

    function projectPointOnSegment(point, segmentStart, segmentEnd) {
      const ax = segmentStart.x;
      const ay = segmentStart.y;
      const bx = segmentEnd.x;
      const by = segmentEnd.y;
      const abx = bx - ax;
      const aby = by - ay;
      const apx = point.x - ax;
      const apy = point.y - ay;
      const abLenSq = abx * abx + aby * aby;
      if (abLenSq === 0) {
        const dx = point.x - ax;
        const dy = point.y - ay;
        return { fraction: 0, distSq: dx * dx + dy * dy };
      }
      let t = (apx * abx + apy * aby) / abLenSq;
      t = Math.max(0, Math.min(1, t));
      const projX = ax + abx * t;
      const projY = ay + aby * t;
      const dx = point.x - projX;
      const dy = point.y - projY;
      return { fraction: t, distSq: dx * dx + dy * dy };
    }

    function interpolateLatLng(a, b, t) {
      if (!a || !b) return a || b || null;
      const fraction = Math.max(0, Math.min(1, Number.isFinite(t) ? t : 0));
      const lat = a.lat + (b.lat - a.lat) * fraction;
      let lng = a.lng + (b.lng - a.lng) * fraction;
      if (!Number.isFinite(lat) || !Number.isFinite(lng)) {
        return { lat: a.lat, lng: a.lng };
      }
      return { lat, lng };
    }

    function buildRouteProgress(route) {
      if (!route || !route.geometry || !Array.isArray(route.geometry.coordinates)) {
        return null;
      }
      const coords = route.geometry.coordinates
        .map((entry) => ({ lat: entry[1], lng: entry[0] }))
        .filter((point) => Number.isFinite(point.lat) && Number.isFinite(point.lng));
      if (coords.length < 2) {
        return null;
      }
      const cumulativeMeters = new Array(coords.length).fill(0);
      let totalMeters = 0;
      for (let i = 1; i < coords.length; i += 1) {
        const prev = coords[i - 1];
        const curr = coords[i];
        const segment = haversineMeters(prev.lat, prev.lng, curr.lat, curr.lng);
        totalMeters += Number.isFinite(segment) ? segment : 0;
        cumulativeMeters[i] = totalMeters;
      }
      const annotations = route.legs && route.legs[0] && route.legs[0].annotation
        ? route.legs[0].annotation
        : null;
      let cumulativeSeconds = null;
      let totalSeconds = null;
      if (annotations && Array.isArray(annotations.duration)
        && annotations.duration.length === coords.length - 1) {
        cumulativeSeconds = new Array(coords.length).fill(0);
        totalSeconds = 0;
        for (let i = 1; i < coords.length; i += 1) {
          const duration = Number(annotations.duration[i - 1]);
          const safeDuration = Number.isFinite(duration) ? Math.max(0, duration) : 0;
          totalSeconds += safeDuration;
          cumulativeSeconds[i] = totalSeconds;
        }
      } else if (typeof route.duration === 'number' && totalMeters > 0) {
        const durationSeconds = Math.max(0, Number(route.duration));
        cumulativeSeconds = new Array(coords.length).fill(0);
        totalSeconds = durationSeconds;
        let accumulated = 0;
        for (let i = 1; i < coords.length; i += 1) {
          const segmentMeters = cumulativeMeters[i] - cumulativeMeters[i - 1];
          const ratio = segmentMeters > 0 ? segmentMeters / totalMeters : 0;
          const increment = durationSeconds * ratio;
          accumulated += increment;
          cumulativeSeconds[i] = accumulated;
        }
      }
      return {
        coords,
        cumulativeMeters,
        totalMeters,
        cumulativeSeconds,
        totalSeconds,
        version: coords.length,
      };
    }

    function withDurationBaselines(durations, fallbackDistanceKm) {
      if (!durations || typeof durations !== 'object') {
        return null;
      }
      const result = {};
      Object.entries(durations).forEach(([mode, info]) => {
        if (!info || typeof info !== 'object') return;
        const baseMinutes = Number(info.minutes);
        const baseDistance = info.distanceKm != null ? Number(info.distanceKm) : null;
        const normalizedMinutes = Number.isFinite(baseMinutes)
          ? Math.max(1, Math.round(baseMinutes))
          : null;
        const normalizedDistance = Number.isFinite(baseDistance)
          ? Number(baseDistance.toFixed(2))
          : (Number.isFinite(fallbackDistanceKm) ? Number(fallbackDistanceKm.toFixed(2)) : null);
        const formattedLabel = typeof info.formatted === 'string' && info.formatted
          ? info.formatted
          : (normalizedMinutes != null ? formatMinutesToLabel(normalizedMinutes) : '');
        result[mode] = {
          ...info,
          minutes: normalizedMinutes != null ? normalizedMinutes : info.minutes,
          formatted: formattedLabel,
          distanceKm: normalizedDistance != null ? normalizedDistance : info.distanceKm,
          baselineMinutes: normalizedMinutes,
          baselineDistanceKm: normalizedDistance,
        };
      });
      return result;
    }

    function ensureRouteTracking(routeInfo, profile) {
      if (!routeInfo) return;
      if (routeInfo.raw) {
        const progress = buildRouteProgress(routeInfo.raw);
        if (progress) {
          routeInfo.progress = progress;
          routeInfo.trimmedCoords = progress.coords.map((point) => ({ ...point }));
          routeInfo.baselineDistKm = Number(progress.totalMeters / 1000);
        }
      }
      if (!routeInfo.baselineDistKm && Number.isFinite(routeInfo.distKm)) {
        routeInfo.baselineDistKm = Number(routeInfo.distKm);
      }
      if (routeInfo.modeDurations) {
        routeInfo.modeDurations = withDurationBaselines(
          routeInfo.modeDurations,
          routeInfo.baselineDistKm,
        ) || routeInfo.modeDurations;
      }
      if (!Number.isFinite(routeInfo.primaryBaselineMinutes)) {
        const profileInfo = routeInfo.modeDurations && routeInfo.modeDurations[profile];
        if (profileInfo && Number.isFinite(profileInfo.minutes)) {
          routeInfo.primaryBaselineMinutes = profileInfo.minutes;
        } else if (routeInfo.raw && typeof routeInfo.raw.duration === 'number') {
          routeInfo.primaryBaselineMinutes = Math.max(1, Math.round(routeInfo.raw.duration / 60));
        } else if (Number.isFinite(routeInfo.durMin)) {
          routeInfo.primaryBaselineMinutes = Math.max(1, Math.round(routeInfo.durMin));
        }
      }
      if (Number.isFinite(routeInfo.primaryBaselineMinutes) && !Number.isFinite(routeInfo.durMin)) {
        routeInfo.durMin = routeInfo.primaryBaselineMinutes;
      }
      if (!routeInfo.trimmedCoords && routeInfo.raw && routeInfo.raw.geometry) {
        routeInfo.trimmedCoords = (routeInfo.raw.geometry.coordinates || [])
          .map((entry) => ({ lat: entry[1], lng: entry[0] }));
      }
    }

    function computeRemainingFromProgress(progress, index, fraction) {
      if (!progress || !progress.coords || progress.coords.length < 2) {
        return null;
      }
      const clampedIndex = Math.min(Math.max(0, index), progress.coords.length - 2);
      const safeFraction = Math.max(0, Math.min(1, Number.isFinite(fraction) ? fraction : 0));
      const metersToSegmentStart = progress.cumulativeMeters[clampedIndex];
      const segmentMeters = progress.cumulativeMeters[clampedIndex + 1] - metersToSegmentStart;
      const traveledMeters = metersToSegmentStart + segmentMeters * safeFraction;
      const remainingMeters = Math.max(0, progress.totalMeters - traveledMeters);
      let remainingSeconds = null;
      if (progress.cumulativeSeconds && progress.totalSeconds != null) {
        const secondsToSegmentStart = progress.cumulativeSeconds[clampedIndex];
        const segmentSeconds = progress.cumulativeSeconds[clampedIndex + 1] - secondsToSegmentStart;
        const travelledSeconds = secondsToSegmentStart + segmentSeconds * safeFraction;
        remainingSeconds = Math.max(0, progress.totalSeconds - travelledSeconds);
      } else if (progress.totalMeters > 0 && progress.totalSeconds != null) {
        const ratio = remainingMeters / progress.totalMeters;
        remainingSeconds = Math.max(0, progress.totalSeconds * ratio);
      }
      return { remainingMeters, remainingSeconds };
    }

    function getCurrentRouteCoordsForShare(routeInfo) {
      if (!routeInfo) return [];
      if (Array.isArray(routeInfo.trimmedCoords) && routeInfo.trimmedCoords.length) {
        return routeInfo.trimmedCoords.map((point) => ({ lat: point.lat, lng: point.lng }));
      }
      if (routeInfo.raw && routeInfo.raw.geometry && Array.isArray(routeInfo.raw.geometry.coordinates)) {
        return routeInfo.raw.geometry.coordinates
          .map((entry) => ({ lat: entry[1], lng: entry[0] }));
      }
      return [];
    }

    function updateRouteProgressFromLocation(lat, lng) {
      if (!currentRouteInfo || !currentRouteInfo.raw) return;
      const profileKey = currentRouteInfo.profile || 'driving';
      ensureRouteTracking(currentRouteInfo, profileKey);
      const progress = currentRouteInfo.progress;
      if (!progress || !progress.coords || progress.coords.length < 2) return;

      const targetPoint = latLngToMercatorPoint(lat, lng);
      let bestMatch = { distSq: Infinity, index: 0, fraction: 0 };
      for (let i = 0; i < progress.coords.length - 1; i += 1) {
        const start = latLngToMercatorPoint(progress.coords[i].lat, progress.coords[i].lng);
        const end = latLngToMercatorPoint(progress.coords[i + 1].lat, progress.coords[i + 1].lng);
        const projected = projectPointOnSegment(targetPoint, start, end);
        if (projected.distSq < bestMatch.distSq) {
          bestMatch = { distSq: projected.distSq, index: i, fraction: projected.fraction };
        }
      }

      const remaining = computeRemainingFromProgress(progress, bestMatch.index, bestMatch.fraction);
      if (!remaining) return;

      const coords = progress.coords;
      const segmentStart = coords[bestMatch.index];
      const segmentEnd = coords[bestMatch.index + 1] || segmentStart;
      const projectedPoint = interpolateLatLng(segmentStart, segmentEnd, bestMatch.fraction);
      const trimmed = [projectedPoint];
      for (let i = bestMatch.index + 1; i < coords.length; i += 1) {
        trimmed.push(coords[i]);
      }
      if (trimmed.length < 2) {
        trimmed.push(coords[coords.length - 1]);
      }
      const trimmedLatLngs = trimmed.map((point) => [point.lat, point.lng]);
      if (routeLayer && typeof routeLayer.setLatLngs === 'function') {
        try {
          routeLayer.setLatLngs(trimmedLatLngs);
        } catch (err) {
          console.warn('No se pudo actualizar la geometría de la ruta en vivo:', err);
        }
      }
      currentRouteInfo.trimmedCoords = trimmed.map((point) => ({ lat: point.lat, lng: point.lng }));

      const remainingKm = Number((remaining.remainingMeters / 1000).toFixed(2));
      if (Number.isFinite(remainingKm)) {
        currentRouteInfo.distKm = remainingKm;
      }
      const baselineMeters = Number.isFinite(progress.totalMeters) ? progress.totalMeters : null;
      const ratio = baselineMeters && baselineMeters > 0 ? remaining.remainingMeters / baselineMeters : 1;

      if (currentRouteInfo.modeDurations && typeof currentRouteInfo.modeDurations === 'object') {
        Object.entries(currentRouteInfo.modeDurations).forEach(([mode, info]) => {
          if (!info || typeof info !== 'object') return;
          const baseMinutes = Number.isFinite(info.baselineMinutes) ? info.baselineMinutes : null;
          if (baseMinutes !== null) {
            const updatedMinutes = Math.max(1, Math.round(baseMinutes * ratio));
            info.minutes = updatedMinutes;
            info.formatted = formatMinutesToLabel(updatedMinutes);
          }
          const baseDistance = Number.isFinite(info.baselineDistanceKm) ? info.baselineDistanceKm : null;
          if (baseDistance !== null) {
            info.distanceKm = Number((baseDistance * ratio).toFixed(2));
          }
        });
      }

      if (Number.isFinite(currentRouteInfo.primaryBaselineMinutes)) {
        currentRouteInfo.durMin = Math.max(1, Math.round(currentRouteInfo.primaryBaselineMinutes * ratio));
      } else if (Number.isFinite(remaining.remainingSeconds)) {
        currentRouteInfo.durMin = Math.max(1, Math.round(remaining.remainingSeconds / 60));
      }

      updateMyRouteCard();
      if (routeModalView && routeModalView.style.display === 'flex' && currentRouteInfo.raw) {
        populateModalFromRoute(currentRouteInfo.raw, 'view');
      }
      if (routeModalNew && routeModalNew.style.display === 'flex' && currentRouteInfo.raw) {
        populateModalFromRoute(currentRouteInfo.raw, 'new');
      }
    }

    function stopRouteProgressTimer() {
      if (routeProgressTimer) {
        clearInterval(routeProgressTimer);
        routeProgressTimer = null;
      }
    }

    function refreshRouteProgress(options = {}) {
      if (!currentRouteInfo || !lastKnownLocation) return;
      try {
        updateRouteProgressFromLocation(lastKnownLocation.lat, lastKnownLocation.lng);
      } catch (err) {
        if (!options.silent) {
          console.warn('No se pudo actualizar el progreso de la ruta programado:', err);
        }
      }
      if (!options.skipShare) {
        maybeSendShareLocation(
          lastKnownLocation.lat,
          lastKnownLocation.lng,
          lastKnownLocation.accuracy,
        );
      }
    }

    function startRouteProgressTimer(force = false) {
      if (!currentRouteInfo) {
        stopRouteProgressTimer();
        return;
      }
      if (routeProgressTimer && !force) return;
      stopRouteProgressTimer();
      routeProgressTimer = setInterval(() => {
        if (!currentRouteInfo) {
          stopRouteProgressTimer();
          return;
        }
        refreshRouteProgress({ silent: true });
      }, ROUTE_PROGRESS_REFRESH_MS);
      if (lastKnownLocation) {
        refreshRouteProgress({ silent: true });
      }
    }

    function hideConfirmModal(result) {
      if (!confirmModal) return;
      confirmModal.classList.add('hidden');
      confirmModal.setAttribute('aria-hidden', 'true');
      document.body.classList.remove('overflow-hidden');
      const resolver = confirmResolver;
      confirmResolver = null;
      if (typeof resolver === 'function') {
        try { resolver(!!result); }
        catch (err) { console.warn('No se pudo resolver confirmación', err); }
      }
      if (confirmAcceptBtn) confirmAcceptBtn.textContent = 'Aceptar';
      if (confirmCancelBtn) confirmCancelBtn.textContent = 'Cancelar';
      if (confirmTitleEl) confirmTitleEl.textContent = 'Confirma tu acción';
      if (confirmModalCard) confirmModalCard.dataset.tone = 'default';
    }

    function showConfirm(message, options = {}) {
      if (!confirmModal || !confirmMessageEl || !confirmAcceptBtn || !confirmCancelBtn) {
        return Promise.resolve(window.confirm(message));
      }
      if (confirmResolver) {
        hideConfirmModal(false);
      }
      if (confirmModalCard) {
        confirmModalCard.dataset.tone = options.tone || 'default';
      }
      if (confirmTitleEl) {
        confirmTitleEl.textContent = options.title || 'Confirma tu acción';
      }
      confirmMessageEl.textContent = message || '¿Confirmar acción?';
      confirmAcceptBtn.textContent = options.acceptText || 'Aceptar';
      confirmCancelBtn.textContent = options.cancelText || 'Cancelar';
      confirmModal.classList.remove('hidden');
      confirmModal.setAttribute('aria-hidden', 'false');
      document.body.classList.add('overflow-hidden');
      return new Promise((resolve) => {
        confirmResolver = resolve;
        requestAnimationFrame(() => {
          try { confirmAcceptBtn.focus(); }
          catch (err) { console.warn('No se pudo enfocar el botón de confirmación', err); }
        });
      });
    }

    if (confirmAcceptBtn) {
      confirmAcceptBtn.addEventListener('click', () => hideConfirmModal(true));
    }
    if (confirmCancelBtn) {
      confirmCancelBtn.addEventListener('click', () => hideConfirmModal(false));
    }
    if (confirmModal) {
      confirmModal.addEventListener('click', (event) => {
        if (event.target === confirmModal) {
          hideConfirmModal(false);
        }
      });
    }
    document.addEventListener('keydown', (event) => {
      if (event.key === 'Escape' && confirmModal && !confirmModal.classList.contains('hidden') && confirmResolver) {
        event.preventDefault();
        hideConfirmModal(false);
      }
    });

    function showProfileGeneralFeedback(message, tone = 'info') {
      if (!profileGeneralFeedback) return;
      profileGeneralFeedback.textContent = message || '';
      profileGeneralFeedback.classList.toggle('hidden', !message);
      profileGeneralFeedback.classList.remove('text-slate-500', 'text-emerald-600', 'text-red-600');
      if (!message) {
        profileGeneralFeedback.classList.add('text-slate-500');
        return;
      }
      if (tone === 'success') {
        profileGeneralFeedback.classList.add('text-emerald-600');
      } else if (tone === 'error') {
        profileGeneralFeedback.classList.add('text-red-600');
      } else {
        profileGeneralFeedback.classList.add('text-slate-500');
      }
    }

    function setupPasswordVisibilityToggle(toggleBtn, inputEl) {
      if (!toggleBtn || !inputEl) return;
      const showIcon = '<i class="bx bx-show" aria-hidden="true"></i>';
      const hideIcon = '<i class="bx bx-hide" aria-hidden="true"></i>';
      toggleBtn.innerHTML = showIcon;
      toggleBtn.addEventListener('click', () => {
        const isHidden = inputEl.getAttribute('type') === 'password';
        inputEl.setAttribute('type', isHidden ? 'text' : 'password');
        toggleBtn.setAttribute('aria-pressed', isHidden ? 'true' : 'false');
        toggleBtn.setAttribute('aria-label', isHidden ? 'Ocultar contraseña' : 'Mostrar contraseña');
        toggleBtn.innerHTML = isHidden ? hideIcon : showIcon;
        try {
          inputEl.focus({ preventScroll: true });
        } catch (err) {
          // ignore focus errors
        }
      });
    }

    setupPasswordVisibilityToggle(loginPasswordToggle, loginPassword);
    setupPasswordVisibilityToggle(signupPasswordToggle, su_password);
    setupPasswordVisibilityToggle(accountDeletePasswordToggle, accountDeletePasswordInput);

    function setActiveProfileTab(tab) {
      if (!profileTabs || !profileTabs.length) return;
      profileTabs.forEach(btn => {
        if (!btn) return;
        if (btn.dataset.tab === tab) {
          btn.classList.add('profile-tab-active');
        } else {
          btn.classList.remove('profile-tab-active');
        }
      });
      if (profileTabGeneral) profileTabGeneral.classList.toggle('hidden', tab !== 'general');
      if (profileTabShare) {
        const showingShare = tab === 'share';
        profileTabShare.classList.toggle('hidden', !showingShare);
        if (showingShare) {
          renderShareContacts();
        }
      }
      if (profileTabHistory) {
        const showingHistory = tab === 'history';
        profileTabHistory.classList.toggle('hidden', !showingHistory);
        if (showingHistory) {
          renderShareHistory();
        }
      }
      if (profileTabAccount) {
        const showingAccount = tab === 'account';
        profileTabAccount.classList.toggle('hidden', !showingAccount);
      }
    }

    function getShareContacts() {
      if (!appUser) return [];
      return Array.isArray(appUser.share_contacts) ? appUser.share_contacts : [];
    }

    function renderShareContacts() {
      if (!shareContactsList) return;
      const contacts = getShareContacts();

      if (shareContactsFeedback) {
        shareContactsFeedback.textContent = '';
        shareContactsFeedback.classList.add('hidden');
        shareContactsFeedback.removeAttribute('data-tone');
      }

      shareContactsList.innerHTML = '';
      activeShareContactEditor = null;

      const ensureEmptyMessage = (message) => {
        if (!shareContactsEmpty) return;
        shareContactsEmpty.textContent = message;
        shareContactsEmpty.classList.remove('hidden');
      };

      if (!appUser) {
        ensureEmptyMessage('Inicia sesión para administrar tus contactos.');
        if (addShareContactBtn) addShareContactBtn.classList.add('hidden');
        return;
      }

      if (!contacts.length) {
        ensureEmptyMessage('Aún no agregas contactos para compartir tus recorridos.');
      } else if (shareContactsEmpty) {
        shareContactsEmpty.classList.add('hidden');
      }

      const makeInitials = (name, phone, index) => {
        if (typeof name === 'string' && name.trim()) {
          const parts = name.trim().split(/\s+/);
          const first = parts[0] ? parts[0][0] : '';
          const second = parts.length > 1 ? parts[1][0] : '';
          const label = (first + second).toUpperCase();
          if (label) return label;
        }
        if (typeof phone === 'string' && phone.trim()) {
          const digits = phone.replace(/[^0-9+]/g, '');
          if (digits) return digits.slice(-2).toUpperCase();
        }
        return `#${index + 1}`;
      };

      contacts.forEach((contact, index) => {
        const li = document.createElement('li');
        li.className = 'share-contact-item';
        li.dataset.contactIndex = String(index);

        const card = document.createElement('div');
        card.className = 'share-contact-card';

        const avatar = document.createElement('div');
        avatar.className = 'share-contact-avatar';
        avatar.textContent = makeInitials(contact && contact.name, contact && contact.phone, index);
        card.appendChild(avatar);

        const info = document.createElement('div');
        info.className = 'share-contact-info';
        const nameLine = document.createElement('div');
        nameLine.className = 'share-contact-name';
        nameLine.textContent = contact && contact.name ? contact.name : 'Contacto sin nombre';
        info.appendChild(nameLine);

        const meta = document.createElement('div');
        meta.className = 'share-contact-meta';
        if (contact && contact.phone) {
          const phoneChip = document.createElement('span');
          phoneChip.textContent = contact.phone;
          meta.appendChild(phoneChip);
        }
        info.appendChild(meta);
        if (contact && contact.email) {
          const emailLine = document.createElement('div');
          emailLine.className = 'share-contact-email';
          emailLine.textContent = contact.email;
          info.appendChild(emailLine);
        }
        card.appendChild(info);

        const actions = document.createElement('div');
        actions.className = 'share-contact-actions';

        const editBtn = document.createElement('button');
        editBtn.type = 'button';
        editBtn.className = 'share-contact-action';
        editBtn.dataset.shareAction = 'edit';
        editBtn.dataset.index = index;
        editBtn.textContent = 'Editar nombre';
        actions.appendChild(editBtn);

        const removeBtn = document.createElement('button');
        removeBtn.type = 'button';
        removeBtn.className = 'share-contact-remove';
        removeBtn.dataset.shareAction = 'remove';
        removeBtn.dataset.index = index;
        removeBtn.textContent = 'Eliminar';
        actions.appendChild(removeBtn);

        card.appendChild(actions);
        li.appendChild(card);

        const editPanel = document.createElement('div');
        editPanel.className = 'share-contact-edit hidden';
        editPanel.dataset.editIndex = index;

        const label = document.createElement('label');
        label.setAttribute('for', `shareContactEdit-${index}`);
        label.textContent = 'Nombre para mostrar';
        editPanel.appendChild(label);

        const input = document.createElement('input');
        input.id = `shareContactEdit-${index}`;
        input.type = 'text';
        input.className = 'share-contact-edit-input';
        input.dataset.editIndex = index;
        input.value = contact && contact.name ? contact.name : '';
        input.placeholder = 'Ej: Mamá';
        editPanel.appendChild(input);

        const buttons = document.createElement('div');
        buttons.className = 'share-contact-edit-actions';

        const cancelBtn = document.createElement('button');
        cancelBtn.type = 'button';
        cancelBtn.className = 'share-contact-cancel';
        cancelBtn.dataset.shareAction = 'cancel';
        cancelBtn.dataset.index = index;
        cancelBtn.textContent = 'Cancelar';
        buttons.appendChild(cancelBtn);

        const saveBtn = document.createElement('button');
        saveBtn.type = 'button';
        saveBtn.className = 'share-contact-save';
        saveBtn.dataset.shareAction = 'save';
        saveBtn.dataset.index = index;
        saveBtn.textContent = 'Guardar nombre';
        buttons.appendChild(saveBtn);

        editPanel.appendChild(buttons);
        li.appendChild(editPanel);

        shareContactsList.appendChild(li);
      });

      if (addShareContactBtn) {
        if (contacts.length >= 3) {
          addShareContactBtn.classList.add('hidden');
        } else {
          addShareContactBtn.classList.remove('hidden');
        }
      }
    }

    function setChatSidebarOpen(open) {
      if (!chatSidebar) return;
      chatSidebarOpen = !!open;
      chatSidebar.dataset.open = chatSidebarOpen ? '1' : '0';
      chatSidebar.setAttribute('aria-hidden', chatSidebarOpen ? 'false' : 'true');
      if (chatSidebarBackdrop) {
        chatSidebarBackdrop.dataset.visible = chatSidebarOpen ? '1' : '0';
        chatSidebarBackdrop.setAttribute('aria-hidden', chatSidebarOpen ? 'false' : 'true');
      }
      if (document && document.body) {
        document.body.style.overflow = chatSidebarOpen ? 'hidden' : '';
      }
    }

    function setActiveChatTab(tab) {
      if (tab !== 'assistant') {
        tab = 'assistant';
      }
      chatActiveTab = tab;
      storeLastChatTab(tab);
      if (chatTabButtons && chatTabButtons.length) {
        chatTabButtons.forEach((btn) => {
          if (!btn) return;
          const isActive = btn.dataset.chatTab === tab;
          if (isActive) btn.classList.add('chat-tab-active');
          else btn.classList.remove('chat-tab-active');
        });
      }
      if (chatListAssistant) {
        chatListAssistant.classList.toggle('hidden', tab !== 'assistant');
      }
    }

    function formatDateTime(iso) {
      if (!iso) return '';
      try {
        const date = new Date(iso);
        if (Number.isNaN(date.getTime())) return '';
        return date.toLocaleString('es-CO', { dateStyle: 'short', timeStyle: 'short' });
      } catch (err) {
        return '';
      }
    }

    function highlightActiveChat(targetId = activeChatId) {
      const items = document.querySelectorAll('.chat-sidebar-item');
      items.forEach((item) => {
        const same = Number(item.dataset.id) === Number(targetId || 0);
        if (same) item.dataset.active = '1';
        else item.dataset.active = '0';
      });
    }

    function createChatListItem(chatItem) {
      const container = document.createElement('div');
      container.className = 'chat-sidebar-item';
      container.dataset.id = chatItem.id;
      container.dataset.type = 'assistant';

      const main = document.createElement('button');
      main.type = 'button';
      main.className = 'chat-sidebar-item-main';

      const title = document.createElement('div');
      title.className = 'chat-sidebar-item-title';
      title.textContent = chatItem.title || 'Chat sin título';
      main.appendChild(title);

      const subtitle = document.createElement('div');
      subtitle.className = 'chat-sidebar-item-sub';
      subtitle.textContent = chatItem.updated_at
        ? `Actualizado: ${formatDateTime(chatItem.updated_at)}`
        : 'Sin mensajes recientes';
      main.appendChild(subtitle);

      main.addEventListener('click', () => {
        setChatSidebarOpen(false);
        setActiveChatTab('assistant');
        setActiveChat('assistant', chatItem.id, { keepSidebar: true });
      });

      const deleteBtn = document.createElement('button');
      deleteBtn.type = 'button';
      deleteBtn.className = 'chat-delete-btn';
      deleteBtn.dataset.id = chatItem.id;
      deleteBtn.dataset.type = 'assistant';
      deleteBtn.setAttribute('aria-label', `Eliminar chat ${chatItem.title || ''}`.trim());
      deleteBtn.textContent = '🗑️';

      container.appendChild(main);
      container.appendChild(deleteBtn);

      return container;
    }

    function renderChatLists() {
      if (!chatListAssistant) return;
      chatListAssistant.innerHTML = '';

      if (!appUser) {
        if (chatSidebarEmpty) {
          chatSidebarEmpty.textContent = 'Inicia sesión para guardar tus conversaciones.';
          chatSidebarEmpty.classList.remove('hidden');
        }
        setActiveChatTab('assistant');
        highlightActiveChat();
        return;
      }

      if (chatSidebarEmpty) {
        chatSidebarEmpty.classList.add('hidden');
      }

      if (assistantChats.length) {
        assistantChats.forEach((item) => {
          chatListAssistant.appendChild(createChatListItem(item));
        });
      } else {
        const empty = document.createElement('div');
        empty.className = 'chat-sidebar-empty';
        empty.textContent = 'No tienes chats guardados. Crea uno nuevo.';
        chatListAssistant.appendChild(empty);
      }

      setActiveChatTab('assistant');
      highlightActiveChat();
    }

    function openShareConversation(chatItem) {
      if (!appUser) {
        addMessage('bot', 'Inicia sesión para ver tus rutas compartidas.');
        return;
      }
      if (!chatItem) {
        addMessage('bot', 'No se encontró la ruta compartida seleccionada.');
        return;
      }
      const token = chatItem.token || '';
      if (!token) {
        addMessage('bot', 'No se encontró el enlace para esta ruta compartida.');
        return;
      }
      const url = `/share/${encodeURIComponent(token)}`;
      try {
        window.open(url, '_blank', 'noopener');
        addMessage('bot', 'Abriendo el historial compartido en una nueva pestaña.');
      } catch (err) {
        addMessage('bot', 'No se pudo abrir el historial compartido: ' + (err.message || err));
      }
    }

    function renderShareHistory() {
      if (!shareHistoryList) return;

      const history = Array.isArray(shareChats) ? shareChats : [];

      shareHistoryList.innerHTML = '';

      if (!appUser) {
        if (shareHistoryEmpty) {
          shareHistoryEmpty.textContent = 'Inicia sesión para revisar el historial.';
          shareHistoryEmpty.classList.remove('hidden');
        }
        return;
      }

      if (!history.length) {
        if (shareHistoryEmpty) {
          shareHistoryEmpty.textContent = 'Aún no compartes rutas.';
          shareHistoryEmpty.classList.remove('hidden');
        }
        return;
      }

      if (shareHistoryEmpty) {
        shareHistoryEmpty.classList.add('hidden');
      }

      const fragment = document.createDocumentFragment();

      history.forEach((item) => {
        const li = document.createElement('li');
        li.className = 'share-history-card';

        const title = document.createElement('div');
        title.className = 'share-history-title';
        title.textContent = item.route_name || 'Ruta compartida';
        li.appendChild(title);

        const meta = document.createElement('div');
        meta.className = 'share-history-meta';

        const contactChip = document.createElement('span');
        contactChip.textContent = `Contacto: ${item.contact_name || item.contact_phone || item.share_phone || '—'}`;
        meta.appendChild(contactChip);

        const snapshot = item.route_snapshot && typeof item.route_snapshot === 'object' ? item.route_snapshot : {};
        const addressValue = snapshot.address
          || (snapshot.to && typeof snapshot.to === 'object' ? snapshot.to.address : null);
        if (addressValue) {
          const addressLine = document.createElement('div');
          addressLine.textContent = `Dirección: ${addressValue}`;
          meta.appendChild(addressLine);
        } else if (snapshot.to && typeof snapshot.to === 'object'
          && typeof snapshot.to.lat === 'number' && typeof snapshot.to.lng === 'number') {
          const coordsLine = document.createElement('div');
          coordsLine.textContent = `Coordenadas destino: ${snapshot.to.lat.toFixed(5)}, ${snapshot.to.lng.toFixed(5)}`;
          meta.appendChild(coordsLine);
        }

        const statusChip = document.createElement('span');
        const isActive = !!item.active;
        if (isActive) {
          statusChip.textContent = 'Activa';
        } else {
          const finishedLabel = item.ended_at
            ? formatDateTime(item.ended_at)
            : (item.updated_at ? formatDateTime(item.updated_at) : '');
          statusChip.textContent = finishedLabel ? `Finalizada: ${finishedLabel}` : 'Finalizada';
        }
        meta.appendChild(statusChip);

        if (isActive && item.updated_at) {
          const updatedLine = document.createElement('div');
          updatedLine.className = 'share-history-updated';
          updatedLine.textContent = `Actualizada: ${formatDateTime(item.updated_at)}`;
          meta.appendChild(updatedLine);
        }

        if (!isActive) {
          const lastLocation = item.last_location && typeof item.last_location === 'object'
            ? item.last_location
            : null;
          if (lastLocation && typeof lastLocation.lat === 'number' && typeof lastLocation.lng === 'number') {
            const finalLine = document.createElement('div');
            finalLine.className = 'share-history-updated';
            const coordsText = `${lastLocation.lat.toFixed(5)}, ${lastLocation.lng.toFixed(5)}`;
            const finalTs = item.last_location_at || item.ended_at || item.updated_at;
            finalLine.textContent = finalTs
              ? `Última ubicación guardada (${formatDateTime(finalTs)}): ${coordsText}`
              : `Última ubicación guardada: ${coordsText}`;
            meta.appendChild(finalLine);
          }
        }

        if (snapshot && snapshot.approximate) {
          const approxLine = document.createElement('div');
          approxLine.className = 'share-history-warning';
          approxLine.textContent = 'Ubicación aproximada según los datos disponibles.';
          meta.appendChild(approxLine);
        }

        const modeSummary = snapshot && (snapshot.mode_durations || snapshot.modeDurations);
        if (modeSummary && typeof modeSummary === 'object') {
          const durationParts = [];
          MODE_DISPLAY_ORDER.forEach((mode) => {
            const info = modeSummary[mode];
            if (!info) return;
            const label = typeof info.formatted === 'string' && info.formatted
              ? info.formatted
              : formatMinutesToLabel(info.minutes);
            if (!label) return;
            const config = getProfileConfig(mode);
            const pieces = [`${config.label}: ${label}`];
            const chipDistance = formatDistanceKm(info.distanceKm ?? info.distance_km);
            if (chipDistance) {
              pieces.push(chipDistance);
            }
            durationParts.push(pieces.join(' · '));
          });
          if (durationParts.length) {
            const durationLine = document.createElement('div');
            durationLine.textContent = 'Tiempos estimados · ' + durationParts.join(' · ');
            meta.appendChild(durationLine);
          }
        }

        li.appendChild(meta);

        const actions = document.createElement('div');
        actions.className = 'share-history-actions';

        const openBtn = document.createElement('button');
        openBtn.type = 'button';
        openBtn.dataset.shareOpen = item.id;
        openBtn.className = 'share-history-open';
        openBtn.textContent = 'Ver conversación';
        actions.appendChild(openBtn);

        const deleteBtn = document.createElement('button');
        deleteBtn.type = 'button';
        deleteBtn.dataset.shareDelete = item.id;
        deleteBtn.className = 'share-history-delete';
        deleteBtn.textContent = 'Eliminar';
        actions.appendChild(deleteBtn);

        li.appendChild(actions);
        fragment.appendChild(li);
      });

      shareHistoryList.appendChild(fragment);
    }

    async function deleteAllAssistantChats() {
      if (!appUser) {
        addMessage('bot', 'Inicia sesión para administrar tus chats.');
        return;
      }
      const confirmed = await showConfirm('¿Eliminar todos tus chats personales? Esta acción no se puede deshacer.', { acceptText: 'Eliminar', cancelText: 'Cancelar' });
      if (!confirmed) return;
      if (deleteAllChatsBtn) deleteAllChatsBtn.disabled = true;
      showProfileGeneralFeedback('Eliminando tus chats personales…', 'info');
      try {
        const res = await fetch('/api/chats', { method: 'DELETE' });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
          throw new Error(data.error || 'No se pudo borrar tus chats personales.');
        }

        const existingIds = Array.isArray(assistantChats)
          ? assistantChats.map((item) => item && item.id).filter((id) => Number.isFinite(Number(id)))
          : [];
        existingIds.forEach((id) => clearAssistantSnapshot(id));
        assistantChats = [];
        activeChatId = null;
        activeChatMeta = null;
        activeChatHasUserMessages = false;
        activeChatIsDraft = false;
        clearStoredActiveChatState(appUser ? appUser.id : null);
        if (appUser && appUser.id) {
          clearStoredLastAssistantChatId(appUser.id);
        }

        await loadChatHistory({ skipActiveReload: true });
        startNewAssistantDraft({ keepSidebar: true });
        showProfileGeneralFeedback(data.deleted ? `Se borraron ${data.deleted} chats personales.` : 'Se borraron tus chats personales.', 'success');
        addMessage('bot', 'Tus chats personales fueron eliminados.');
      } catch (err) {
        const message = err && err.message ? err.message : 'No se pudo borrar tus chats personales.';
        showProfileGeneralFeedback(message, 'error');
        addMessage('bot', '⚠️ ' + message);
      } finally {
        if (deleteAllChatsBtn) deleteAllChatsBtn.disabled = false;
      }
    }

    async function deleteAllShareChatHistory() {
      if (!appUser) {
        addMessage('bot', 'Inicia sesión para administrar tus chats compartidos.');
        return;
      }
      const confirmed = await showConfirm('¿Eliminar todos tus chats compartidos? Se cerrarán las sesiones activas.', { acceptText: 'Eliminar', cancelText: 'Cancelar' });
      if (!confirmed) return;
      if (deleteAllShareChatsBtn) deleteAllShareChatsBtn.disabled = true;
      showProfileGeneralFeedback('Eliminando tus chats compartidos…', 'info');
      try {
        const res = await fetch('/api/share/chats', { method: 'DELETE' });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
          throw new Error(data.error || 'No se pudo borrar tus chats compartidos.');
        }

        shareChats = [];
        renderShareHistory();
        await loadChatHistory({ skipActiveReload: true });
        showProfileGeneralFeedback(data.deleted ? `Se borraron ${data.deleted} chats compartidos.` : 'Se borraron tus chats compartidos.', 'success');
        addMessage('bot', 'Tus chats compartidos fueron eliminados.');
      } catch (err) {
        const message = err && err.message ? err.message : 'No se pudo borrar tus chats compartidos.';
        showProfileGeneralFeedback(message, 'error');
        addMessage('bot', '⚠️ ' + message);
      } finally {
        if (deleteAllShareChatsBtn) deleteAllShareChatsBtn.disabled = false;
      }
    }

    async function confirmAndDeleteChat(type, id) {
      if (!appUser) {
        addMessage('bot', 'Inicia sesión para administrar tus chats.');
        return;
      }
      const numericId = Number(id);
      if (Number.isNaN(numericId)) return;
      const isAssistant = type === 'assistant';
      const sourceList = isAssistant ? assistantChats : shareChats;
      const item = sourceList.find((chatItem) => Number(chatItem.id) === numericId) || null;
      const label = isAssistant
        ? (item && item.title) || `Chat ${numericId}`
        : (item && item.route_name) || `Ruta ${numericId}`;
      const question = isAssistant
        ? `¿Eliminar el chat "${label}"? Se borrará definitivamente.`
        : `¿Eliminar el historial compartido "${label}"?`;
      const confirmed = await showConfirm(question, { acceptText: 'Eliminar', cancelText: 'Cancelar' });
      if (!confirmed) return;

      const endpoint = isAssistant ? `/api/chats/${numericId}` : `/api/share/chats/${numericId}`;
      try {
        const res = await fetch(endpoint, { method: 'DELETE' });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
          throw new Error(data.error || 'No se pudo eliminar el chat.');
        }

        if (isAssistant) {
          assistantChats = assistantChats.filter((chatItem) => Number(chatItem.id) !== numericId);
          clearAssistantSnapshot(numericId);
          if (activeChatType === 'assistant' && Number(activeChatId) === numericId) {
            activeChatId = null;
            activeChatMeta = null;
          }
          if (appUser && appUser.id) {
            clearStoredLastAssistantChatId(appUser.id, numericId);
          }
          clearStoredActiveChatState(appUser ? appUser.id : null, numericId);
          startNewAssistantDraft();
        } else {
          shareChats = shareChats.filter((chatItem) => Number(chatItem.id) !== numericId);
          renderShareHistory();
        }

        await loadChatHistory({ skipActiveReload: true });
        addMessage('bot', isAssistant ? 'Chat eliminado.' : 'Historial compartido eliminado.');
      } catch (err) {
        addMessage('bot', '⚠️ ' + (err.message || 'No se pudo eliminar el chat.'));
      }
    }

    function createChatBubble(role, text, options = {}) {
      if (!chat) return null;
      const wrap = document.createElement('div');
      wrap.className = `chat-row ${role === 'user' ? 'user' : 'bot'} fade-in`;

      const avatar = document.createElement('div');
      avatar.className = 'chat-avatar';
      if (role === 'user') {
        avatar.textContent = options.avatar || '🧑';
      } else {
        const iconUrl = options.avatarUrl || BOT_ICON_URL || null;
        if (iconUrl) {
          const img = document.createElement('img');
          img.src = iconUrl;
          img.alt = options.avatarLabel || 'CartiBot';
          img.width = 34;
          img.height = 34;
          avatar.appendChild(img);
        } else {
          avatar.textContent = options.avatar || '🤖';
        }
      }

      const bubble = document.createElement('div');
      bubble.className = `chat-bubble ${role === 'user' ? 'user' : 'bot'}`;
      if (options.emergency) {
        bubble.classList.add('emergency');
      }
      if (options.label) {
        const label = document.createElement('span');
        label.className = 'chat-bubble-label';
        label.textContent = options.label;
        bubble.appendChild(label);
      }
      const textNode = document.createElement('div');
      textNode.textContent = text;
      bubble.appendChild(textNode);

      if (role === 'user') {
        wrap.appendChild(bubble);
        wrap.appendChild(avatar);
      } else {
        wrap.appendChild(avatar);
        wrap.appendChild(bubble);
      }

      return wrap;
    }

    function appendChatBubble(role, text, options = {}) {
      if (!chat) return;
      const bubble = createChatBubble(role, text, options);
      if (!bubble) return;
      chat.appendChild(bubble);
      chat.scrollTop = chat.scrollHeight;
    }

    function renderChatMessages(messages) {
      if (!chat) return;
      chat.dataset.context = 'assistant';
      chat.innerHTML = '';

      if (!Array.isArray(messages) || !messages.length) {
        appendChatBubble('bot', CHAT_GREETING);
        return;
      }

      messages.forEach((msg) => {
        const payloadText = msg && (msg.text || msg.message) ? (msg.text || msg.message) : '';
        if (!payloadText) return;
        const role = msg.sender === 'user' ? 'user' : 'bot';
        appendChatBubble(role, payloadText, { emergency: !!msg.emergency });
      });
    }

    function updateChatHeader(meta) {
      if (!chatTitleEl || !chatSubtitleEl) return;
      chatTitleEl.textContent = meta && meta.title ? meta.title : 'Chat inteligente';
      chatSubtitleEl.textContent = 'Conversación estilo mensajería para planear tu ruta.';
    }

    function setChatComposerEnabled(enabled, hint) {
      if (!form) return;
      const submitBtn = form.querySelector('button[type="submit"]');
      if (input) {
        input.disabled = !enabled;
        if (!enabled) {
          input.value = '';
          input.placeholder = hint || 'Selecciona un chat personal para escribir.';
        } else {
          input.placeholder = 'Escribe tu mensaje...';
        }
      }
      if (submitBtn) submitBtn.disabled = !enabled;
      if (voiceBtn) {
        voiceBtn.disabled = !enabled;
        if (!enabled) voiceBtn.classList.add('disabled');
        else voiceBtn.classList.remove('disabled');
      }
      form.dataset.disabled = enabled ? '' : '1';
    }

    async function fetchAssistantChat(chatId) {
      const res = await fetch(`/api/chats/${chatId}/messages`, { cache: 'no-store' });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(data.error || 'No se pudo cargar el chat.');
      }
      return data;
    }

    async function setActiveChat(type, id, options = {}) {
      if (!id) return;
      const keepSidebar = !!options.keepSidebar;
      const normalizedType = type === 'assistant' ? 'assistant' : 'assistant';
      const previousType = activeChatType;
      const previousId = activeChatId;
      const switchingToDifferentChat = !(previousType === normalizedType && Number(previousId || 0) === Number(id));

      if (previousType === 'assistant' && previousId) {
        captureAssistantSnapshot(previousId);
      }

      activeChatType = 'assistant';
      activeChatId = id;
      activeChatIsDraft = false;
      highlightActiveChat(id, 'assistant');

      if (!appUser) {
        setChatComposerEnabled(false, 'Inicia sesión para chatear.');
      } else {
        setChatComposerEnabled(true);
      }

      try {
        isFetchingChat = true;
        const data = await fetchAssistantChat(id);
        activeChatMeta = data.chat || null;
        const messageList = Array.isArray(data.messages) ? data.messages : [];
        activeChatHasUserMessages = messageList.some((msg) => msg && msg.sender === 'user');
        renderChatMessages(messageList);
        updateChatHeader(activeChatMeta);
        highlightActiveChat(id, 'assistant');
        if (!keepSidebar && window.innerWidth < 1024) {
          setChatSidebarOpen(false);
        }
        if (!appUser) {
          setChatComposerEnabled(false, 'Inicia sesión para chatear.');
        } else {
          setChatComposerEnabled(true);
          if (Object.prototype.hasOwnProperty.call(data, 'snapshot')) {
            storeAssistantSnapshotFromServer(id, data.snapshot);
          }
          if (switchingToDifferentChat) {
            await applyAssistantSnapshot(id);
          }
          if (appUser && appUser.id) {
            storeLastAssistantChatId(appUser.id, id);
          }
          storeActiveChatState(appUser ? appUser.id : null, 'assistant', id);
        }
      } catch (err) {
        console.warn('No se pudo cargar el chat', err);
        activeChatMeta = null;
        activeChatHasUserMessages = false;
        renderChatMessages([]);
        updateChatHeader(null);
        const hint = appUser ? (err.message || 'No se pudo cargar el chat.') : 'Inicia sesión para chatear.';
        setChatComposerEnabled(false, hint);
      } finally {
        isFetchingChat = false;
      }
    }

    async function refreshActiveChatMessages() {
      if (!activeChatId) return;
      await setActiveChat(activeChatType, activeChatId, { keepSidebar: true });
    }

    async function loadChatHistory(options = {}) {
      if (!appUser) {
        assistantChats = [];
        shareChats = [];
        renderChatLists();
        renderShareHistory();
        activeChatId = null;
        activeChatMeta = null;
        activeChatType = 'assistant';
        chatActiveTab = 'assistant';
        activeChatIsDraft = true;
        activeChatHasUserMessages = false;
        renderChatMessages([]);
        updateChatHeader(null);
        setChatComposerEnabled(true);
        return;
      }

      try {
        const res = await fetch('/api/chats/history', { cache: 'no-store' });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
          throw new Error(data.error || 'No se pudo cargar el historial.');
        }
        assistantChats = Array.isArray(data.assistant_chats) ? data.assistant_chats : [];
        shareChats = Array.isArray(data.share_chats) ? data.share_chats : [];
        renderChatLists();
        renderShareHistory();

        const skipActiveReload = !!options.skipActiveReload;
        let targetId = options.targetId;

        if (!targetId) {
          const storedState = getStoredActiveChatState(appUser ? appUser.id : null);
          if (storedState && storedState.type === 'assistant' && storedState.id) {
            if (assistantChats.some((c) => Number(c.id) === Number(storedState.id))) {
              targetId = storedState.id;
            }
          }
        }

        if (!targetId && appUser && appUser.id) {
          const stored = getStoredLastAssistantChatId(appUser.id);
          if (stored && assistantChats.some((c) => Number(c.id) === Number(stored))) {
            targetId = stored;
          }
        }

        if (!targetId && activeChatType === 'assistant' && activeChatId && assistantChats.some((c) => Number(c.id) === Number(activeChatId))) {
          targetId = activeChatId;
        } else if (!targetId && !activeChatIsDraft && assistantChats.length) {
          targetId = assistantChats[0].id;
        }

        if (targetId && !skipActiveReload) {
          setActiveChatTab(chatActiveTab || 'assistant');
          await setActiveChat('assistant', targetId, { keepSidebar: true });
        } else {
          setActiveChatTab(chatActiveTab || 'assistant');
          highlightActiveChat();
          if (!targetId) {
            if (activeChatIsDraft && appUser) {
              setChatComposerEnabled(true);
            } else {
              const hint = assistantChats.length ? 'Selecciona un chat para escribir.' : 'Crea un nuevo chat para comenzar.';
              setChatComposerEnabled(false, hint);
            }
          }
        }
      } catch (err) {
        console.warn('No se pudo cargar el historial de chats', err);
      }
    }

    function handleCreateNewChat(triggerBtn) {
      if (!appUser) {
        addMessage('bot', 'Inicia sesión para crear un chat personal.');
        return;
      }
      if (triggerBtn) triggerBtn.disabled = true;
      try {
        if ((activeChatIsDraft && !activeChatHasUserMessages) || (activeChatId && !activeChatHasUserMessages)) {
          setChatSidebarOpen(false);
          return;
        }
        startNewAssistantDraft();
      } finally {
        if (triggerBtn) triggerBtn.disabled = false;
      }
    }

    function startNewAssistantDraft(options = {}) {
      if (!appUser) {
        activeChatType = 'assistant';
        activeChatId = null;
        activeChatMeta = null;
        activeChatIsDraft = false;
        activeChatHasUserMessages = false;
        highlightActiveChat();
        renderChatMessages([]);
        updateChatHeader(null);
        setChatComposerEnabled(false, 'Inicia sesión para chatear.');
        return;
      }

      activeChatType = 'assistant';
      activeChatId = null;
      activeChatMeta = null;
      activeChatIsDraft = true;
      activeChatHasUserMessages = false;
      clearStoredActiveChatState(appUser ? appUser.id : null);
      setActiveChatTab('assistant');
      highlightActiveChat();
      renderChatMessages([]);
      updateChatHeader(null);
      resetAssistantContext();
      setChatComposerEnabled(true);
      if (input && typeof input.focus === 'function') {
        try { input.focus({ preventScroll: true }); }
        catch (err) { /* ignore focus errors */ }
      }
      if (!options.keepSidebar) {
        setChatSidebarOpen(false);
      }
    }

    function resetAssistantContext() {
      if (list) list.innerHTML = '';
      clearMarkers();
      clearRoute();
      hideModal(routeModalNew);
      hideModal(routeModalView);
      map.setView(DEFAULT_CENTER, 13);
      lastRenderedPlaces = [];
      lastRenderedIntent = null;
      if (activeChatType === 'assistant' && activeChatId) {
        setAssistantSnapshot(activeChatId, { places: [], intent: null });
      }
    }

    function resetShareContactForm() {
      if (shareContactNameInput) shareContactNameInput.value = '';
      if (shareContactEmailInput) shareContactEmailInput.value = '';
      resetPhoneField(shareContactPhoneCodeSelect, shareContactPhoneInput);
      markInputError(shareContactNameInput, false);
      markInputError(shareContactEmailInput, false);
      markInputError(shareContactPhoneInput, false);
      if (shareContactError) {
        shareContactError.textContent = '';
        shareContactError.classList.add('hidden');
      }
    }

    function validateShareContactForm() {
      const errors = [];
      const name = shareContactNameInput ? shareContactNameInput.value.trim() : '';
      const email = shareContactEmailInput ? shareContactEmailInput.value.trim() : '';
      const phoneValue = buildPhoneValue(shareContactPhoneCodeSelect, shareContactPhoneInput);
      const phoneDigits = normalizePhoneDigits(shareContactPhoneInput ? shareContactPhoneInput.value : '');

      markInputError(shareContactNameInput, false);
      markInputError(shareContactEmailInput, false);
      markInputError(shareContactPhoneInput, false);

      if (name.length < 2) {
        errors.push('Ingresa el nombre del contacto.');
        markInputError(shareContactNameInput, true);
      }

      if (email && !validateEmail(email)) {
        errors.push('El correo del contacto no es válido.');
        markInputError(shareContactEmailInput, true);
      }

      if (!phoneDigits || phoneDigits.length < 7 || !phoneValue) {
        errors.push('Ingresa un teléfono válido para el contacto.');
        markInputError(shareContactPhoneInput, true);
      }

      if (errors.length) {
        if (shareContactError) {
          shareContactError.textContent = errors.join(' ');
          shareContactError.classList.remove('hidden');
        }
        return null;
      }

      if (shareContactError) {
        shareContactError.textContent = '';
        shareContactError.classList.add('hidden');
      }

      return { name, email, phone: phoneValue };
    }

    function openProfileModal() {
      if (!profileModal) return;
      if (!appUser) {
        addMessage('bot', 'Necesitas iniciar sesión para ver tu perfil.');
        return;
      }
      setActiveProfileTab('general');
      renderShareContacts();
      renderShareHistory();
      showProfileGeneralFeedback('', 'info');
      showModal(profileModal);
    }

    async function handleAddShareContact() {
      if (!appUser) {
        if (shareContactError) {
          shareContactError.textContent = 'Debes iniciar sesión para agregar contactos.';
          shareContactError.classList.remove('hidden');
        }
        return;
      }

      const validated = validateShareContactForm();
      if (!validated) {
        return;
      }
      const { name, email, phone } = validated;

      if (saveShareContactBtn) saveShareContactBtn.disabled = true;

      try {
        const res = await fetch('/api/share/contacts', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ name, email, phone })
        });
        const data = await res.json();
        if (!res.ok) {
          throw new Error(data.error || 'No se pudo guardar el contacto.');
        }
        hideModal(shareContactModal);
        resetShareContactForm();
        await refreshAppUser();
        setActiveProfileTab('share');
        showModal(profileModal);
        addMessage('bot', 'Contacto agregado para compartir rutas.');
      } catch (err) {
        if (shareContactError) {
          shareContactError.textContent = err.message;
          shareContactError.classList.remove('hidden');
        }
      } finally {
        if (saveShareContactBtn) saveShareContactBtn.disabled = false;
      }
    }

    function openShareContactModal() {
      if (!shareContactModal) return;
      if (!appUser) {
        addMessage('bot', 'Necesitas iniciar sesión para administrar contactos.');
        return;
      }
      resetShareContactForm();
      showModal(shareContactModal);
    }

    function openShareSelectModal() {
      if (!shareSelectModal || !shareSelectList) return;
      const contacts = getShareContacts();
      shareSelectList.innerHTML = '';
      contacts.forEach((contact, index) => {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'w-full text-left rounded-xl px-4 py-2 border border-emerald-200 bg-emerald-50 text-sm hover:bg-emerald-100';
        const labelParts = [];
        if (contact && contact.name) labelParts.push(contact.name);
        if (contact && contact.phone) labelParts.push(contact.phone);
        btn.textContent = labelParts.join(' · ') || `Contacto ${index + 1}`;
        btn.dataset.index = index;
        shareSelectList.appendChild(btn);
      });
      showModal(shareSelectModal);
    }

    async function startShareWithContact(index) {
      const contacts = getShareContacts();
      if (!currentRouteInfo) {
        addMessage('bot', 'No hay una ruta activa para compartir.');
        return;
      }
      if (!appUser) {
        addMessage('bot', 'Necesitas iniciar sesión para compartir rutas.');
        return;
      }
      if (shareToken) {
        addMessage('bot', 'Ya estás compartiendo esta ruta.');
        return;
      }
      if (!contacts[index]) {
        addMessage('bot', 'No se encontró el contacto seleccionado.');
        return;
      }
      if (!shareRouteBtn) return;

      shareRouteBtn.disabled = true;
      shareRouteBtn.textContent = 'Compartiendo...';

      const coords = currentRouteInfo.raw && currentRouteInfo.raw.geometry && Array.isArray(currentRouteInfo.raw.geometry.coordinates)
        ? currentRouteInfo.raw.geometry.coordinates.map(c => ({ lat: c[1], lng: c[0] }))
        : [];

      try {
        const res = await fetch('/api/share/start', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            contact_index: index,
            route: {
              name: currentRouteInfo.name,
              profile: currentRouteInfo.profile,
              profile_label: getProfileDisplay(currentRouteInfo.profile || 'driving'),
              distance_km: Number.isFinite(currentRouteInfo.distKm)
                ? Number((currentRouteInfo.distKm).toFixed(2))
                : null,
              duration_min: Number.isFinite(currentRouteInfo.durMin) ? currentRouteInfo.durMin : null,
              to: currentRouteInfo.to || null,
              from: currentRouteInfo.from || null,
              address: currentRouteInfo.address || null,
              approximate: !!currentRouteInfo.approximate,
              mode_durations: currentRouteInfo.modeDurations || null,
              coords: coords,
            }
          })
        });
        const data = await res.json();
        if (!res.ok) {
          throw new Error(data.error || 'No se pudo compartir la ruta.');
        }
        shareToken = data.token;
        shareCoordsSent = coords.length > 0;
        if (coords.length) {
          const firstPoint = coords[0];
          const lastPoint = coords[coords.length - 1];
          shareCoordsSignature = `${coords.length}:${firstPoint.lat.toFixed(5)},${firstPoint.lng.toFixed(5)}:${lastPoint.lat.toFixed(5)},${lastPoint.lng.toFixed(5)}`;
        } else {
          shareCoordsSignature = null;
        }
        shareLastLocationSentAt = 0;
        shareActiveContactName = data.contact || (contacts[index].name || contacts[index].phone);
        shareStopNoticeSent = false;
        markShareActive(shareActiveContactName);
        addMessage('bot', 'Tu ruta se está compartiendo por WhatsApp.');
        if (data.url) {
          window.open(data.url, '_blank', 'noopener');
        }
        await loadChatHistory({ skipActiveReload: true });
        if (lastKnownLocation && typeof lastKnownLocation.lat === 'number' && typeof lastKnownLocation.lng === 'number') {
          maybeSendShareLocation(lastKnownLocation.lat, lastKnownLocation.lng, lastKnownLocation.accuracy);
        }
      } catch (err) {
        addMessage('bot', '⚠️ Error al compartir: ' + err.message);
        shareRouteBtn.disabled = false;
        shareRouteBtn.textContent = 'Compartir';
      }

      updateShareUI();
    }

    async function refreshAppUser() {
      try {
        const res = await fetch('/api/me');
        if (!res.ok) throw new Error('Respuesta inválida');
        const data = await res.json();
        if (data.authenticated) {
          setAppUser(data);
        } else {
          setAppUser(null);
        }
      } catch (err) {
        console.warn('No se pudo actualizar la sesión del usuario', err);
      }
      return appUser;
    }

    function markShareActive(contactName) {
      if (!shareStatus) return;
      if (contactName) {
        shareActiveContactName = contactName;
      }
      const contacts = getShareContacts();
      const fallback = contacts.length ? (contacts[0].name || contacts[0].phone) : null;
      const label = shareActiveContactName || fallback || 'tu contacto';
      shareStatus.dataset.state = 'active';
      shareStatus.textContent = 'Compartiendo con ' + label;
      shareStatus.classList.remove('hidden');
    }

    function markShareStopped(message) {
      if (!shareStatus) return;
      shareActiveContactName = null;
      shareStatus.dataset.state = 'ended';
      shareStatus.textContent = message || 'Compartir detenido.';
      shareStatus.classList.remove('hidden');
    }

    function openUserMenu() {
      if (!appUser || !userMenu) return;
      userMenu.classList.remove('hidden');
      userMenuOpen = true;
      if (loginBtnHeader) {
        loginBtnHeader.setAttribute('aria-expanded', 'true');
      }
    }

    function closeUserMenu() {
      if (userMenu) {
        userMenu.classList.add('hidden');
      }
      userMenuOpen = false;
      if (loginBtnHeader) {
        loginBtnHeader.setAttribute('aria-expanded', 'false');
      }
    }

    function toggleUserMenu() {
      if (!appUser) return;
      if (userMenuOpen) {
        closeUserMenu();
      } else {
        openUserMenu();
      }
    }

    function updateAuthUI() {
      if (!loginBtnLabel) return;
      const isAuthenticated = !!(appUser && (appUser.authenticated === undefined || appUser.authenticated));

      if (!isAuthenticated) {
        loginBtnLabel.textContent = 'Iniciar sesión';
        if (userMenuCaret) userMenuCaret.classList.add('hidden');
        if (logoutBtn) logoutBtn.disabled = true;
        if (userMenuGreeting) userMenuGreeting.textContent = '';
      if (userMenuEmail) {
        userMenuEmail.textContent = '';
        userMenuEmail.classList.add('hidden');
      }
      if (favoritesHeaderBtn) {
        favoritesHeaderBtn.classList.add('hidden');
        favoritesHeaderBtn.disabled = true;
      }
      closeUserMenu();
      return;
    }

      const displayName = appUser.name || appUser.user_name || 'Usuario';
      const displayEmail = appUser.email || appUser.user_email || '';
      loginBtnLabel.textContent = `Hola, ${displayName}`;
      if (userMenuCaret) userMenuCaret.classList.remove('hidden');
      if (logoutBtn) logoutBtn.disabled = false;
      if (userMenuGreeting) userMenuGreeting.textContent = `Hola, ${displayName}`;
      if (userMenuEmail) {
        userMenuEmail.textContent = displayEmail;
        if (displayEmail) {
          userMenuEmail.classList.remove('hidden');
        } else {
          userMenuEmail.classList.add('hidden');
        }
      }
      if (favoritesHeaderBtn) {
        favoritesHeaderBtn.classList.remove('hidden');
        favoritesHeaderBtn.disabled = false;
      }
    }

    function updateChatHistoryVisibility() {
      const isAuthenticated = !!(appUser && (appUser.authenticated === undefined || appUser.authenticated));
      if (chatSidebarToggle) chatSidebarToggle.classList.toggle('guest-hidden', !isAuthenticated);
      if (chatSidebar) chatSidebar.classList.toggle('guest-hidden', !isAuthenticated);
      if (chatSidebarBackdrop) chatSidebarBackdrop.classList.toggle('guest-hidden', !isAuthenticated);
      if (newChatButtons && newChatButtons.length) {
        newChatButtons.forEach((btn) => {
          if (!btn) return;
          btn.classList.toggle('guest-hidden', !isAuthenticated);
        });
      }
      if (!isAuthenticated) {
        setChatSidebarOpen(false);
      }
    }

    function setAppUser(user) {
      appUser = user;
      if (appUser) {
        if (!Array.isArray(appUser.share_contacts)) {
          appUser.share_contacts = [];
        }
        fetchFavoriteRoutes({ silent: true });
      } else {
        closeUserMenu();
        shareActiveContactName = null;
        assistantSnapshots = {};
        persistAssistantSnapshots();
        snapshotSyncTimers.forEach((timer) => { if (timer) clearTimeout(timer); });
        snapshotSyncTimers.clear();
        lastRenderedPlaces = [];
        lastRenderedIntent = null;
        suppressRoutePersistence = true;
        clearRoute();
        suppressRoutePersistence = false;
        clearMarkers();
        if (list) list.innerHTML = '';
        assistantChats = [];
        shareChats = [];
        applyFavoriteData([]);
        favoritesLoaded = false;
        if (favoritesModal) hideModal(favoritesModal);
        updateFavoriteToggleUI();
      }
      updateAuthUI();
      updateChatHistoryVisibility();
      renderShareContacts();
      renderShareHistory();
      updateShareUI();
      loadChatHistory().catch((err) => {
        console.warn('No se pudo actualizar el historial de chat', err);
      });
    }

    function updateShareUI() {
      if (!shareRouteBtn) return;
      const hasContacts = !!(appUser && getShareContacts().length);
      if (!currentRouteInfo || !hasContacts) {
        shareRouteBtn.classList.add('hidden');
        shareRouteBtn.disabled = false;
        shareRouteBtn.textContent = 'Compartir';
        if (shareStatus && shareStatus.dataset.state !== 'ended') {
          shareStatus.classList.add('hidden');
          shareStatus.dataset.state = 'idle';
        }
        return;
      }

      shareRouteBtn.classList.remove('hidden');
      if (shareToken) {
        shareRouteBtn.disabled = true;
        shareRouteBtn.textContent = 'Compartiendo...';
        markShareActive();
      } else {
        shareRouteBtn.disabled = false;
        shareRouteBtn.textContent = 'Compartir';
        if (shareStatus && shareStatus.dataset.state !== 'ended') {
          shareStatus.classList.add('hidden');
          shareStatus.dataset.state = 'idle';
        }
      }
    }

    async function stopSharingRoute(sendRequest = true, message) {
      if (!shareToken) {
        if (message && shareStatus && shareStatus.dataset.state === 'active') {
          markShareStopped(message);
        }
        updateShareUI();
        return;
      }
      const tokenToStop = shareToken;
      if (sendRequest) {
        try {
          await fetch(`/api/share/${tokenToStop}/stop`, { method: 'POST' });
        } catch (err) {
          console.warn('No se pudo notificar fin de compartición', err);
        }
      }
      shareToken = null;
      shareCoordsSent = false;
      shareLastLocationSentAt = 0;
      shareCoordsSignature = null;
      shareActiveContactName = null;
      shareStopNoticeSent = false;
      if (message) {
        markShareStopped(message);
      } else {
        markShareStopped('Compartir detenido.');
      }
      try {
        await loadChatHistory({ skipActiveReload: true });
      } catch (err) {
        console.warn('No se pudo actualizar el historial compartido tras detener la ruta', err);
      }
      updateShareUI();
    }

    function notifyShareStop(reason = 'unload') {
      const token = shareToken;
      if (!token || shareStopNoticeSent) return;
      shareStopNoticeSent = true;
      const stopUrl = `/api/share/${token}/stop`;
      const payload = JSON.stringify({ reason });
      let sent = false;
      if (navigator && typeof navigator.sendBeacon === 'function') {
        try {
          const blob = new Blob([payload], { type: 'application/json' });
          sent = navigator.sendBeacon(stopUrl, blob);
        } catch (err) {
          sent = false;
        }
      }
      if (!sent) {
        try {
          fetch(stopUrl, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: payload,
            keepalive: true,
          }).catch(() => {});
        } catch (err) {
          // ignore
        }
      }
    }

    async function maybeSendShareLocation(lat, lng, accuracy) {
      if (!shareToken) return;
      const now = Date.now();
      if (now - shareLastLocationSentAt < SHARE_LOCATION_MIN_MS) return;
      shareLastLocationSentAt = now;

      const payload = {
        lat,
        lng,
        accuracy: typeof accuracy === 'number' ? accuracy : null,
      };

      if (currentRouteInfo) {
        payload.route = {
          distance_km: Number.isFinite(currentRouteInfo.distKm)
            ? Number((currentRouteInfo.distKm).toFixed(2))
            : null,
          duration_min: Number.isFinite(currentRouteInfo.durMin) ? currentRouteInfo.durMin : null,
          to: currentRouteInfo.to || null,
          profile: currentRouteInfo.profile || null,
          profile_label: getProfileDisplay(currentRouteInfo.profile || 'driving'),
          mode_durations: currentRouteInfo.modeDurations || null,
        };
        const coordsForShare = getCurrentRouteCoordsForShare(currentRouteInfo);
        if (coordsForShare && coordsForShare.length) {
          const firstPoint = coordsForShare[0];
          const lastPoint = coordsForShare[coordsForShare.length - 1];
          const signature = `${coordsForShare.length}:${firstPoint.lat.toFixed(5)},${firstPoint.lng.toFixed(5)}:${lastPoint.lat.toFixed(5)},${lastPoint.lng.toFixed(5)}`;
          if (!shareCoordsSent || signature !== shareCoordsSignature) {
            payload.route.coords = coordsForShare;
            shareCoordsSignature = signature;
            shareCoordsSent = true;
          }
        } else {
          shareCoordsSignature = null;
        }
      }

      try {
        const res = await fetch(`/api/share/${shareToken}/location`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
        });
        if (!res.ok) {
          if (res.status === 400 || res.status === 404) {
            shareToken = null;
            shareCoordsSent = false;
            shareLastLocationSentAt = 0;
            shareCoordsSignature = null;
            shareStopNoticeSent = false;
            markShareStopped('Ruta compartida finalizada.');
            try {
              await loadChatHistory({ skipActiveReload: true });
            } catch (err) {
              console.warn('No se pudo refrescar el historial tras detener la ruta compartida', err);
            }
            updateShareUI();
          }
        }
      } catch (err) {
        console.warn('No se pudo actualizar la ubicación compartida', err);
      }
    }

    /* ---------- Login flow ---------- */
    async function logoutUser() {
      closeUserMenu();
      try {
        await stopSharingRoute(true, 'Compartir detenido al cerrar sesión.');
      } catch (err) {
        console.warn('No se pudo detener la compartición al cerrar sesión', err);
      }
      try {
        await fetch('/api/logout', { method: 'POST' });
      } catch (err) {
        console.warn('Error al cerrar sesión', err);
      }
      if (appUser && appUser.id && activeChatId) {
        storeLastAssistantChatId(appUser.id, activeChatId);
        storeActiveChatState(appUser.id, 'assistant', activeChatId);
      }
      setAppUser(null);
      addMessage('bot', 'Has cerrado sesión.');
    }

    loginBtnHeader.addEventListener('click', () => {
      if (appUser) {
        toggleUserMenu();
        return;
      }
      loginError.classList.add('hidden'); loginError.textContent = '';
      loginEmail.value = ''; loginPassword.value = '';
      showModal(loginModal);
    });
    closeLoginX.addEventListener('click', () => hideModal(loginModal));

    if (logoutBtn) {
      logoutBtn.addEventListener('click', async () => {
        const confirmed = await showConfirm('¿Quieres cerrar sesión?', { acceptText: 'Cerrar sesión', cancelText: 'Cancelar' });
        if (!confirmed) return;
        await logoutUser();
      });
    }

    document.addEventListener('click', (event) => {
      if (!appUser || !userMenuOpen) return;
      if (!loginBtnHeader.contains(event.target) && (!userMenu || !userMenu.contains(event.target))) {
        closeUserMenu();
      }
    });

    if (profileLink) {
      profileLink.addEventListener('click', (event) => {
        event.preventDefault();
        closeUserMenu();
        openProfileModal();
      });
    }

    if (closeProfileX) {
      closeProfileX.addEventListener('click', () => hideModal(profileModal));
    }

    if (profileTabs && profileTabs.length) {
      profileTabs.forEach(btn => {
        btn.addEventListener('click', () => {
          const tab = btn.dataset.tab || 'general';
          setActiveProfileTab(tab);
        });
      });
    }

    if (deleteAllChatsBtn) {
      deleteAllChatsBtn.addEventListener('click', deleteAllAssistantChats);
    }

    if (deleteAllShareChatsBtn) {
      deleteAllShareChatsBtn.addEventListener('click', deleteAllShareChatHistory);
    }

    if (addShareContactBtn) {
      addShareContactBtn.addEventListener('click', () => {
        const contacts = getShareContacts();
        if (contacts.length >= 3) {
          if (shareContactsFeedback) {
            shareContactsFeedback.textContent = 'Puedes registrar hasta 3 contactos.';
            shareContactsFeedback.removeAttribute('data-tone');
            shareContactsFeedback.classList.remove('hidden');
          }
          return;
        }
        if (profileModal) hideModal(profileModal);
        openShareContactModal();
      });
    }

    if (closeShareContactX) {
      closeShareContactX.addEventListener('click', () => {
        hideModal(shareContactModal);
        setActiveProfileTab('share');
        if (profileModal) showModal(profileModal);
      });
    }

    if (cancelShareContactBtn) {
      cancelShareContactBtn.addEventListener('click', () => {
        hideModal(shareContactModal);
        setActiveProfileTab('share');
        if (profileModal) showModal(profileModal);
      });
    }

    if (saveShareContactBtn) {
      saveShareContactBtn.addEventListener('click', () => {
        handleAddShareContact();
      });
    }

    if (deleteAccountBtn) {
      deleteAccountBtn.addEventListener('click', () => {
        openAccountDeleteModal();
      });
    }

    if (closeAccountDeleteX) {
      closeAccountDeleteX.addEventListener('click', () => {
        closeAccountDeleteModal();
      });
    }

    if (accountDeleteCancelBtn) {
      accountDeleteCancelBtn.addEventListener('click', () => {
        closeAccountDeleteModal();
      });
    }

    if (accountDeleteContinueBtn) {
      accountDeleteContinueBtn.addEventListener('click', () => {
        handleAccountDeleteContinue();
      });
    }

    if (shareContactsList) {
      shareContactsList.addEventListener('click', async (event) => {
        const actionBtn = event.target.closest('[data-share-action]');
        if (!actionBtn) return;
        const idx = parseInt(actionBtn.dataset.index, 10);
        if (Number.isNaN(idx)) return;
        const action = actionBtn.dataset.shareAction;

        if (action === 'edit') {
          event.preventDefault();
          if (activeShareContactEditor === idx) {
            closeAllShareContactEditors();
          } else {
            openShareContactEditor(idx);
          }
          return;
        }

        if (action === 'cancel') {
          event.preventDefault();
          closeAllShareContactEditors();
          return;
        }

        if (action === 'save') {
          event.preventDefault();
          const item = getShareContactItem(idx);
          if (!item) return;
          const input = item.querySelector('.share-contact-edit-input');
          const newName = input ? input.value.trim() : '';
          if (shareContactsFeedback) {
            shareContactsFeedback.textContent = '';
            shareContactsFeedback.classList.add('hidden');
            shareContactsFeedback.removeAttribute('data-tone');
          }
          await handleRenameShareContact(idx, newName, actionBtn);
          return;
        }

        if (action === 'remove') {
          event.preventDefault();
          closeAllShareContactEditors();
          const contacts = getShareContacts();
          const contact = contacts[idx] || {};
          const label = contact.name || contact.phone || `#${idx + 1}`;
          const confirmed = await showConfirm(`¿Eliminar el contacto ${label}?`, { acceptText: 'Eliminar', cancelText: 'Cancelar' });
          if (!confirmed) return;
          if (shareContactsFeedback) {
            shareContactsFeedback.textContent = '';
            shareContactsFeedback.classList.add('hidden');
            shareContactsFeedback.removeAttribute('data-tone');
          }
          try {
            const res = await fetch(`/api/share/contacts/${idx}`, { method: 'DELETE' });
            const data = await res.json();
            if (!res.ok) {
              throw new Error(data.error || 'No se pudo eliminar el contacto.');
            }
            await refreshAppUser();
            setActiveProfileTab('share');
            addMessage('bot', 'Contacto eliminado.');
          } catch (err) {
            if (shareContactsFeedback) {
              shareContactsFeedback.textContent = err.message;
              shareContactsFeedback.dataset.tone = 'error';
              shareContactsFeedback.classList.remove('hidden');
            }
          }
        }
      });
    }

    if (shareHistoryList) {
      shareHistoryList.addEventListener('click', (event) => {
        const openBtn = event.target.closest('[data-share-open]');
        if (openBtn) {
          const id = parseInt(openBtn.dataset.shareOpen || '', 10);
          if (!Number.isNaN(id)) {
            const item = shareChats.find((entry) => Number(entry.id) === id) || null;
            openShareConversation(item);
          }
          event.preventDefault();
          return;
        }
        const deleteBtn = event.target.closest('[data-share-delete]');
        if (deleteBtn) {
          const id = parseInt(deleteBtn.dataset.shareDelete || '', 10);
          if (!Number.isNaN(id)) {
            confirmAndDeleteChat('share', id);
          }
          event.preventDefault();
        }
      });
    }

    if (shareSelectList) {
      shareSelectList.addEventListener('click', (event) => {
        const btn = event.target.closest('button');
        if (!btn) return;
        const idx = parseInt(btn.dataset.index, 10);
        if (Number.isNaN(idx)) return;
        hideModal(shareSelectModal);
        startShareWithContact(idx);
      });
    }

    if (closeShareSelectX) {
      closeShareSelectX.addEventListener('click', () => hideModal(shareSelectModal));
    }

    if (cancelShareSelectBtn) {
      cancelShareSelectBtn.addEventListener('click', () => hideModal(shareSelectModal));
    }

    loginSubmitBtn.addEventListener('click', async () => {
      loginError.classList.add('hidden'); loginError.textContent = '';
      markInputError(loginEmail, false);
      markInputError(loginPassword, false);
      const email = loginEmail.value.trim();
      const password = loginPassword.value || '';
      if (!validateEmail(email)) {
        loginError.textContent = 'Ingresa un correo electrónico válido.'; loginError.classList.remove('hidden');
        markInputError(loginEmail, true);
        return;
      }
      if (!password) {
        loginError.textContent = 'La contraseña es obligatoria.'; loginError.classList.remove('hidden');
        markInputError(loginPassword, true);
        return;
      }
      try {
        const res = await fetch('/api/login', {
          method: 'POST', headers: {'Content-Type':'application/json'},
          body: JSON.stringify({ email, password })
        });
        const data = await res.json();
        if (!res.ok) {
          loginError.textContent = data.error || 'Error al iniciar sesión'; loginError.classList.remove('hidden'); return;
        }
        // login OK
        hideModal(loginModal);
        const updatedUser = await refreshAppUser();
        const displayName = (updatedUser && (updatedUser.name || updatedUser.user_name)) || data.name || 'usuario';
        addMessage('bot', `Has iniciado sesión correctamente, ${displayName}.`);
      } catch (err) {
        loginError.textContent = 'Error de red: ' + err.message; loginError.classList.remove('hidden');
      }
    });

    toSignupLink.addEventListener('click', (e) => { e.preventDefault(); hideModal(loginModal); showModal(signupModal); });

    /* ---------- Signup flow (2 pasos) ---------- */
    closeSignupX.addEventListener('click', () => hideModal(signupModal));
    signupBackBtn.addEventListener('click', () => {
      if (!signupStep2.classList.contains('hidden')) {
        // volver al primer paso
        signupStep2.classList.add('hidden');
        signupStep1.classList.remove('hidden');
        signupNextBtn.textContent = 'Siguiente';
        displaySignupErrors([]);
      } else {
        hideModal(signupModal);
        showModal(loginModal);
      }
    });

    function displaySignupErrors(messages) {
      if (!signupError) return;
      if (!messages || !messages.length) {
        signupError.classList.add('hidden');
        signupError.textContent = '';
        signupError.innerHTML = '';
        return;
      }
      signupError.innerHTML = `<ul class="list-disc pl-5 space-y-1">${messages.map((msg) => `<li>${msg}</li>`).join('')}</ul>`;
      signupError.classList.remove('hidden');
    }

    function validateSignupPrimaryFields() {
      const messages = [];
      const name = su_name.value.trim();
      markInputError(su_name, false);
      if (name.length < 3) {
        messages.push('Ingresa tu nombre completo (mínimo 3 caracteres).');
        markInputError(su_name, true);
      }

      const dob = su_dob.value;
      markInputError(su_dob, false);
      const age = getAgeFromDate(dob);
      if (!dob) {
        messages.push('Selecciona tu fecha de nacimiento.');
        markInputError(su_dob, true);
      } else if (!Number.isFinite(age) || age < 13) {
        messages.push('Debes tener al menos 13 años para registrarte.');
        markInputError(su_dob, true);
      }

      const email = su_email.value.trim();
      markInputError(su_email, false);
      if (!validateEmail(email)) {
        messages.push('Ingresa un correo electrónico válido.');
        markInputError(su_email, true);
      }

      const phoneDigits = normalizePhoneDigits(su_phone ? su_phone.value : '');
      const phoneValue = buildPhoneValue(su_phone_code, su_phone);
      markInputError(su_phone, false);
      if (!phoneDigits || phoneDigits.length < 7 || !phoneValue) {
        messages.push('Incluye un teléfono de contacto válido.');
        markInputError(su_phone, true);
      }

      const password = su_password.value || '';
      markInputError(su_password, false);
      if (!validateStrongPassword(password)) {
        messages.push('La contraseña debe tener al menos 8 caracteres e incluir mayúsculas, minúsculas y números.');
        markInputError(su_password, true);
      }

      return {
        valid: messages.length === 0,
        messages,
        values: { name, dob, email, phone: phoneValue, password },
      };
    }

    function validateSignupShareFields() {
      const shareEnabled = !!(su_share_toggle && su_share_toggle.checked);
      const messages = [];
      const values = { enabled: shareEnabled, name: '', email: '', phone: '' };

      markInputError(su_share_name, false);
      markInputError(su_share_email, false);
      markInputError(su_share_phone, false);

      if (!shareEnabled) {
        return { valid: true, messages, values };
      }

      const shareName = su_share_name.value.trim();
      if (shareName.length < 2) {
        messages.push('Indica el nombre del contacto con quien compartirás.');
        markInputError(su_share_name, true);
      }

      const shareEmail = su_share_email.value.trim();
      if (shareEmail && !validateEmail(shareEmail)) {
        messages.push('El correo del contacto no es válido.');
        markInputError(su_share_email, true);
      }

      const shareDigits = normalizePhoneDigits(su_share_phone ? su_share_phone.value : '');
      const sharePhoneValue = buildPhoneValue(su_share_phone_code, su_share_phone);
      if (!shareDigits || shareDigits.length < 7 || !sharePhoneValue) {
        messages.push('Ingresa un teléfono válido para el contacto.');
        markInputError(su_share_phone, true);
      }

      values.name = shareName;
      values.email = shareEmail;
      values.phone = sharePhoneValue;
      return { valid: messages.length === 0, messages, values };
    }

    signupNextBtn.addEventListener('click', async () => {
      displaySignupErrors([]);
      const primaryValidation = validateSignupPrimaryFields();
      if (!primaryValidation.valid) {
        displaySignupErrors(primaryValidation.messages);
        return;
      }

      if (!signupStep2.classList.contains('hidden')) {
        const shareValidation = validateSignupShareFields();
        if (!shareValidation.valid) {
          displaySignupErrors(shareValidation.messages);
          return;
        }

        const { name, dob, email, phone, password } = primaryValidation.values;
        const shareValues = shareValidation.values;
        const sharePayload = shareValues.enabled
          ? { enabled: true, name: shareValues.name, email: shareValues.email, phone: shareValues.phone }
          : { enabled: false };

        try {
          const res = await fetch('/api/send_share_code', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ name, dob, email, phone, password, share: sharePayload }),
          });
          const data = await res.json();
          if (!res.ok) {
            displaySignupErrors([data.error || 'Error registrando usuario']);
            return;
          }

          if (data.requires_verification) {
            showModal(verifyModal);
            verifyError.classList.add('hidden');
            verifyError.textContent = '';
            verifyCodeInput.value = '';
          } else {
            hideModal(signupModal);
            const updatedUser = await refreshAppUser();
            const displayName = (updatedUser && (updatedUser.name || updatedUser.user_name)) || name || 'usuario';
            addMessage('bot', `Cuenta creada e inicio de sesión realizado, ${displayName}.`);
          }
        } catch (err) {
          displaySignupErrors([`Error de red: ${err.message}`]);
        }

      } else {
        signupStep1.classList.add('hidden');
        signupStep2.classList.remove('hidden');
        signupNextBtn.textContent = 'Crear cuenta';
      }
    });


    su_share_toggle.addEventListener('change', () => {
      if (su_share_toggle.checked) {
        su_share_fields.classList.remove('hidden');
      } else {
        su_share_fields.classList.add('hidden');
        markInputError(su_share_name, false);
        markInputError(su_share_email, false);
        markInputError(su_share_phone, false);
      }
    });

    closeVerifyX.addEventListener('click', () => hideModal(verifyModal));

    verifySubmitBtn.addEventListener('click', async () => {
      verifyError.classList.add('hidden'); verifyError.textContent = '';
      const code = verifyCodeInput.value.trim();
      if (!code || code.length !== 6) {
        verifyError.textContent = 'Introduce el código de 6 dígitos.'; verifyError.classList.remove('hidden'); return;
      }
      try {
        const res = await fetch('/api/verify_share_code', {
          method: 'POST', headers: {'Content-Type':'application/json'},
          body: JSON.stringify({ code })
        });
        const data = await res.json();
        if (!res.ok) {
          verifyError.textContent = data.error || 'Código inválido'; verifyError.classList.remove('hidden'); return;
        }
        // verificado y cuenta creada
        hideModal(verifyModal);
        hideModal(signupModal);
        const updatedUser = await refreshAppUser();
        const displayName = (updatedUser && (updatedUser.name || updatedUser.user_name)) || su_name.value.trim() || 'usuario';
        addMessage('bot', `Cuenta creada e inicio de sesión realizado. Compartir activado, ${displayName}.`);
      } catch (err) {
        verifyError.textContent = 'Error de red: ' + err.message; verifyError.classList.remove('hidden');
      }
    });

    resendCodeBtn.addEventListener('click', async () => {
      // Reusar /api/send_share_code para reenviar: necesitamos reenviar los mismos datos.
      // Para simplificar, pedimos al usuario que vuelva a crear la cuenta (simple y seguro).
      verifyError.classList.remove('hidden');
      verifyError.textContent = 'Si no recibiste el código, vuelve a intentar crear la cuenta y asegúrate del número.';
    });

    function addMessage(role, text) {
      appendChatBubble(role, text);
    }

    function setLoading(on) {
      if (!chat) return;
      if (on) {
        addMessage('bot', 'Escribiendo…');
        chat.dataset.loading = '1';
      } else {
        if (chat.dataset.loading === '1') {
          chat.removeChild(chat.lastElementChild);
          chat.dataset.loading = '';
        }
      }
    }

    function ensureSpeechRecognition() {
      if (speechRecognition) return true;
      const SpeechRecognition = window.SpeechRecognition || window.webkitSpeechRecognition;
      if (!SpeechRecognition) return false;
      speechRecognition = new SpeechRecognition();
      speechRecognition.lang = 'es-ES';
      speechRecognition.interimResults = false;
      speechRecognition.maxAlternatives = 1;
      speechRecognition.continuous = true;
      speechRecognition.addEventListener('start', () => {
        speechListening = true;
        if (voiceBtn) {
          voiceBtn.classList.add('recording');
          voiceBtn.textContent = '⏹';
        }
      });
      speechRecognition.addEventListener('end', () => {
        const stoppedManually = voiceManualStop;
        speechListening = false;
        if (voiceBtn && stoppedManually) {
          voiceBtn.classList.remove('recording');
          voiceBtn.textContent = '🎤';
        }
        if (!stoppedManually) {
          setTimeout(() => {
            if (!voiceManualStop) {
              try { speechRecognition.start(); }
              catch (err) { console.warn('No se pudo continuar con dictado', err); }
            }
          }, 180);
        } else {
          voiceManualStop = false;
        }
      });
      speechRecognition.addEventListener('result', (event) => {
        const transcript = Array.from(event.results)
          .map(result => (result[0] && result[0].transcript) ? result[0].transcript : '')
          .join(' ')
          .trim();
        if (transcript) {
          input.value = transcript;
          try { form.requestSubmit(); }
          catch (err) { form.dispatchEvent(new Event('submit', { cancelable: true, bubbles: true })); }
        } else {
          addMessage('bot', 'No se detectó voz clara. Intenta grabar de nuevo.');
        }
      });
      speechRecognition.addEventListener('error', (event) => {
        voiceManualStop = true;
        const message = event && event.error === 'not-allowed'
          ? 'Permiso de micrófono denegado. Revisa los ajustes del navegador.'
          : 'No se pudo procesar el audio. Intenta nuevamente.';
        addMessage('bot', message);
      });
      return true;
    }

    function handleVoiceButton() {
      if (!voiceBtn) return;
      if (!appUser) {
        addMessage('bot', 'Inicia sesión para usar el dictado de voz.');
        return;
      }
      if (form && form.dataset.disabled === '1') {
        addMessage('bot', 'Selecciona un chat personal para escribir.');
        return;
      }
      if (!activeChatId || activeChatType !== 'assistant') {
        addMessage('bot', 'Selecciona un chat personal para usar el dictado.');
        return;
      }
      if (!ensureSpeechRecognition()) {
        if (!speechUnsupportedNotified) {
          addMessage('bot', 'Tu navegador no soporta dictado por voz. Prueba con Chrome, Edge o Safari móvil.');
          speechUnsupportedNotified = true;
        }
        return;
      }
      if (!speechRecognition) return;
      try {
        if (speechListening) {
          voiceManualStop = true;
          speechRecognition.stop();
        } else {
          voiceManualStop = false;
          speechRecognition.start();
        }
      } catch (err) {
        speechListening = false;
        voiceBtn.classList.remove('recording');
        voiceBtn.textContent = '🎤';
        addMessage('bot', 'No se pudo iniciar el dictado: ' + err.message);
      }
    }

    function clearMarkers(){ markers.forEach(m => map.removeLayer(m)); markers = []; }

    function clonePlacesList(list) {
      if (!Array.isArray(list)) return [];
      try {
        return JSON.parse(JSON.stringify(list));
      } catch (err) {
        return list.map((item) => ({ ...(item || {}) }));
      }
    }

    function sanitizePlaceForFavorite(place) {
      if (!place || typeof place !== 'object') return null;
      const cloned = clonePlacesList([place]);
      const result = cloned && cloned[0] ? cloned[0] : null;
      if (!result) return null;
      if (result.lat !== undefined) {
        const lat = Number(result.lat);
        result.lat = Number.isFinite(lat) ? lat : undefined;
      }
      if (result.lng !== undefined) {
        const lng = Number(result.lng);
        result.lng = Number.isFinite(lng) ? lng : undefined;
      }
      return result;
    }

    function buildFavoriteKey(route) {
      if (!route || typeof route !== 'object') return null;
      const destination = route.to || {};
      const lat = Number(destination.lat);
      const lng = Number(destination.lng);
      const name = ((route.name || destination.name || '') + '').trim().toLowerCase();
      const address = ((route.address || destination.address || '') + '').trim().toLowerCase();
      const parts = [];
      if (Number.isFinite(lat) && Number.isFinite(lng)) {
        parts.push(lat.toFixed(6));
        parts.push(lng.toFixed(6));
      }
      if (name) {
        parts.push(name);
      }
      if (!parts.length && address) {
        parts.push(address);
      }
      if (!parts.length) return null;
      return parts.join('|');
    }

    function buildFavoriteKeyFromPlace(place) {
      if (!place || typeof place !== 'object') return null;
      const lat = Number(place.lat);
      const lng = Number(place.lng);
      const routeLike = {
        name: place.name || null,
        address: place.address || null,
        to: {
          lat: Number.isFinite(lat) ? lat : undefined,
          lng: Number.isFinite(lng) ? lng : undefined,
          name: place.name || null,
          address: place.address || null,
        },
      };
      if (place.category) {
        routeLike.category = place.category;
      }
      return buildFavoriteKey(routeLike);
    }

    function rebuildFavoriteLookup() {
      favoriteLookup = new Map();
      if (!Array.isArray(favoriteRoutes)) {
        updateFavoriteToggleUI();
        return;
      }
      favoriteRoutes.forEach((fav) => {
        if (!fav) return;
        const key = buildFavoriteKey(fav.route || fav);
        if (key) {
          favoriteLookup.set(key, fav);
        }
      });
      updateFavoriteToggleUI();
    }

    function formatFavoriteCategory(primary, secondary) {
      const normalized = normalizeFavoriteCategoryValue(primary, secondary);
      if (!normalized) return 'Otros';
      return normalized.charAt(0).toUpperCase() + normalized.slice(1);
    }

    function updateFavoriteFilterOptions() {
      if (!favoritesFilter) return;
      const previous = favoritesFilter.value || '';
      const options = new Map();
      options.set('', 'Todas');
      (favoriteRoutes || []).forEach((fav) => {
        if (!fav) return;
        const normalizedValue = normalizeFavoriteCategoryValue(
          fav.category,
          fav.place && fav.place.category,
        );
        const label = normalizedValue.charAt(0).toUpperCase() + normalizedValue.slice(1);
        const value = normalizedValue.toLowerCase();
        if (!options.has(value)) {
          options.set(value, label);
        }
      });
      favoritesFilter.innerHTML = '';
      options.forEach((label, value) => {
        const option = document.createElement('option');
        option.value = value;
        option.textContent = label;
        favoritesFilter.appendChild(option);
      });
      if (options.has(previous)) {
        favoritesFilter.value = previous;
      } else {
        favoritesFilter.value = '';
      }
    }

    function renderFavoritesList(filterValue = '') {
      if (!favoritesList) return;
      const normalizedFilter = (filterValue || '').toLowerCase();
      favoritesList.innerHTML = '';
      const items = Array.isArray(favoriteRoutes) ? favoriteRoutes : [];
      const fragment = document.createDocumentFragment();
      let rendered = 0;
      const total = items.length;

      items.forEach((fav) => {
        if (!fav || !fav.route) return;
        const normalizedValue = normalizeFavoriteCategoryValue(
          fav.category,
          fav.place && fav.place.category,
        ).toLowerCase();
        if (normalizedFilter && normalizedValue !== normalizedFilter) return;
        const label = formatFavoriteCategory(fav.category, fav.place && fav.place.category);

        const routeData = fav.route || {};
        const placeData = fav.place || {};
        const title = routeData.name || (routeData.to && routeData.to.name) || placeData.name || 'Ruta favorita';
        const description = placeData.description || routeData.address || placeData.address || '';
        const neighborhood = placeData.neighborhood || placeData.barrio || '';
        const bestTime = placeData.best_time || placeData.mejor_horario || '';
        const tip = placeData.tips || '';
        const addressLine = placeData.address || routeData.address || '';

        const card = document.createElement('article');
        card.className = 'favorite-card';
        card.setAttribute('role', 'listitem');

        const header = document.createElement('div');
        header.className = 'favorite-card-header';
        const titleRow = document.createElement('div');
        titleRow.className = 'favorite-card-title-row';
        const titleEl = document.createElement('div');
        titleEl.className = 'favorite-card-title';
        titleEl.textContent = title;
        const chipEl = document.createElement('span');
        chipEl.className = 'favorite-card-chip';
        chipEl.textContent = label;
        titleRow.appendChild(titleEl);
        titleRow.appendChild(chipEl);
        header.appendChild(titleRow);
        const metaParts = [];
        if (neighborhood) metaParts.push(neighborhood);
        if (bestTime) metaParts.push(`Mejor horario: ${bestTime}`);
        if (metaParts.length) {
          const metaEl = document.createElement('div');
          metaEl.className = 'favorite-card-meta';
          metaParts.forEach((part) => {
            const chip = document.createElement('span');
            chip.textContent = part;
            metaEl.appendChild(chip);
          });
          header.appendChild(metaEl);
        }
        card.appendChild(header);

        const body = document.createElement('div');
        body.className = 'favorite-card-body';
        if (description) {
          const descEl = document.createElement('p');
          descEl.textContent = description;
          body.appendChild(descEl);
        }
        if (addressLine && (!description || description.indexOf(addressLine) === -1)) {
          const addressEl = document.createElement('div');
          addressEl.className = 'favorite-address';
          addressEl.textContent = addressLine;
          body.appendChild(addressEl);
        }
        if (tip) {
          const tipEl = document.createElement('div');
          tipEl.className = 'favorite-card-note';
          tipEl.textContent = `Tip: ${tip}`;
          body.appendChild(tipEl);
        }
        if (body.childNodes.length) {
          card.appendChild(body);
        }

        const footer = document.createElement('div');
        footer.className = 'favorite-card-footer';

        const buttonWrap = document.createElement('div');
        buttonWrap.className = 'favorite-card-action-buttons';

        const startBtn = document.createElement('button');
        startBtn.type = 'button';
        startBtn.className = 'favorite-start-btn';
        startBtn.textContent = 'Iniciar ruta';
        startBtn.addEventListener('click', () => {
          startRouteFromFavorite(fav);
        });

        const removeBtn = document.createElement('button');
        removeBtn.type = 'button';
        removeBtn.className = 'favorite-remove-btn';
        removeBtn.textContent = 'Quitar';
        removeBtn.addEventListener('click', async () => {
          if (!appUser) {
            addMessage('bot', 'Inicia sesión para administrar tus favoritos.');
            return;
          }
          const confirmed = await showConfirm(`¿Quitar "${title}" de tus favoritos?`, { acceptText: 'Quitar', cancelText: 'Cancelar' });
          if (!confirmed) return;
          removeBtn.disabled = true;
          try {
            await toggleFavorite(fav.route, fav.place || null, fav.category || null);
            addMessage('bot', `Ruta eliminada de favoritos: ${title}.`);
          } catch (err) {
            addMessage('bot', 'No se pudo quitar de favoritos: ' + err.message);
          } finally {
            removeBtn.disabled = false;
          }
        });

        buttonWrap.appendChild(startBtn);
        buttonWrap.appendChild(removeBtn);
        footer.appendChild(buttonWrap);
        card.appendChild(footer);

        fragment.appendChild(card);
        rendered += 1;
      });

      favoritesList.appendChild(fragment);

      if (favoritesEmpty) {
        favoritesEmpty.classList.toggle('hidden', rendered > 0);
      }
      if (favoritesListWrapper) {
        favoritesListWrapper.classList.toggle('hidden', rendered === 0);
      }
      if (favoritesMeta) {
        if (!total) {
          favoritesMeta.textContent = 'Aún no tienes rutas favoritas.';
        } else {
          favoritesMeta.textContent = `Mostrando ${rendered} de ${total} rutas`;
        }
      }
    }

    function applyFavoriteData(favorites) {
      favoriteRoutes = Array.isArray(favorites) ? favorites.slice() : [];
      rebuildFavoriteLookup();
      updateFavoriteFilterOptions();
      renderFavoritesList(favoritesFilter ? favoritesFilter.value : '');
    }

    async function fetchFavoriteRoutes(options = {}) {
      if (!appUser) {
        applyFavoriteData([]);
        favoritesLoaded = false;
        return;
      }
      try {
        const res = await fetch('/api/favorites', { cache: 'no-store' });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || data.error) {
          throw new Error(data.error || 'No se pudo cargar las rutas favoritas.');
        }
        applyFavoriteData(Array.isArray(data.favorites) ? data.favorites : []);
      } catch (err) {
        console.warn('No se pudieron obtener los favoritos:', err);
        if (!options.silent) {
          addMessage('bot', 'No se pudieron cargar tus rutas favoritas: ' + err.message);
        }
      } finally {
        favoritesLoaded = true;
        if (options.openAfter && favoritesModal) {
          showModal(favoritesModal);
        }
      }
    }

    function openFavoritesModal() {
      if (!favoritesModal) return;
      if (!appUser) {
        addMessage('bot', 'Inicia sesión para ver tus rutas favoritas.');
        return;
      }
      if (!favoritesLoaded) {
        fetchFavoriteRoutes({ openAfter: true });
        return;
      }
      renderFavoritesList(favoritesFilter ? favoritesFilter.value : '');
      showModal(favoritesModal);
    }

    function closeFavoritesModal() {
      if (!favoritesModal) return;
      hideModal(favoritesModal);
    }

    async function toggleFavorite(routePayload, placePayload, categoryOverride) {
      if (!routePayload) {
        throw new Error('Ruta inválida.');
      }
      const body = { route: routePayload };
      if (placePayload) {
        body.place = placePayload;
      }
      if (categoryOverride) {
        body.category = categoryOverride;
      }
      const res = await fetch('/api/favorites/toggle', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || data.error) {
        throw new Error(data.error || 'No se pudo actualizar favoritos.');
      }
      applyFavoriteData(Array.isArray(data.favorites) ? data.favorites : []);
      return data;
    }

    async function handleFavoriteToggle() {
      if (!currentRouteInfo) {
        addMessage('bot', 'No hay una ruta activa para guardar.');
        return;
      }
      if (!appUser) {
        addMessage('bot', 'Inicia sesión para guardar rutas favoritas.');
        return;
      }
      const sanitizedRoute = sanitizeRouteForSnapshot(currentRouteInfo);
      if (!sanitizedRoute) {
        addMessage('bot', 'No se pudo preparar la ruta para favoritos.');
        return;
      }
      if (currentRouteInfo.category) {
        sanitizedRoute.category = currentRouteInfo.category;
      }
      const placePayload = sanitizePlaceForFavorite(currentRouteInfo.place || null);

      if (favoriteRouteBtn) {
        favoriteRouteBtn.disabled = true;
      }
      try {
        const result = await toggleFavorite(sanitizedRoute, placePayload, currentRouteInfo.category || null);
        if (result && result.favorited) {
          addMessage('bot', `Ruta guardada en favoritos: ${sanitizedRoute.name || 'Destino'}.`);
        } else {
          addMessage('bot', 'Ruta eliminada de tus favoritos.');
        }
      } catch (err) {
        addMessage('bot', 'No se pudo actualizar favoritos: ' + err.message);
      } finally {
        if (favoriteRouteBtn) {
          favoriteRouteBtn.disabled = false;
        }
        updateFavoriteToggleUI();
      }
    }

    function startRouteFromFavorite(favorite) {
      if (!favorite || !favorite.route || !favorite.route.to) {
        addMessage('bot', 'No se pudo iniciar la ruta favorita.');
        return;
      }
      const to = favorite.route.to;
      const dest = {
        lat: Number(to.lat),
        lng: Number(to.lng),
        name: to.name || favorite.route.name || 'Destino favorito',
        address: to.address || favorite.route.address || (favorite.place && favorite.place.address) || '',
        approximate: !!favorite.route.approximate,
        category: favorite.route.category || (favorite.place && favorite.place.category) || null,
        place: sanitizePlaceForFavorite(favorite.place || null),
      };
      if (!Number.isFinite(dest.lat) || !Number.isFinite(dest.lng)) {
        addMessage('bot', 'Esta ruta favorita no tiene coordenadas válidas.');
        return;
      }
      closeFavoritesModal();
      startRoutingTo(dest);
    }

    function updateFavoriteToggleUI() {
      updatePlaceFavoriteIndicators();
      if (!favoriteRouteBtn) return;
      if (!currentRouteInfo) {
        favoriteRouteBtn.classList.add('hidden');
        favoriteRouteBtn.setAttribute('aria-pressed', 'false');
        favoriteRouteBtn.classList.remove('active');
        favoriteRouteBtn.textContent = '☆ Favorito';
        return;
      }
      favoriteRouteBtn.classList.remove('hidden');
      const key = buildFavoriteKey(currentRouteInfo);
      const isFavorited = key ? favoriteLookup.has(key) : false;
      favoriteRouteBtn.setAttribute('aria-pressed', isFavorited ? 'true' : 'false');
      favoriteRouteBtn.classList.toggle('active', !!isFavorited);
      favoriteRouteBtn.textContent = isFavorited ? '★ Favorito' : '☆ Favorito';
      if (!appUser) {
        favoriteRouteBtn.disabled = true;
        favoriteRouteBtn.classList.add('disabled');
      } else {
        favoriteRouteBtn.disabled = false;
        favoriteRouteBtn.classList.remove('disabled');
      }
    }

    function cloneSnapshot(snapshot) {
      if (!snapshot || typeof snapshot !== 'object') {
        return { route: null, places: [], intent: null };
      }
      let cloned;
      try {
        cloned = JSON.parse(JSON.stringify(snapshot));
      } catch (err) {
        cloned = {
          route: snapshot.route === undefined ? undefined : snapshot.route,
          places: clonePlacesList(snapshot.places || []),
          intent: snapshot.intent || null,
        };
      }
      if (!Object.prototype.hasOwnProperty.call(cloned, 'route')) {
        cloned.route = snapshot.route === undefined ? null : snapshot.route;
      }
      if (!Object.prototype.hasOwnProperty.call(cloned, 'places')) {
        cloned.places = clonePlacesList(snapshot.places || []);
      }
      if (!Object.prototype.hasOwnProperty.call(cloned, 'intent')) {
        cloned.intent = snapshot.intent || null;
      }
      if (!Array.isArray(cloned.places)) {
        cloned.places = clonePlacesList(snapshot.places || []);
      }
      if (cloned.intent === undefined) cloned.intent = null;
      return cloned;
    }

    function storeAssistantSnapshotFromServer(chatId, snapshot) {
      if (!chatId) return;
      const key = String(chatId);
      if (snapshotSyncTimers.has(key)) {
        const pending = snapshotSyncTimers.get(key);
        if (pending) clearTimeout(pending);
        snapshotSyncTimers.delete(key);
      }
      if (!snapshot) {
        if (assistantSnapshots && assistantSnapshots[key]) {
          delete assistantSnapshots[key];
          persistAssistantSnapshots();
        }
        return;
      }
      assistantSnapshots = assistantSnapshots || {};
      assistantSnapshots[key] = cloneSnapshot(snapshot);
      persistAssistantSnapshots();
    }

    async function fetchAssistantSnapshotFromServer(chatId) {
      if (!appUser || !chatId) return null;
      try {
        const res = await fetch(`/api/chats/${chatId}/snapshot`, { cache: 'no-store' });
        if (!res.ok) return null;
        const data = await res.json().catch(() => ({}));
        if (data && typeof data === 'object' && data.snapshot) {
          return data.snapshot;
        }
      } catch (err) {
        console.warn('No se pudo cargar el estado del chat desde el servidor', err);
      }
      return null;
    }

    async function saveAssistantSnapshotToServer(chatId, snapshot) {
      if (!appUser || !chatId) return;
      const payload = cloneSnapshot(snapshot || {});
      try {
        await fetch(`/api/chats/${chatId}/snapshot`, {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            route: payload.route === undefined ? null : payload.route,
            places: Array.isArray(payload.places) ? payload.places : [],
            intent: payload.intent || null,
          }),
        });
      } catch (err) {
        console.warn('No se pudo sincronizar el estado del chat', err);
      }
    }

    function queueAssistantSnapshotSync(chatId, snapshot) {
      if (!appUser || !chatId) return;
      const key = String(chatId);
      if (snapshotSyncTimers.has(key)) {
        const existing = snapshotSyncTimers.get(key);
        if (existing) clearTimeout(existing);
      }
      const payload = cloneSnapshot(snapshot || {});
      const timer = setTimeout(() => {
        snapshotSyncTimers.delete(key);
        saveAssistantSnapshotToServer(chatId, payload);
      }, 600);
      snapshotSyncTimers.set(key, timer);
    }

    function loadAssistantSnapshots() {
      if (typeof window === 'undefined' || !window.localStorage) return {};
      try {
        const raw = window.localStorage.getItem(ASSISTANT_SNAPSHOT_STORAGE_KEY);
        if (!raw) return {};
        const parsed = JSON.parse(raw);
        return parsed && typeof parsed === 'object' ? parsed : {};
      } catch (err) {
        console.warn('No se pudo leer el estado de los chats', err);
        return {};
      }
    }

    function persistAssistantSnapshots() {
      if (typeof window === 'undefined' || !window.localStorage) return;
      try {
        if (!assistantSnapshots || Object.keys(assistantSnapshots).length === 0) {
          window.localStorage.removeItem(ASSISTANT_SNAPSHOT_STORAGE_KEY);
        } else {
          window.localStorage.setItem(ASSISTANT_SNAPSHOT_STORAGE_KEY, JSON.stringify(assistantSnapshots));
        }
      } catch (err) {
        console.warn('No se pudo guardar el estado de los chats', err);
      }
    }

    function getAssistantSnapshot(chatId) {
      if (!chatId) return null;
      const key = String(chatId);
      const snapshot = assistantSnapshots && typeof assistantSnapshots === 'object' ? assistantSnapshots[key] : null;
      return snapshot && typeof snapshot === 'object' ? snapshot : null;
    }

    function setAssistantSnapshot(chatId, partial, options = {}) {
      if (!appUser || !chatId || !partial) return;
      const key = String(chatId);
      const current = getAssistantSnapshot(chatId) || {};
      const next = { ...current };

      if (Object.prototype.hasOwnProperty.call(partial, 'route')) {
        if (partial.route === null) {
          next.route = null;
        } else if (partial.route) {
          try {
            next.route = JSON.parse(JSON.stringify(partial.route));
          } catch (err) {
            next.route = partial.route;
          }
        } else {
          next.route = null;
        }
      }

      if (Object.prototype.hasOwnProperty.call(partial, 'places')) {
        next.places = clonePlacesList(partial.places);
      }

      if (Object.prototype.hasOwnProperty.call(partial, 'intent')) {
        next.intent = partial.intent || null;
      }

      assistantSnapshots = assistantSnapshots || {};
      assistantSnapshots[key] = next;
      persistAssistantSnapshots();
      if (!options.skipSync) {
        queueAssistantSnapshotSync(chatId, next);
      }
    }

    function clearAssistantSnapshot(chatId) {
      if (!chatId || !assistantSnapshots) return;
      const key = String(chatId);
      if (assistantSnapshots[key]) {
        delete assistantSnapshots[key];
        persistAssistantSnapshots();
      }
      if (snapshotSyncTimers.has(key)) {
        const pending = snapshotSyncTimers.get(key);
        if (pending) clearTimeout(pending);
        snapshotSyncTimers.delete(key);
      }
    }

    function sanitizeRouteForSnapshot(routeInfo) {
      if (!routeInfo) return null;
      const base = {
        name: routeInfo.name || null,
        distKm: Number.isFinite(routeInfo.distKm) ? routeInfo.distKm : (routeInfo.distKm || null),
        durMin: Number.isFinite(routeInfo.durMin) ? routeInfo.durMin : (routeInfo.durMin || null),
        profile: routeInfo.profile || null,
        profileLabel: routeInfo.profileLabel || null,
        from: routeInfo.from ? { lat: routeInfo.from.lat, lng: routeInfo.from.lng } : null,
        to: routeInfo.to ? {
          lat: routeInfo.to.lat,
          lng: routeInfo.to.lng,
          name: routeInfo.to.name || null,
          address: routeInfo.to.address || routeInfo.address || null,
        } : null,
        raw: null,
        address: routeInfo.address || null,
        approximate: !!routeInfo.approximate,
      };
      if (routeInfo.modeDurations && typeof routeInfo.modeDurations === 'object') {
        try {
          base.modeDurations = JSON.parse(JSON.stringify(routeInfo.modeDurations));
        } catch (err) {
          base.modeDurations = routeInfo.modeDurations;
        }
      }
      if (routeInfo.category) {
        base.category = routeInfo.category;
      }
      if (routeInfo.place) {
        base.place = sanitizePlaceForFavorite(routeInfo.place);
      }
      if (routeInfo.raw) {
        try {
          base.raw = JSON.parse(JSON.stringify(routeInfo.raw));
        } catch (err) {
          base.raw = routeInfo.raw;
        }
      }
      return base;
    }

    function persistCurrentRoute() {
      if (suppressRoutePersistence) return;
      if (activeChatType !== 'assistant' || !activeChatId) return;
      if (!currentRouteInfo) {
        setAssistantSnapshot(activeChatId, { route: null });
        return;
      }
      const sanitized = sanitizeRouteForSnapshot(currentRouteInfo);
      setAssistantSnapshot(activeChatId, { route: sanitized });
    }

    function applyRouteSnapshotData(routeData) {
      routeSteps.forEach(m => { try { map.removeLayer(m); } catch (e) {} });
      routeSteps = [];
      if (routeLayer) { try { map.removeLayer(routeLayer); } catch (e) {} }
      routeLayer = null;
      if (destMarker) { try { map.removeLayer(destMarker); } catch (e) {} }
      destMarker = null;

      if (!routeData) {
        currentRouteInfo = null;
        updateMyRouteCard();
        return;
      }

      const normalizeMetric = (primary, fallback) => {
        const value = primary ?? fallback;
        if (value === null || value === undefined || value === '') return null;
        const asNumber = Number(value);
        if (Number.isFinite(asNumber)) {
          return Math.round(asNumber * 100) / 100;
        }
        return value;
      };

      const normalizePoint = (point) => {
        if (!point || typeof point !== 'object') return null;
        const lat = typeof point.lat === 'number' ? point.lat : Number(point.lat);
        const lng = typeof point.lng === 'number' ? point.lng : Number(point.lng);
        if (!Number.isFinite(lat) || !Number.isFinite(lng)) return null;
        const normalized = { lat, lng };
        if (point.name) normalized.name = point.name;
        if (point.address) normalized.address = point.address;
        return normalized;
      };

      const fromPoint = normalizePoint(routeData.from);
      const toPoint = normalizePoint(routeData.to);

      if (!fromPoint || !toPoint) {
        currentRouteInfo = null;
        updateMyRouteCard();
        return;
      }

      let rawPayload = routeData.raw || null;
      if (!rawPayload && typeof routeData.raw_json === 'string') {
        try {
          rawPayload = JSON.parse(routeData.raw_json);
        } catch (err) {
          rawPayload = null;
        }
      }

      currentRouteInfo = {
        name: routeData.name || 'Ruta seleccionada',
        distKm: normalizeMetric(routeData.distance_km, routeData.distKm),
        durMin: normalizeMetric(routeData.duration_min, routeData.durMin),
        profile: routeData.profile || 'driving',
        profileLabel: routeData.profileLabel || routeData.profile_label || null,
        from: fromPoint,
        to: toPoint,
        raw: rawPayload,
        address: routeData.address || toPoint.address || null,
        approximate: !!routeData.approximate,
        modeDurations: routeData.modeDurations || routeData.mode_durations || null,
        category: routeData.category || null,
        place: sanitizePlaceForFavorite(routeData.place || null),
      };

      if (currentRouteInfo.modeDurations && typeof currentRouteInfo.modeDurations === 'object') {
        const normalizedDurations = {};
        Object.entries(currentRouteInfo.modeDurations).forEach(([mode, info]) => {
          if (!info || typeof info !== 'object') return;
          const minutes = Number(info.minutes ?? info.minutos ?? info.tiempo);
          if (!Number.isFinite(minutes)) return;
          const distanceValue = info.distanceKm ?? info.distancia ?? info.distance_km;
          const normalizedMinutes = Math.max(1, Math.round(minutes));
          const normalized = {
            minutes: normalizedMinutes,
            formatted: typeof info.formatted === 'string' && info.formatted
              ? info.formatted
              : formatMinutesToLabel(normalizedMinutes),
          };
          if (distanceValue !== undefined && distanceValue !== null && distanceValue !== '') {
            const distanceNumber = Number(distanceValue);
            if (Number.isFinite(distanceNumber)) {
              normalized.distanceKm = Math.round(distanceNumber * 100) / 100;
            }
          }
          normalizedDurations[mode] = normalized;
        });
        currentRouteInfo.modeDurations = normalizedDurations;
      } else {
        currentRouteInfo.modeDurations = null;
      }

      if (currentRouteInfo.raw && currentRouteInfo.raw.geometry && Array.isArray(currentRouteInfo.raw.geometry.coordinates)) {
        const coords = currentRouteInfo.raw.geometry.coordinates.map((c) => [c[1], c[0]]);
        if (coords.length) {
          routeLayer = L.polyline(coords, { weight: 6, opacity: 0.95 }).addTo(map);
          if (currentRouteInfo.to && typeof currentRouteInfo.to.lat === 'number' && typeof currentRouteInfo.to.lng === 'number') {
            const toLatLng = L.latLng(currentRouteInfo.to.lat, currentRouteInfo.to.lng);
            destMarker = L.marker(toLatLng, { title: currentRouteInfo.name || 'Destino' }).addTo(map).bindPopup(`<b>${currentRouteInfo.name || 'Destino'}</b>`);
          }
          if (destMarker) {
            const openDestPopup = () => {
              try { destMarker.openPopup(); }
              catch (err) { console.warn('No se pudo abrir el destino guardado', err); }
            };
            if (map && typeof map.once === 'function') {
              map.once('moveend', openDestPopup);
            }
            setTimeout(openDestPopup, 0);
          }
          if (currentRouteInfo.raw.legs && currentRouteInfo.raw.legs.length) {
            const steps = currentRouteInfo.raw.legs[0].steps || [];
            steps.forEach((s) => {
              if (s.maneuver && s.maneuver.location) {
                const marker = L.circleMarker([s.maneuver.location[1], s.maneuver.location[0]], { radius: 3, opacity: 0.9 }).addTo(map);
                routeSteps.push(marker);
              }
            });
          }
          try {
            const bounds = L.latLngBounds(coords);
            if (currentRouteInfo.from && typeof currentRouteInfo.from.lat === 'number' && typeof currentRouteInfo.from.lng === 'number') {
              bounds.extend([currentRouteInfo.from.lat, currentRouteInfo.from.lng]);
            }
            if (currentRouteInfo.to && typeof currentRouteInfo.to.lat === 'number' && typeof currentRouteInfo.to.lng === 'number') {
              bounds.extend([currentRouteInfo.to.lat, currentRouteInfo.to.lng]);
            }
            map.fitBounds(bounds.pad(0.18));
          } catch (err) {
            console.warn('No se pudo enfocar la ruta guardada', err);
          }
        }
      }

      ensureRouteTracking(currentRouteInfo, currentRouteInfo.profile || 'driving');
      startRouteProgressTimer(true);
      updateMyRouteCard();
    }

    function captureAssistantSnapshot(chatId) {
      if (!chatId || activeChatType !== 'assistant') return;
      const payload = {
        route: currentRouteInfo ? sanitizeRouteForSnapshot(currentRouteInfo) : null,
        places: lastRenderedPlaces,
        intent: lastRenderedIntent,
      };
      setAssistantSnapshot(chatId, payload);
    }

    async function applyAssistantSnapshot(chatId) {
      suppressRoutePersistence = true;
      clearRoute();
      suppressRoutePersistence = false;

      if (!chatId) {
        lastRenderedPlaces = [];
        lastRenderedIntent = null;
        if (list) list.innerHTML = '';
        clearMarkers();
        return;
      }

      let snapshot = getAssistantSnapshot(chatId);
      if (!snapshot && appUser) {
        snapshot = await fetchAssistantSnapshotFromServer(chatId);
        if (snapshot) {
          storeAssistantSnapshotFromServer(chatId, snapshot);
        }
      }

      if (snapshot && snapshot.route) {
        suppressRoutePersistence = true;
        applyRouteSnapshotData(snapshot.route);
        suppressRoutePersistence = false;
      } else {
        suppressRoutePersistence = true;
        currentRouteInfo = null;
        updateMyRouteCard();
        suppressRoutePersistence = false;
      }

      const places = snapshot && Array.isArray(snapshot.places) ? snapshot.places : [];
      const intent = snapshot && snapshot.intent ? snapshot.intent : null;
      lastRenderedPlaces = clonePlacesList(places);
      lastRenderedIntent = intent || null;
      if (places.length) {
        renderPlaces(places, intent, { skipSnapshot: true });
      } else {
        if (list) list.innerHTML = '';
        clearMarkers();
      }
    }

    function clearRoute() {
      stopSharingRoute(true, 'Compartir detenido.').catch(() => {});
      stopRouteProgressTimer();
      if (routeLayer) { try { map.removeLayer(routeLayer); } catch(e){}; routeLayer = null; }
      if (destMarker) { try { map.removeLayer(destMarker); } catch(e){}; destMarker = null; }
      routeSteps.forEach(m => { try { map.removeLayer(m); } catch(e){}; });
      routeSteps = [];
      modalNewSummary.textContent = '';
      modalNewSteps.innerHTML = '';
      modalNewSmallSummary.textContent = '';
      modalViewSummary.textContent = '';
      modalViewSteps.innerHTML = '';
      modalViewSmallSummary.textContent = '';
      currentRouteInfo = null;
      shareCoordsSignature = null;
      updateMyRouteCard();
    }

    function cancelPendingRoute(showMessage = true) {
      const hadRoute = !!(currentRouteInfo || routeLayer || destMarker);
      clearRoute();
      hideModal(routeModalNew);
      if (hadRoute && showMessage) {
        addMessage('bot', 'Ruta cancelada.');
      }
    }

    function updateMyRouteCard() {
      if (!currentRouteInfo) {
        myRouteCard.classList.add('hidden');
        if (routeDurations) {
          routeDurations.classList.add('hidden');
          routeDurations.innerHTML = '';
        }
        updateDestinationButton();
        updateShareUI();
        persistCurrentRoute();
        updateFavoriteToggleUI();
        return;
      }
      routeTitle.textContent = currentRouteInfo.name || 'Ruta seleccionada';
      const summaryParts = [];
      if (currentRouteInfo.address) summaryParts.push(escapeHtml(currentRouteInfo.address));
      const distanceLabel = formatDistanceKm(currentRouteInfo.distKm);
      if (distanceLabel) summaryParts.push(`<strong>${escapeHtml(distanceLabel)}</strong>`);
      if (currentRouteInfo.approximate) summaryParts.push(escapeHtml('Ubicación aproximada'));
      const summaryHtml = summaryParts.filter((part) => part && String(part).trim()).join(' · ') || 'Ruta pendiente de cálculo.';
      routeSummarySmall.innerHTML = summaryHtml;
      if (routeDurations) {
        const durations = currentRouteInfo.modeDurations || null;
        if (durations && typeof durations === 'object') {
          const activeModes = new Set();
          MODE_DISPLAY_ORDER.forEach((mode) => {
            const data = durations[mode];
            if (!data || (typeof data.minutes !== 'number' && typeof data.formatted !== 'string')) return;
            const config = getProfileConfig(mode);
            let chip = routeDurations.querySelector(`[data-mode="${mode}"]`);
            if (!chip) {
              chip = document.createElement('div');
              chip.className = 'mode-chip';
              chip.dataset.mode = mode;
              const labelSpan = document.createElement('span');
              labelSpan.className = 'mode-label';
              chip.appendChild(labelSpan);
              const valueSpan = document.createElement('span');
              valueSpan.className = 'mode-value';
              chip.appendChild(valueSpan);
              routeDurations.appendChild(chip);
            }
            const labelSpan = chip.querySelector('.mode-label');
            const valueSpan = chip.querySelector('.mode-value');
            if (labelSpan) {
              labelSpan.textContent = `${config.icon || ''} ${config.label}`.trim();
            }
            if (valueSpan) {
              const label = typeof data.formatted === 'string' && data.formatted
                ? data.formatted
                : formatMinutesToLabel(data.minutes);
              valueSpan.textContent = label;
            }
            routeDurations.appendChild(chip);
            activeModes.add(mode);
          });
          Array.from(routeDurations.children).forEach((child) => {
            const mode = child && child.dataset ? child.dataset.mode : null;
            if (!mode || !activeModes.has(mode)) {
              child.remove();
            }
          });
          routeDurations.classList.toggle('hidden', activeModes.size === 0);
        } else {
          routeDurations.classList.add('hidden');
          routeDurations.innerHTML = '';
        }
      }
      if (liveRerouteEnabled) {
        liveToggleBtn.textContent = 'Live: On';
        liveToggleBtn.classList.remove('live-off');
        liveToggleBtn.classList.add('live-on');
      } else {
        liveToggleBtn.textContent = 'Live: Off';
        liveToggleBtn.classList.remove('live-on');
        liveToggleBtn.classList.add('live-off');
      }
      myRouteCard.classList.remove('hidden');
      updateDestinationButton();
      updateShareUI();
      persistCurrentRoute();
      updateFavoriteToggleUI();
    }

    function renderPlaces(places, intent = null, options = {}) {
      const skipSnapshot = !!options.skipSnapshot;
      const safePlaces = clonePlacesList(Array.isArray(places) ? places : []);

      lastRenderedPlaces = clonePlacesList(safePlaces);
      lastRenderedIntent = intent || null;

      list.innerHTML = '';
      clearMarkers();

      if (!safePlaces.length) {
        if (!skipSnapshot && activeChatType === 'assistant' && activeChatId) {
          setAssistantSnapshot(activeChatId, { places: [], intent: lastRenderedIntent });
        }
        return;
      }

      const bounds = L.latLngBounds();
      let hasAnyCoords = false;

      safePlaces.forEach((p) => {
        if (typeof p.lat === 'number' && typeof p.lng === 'number') {
          bounds.extend([p.lat, p.lng]);
          hasAnyCoords = true;
        }
      });

      if (hasAnyCoords) {
        if (userMarker) {
          bounds.extend(userMarker.getLatLng());
          const userLatLng = userMarker.getLatLng();
          const boundsCenter = bounds.getCenter();
          const distance = map.distance(userLatLng, boundsCenter);
          if (distance < 5000) {
            const preferredZoom = Math.max(map.getZoom() || 14, 14);
            map.setView(userLatLng, preferredZoom);
          } else {
            map.fitBounds(bounds.pad(0.2));
          }
        } else {
          map.fitBounds(bounds.pad(0.2));
        }
      }

      safePlaces.forEach((p, i) => {
        const li = document.createElement('li');
        li.className = 'p-3 rounded-xl border border-slate-200 hover:bg-white transition-colors';
        const placeSnapshot = sanitizePlaceForFavorite(p);

        const hasCoords = typeof p.lat === 'number' && typeof p.lng === 'number';
        if (hasCoords) {
          li.dataset.lat = p.lat;
          li.dataset.lng = p.lng;
        }
        li.dataset.name = p.name || 'Destino sugerido';
        if (p.address) {
          li.dataset.address = p.address;
        } else {
          delete li.dataset.address;
        }
        if (p.approximate) {
          li.dataset.approximate = '1';
        } else {
          delete li.dataset.approximate;
        }
        if (p.category) {
          li.dataset.category = p.category;
        } else {
          delete li.dataset.category;
        }

        const metaParts = [];
        if (p.category) metaParts.push(p.category);
        if (p.neighborhood) metaParts.push(p.neighborhood);
        if (p.best_time) metaParts.push(`Mejor horario: ${p.best_time}`);

        const hasApproxNote = !!(hasCoords && p.approximate);
        const hasMissingCoords = !hasCoords;

        const favoriteKey = buildFavoriteKeyFromPlace(placeSnapshot || p);
        const isFavorited = favoriteKey ? favoriteLookup.has(favoriteKey) : false;
        li.dataset.favoriteKey = favoriteKey || '';

        const header = document.createElement('div');
        header.className = 'flex items-start justify-between gap-2';

        const titleEl = document.createElement('div');
        titleEl.className = 'font-medium text-slate-700';
        titleEl.textContent = p.name || 'Recomendación';
        header.appendChild(titleEl);

        const favoriteBadge = document.createElement('span');
        favoriteBadge.className = 'favorite-indicator';
        favoriteBadge.textContent = '⭐ Favorito';
        favoriteBadge.dataset.state = isFavorited ? 'on' : 'off';
        if (!isFavorited) {
          favoriteBadge.classList.add('hidden');
        }
        header.appendChild(favoriteBadge);
        li.appendChild(header);

        if (p.description) {
          const descriptionEl = document.createElement('div');
          descriptionEl.className = 'text-slate-600 text-xs mt-1';
          descriptionEl.textContent = p.description;
          li.appendChild(descriptionEl);
        }

        if (metaParts.length) {
          const metaEl = document.createElement('div');
          metaEl.className = 'mt-1 text-[11px] uppercase tracking-wide text-slate-400';
          metaEl.textContent = metaParts.join(' · ');
          li.appendChild(metaEl);
        }

        if (Array.isArray(p.highlights) && p.highlights.length) {
          const highlightList = document.createElement('ul');
          highlightList.className = 'mt-2 pl-4 list-disc text-xs text-slate-600';
          p.highlights.forEach((highlight) => {
            const itemEl = document.createElement('li');
            itemEl.textContent = highlight;
            highlightList.appendChild(itemEl);
          });
          li.appendChild(highlightList);
        }

        if (p.why) {
          const whyEl = document.createElement('div');
          whyEl.className = 'mt-2 text-xs text-slate-600';
          const label = document.createElement('span');
          label.className = 'font-semibold';
          label.textContent = 'Ideal porque:';
          whyEl.appendChild(label);
          whyEl.appendChild(document.createTextNode(` ${p.why}`));
          li.appendChild(whyEl);
        }

        if (p.tips) {
          const tipEl = document.createElement('div');
          tipEl.className = 'mt-1 text-xs text-slate-600';
          const label = document.createElement('span');
          label.className = 'font-semibold';
          label.textContent = 'Tip:';
          tipEl.appendChild(label);
          tipEl.appendChild(document.createTextNode(` ${p.tips}`));
          li.appendChild(tipEl);
        }

        if (p.address) {
          const addressEl = document.createElement('div');
          addressEl.className = 'mt-2 text-[11px] text-slate-400';
          addressEl.textContent = p.address;
          li.appendChild(addressEl);
        }

        if (hasApproxNote) {
          const approxEl = document.createElement('div');
          approxEl.className = 'mt-2 text-[11px] text-amber-600';
          approxEl.textContent = 'Ubicación aproximada, verifica al llegar.';
          li.appendChild(approxEl);
        } else if (hasMissingCoords) {
          const missingEl = document.createElement('div');
          missingEl.className = 'mt-2 text-[11px] text-amber-600';
          missingEl.textContent = 'No se encontró coordenada exacta para el mapa.';
          li.appendChild(missingEl);
        }

        const actionsRow = document.createElement('div');
        actionsRow.className = 'mt-3 flex gap-2 items-center';

        if (hasCoords) {
          const routeBtn = document.createElement('button');
          routeBtn.type = 'button';
          routeBtn.className = 'routeBtn ml-auto rounded-md px-3 py-1 border border-slate-200 bg-white text-xs';
          routeBtn.textContent = 'Ir aquí';
          actionsRow.appendChild(routeBtn);
        } else {
          const disabledBtn = document.createElement('button');
          disabledBtn.type = 'button';
          disabledBtn.className = 'rounded-md px-3 py-1 border border-slate-200 bg-white text-xs opacity-60 cursor-not-allowed';
          disabledBtn.disabled = true;
          disabledBtn.textContent = 'Sin ruta';
          actionsRow.appendChild(disabledBtn);
        }

        li.appendChild(actionsRow);

        list.appendChild(li);

        if (hasCoords) {
          const marker = L.marker([p.lat, p.lng]).addTo(map);
          const popupButtonId = `map-route-${Date.now()}-${i}-${Math.floor(Math.random() * 100000)}`;
          const popupDescription = p.description
            ? `<div class="text-xs text-slate-600">${escapeHtml(p.description)}</div>`
            : '';
          const isCurrentRouteDestination = currentRouteInfo
            && currentRouteInfo.to
            && isSameDestination(currentRouteInfo.to, { lat: p.lat, lng: p.lng });
          const popupButtonHtml = isCurrentRouteDestination
            ? ''
            : `<button type="button" class="map-popup-route-btn" data-route-popup-id="${popupButtonId}">
                <span>🧭</span>
                <span>¿Cómo llegar aquí?</span>
              </button>`;
          const popupHtml = `
            <div class="space-y-2 text-sm text-slate-700">
              <div class="font-semibold">${escapeHtml(p.name || 'Destino')}</div>
              ${popupDescription}
              ${popupButtonHtml}
            </div>
          `;
          marker.bindPopup(popupHtml.trim());
          const popupName = p.name || 'Destino';
          const destinationInfo = {
            lat: p.lat,
            lng: p.lng,
            name: popupName,
            address: p.address || '',
            approximate: !!p.approximate,
            category: p.category || null,
            place: placeSnapshot,
          };
          marker.on('popupopen', (event) => {
            const popupEl = event && event.popup && typeof event.popup.getElement === 'function'
              ? event.popup.getElement()
              : null;
            if (!popupEl) return;
            const btn = popupEl.querySelector(`[data-route-popup-id="${popupButtonId}"]`);
            if (!btn) return;
            if (currentRouteInfo && currentRouteInfo.to && isSameDestination(currentRouteInfo.to, destinationInfo)) {
              btn.style.display = 'none';
              btn.setAttribute('aria-hidden', 'true');
              btn.setAttribute('tabindex', '-1');
              return;
            }
            btn.style.display = '';
            btn.removeAttribute('aria-hidden');
            btn.removeAttribute('tabindex');
            const handleClick = (ev) => {
              ev.preventDefault();
              startRoutingTo(destinationInfo);
              try { marker.closePopup(); } catch (err) { console.warn('No se pudo cerrar el popup del mapa', err); }
            };
            btn.addEventListener('click', handleClick, { once: true });
          });
          markers.push(marker);
          if (i === 0 && !hasActiveDestination()) marker.openPopup();
        }
      });

      if (!skipSnapshot && activeChatType === 'assistant' && activeChatId) {
        setAssistantSnapshot(activeChatId, { places: safePlaces, intent: lastRenderedIntent });
      }

      updatePlaceFavoriteIndicators();

      document.querySelectorAll('.routeBtn').forEach((btn, index) => {
        btn.addEventListener('click', (e) => {
          e.preventDefault();
          const place = safePlaces[index];
          const lat = place && typeof place.lat === 'number' ? place.lat : NaN;
          const lng = place && typeof place.lng === 'number' ? place.lng : NaN;
          if (!Number.isFinite(lat) || !Number.isFinite(lng)) {
            addMessage('bot', 'No se pudo iniciar la ruta porque faltan coordenadas precisas.');
            return;
          }
          const destination = {
            lat,
            lng,
            name: (place && place.name) || 'Destino sugerido',
            address: (place && place.address) || '',
            approximate: !!(place && place.approximate),
            category: place && place.category ? place.category : null,
            place: sanitizePlaceForFavorite(place),
          };
          startRoutingTo(destination);
        });
      });
    }

    function updatePlaceFavoriteIndicators() {
      if (!list) return;
      const items = Array.from(list.children || []);
      items.forEach((item) => {
        if (!item || !item.dataset) return;
        const key = item.dataset.favoriteKey || '';
        const badge = item.querySelector('.favorite-indicator');
        if (!badge) return;
        const isFavorited = key && favoriteLookup.has(key);
        badge.dataset.state = isFavorited ? 'on' : 'off';
        badge.classList.toggle('hidden', !isFavorited);
      });
    }

    function computeDisplayRadius(reportedAccuracy) {
      if (!reportedAccuracy || reportedAccuracy <= 0) return 12;
      const clamped = Math.max(10, Math.min(reportedAccuracy, 15));
      return clamped;
    }

    async function checkGeolocationPermission() {
      if (!permissionQuerySupported) return null;
      try {
        const p = await navigator.permissions.query({ name: 'geolocation' });
        permissionStateCached = p.state;
        p.onchange = () => { permissionStateCached = p.state; };
        return p.state;
      } catch (e) {
        return null;
      }
    }

    function requestHighAccuracyOnce() {
      return new Promise((resolve) => {
        if (!navigator.geolocation) return resolve(null);
        navigator.geolocation.getCurrentPosition((pos) => resolve(pos), (err) => resolve(null),
          { enableHighAccuracy: true, timeout: 10000, maximumAge: 0 });
      });
    }

    function setFollowUser(on) {
      followUser = !!on;
      if (locateBtn) {
        if (followUser) locateBtn.classList.add('active');
        else locateBtn.classList.remove('active');
      }
    }

    function hasActiveDestination() {
      return !!(currentRouteInfo
        && currentRouteInfo.to
        && typeof currentRouteInfo.to.lat === 'number'
        && typeof currentRouteInfo.to.lng === 'number');
    }

    function updateDestinationButton() {
      if (!destinationBtn) return;
      destinationBtn.classList.toggle('hidden', !hasActiveDestination());
    }

    function focusMapOnUser(lat, lng, zoomHint = 16) {
      if (!map) return;
      const currentZoom = map.getZoom();
      const targetZoom = Math.max(typeof currentZoom === 'number' ? currentZoom : zoomHint, zoomHint);
      try {
        map.flyTo([lat, lng], targetZoom, { animate: true, duration: 0.9, easeLinearity: 0.25 });
      } catch (err) {
        try { map.setView([lat, lng], targetZoom); }
        catch (e) { console.warn('No se pudo centrar el mapa:', e); }
      }
    }

    function recenterOnUser(zoomHint = 16) {
      if (!userMarker) return false;
      const latlng = userMarker.getLatLng();
      if (!latlng) return false;
      setFollowUser(true);
      focusMapOnUser(latlng.lat, latlng.lng, zoomHint);
      return true;
    }

    function focusMapOnDestination(zoomHint = 17) {
      if (!map || !hasActiveDestination()) return false;
      const { lat, lng } = currentRouteInfo.to;
      setFollowUser(false);
      const target = [lat, lng];
      const currentZoom = map.getZoom();
      const targetZoom = Math.max(
        typeof currentZoom === 'number' ? currentZoom : zoomHint,
        zoomHint,
      );
      try {
        map.flyTo(target, targetZoom, { animate: true, duration: 0.9, easeLinearity: 0.2 });
      } catch (err) {
        try { map.setView(target, targetZoom); }
        catch (e) { console.warn('No se pudo centrar en el destino:', e); }
      }
      if (destMarker) {
        const openPopup = () => {
          try { destMarker.openPopup(); }
          catch (err) { console.warn('No se pudo abrir el destino:', err); }
        };
        if (map && typeof map.once === 'function') {
          map.once('moveend', openPopup);
        }
        openPopup();
      }
      return true;
    }

    async function locateUser(showChatMessage = true) {
      if (!navigator.geolocation) {
        if (showChatMessage) addMessage('bot', '⚠️ Geolocalización no disponible en tu navegador.');
        return;
      }

      const perm = await checkGeolocationPermission();

      if (perm === 'prompt') {
        if (showChatMessage && !permissionMessageShown) {
          addMessage('bot', 'Solicitando permiso para acceder a tu ubicación...');
          permissionMessageShown = true;
        }
      } else if (perm === 'denied') {
        if (showChatMessage) addMessage('bot', '⚠️ Acceso a la ubicación denegado. Revisa permisos del navegador para esta página.');
        setFollowUser(false);
        return;
      } else {
        if (showChatMessage) addMessage('bot', 'Determinando posición actual...');
      }

      navigator.geolocation.getCurrentPosition(async (pos) => {
        const lat = pos.coords.latitude;
        const lng = pos.coords.longitude;
        const acc = pos.coords.accuracy || 0;

        const displayRadius = computeDisplayRadius(acc);
        lastKnownLocation = { lat, lng, accuracy: acc };

        if (userMarker) {
          userMarker.setLatLng([lat, lng]);
        } else {
          userMarker = L.marker([lat, lng], {title: 'Tú'}).addTo(map).bindPopup('<b>Tú estás aquí</b>').openPopup();
        }

        if (accuracyCircle) {
          accuracyCircle.setLatLng([lat, lng]).setRadius(displayRadius);
        } else {
          accuracyCircle = L.circle([lat, lng], { radius: displayRadius }).addTo(map);
        }

        if (liveRerouteEnabled) {
          try {
            updateRouteProgressFromLocation(lat, lng);
          } catch (err) {
            console.warn('No se pudo actualizar el progreso con la ubicación manual:', err);
          }
        }
        setFollowUser(true);
        focusMapOnUser(lat, lng, 16);

        if (showChatMessage) addMessage('bot', `Ubicación detectada (precisión ± ${Math.round(acc)} m). Te centramos en el mapa.`);

        if (shareToken) {
          maybeSendShareLocation(lat, lng, acc);
        }

        if (acc > 30) {
          const better = await requestHighAccuracyOnce();
          if (better && better.coords) {
            const bacc = better.coords.accuracy || 0;
            const blat = better.coords.latitude;
            const blng = better.coords.longitude;
            const bdisp = computeDisplayRadius(bacc);
            if (userMarker) userMarker.setLatLng([blat, blng]);
            if (accuracyCircle) accuracyCircle.setLatLng([blat, blng]).setRadius(bdisp);
            lastKnownLocation = { lat: blat, lng: blng, accuracy: bacc };
            focusMapOnUser(blat, blng, 17);
          }
        }

        startPositionWatch();

      }, (err) => {
        console.warn('Geolocation error', err);
        if (err.code === 1) {
          addMessage('bot', '⚠️ Permiso denegado para acceder a la ubicación. Puedes volver a intentarlo con el botón "Mi ubicación".');
          setFollowUser(false);
        } else if (err.code === 3) {
          addMessage('bot', '⚠️ Tiempo de espera agotado al intentar obtener la ubicación. Intenta de nuevo.');
        } else {
          addMessage('bot', '⚠️ Error al obtener la ubicación: ' + err.message);
        }
      }, { enableHighAccuracy: true, timeout: 10000, maximumAge: 0 });
    }

    function populateModalFromRoute(route, prefix) {
      const legs = route.legs && route.legs.length ? route.legs[0] : null;
      const distKmValue = route.distance / 1000;
      const distKmLabel = formatDistanceKm(distKmValue);
      const durationsForModal = currentRouteInfo && currentRouteInfo.modeDurations
        ? currentRouteInfo.modeDurations
        : null;

      const buildDurationsMarkup = () => {
        if (!durationsForModal || typeof durationsForModal !== 'object') {
          return '';
        }
        const parts = [];
        MODE_DISPLAY_ORDER.forEach((mode) => {
          const info = durationsForModal[mode];
          if (!info || (typeof info.minutes !== 'number' && typeof info.formatted !== 'string')) return;
          const config = getProfileConfig(mode);
          const label = typeof info.formatted === 'string' && info.formatted
            ? info.formatted
            : formatMinutesToLabel(info.minutes);
          parts.push(`<div class="mode-chip"><span>${config.icon || ''} ${config.label}</span><span>${label}</span></div>`);
        });
        if (!parts.length) return '';
        return `<div class="mode-duration-chips">${parts.join('')}</div>`;
      };

      const summaryHtml = `<div><strong>${distKmLabel || '--'}</strong></div>${buildDurationsMarkup()}`;

      if (prefix === 'new') {
        modalNewSummary.innerHTML = summaryHtml;
        modalNewSmallSummary.textContent = distKmLabel || '--';
        modalNewSteps.innerHTML = '';
        if (legs && legs.steps && legs.steps.length) {
          legs.steps.forEach((s, idx) => {
            const div = document.createElement('div');
            div.className = 'step-item';
            const instr = (s.maneuver && s.maneuver.instruction) ? s.maneuver.instruction : (s.name || 'Sigue');
            const stepDist = formatDistanceKm(s.distance/1000);
            const stepDuration = s.duration ? formatMinutesToLabel(s.duration / 60) : '';
            const metaParts = [stepDist, stepDuration].filter(Boolean).join(' · ');
            div.innerHTML = `<div class="font-medium">${idx+1}. ${instr}</div><div class="text-xs text-slate-600">${metaParts}</div>`;
            modalNewSteps.appendChild(div);
          });
        } else {
          modalNewSteps.innerHTML = '<div>Ruta generada (sin pasos disponibles).</div>';
        }
      } else if (prefix === 'view') {
        modalViewSummary.innerHTML = summaryHtml;
        modalViewSmallSummary.textContent = distKmLabel || '--';
        modalViewSteps.innerHTML = '';
        if (legs && legs.steps && legs.steps.length) {
          legs.steps.forEach((s, idx) => {
            const div = document.createElement('div');
            div.className = 'step-item';
            const instr = (s.maneuver && s.maneuver.instruction) ? s.maneuver.instruction : (s.name || 'Sigue');
            const stepDist = formatDistanceKm(s.distance/1000);
            const stepDuration = s.duration ? formatMinutesToLabel(s.duration / 60) : '';
            const metaParts = [stepDist, stepDuration].filter(Boolean).join(' · ');
            div.innerHTML = `<div class="font-medium">${idx+1}. ${instr}</div><div class="text-xs text-slate-600">${metaParts}</div>`;
            modalViewSteps.appendChild(div);
          });
        } else {
          modalViewSteps.innerHTML = '<div>Ruta generada (sin pasos disponibles).</div>';
        }
      }
    }

    async function requestOsrmRoute(profileKey, from, to, { includeSteps = false } = {}) {
      const osrmProfile = getOsrmProfile(profileKey);
      const params = ['overview=full', 'geometries=geojson'];
      if (includeSteps) {
        params.push('steps=true', 'annotations=true');
      }
      const url = `https://router.project-osrm.org/route/v1/${encodeURIComponent(osrmProfile)}/`
        + `${from.lng},${from.lat};${to.lng},${to.lat}`
        + `?${params.join('&')}`;
      const resp = await fetch(url);
      if (!resp.ok) {
        throw new Error('Error al solicitar la ruta: ' + resp.status);
      }
      const data = await resp.json();
      if (!data.routes || !data.routes.length) {
        throw new Error('No se encontró ruta.');
      }
      return data.routes[0];
    }

    async function computeModeDurations(from, to, cache = {}) {
      const results = {};
      const localCache = { ...cache };
      const WALKING_SPEED_KMH = 4.5;
      const MIN_DRIVING_SPEED_KMH = 18;
      for (const mode of MODE_DISPLAY_ORDER) {
        const config = getProfileConfig(mode);
        let route = localCache[mode];
        if (!route) {
          const osrmKey = getOsrmProfile(mode);
          route = localCache[osrmKey];
        }
        if (!route) {
          try {
            route = await requestOsrmRoute(mode, from, to, { includeSteps: false });
          } catch (err) {
            console.warn(`No se pudo estimar la duración para ${mode}:`, err);
            continue;
          }
        }
        if (!route) continue;
        localCache[mode] = route;
        const osrmKey = getOsrmProfile(mode);
        if (!localCache[osrmKey]) {
          localCache[osrmKey] = route;
        }
        let minutes = typeof route.duration === 'number' ? route.duration / 60 : null;
        const distanceKm = typeof route.distance === 'number' ? route.distance / 1000 : null;
        if (minutes != null && distanceKm != null) {
          if (mode === 'walking') {
            const walkingMinutes = (distanceKm / WALKING_SPEED_KMH) * 60;
            if (Number.isFinite(walkingMinutes) && walkingMinutes > 0) {
              minutes = Math.max(minutes, walkingMinutes);
            }
          } else if (mode === 'driving') {
            const drivingMinutes = (distanceKm / MIN_DRIVING_SPEED_KMH) * 60;
            if (Number.isFinite(drivingMinutes) && drivingMinutes > 0) {
              minutes = Math.max(minutes, drivingMinutes * 0.6);
            }
          }
        }
        if (minutes != null) {
          const rounded = Math.max(1, Math.round(minutes));
          const formatted = formatMinutesToLabel(rounded);
          results[mode] = {
            minutes: rounded,
            formatted: formatted,
            distanceKm: distanceKm != null ? Number(distanceKm.toFixed(2)) : null,
          };
        }
      }
      return results;
    }

    async function recalcRouteFromCurrent() {
      if (!currentRouteInfo || !currentRouteInfo.to) return;
      if (!userMarker) return;
      const now = Date.now();
      if (now - lastRecalcAt < RECALC_MIN_MS) return;
      lastRecalcAt = now;

      const from = userMarker.getLatLng();
      const to = L.latLng(currentRouteInfo.to.lat, currentRouteInfo.to.lng);
      const profile = currentRouteInfo.profile || 'driving';

      try {
        const route = await requestOsrmRoute(profile, from, to, { includeSteps: true });
        if (routeLayer) { try { map.removeLayer(routeLayer); } catch(e){}; routeLayer = null; }
        const coords = route.geometry.coordinates.map(c => [c[1], c[0]]);
        routeLayer = L.polyline(coords, { weight: 6, opacity: 0.95 }).addTo(map);

        routeSteps.forEach(m => { try { map.removeLayer(m); } catch(e){}; });
        routeSteps = [];
        if (route.legs && route.legs.length) {
          const steps = route.legs[0].steps || [];
          steps.forEach((s) => {
            if (s.maneuver && s.maneuver.location) {
              const m = L.circleMarker([s.maneuver.location[1], s.maneuver.location[0]], { radius: 3, opacity:0.9 }).addTo(map);
              routeSteps.push(m);
            }
          });
        }

        currentRouteInfo.raw = route;
        currentRouteInfo.from = { lat: from.lat, lng: from.lng };
        currentRouteInfo.distKm = route.distance / 1000;
        const durations = await computeModeDurations(from, to, {
          [profile]: route,
          [getOsrmProfile(profile)]: route,
        });
        const normalizedDurations = withDurationBaselines(durations, currentRouteInfo.distKm) || durations;
        currentRouteInfo.modeDurations = normalizedDurations;
        const primaryEntry = normalizedDurations && normalizedDurations[profile] ? normalizedDurations[profile] : null;
        const primaryDuration = primaryEntry && Number.isFinite(primaryEntry.minutes)
          ? primaryEntry.minutes
          : Math.round(route.duration / 60);
        currentRouteInfo.durMin = Number.isFinite(primaryDuration) ? primaryDuration : null;
        currentRouteInfo.primaryBaselineMinutes = primaryEntry && Number.isFinite(primaryEntry.baselineMinutes)
          ? primaryEntry.baselineMinutes
          : (Number.isFinite(primaryDuration) ? primaryDuration : currentRouteInfo.primaryBaselineMinutes);
        currentRouteInfo.profileLabel = getProfileDisplay(profile);
        shareCoordsSignature = null;
        ensureRouteTracking(currentRouteInfo, profile);
        updateMyRouteCard();

        if (routeModalNew.style.display === 'flex') {
          populateModalFromRoute(route, 'new');
        }
        if (routeModalView.style.display === 'flex') {
          populateModalFromRoute(route, 'view');
        }

      } catch (err) {
        console.error('Re-route error:', err);
      }
    }

    async function startRoutingTo(dest) {
      const lat = dest ? Number(dest.lat) : NaN;
      const lng = dest ? Number(dest.lng) : NaN;
      if (!Number.isFinite(lat) || !Number.isFinite(lng)) {
        addMessage('bot', 'No se pudo iniciar la ruta porque faltan coordenadas precisas.');
        return;
      }

      const normalizedDest = {
        ...dest,
        lat,
        lng,
      };
      const destinationName = normalizedDest.name || 'Destino';
      const destinationAddress = normalizedDest.address || '';

      const hadRoute = !!currentRouteInfo;
      const previousDestination = hadRoute && currentRouteInfo && currentRouteInfo.to
        ? { lat: currentRouteInfo.to.lat, lng: currentRouteInfo.to.lng }
        : null;
      const sameDestination = hadRoute && previousDestination
        ? isSameDestination(previousDestination, normalizedDest)
        : false;
      const previousName = hadRoute && currentRouteInfo && currentRouteInfo.to && currentRouteInfo.to.name
        ? currentRouteInfo.to.name
        : (hadRoute && currentRouteInfo && currentRouteInfo.name ? currentRouteInfo.name : null);

      if (hadRoute || routeLayer || destMarker || routeSteps.length) {
        clearRoute();
      } else {
        stopRouteProgressTimer();
      }

      if (hadRoute) {
        if (sameDestination) {
          addMessage('bot', 'Recalculando tu ruta actual…');
        } else {
          const label = previousName ? `ruta hacia ${previousName}` : 'ruta anterior';
          addMessage('bot', `Se canceló la ${label}.`);
        }
      }

      const profile = 'driving';
      const profileConfig = getProfileConfig(profile);

      let from;
      if (userMarker) {
        from = userMarker.getLatLng();
      } else {
        from = map.getCenter();
        addMessage('bot', 'Aviso: no compartiste ubicación, se usará la posición visible del mapa como origen.');
      }
      const to = L.latLng(normalizedDest.lat, normalizedDest.lng);

      destMarker = L.marker(to, {title: destinationName}).addTo(map).bindPopup(`<b>${destinationName}</b>`).openPopup();

      modalNewTitle.textContent = `Ruta a: ${destinationName}`;
      modalNewSmallSummary.textContent = '';
      modalNewSummary.textContent = 'Calculando ruta…';
      modalNewSteps.innerHTML = '';
      showModal(routeModalNew);

      try {
        const route = await requestOsrmRoute(profile, from, to, { includeSteps: true });

        const coords = route.geometry.coordinates.map(c => [c[1], c[0]]);
        routeLayer = L.polyline(coords, { weight: 6, opacity: 0.95 }).addTo(map);

        const bounds = L.latLngBounds(coords);
        bounds.extend(from);
        bounds.extend(to);
        map.fitBounds(bounds.pad(0.18));

        const distKm = route.distance / 1000;
        const routeCache = {
          [profile]: route,
          [getOsrmProfile(profile)]: route,
        };
        const modeDurations = await computeModeDurations(from, to, routeCache);
        const normalizedDurations = withDurationBaselines(modeDurations, distKm) || modeDurations;
        const profileEntry = normalizedDurations && normalizedDurations[profile]
          ? normalizedDurations[profile]
          : null;
        const selectedDurationRaw = profileEntry && Number.isFinite(profileEntry.minutes)
          ? profileEntry.minutes
          : Math.round(route.duration / 60);
        const selectedDuration = Number.isFinite(selectedDurationRaw) ? selectedDurationRaw : null;

        shareCoordsSignature = null;
        currentRouteInfo = {
          name: destinationName,
          distKm: distKm,
          durMin: selectedDuration,
          profile: profile,
          from: { lat: from.lat, lng: from.lng },
          to: { lat: to.lat, lng: to.lng, name: destinationName, address: destinationAddress || null },
          raw: route,
          address: destinationAddress || null,
          approximate: !!normalizedDest.approximate,
          modeDurations: normalizedDurations,
          profileLabel: profileConfig.summary,
          category: normalizedDest.category || (normalizedDest.place && normalizedDest.place.category) || null,
          place: sanitizePlaceForFavorite(normalizedDest.place || null),
          primaryBaselineMinutes: profileEntry && Number.isFinite(profileEntry.baselineMinutes)
            ? profileEntry.baselineMinutes
            : (Number.isFinite(selectedDuration) ? selectedDuration : null),
        };
        ensureRouteTracking(currentRouteInfo, profile);
        startRouteProgressTimer(true);
        updateMyRouteCard();

        populateModalFromRoute(route, 'new');

        if (route.legs && route.legs.length) {
          const steps = route.legs[0].steps || [];
          steps.forEach((s) => {
            if (s.maneuver && s.maneuver.location) {
              const m = L.circleMarker([s.maneuver.location[1], s.maneuver.location[0]], { radius: 3, opacity:0.9 }).addTo(map);
              routeSteps.push(m);
            }
          });
        }

        startPositionWatch();

      } catch (err) {
        console.error(err);
        const fallbackNotes = [];
        if (destinationAddress) {
          fallbackNotes.push(`Dirección aproximada: ${destinationAddress}.`);
        }
        if (Number.isFinite(lat) && Number.isFinite(lng)) {
          fallbackNotes.push(`Coordenadas destino: ${lat.toFixed(5)}, ${lng.toFixed(5)}.`);
        }
        const fallbackMessage = fallbackNotes.join(' ');
        modalNewSummary.innerHTML = `⚠️ No se pudo calcular la ruta automáticamente.${fallbackMessage ? ` <span class="block mt-2 text-sm text-slate-600">${fallbackMessage}</span>` : ''}`;
        addMessage('bot', `⚠️ No se pudo calcular la ruta automáticamente. ${fallbackMessage}`.trim());
        currentRouteInfo = {
          name: destinationName,
          distKm: null,
          durMin: null,
          profile: profile,
          from: { lat: from.lat, lng: from.lng },
          to: { lat: lat, lng: lng, name: destinationName, address: destinationAddress || null },
          raw: null,
          address: destinationAddress || null,
          approximate: !!normalizedDest.approximate,
          modeDurations: null,
          profileLabel: profileConfig.summary,
          category: normalizedDest.category || (normalizedDest.place && normalizedDest.place.category) || null,
          place: sanitizePlaceForFavorite(normalizedDest.place || null),
        };
        updateMyRouteCard();
      }
    }

    if (voiceBtn) {
      voiceBtn.addEventListener('click', handleVoiceButton);
    }

    if (favoritesHeaderBtn) {
      favoritesHeaderBtn.addEventListener('click', () => {
        if (!appUser) {
          addMessage('bot', 'Inicia sesión para ver tus rutas favoritas.');
          return;
        }
        openFavoritesModal();
      });
    }
    if (closeFavoritesX) {
      closeFavoritesX.addEventListener('click', closeFavoritesModal);
    }
    if (favoritesModal) {
      favoritesModal.addEventListener('click', (event) => {
        if (event.target === favoritesModal) {
          closeFavoritesModal();
        }
      });
    }
    if (favoritesFilter) {
      favoritesFilter.addEventListener('change', () => {
        renderFavoritesList(favoritesFilter.value || '');
      });
    }
    if (favoriteRouteBtn) {
      favoriteRouteBtn.addEventListener('click', handleFavoriteToggle);
    }

    if (chatSidebar) {
      chatSidebar.addEventListener('click', (event) => {
        const deleteBtn = event.target.closest('.chat-delete-btn');
        if (!deleteBtn) return;
        event.preventDefault();
        event.stopPropagation();
        const { id, type } = deleteBtn.dataset;
        confirmAndDeleteChat(type || 'assistant', id);
      });
    }

    if (chatSidebarToggle) {
      chatSidebarToggle.addEventListener('click', () => setChatSidebarOpen(!chatSidebarOpen));
    }
    if (chatSidebarClose) {
      chatSidebarClose.addEventListener('click', () => setChatSidebarOpen(false));
    }
    if (chatSidebarBackdrop) {
      chatSidebarBackdrop.addEventListener('click', () => setChatSidebarOpen(false));
    }
    window.addEventListener('keydown', (event) => {
      if (event.key === 'Escape' && chatSidebarOpen) {
        setChatSidebarOpen(false);
      }
    });
    if (chatTabButtons && chatTabButtons.length) {
      chatTabButtons.forEach((btn) => {
        btn.addEventListener('click', () => {
          const tab = btn.dataset.chatTab || 'assistant';
          setActiveChatTab(tab);
          highlightActiveChat();
        });
      });
    }
    if (newChatButtons && newChatButtons.length) {
      newChatButtons.forEach((btn) => {
        btn.addEventListener('click', () => handleCreateNewChat(btn));
      });
    }

    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      if (!form || form.dataset.disabled === '1') {
        addMessage('bot', 'Crea un nuevo chat personal para escribir.');
        return;
      }
      if (activeChatType !== 'assistant' || (!activeChatId && !activeChatIsDraft)) {
        addMessage('bot', 'Selecciona un chat personal para escribir.');
        return;
      }
      const text = input.value.trim();
      if (!text) return;
      addMessage('user', text);
      input.value = '';

      setLoading(true);
      try {
        const payload = {
          message: text,
          category: catSel ? catSel.value : '',
        };
        if (activeChatId) {
          payload.chat_id = activeChatId;
        }

        const res = await fetch('/api/chat', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
        });
        const data = await res.json().catch(() => ({}));
        setLoading(false);
        if (!res.ok || data.error) {
          throw new Error(data.error || 'No se pudo procesar el mensaje.');
        }
        addMessage('bot', data.reply);
        renderPlaces(data.places, data.intent);
        const numericChatId = Number(data.chat_id || (data.chat && data.chat.id));
        if (Number.isFinite(numericChatId) && numericChatId > 0) {
          activeChatId = numericChatId;
          storeActiveChatState(appUser ? appUser.id : null, 'assistant', numericChatId);
          if (appUser && appUser.id) {
            storeLastAssistantChatId(appUser.id, numericChatId);
          }
        }
        if (data.chat && typeof data.chat === 'object') {
          activeChatMeta = data.chat;
        }
        if (appUser) {
          activeChatIsDraft = false;
        }
        activeChatHasUserMessages = true;
        if (appUser) {
          if (activeChatId) {
            await refreshActiveChatMessages();
            await loadChatHistory({ targetId: activeChatId, skipActiveReload: true });
          } else {
            await loadChatHistory({ skipActiveReload: true });
          }
        }
      } catch (err) {
        setLoading(false);
        addMessage('bot', '⚠️ Ocurrió un error: ' + err.message);
      }
    });

    if (locateBtn) {
      locateBtn.addEventListener('click', () => {
        const zoomHint = currentRouteInfo ? 17 : 16;
        if (!recenterOnUser(zoomHint)) {
          locateUser(false);
        }
      });
    }

    if (destinationBtn) {
      destinationBtn.addEventListener('click', () => {
        if (!focusMapOnDestination()) {
          addMessage('bot', 'No hay un destino activo para centrar.');
        }
      });
    }

    if (closeModalNewX) {
      closeModalNewX.addEventListener('click', () => cancelPendingRoute(true));
    }
    if (cancelRoutePreviewBtn) {
      cancelRoutePreviewBtn.addEventListener('click', () => cancelPendingRoute(true));
    }
    startRouteBtn.addEventListener('click', () => {
      if (currentRouteInfo && routeLayer) {
        hideModal(routeModalNew);
        try {
          const bounds = routeLayer.getBounds ? routeLayer.getBounds() : null;
          if (bounds && bounds.isValid && bounds.isValid()) {
            map.fitBounds(bounds.pad(0.12));
          }
          const mapEl = document.getElementById('map');
          if (mapEl && typeof mapEl.scrollIntoView === 'function') {
            mapEl.scrollIntoView({ behavior: 'smooth', block: 'center' });
          }
          setTimeout(() => { focusMapOnDestination(18); }, 220);
          if (destMarker) destMarker.openPopup();
          addMessage('bot', '🚦 Ruta iniciada. Sigue las indicaciones en el mapa.');
        } catch (e) {
          console.warn('No se pudo enfocar la ruta:', e);
        }
      } else {
        addMessage('bot', 'No hay una ruta activa para iniciar.');
      }
    });

    closeModalViewX.addEventListener('click', () => hideModal(routeModalView));

    viewRouteBtn.addEventListener('click', () => {
      if (currentRouteInfo) {
        modalViewTitle.textContent = `Ruta a: ${currentRouteInfo.name}`;
        if (currentRouteInfo.raw) {
          populateModalFromRoute(currentRouteInfo.raw, 'view');
        } else {
          const distance = formatDistanceKm(currentRouteInfo.distKm);
          const duration = Number.isFinite(currentRouteInfo.durMin)
            ? formatMinutesToLabel(currentRouteInfo.durMin)
            : '';
          const metaParts = [distance, duration].filter(Boolean).join(' · ');
          modalViewSummary.textContent = metaParts || '--';
          if (modalViewSmallSummary) {
            modalViewSmallSummary.textContent = distance || '--';
          }
        }
        showModal(routeModalView);
      }
    });

    if (shareRouteBtn) {
      shareRouteBtn.addEventListener('click', async () => {
        if (!currentRouteInfo) {
          addMessage('bot', 'No hay una ruta activa para compartir.');
          return;
        }
        if (!appUser) {
          addMessage('bot', 'Necesitas iniciar sesión para compartir rutas.');
          return;
        }
        if (shareToken) {
          addMessage('bot', 'Ya estás compartiendo esta ruta.');
          return;
        }
        const contacts = getShareContacts();
        if (!contacts.length) {
          addMessage('bot', 'Configura al menos un contacto de compartir en tu perfil.');
          openProfileModal();
          setActiveProfileTab('share');
          return;
        }

        if (contacts.length === 1) {
          startShareWithContact(0);
        } else {
          openShareSelectModal();
        }
      });
    }

    cancelRouteCardBtn.addEventListener('click', async () => {
      const confirmed = await showConfirm('¿Quieres cancelar tu ruta actual?', {
        acceptText: 'Cancelar ruta',
        cancelText: 'Seguir con la ruta',
      });
      if (!confirmed) return;
      clearRoute();
      hideModal(routeModalView);
      hideModal(routeModalNew);
      addMessage('bot', 'Ruta cancelada.');
    });

    liveToggleBtn.addEventListener('click', () => {
      liveRerouteEnabled = !liveRerouteEnabled;
      updateMyRouteCard();
      addMessage('bot', liveRerouteEnabled ? 'Re-ruteo en vivo activado.' : 'Re-ruteo en vivo desactivado.');
    });

    function startPositionWatch() {
      if (!navigator.geolocation) return;
      if (watchId !== null) return;

      watchId = navigator.geolocation.watchPosition((pos) => {
        const lat = pos.coords.latitude;
        const lng = pos.coords.longitude;
        const acc = pos.coords.accuracy || 0;

        const displayRadius = computeDisplayRadius(acc);
        lastKnownLocation = { lat, lng, accuracy: acc };

        if (userMarker) {
          userMarker.setLatLng([lat, lng]);
        } else {
          userMarker = L.marker([lat, lng], {title: 'Tú'}).addTo(map).bindPopup('<b>Tú estás aquí</b>');
        }

        if (accuracyCircle) {
          accuracyCircle.setLatLng([lat, lng]).setRadius(displayRadius);
        } else {
          accuracyCircle = L.circle([lat, lng], { radius: displayRadius }).addTo(map);
        }

        try {
          updateRouteProgressFromLocation(lat, lng);
        } catch (err) {
          console.warn('No se pudo actualizar el progreso de la ruta en vivo:', err);
        }
        startRouteProgressTimer();
        maybeSendShareLocation(lat, lng, acc);

        if (followUser) {
          const zoomHint = currentRouteInfo ? 17 : 16;
          focusMapOnUser(lat, lng, zoomHint);
        }

        if (currentRouteInfo) {
          currentRouteInfo.from = { lat, lng };
          if (liveRerouteEnabled && routeLayer) {
            recalcRouteFromCurrent();
          }
        }

      }, (err) => {
        console.warn('watchPosition error', err);
      }, { enableHighAccuracy: true, maximumAge: 0, timeout: 10000 });
    }

    function stopPositionWatch() {
      if (watchId !== null && navigator.geolocation) {
        navigator.geolocation.clearWatch(watchId);
        watchId = null;
      }
    }

    setAppUser(appUser);

    window.addEventListener('pagehide', () => {
      notifyShareStop('pagehide');
    });

    window.addEventListener('beforeunload', () => {
      notifyShareStop('beforeunload');
    });

    window.addEventListener('load', () => {
      try {
        locateUser(false);
      } catch (e) {
        console.warn('No se pudo solicitar ubicación automáticamente:', e);
      }
      refreshAppUser();
    });
  </script>
</body>
</html>
"""

SHARE_TEMPLATE = r"""
<!doctype html>
<html lang="es">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Ruta compartida en vivo</title>
  <link rel="icon" type="image/x-icon" href="{{ url_for('static', filename='IAC.ico') }}">
  <script src="https://cdn.tailwindcss.com"></script>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap" rel="stylesheet">
  <link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css" />
  <script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
  <style>
    html { font-family: Inter, system-ui, -apple-system, Segoe UI, Roboto, "Helvetica Neue", Arial; }
    body { background: linear-gradient(135deg, #e0f2fe, #f8fafc, #d1fae5); color: #0f172a; }
    .fade-in { animation: fade .25s ease-in; }
    @keyframes fade { from { opacity: 0; transform: translateY(4px); } to { opacity: 1; transform: translateY(0); } }
    .share-glass { background: rgba(255, 255, 255, 0.88); border: 1px solid rgba(148, 163, 184, 0.2); backdrop-filter: blur(16px); border-radius: 24px; box-shadow: 0 25px 60px rgba(15, 118, 110, 0.15); }
    .share-panel { display: flex; flex-direction: column; height: 68vh; }
    @media (min-width: 1024px) {
      .share-panel { height: 72vh; }
    }
    .share-header {
      background: linear-gradient(180deg, rgba(255,255,255,0.96), rgba(241,245,249,0.92));
      border-radius: 22px;
      padding: 18px 22px;
      box-shadow: 0 22px 48px rgba(15, 23, 42, 0.16);
    }
    .map-action-group { position: absolute; right: 16px; bottom: 16px; z-index: 1000; display: flex; flex-direction: column; gap: 10px; }
    .map-action-btn {
      background: linear-gradient(135deg, #0ea5e9, #10b981);
      border-radius: 9999px; padding: 12px 18px; box-shadow: 0 10px 24px rgba(14, 165, 233, 0.25);
      font-weight: 600; cursor: pointer; color: white; display: inline-flex; align-items: center; gap: 8px; transition: transform .2s ease, box-shadow .2s ease;
    }
    .map-action-btn:hover { transform: translateY(-2px); box-shadow: 0 16px 30px rgba(14, 165, 233, 0.32); }
    .map-action-btn[disabled], .map-action-btn.disabled { opacity: 0.6; cursor: not-allowed; box-shadow: none; }
    .map-action-btn.active { box-shadow: 0 0 0 4px rgba(14,165,233,0.25); }
    .btn-soft {
      border-radius: 14px;
      padding: 10px 18px;
      font-weight: 600;
      background: linear-gradient(135deg, #ffffff, #f8fafc);
      border: 1px solid rgba(148, 163, 184, 0.4);
      color: #0f172a;
      box-shadow: 0 12px 28px rgba(15, 23, 42, 0.12);
      transition: transform .18s ease, box-shadow .18s ease, color .18s ease;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 8px;
    }
    .btn-soft:hover { transform: translateY(-1px); box-shadow: 0 18px 36px rgba(15, 23, 42, 0.16); }
    .btn-soft:focus-visible { outline: 2px solid rgba(59, 130, 246, 0.35); outline-offset: 2px; box-shadow: 0 0 0 4px rgba(59, 130, 246, 0.15); }
    .btn-soft:disabled { opacity: 0.55; pointer-events: none; box-shadow: none; transform: none; }
    .btn-soft-muted { border-color: rgba(148, 163, 184, 0.45); color: #475569; box-shadow: 0 12px 26px rgba(148, 163, 184, 0.18); }
    .btn-soft-muted:hover { box-shadow: 0 18px 36px rgba(148, 163, 184, 0.22); }
    .btn-soft-primary { border-color: rgba(16, 185, 129, 0.45); color: #047857; box-shadow: 0 16px 34px rgba(16, 185, 129, 0.22); }
    .btn-soft-primary:hover { box-shadow: 0 22px 44px rgba(16, 185, 129, 0.28); }
    .btn-soft-primary:focus-visible { outline: 2px solid rgba(16, 185, 129, 0.35); outline-offset: 2px; }
    .share-chat-thread { display: flex; flex-direction: column; gap: 12px; padding: 16px 18px; }
    .share-row { display: flex; align-items: flex-end; gap: 10px; }
    .share-row.owner { justify-content: flex-end; }
    .share-avatar { width: 36px; height: 36px; border-radius: 9999px; display: flex; align-items: center; justify-content: center; font-size: 18px; background: rgba(59,130,246,0.16); color: #1d4ed8; box-shadow: 0 8px 16px rgba(59,130,246,0.15); }
    .share-row.owner .share-avatar { background: rgba(52,211,153,0.18); color: #047857; box-shadow: 0 8px 16px rgba(52,211,153,0.22); }
    .share-bubble { border-radius: 22px; padding: 12px 16px; max-width: 80%; box-shadow: 0 12px 24px rgba(15, 23, 42, 0.12); font-size: 0.95rem; line-height: 1.4; background: white; color: #0f172a; border: 1px solid rgba(148, 163, 184, 0.25); }
    .share-bubble.owner { border: 2px solid #22c55e; border-bottom-right-radius: 10px; }
    .share-bubble.guest { border: 2px solid #38bdf8; border-bottom-left-radius: 10px; }
    .share-bubble.emergency { background: #dc2626; color: white; border: 2px solid #b91c1c; box-shadow: 0 0 0 4px rgba(248, 113, 113, 0.28); }
    .share-bubble.emergency .share-bubble-header { color: rgba(255,255,255,0.85); }
    .share-bubble.emergency .share-bubble-body { color: white; }
    #messages { flex: 1; overflow-y: auto; scrollbar-width: thin; padding-right: 4px; }
    #shareMap { height: 70vh; border-radius: 22px; overflow: hidden; }
    .status-pill { border-radius: 999px; padding: 4px 12px; font-size: 0.75rem; display: inline-flex; align-items: center; gap: 6px; }
    .status-live { background: rgba(16, 185, 129, 0.18); color: #047857; border: 1px solid rgba(16, 185, 129, 0.35); }
    .status-ended { background: rgba(248, 113, 113, 0.16); color: #b91c1c; border: 1px solid rgba(248, 113, 113, 0.35); }
    .status-pending { background: rgba(125, 211, 252, 0.2); color: #0369a1; border: 1px solid rgba(14, 165, 233, 0.35); }
    .chat-composer { display: flex; align-items: center; gap: 12px; }
    .chat-composer-field { flex: 1; display: flex; align-items: center; gap: 10px; padding: 10px 14px; border-radius: 9999px; background: white; border: 2px solid #22c55e; box-shadow: 0 12px 30px rgba(16, 185, 129, 0.18); }
    .chat-composer-field input { flex: 1; background: transparent; border: none; outline: none; font-size: 0.95rem; color: #0f172a; }
    .chat-composer-field input::placeholder { color: #94a3b8; }
    .chat-send { width: 48px; height: 48px; border-radius: 9999px; border: none; background: #10b981; color: white; display: flex; align-items: center; justify-content: center; font-size: 1.15rem; box-shadow: 0 14px 24px rgba(16, 185, 129, 0.35); transition: transform .15s ease, box-shadow .15s ease; }
    .chat-send:hover { transform: translateY(-1px); box-shadow: 0 18px 32px rgba(16, 185, 129, 0.45); }
    .chat-send:focus { outline: none; box-shadow: 0 0 0 3px rgba(16, 185, 129, 0.35); }
    .chat-send:disabled { opacity: 0.6; pointer-events: none; box-shadow: none; }
    .chat-voice { width: 48px; height: 48px; border-radius: 9999px; border: 1px solid #dbeafe; background: white; color: #0ea5e9; display: flex; align-items: center; justify-content: center; font-size: 1.15rem; box-shadow: 0 10px 22px rgba(14, 165, 233, 0.18); transition: transform .15s ease, box-shadow .15s ease; }
    .chat-voice:hover { transform: translateY(-1px); box-shadow: 0 16px 28px rgba(14, 165, 233, 0.28); }
    .chat-voice:focus { outline: none; box-shadow: 0 0 0 3px rgba(125, 211, 252, 0.45); }
    .chat-voice.recording { background: #0ea5e9; color: white; border-color: #0ea5e9; box-shadow: 0 14px 32px rgba(14, 165, 233, 0.35); }
    .chat-voice.disabled,
    .chat-voice:disabled { opacity: 0.5; pointer-events: none; box-shadow: none; }
    .mode-duration-chips { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 10px; }
    .mode-chip { border-radius: 12px; padding: 8px 12px; font-size: 0.78rem; font-weight: 600; background: rgba(226, 232, 240, 0.6); color: #0f172a; border: 1px solid rgba(148, 163, 184, 0.35); display: flex; align-items: center; gap: 6px; }
    .mode-chip span { display: inline-flex; align-items: center; }
    .chat-emergency { width: 48px; height: 48px; border-radius: 9999px; border: none; background: #ef4444; color: white; font-weight: 700; display: flex; align-items: center; justify-content: center; font-size: 1.35rem; box-shadow: 0 14px 28px rgba(239, 68, 68, 0.32); transition: transform .15s ease, box-shadow .15s ease; }
    .chat-emergency:hover { transform: translateY(-1px); box-shadow: 0 18px 34px rgba(239, 68, 68, 0.42); background: #dc2626; }
    .chat-emergency:focus { outline: none; box-shadow: 0 0 0 3px rgba(248, 113, 113, 0.45); }
    .chat-emergency:disabled { opacity: 0.6; pointer-events: none; box-shadow: none; }
    #shareVoiceBtn.recording { animation: pulse 1.4s ease-in-out infinite; }
    .share-bubble-header { font-size: 0.75rem; font-weight: 600; color: #475569; margin-bottom: 4px; }
    .share-bubble-body { font-size: 0.95rem; line-height: 1.5; color: #0f172a; }
    .share-stop-btn { border-radius: 9999px; padding: 8px 18px; font-size: 0.8rem; font-weight: 600; border: none; background: #0ea5e9; color: white; box-shadow: 0 14px 30px rgba(14, 165, 233, 0.28); transition: transform .15s ease, box-shadow .15s ease; }
    .share-stop-btn:hover { transform: translateY(-1px); box-shadow: 0 18px 36px rgba(14, 165, 233, 0.38); }
    .share-stop-btn:focus { outline: none; box-shadow: 0 0 0 3px rgba(59, 130, 246, 0.35); }
    .share-stop-btn:disabled { opacity: 0.6; pointer-events: none; box-shadow: none; }
    .hidden { display: none; }
    .disabled { opacity: 0.5; pointer-events: none; }
    @keyframes pulse { 0% { box-shadow: 0 0 0 0 rgba(14, 165, 233, 0.45); } 70% { box-shadow: 0 0 0 14px rgba(14, 165, 233, 0); } 100% { box-shadow: 0 0 0 0 rgba(14, 165, 233, 0); } }
    @media (max-width: 768px) {
      #shareMap { height: 55vh; }
      #messages { max-height: 38vh; }
    }
  </style>
</head>
<body class="min-h-screen text-slate-800">
  <div class="max-w-6xl mx-auto py-6 px-4 space-y-5">
    <header class="share-header flex flex-col md:flex-row md:items-center md:justify-between gap-4">
      <div>
        <h1 class="text-3xl font-bold text-slate-800">Ruta compartida en vivo</h1>
        <p id="participants" class="text-sm text-slate-500">Conectando...</p>
        <p id="viewerRole" class="text-xs text-slate-400"></p>
      </div>
      <div class="flex items-center gap-2 text-xs text-slate-500">
        <span id="connectionStatus" class="hidden"></span>
        <span id="liveStatus" class="status-pill status-pending">Sin actualizaciones aún</span>
      </div>
    </header>

    <div id="shareGuestNotice" class="hidden px-4 py-3 text-sm font-medium text-amber-800 bg-amber-50 border border-amber-200 rounded-xl"></div>

    <div class="grid gap-4 lg:grid-cols-[1.6fr,1fr] xl:grid-cols-[1.8fr,1fr]">
      <section class="space-y-4">
        <div class="share-glass p-5 space-y-4">
          <div class="flex flex-wrap items-center justify-between gap-3">
            <div>
              <div class="text-xs font-semibold uppercase tracking-wide text-slate-500">Mapa en vivo</div>
              <div id="routeSummary" class="text-lg font-semibold text-slate-700 mt-1">Ruta en preparación…</div>
              <div id="shareDurations" class="mode-duration-chips hidden"></div>
            </div>
            <button id="stopShareBtn" type="button" class="share-stop-btn hidden">Finalizar seguimiento</button>
          </div>
          <div class="relative">
            <div id="shareMap"></div>
            <div class="map-action-group">
              <button id="shareLocateBtn" type="button" class="map-action-btn">
                <span>📍</span>
                <span class="hidden sm:inline">Ubicación</span>
              </button>
              <button id="shareDestinationBtn" type="button" class="map-action-btn hidden">
                <span>🎯</span>
                <span class="hidden sm:inline">Destino</span>
              </button>
            </div>
          </div>
        </div>
      </section>

      <aside class="flex flex-col gap-4">
        <div class="share-glass p-5 share-panel">
          <div class="flex flex-wrap items-center justify-between gap-3">
            <div>
              <h2 class="text-lg font-semibold text-slate-700">Conversación en tiempo real</h2>
              <p class="text-xs text-slate-500">Los mensajes de emergencia solo pueden enviarse por el viajero principal.</p>
            </div>
          </div>
          <div id="messages" class="share-chat-thread"></div>
          <div id="composer" class="mt-3">
            <label for="messageInput" class="sr-only">Enviar mensaje</label>
            <div class="chat-composer">
              <div class="chat-composer-field">
                <input id="messageInput" type="text" placeholder="Escribe un mensaje para tu contacto..." autocomplete="off" />
                <button id="sendBtn" type="button" class="chat-send" aria-label="Enviar mensaje">➤</button>
              </div>
              <button id="shareVoiceBtn" type="button" class="chat-voice" aria-label="Mensaje por voz">🎤</button>
              <button id="emergencyBtn" type="button" class="chat-emergency" aria-label="Enviar mensaje de emergencia">🚨</button>
            </div>
          </div>
        </div>
      </aside>
    </div>
  </div>

  <div id="shareConfirmModal" class="fixed inset-0 z-[4000] hidden" role="dialog" aria-modal="true" aria-labelledby="shareConfirmMessage">
    <div class="absolute inset-0 bg-slate-900/60 backdrop-blur-sm"></div>
    <div class="relative flex min-h-screen items-center justify-center px-4">
      <div class="w-full max-w-sm rounded-2xl bg-white p-6 shadow-2xl space-y-4">
        <h3 class="text-lg font-semibold text-slate-800">Confirma tu decisión</h3>
        <p id="shareConfirmMessage" class="text-sm text-slate-600"></p>
        <div class="flex justify-end gap-3 pt-1">
          <button id="shareConfirmCancel" type="button" class="btn-soft btn-soft-muted">Cancelar</button>
          <button id="shareConfirmAccept" type="button" class="btn-soft btn-soft-primary">Aceptar</button>
        </div>
      </div>
    </div>
  </div>

  <script>
    const SHARE_TOKEN = {{ token|tojson }};
    const OWNER_NAME = {{ owner_name|tojson }};
    const CONTACT_NAME = {{ share_name|tojson }};
    const INITIAL_SHARE_STATE = {{ share_json|safe }};
    const stateEndpoint = `/api/share/${SHARE_TOKEN}/state`;
    const messageEndpoint = `/api/share/${SHARE_TOKEN}/message`;
    const stopEndpoint = `/api/share/${SHARE_TOKEN}/stop`;

    let map = null;
    let routeLayer = null;
    let userMarker = null;
    let accuracyCircle = null;
    let shareDestMarker = null;
    let shareCurrentDestination = null;
    let shareFollowUser = true;
    let hasFitRoute = false;
    let lastMessageId = 0;
    let pollingTimer = null;
    let currentMessages = [];
    let viewerRole = 'guest';
    let shareGuestBlocked = false;
    let shareConfirmResolver = null;
    let emergencyAudioCtx = null;
    let shareSpeechRecognition = null;
    let shareSpeechListening = false;
    let shareSpeechUnsupportedNotified = false;
    let shareVoiceManualStop = false;
    let shareStopNotified = false;
    let shareSessionActive = false;
    const SHARE_STATUS_REFRESH_MS = 5000;
    let shareStatusTimer = null;
    let lastShareUpdateTs = null;
    let shareLastMapState = null;

    const participantsEl = document.getElementById('participants');
    const viewerRoleEl = document.getElementById('viewerRole');
    const liveStatusEl = document.getElementById('liveStatus');
    const connectionStatusEl = document.getElementById('connectionStatus');
    const routeSummaryEl = document.getElementById('routeSummary');
    const shareDurationsEl = document.getElementById('shareDurations');
    const guestNoticeEl = document.getElementById('shareGuestNotice');
    const shareConfirmModal = document.getElementById('shareConfirmModal');
    const shareConfirmMessageEl = document.getElementById('shareConfirmMessage');
    const shareConfirmAcceptBtn = document.getElementById('shareConfirmAccept');
    const shareConfirmCancelBtn = document.getElementById('shareConfirmCancel');
    const messagesEl = document.getElementById('messages');
    const messageInput = document.getElementById('messageInput');
    const sendBtn = document.getElementById('sendBtn');
    const emergencyBtn = document.getElementById('emergencyBtn');
    const stopBtn = document.getElementById('stopShareBtn');
    const composer = document.getElementById('composer');
    const shareVoiceBtn = document.getElementById('shareVoiceBtn');
    const shareLocateBtn = document.getElementById('shareLocateBtn');
    const shareDestinationBtn = document.getElementById('shareDestinationBtn');

    const SHARE_MODE_ORDER = ['driving', 'walking'];
    const SHARE_PROFILE_CONFIG = {
      driving: { label: 'Auto', display: 'En automóvil', icon: '🚗' },
      walking: { label: 'Caminando', display: 'Caminando', icon: '🚶' },
    };

    const MAIN_TAB_HEARTBEAT_KEY = 'iat.mainTab.heartbeat.v1';
    const SHARE_ENDED_BROADCAST_KEY = 'iat.shareRouteEnded.v1';
    const SHARE_END_ACK_KEY = 'iat.shareRouteEndedAck.v1';
    let shareCloseScheduled = false;
    let shareCloseAckId = null;
    let shareCloseAckReceived = false;

    function getMainTabHeartbeatTs() {
      try {
        const raw = localStorage.getItem(MAIN_TAB_HEARTBEAT_KEY);
        if (!raw) return 0;
        const data = JSON.parse(raw);
        const ts = Number(data && data.ts);
        return Number.isFinite(ts) ? ts : 0;
      } catch (err) {
        return 0;
      }
    }

    function mainTabLikelyPresent() {
      const ts = getMainTabHeartbeatTs();
      if (!ts) return false;
      return Date.now() - ts < 15000;
    }

    function stopShareStatusTimer() {
      if (shareStatusTimer) {
        clearInterval(shareStatusTimer);
        shareStatusTimer = null;
      }
    }

    function updateShareLiveStatus() {
      if (!liveStatusEl) return;
      if (!lastShareUpdateTs) {
        liveStatusEl.textContent = 'Sin actualizaciones aún';
        return;
      }
      liveStatusEl.textContent = formatLastUpdate(lastShareUpdateTs);
    }

    function startShareStatusTimer(active = true) {
      if (!active) {
        stopShareStatusTimer();
        return;
      }
      if (shareStatusTimer) return;
      shareStatusTimer = setInterval(() => {
        updateShareLiveStatus();
      }, SHARE_STATUS_REFRESH_MS);
    }

    function handleShareEndAck(rawValue) {
      if (!shareCloseAckId || !rawValue) return;
      let data = null;
      try {
        data = JSON.parse(rawValue);
      } catch (err) {
        return;
      }
      if (!data || typeof data.ack_id !== 'string') return;
      if (data.ack_id !== shareCloseAckId) return;
      const ts = Number(data.ts);
      if (ts && Date.now() - ts > 60000) return;
      shareCloseAckReceived = true;
      try {
        localStorage.removeItem(SHARE_END_ACK_KEY);
      } catch (err) {
        // ignorar
      }
    }

    window.addEventListener('storage', (event) => {
      if (event && event.key === SHARE_END_ACK_KEY) {
        handleShareEndAck(event.newValue);
      }
    });

    function notifyMainTabShareEnded(reason, message, ackId) {
      try {
        const payload = {
          token: SHARE_TOKEN,
          reason: reason || 'ended',
          message: message || 'Ruta compartida finalizada.',
          ack_id: ackId || null,
          ts: Date.now(),
        };
        localStorage.setItem(SHARE_ENDED_BROADCAST_KEY, JSON.stringify(payload));
      } catch (err) {
        console.warn('No se pudo notificar a la pestaña principal del fin de la ruta:', err);
      }
    }

    function scheduleShareWindowClose(reason, message) {
      if (shareCloseScheduled) return;
      shareCloseScheduled = true;
      const finalMessage =
        typeof message === 'string' && message ? message : 'Ruta compartida finalizada.';
      shareCloseAckReceived = false;
      const ackId = `ack-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
      shareCloseAckId = ackId;
      const initialHeartbeatTs = getMainTabHeartbeatTs();
      notifyMainTabShareEnded(reason, finalMessage, ackId);
      const decisionDelayMs = 700;
      setTimeout(() => {
        try {
          const ackRaw = localStorage.getItem(SHARE_END_ACK_KEY);
          if (ackRaw) {
            handleShareEndAck(ackRaw);
          }
        } catch (err) {
          // ignorar
        }
        const currentHeartbeatTs = getMainTabHeartbeatTs();
        const heartbeatAdvanced =
          currentHeartbeatTs && currentHeartbeatTs > initialHeartbeatTs + 100;
        const shouldAssumeMainTab = shareCloseAckReceived || heartbeatAdvanced;
        shareCloseAckId = null;
        if (shouldAssumeMainTab) {
          let closed = false;
          try {
            window.close();
            closed = window.closed;
          } catch (err) {
            closed = false;
          }
          if (!closed) {
            setTimeout(() => {
              try {
                if (!document.hidden) {
                  window.location.href = '/';
                }
              } catch (err) {
                window.location.href = '/';
              }
            }, 400);
          }
        } else {
          window.location.href = '/';
        }
      }, decisionDelayMs);
    }

    function getShareModeConfig(mode) {
      return SHARE_PROFILE_CONFIG[mode] || SHARE_PROFILE_CONFIG.driving;
    }

    function formatMinutesToLabel(totalMinutes) {
      const minutes = Number(totalMinutes);
      if (!Number.isFinite(minutes)) return '';
      const safe = Math.max(1, Math.round(minutes));
      const hours = Math.floor(safe / 60);
      const mins = safe % 60;
      if (hours > 0 && mins > 0) return `${hours}h ${mins}m`;
      if (hours > 0) return `${hours}h`;
      return `${mins}m`;
    }

    function formatDistanceKm(value) {
      const distance = Number(value);
      if (!Number.isFinite(distance)) return '';
      const rounded = Math.round(distance * 100) / 100;
      if (rounded >= 100) return `${Math.round(rounded)} km`;
      if (rounded >= 10) return `${rounded.toFixed(1)} km`;
      return `${rounded.toFixed(2)} km`;
    }

    if (messageInput) {
      messageInput.setAttribute('maxlength', '500');
    }

    function hideShareConfirm(result) {
      if (!shareConfirmModal) return;
      shareConfirmModal.classList.add('hidden');
      shareConfirmModal.setAttribute('aria-hidden', 'true');
      document.body.classList.remove('overflow-hidden');
      const resolver = shareConfirmResolver;
      shareConfirmResolver = null;
      if (typeof resolver === 'function') {
        try { resolver(!!result); }
        catch (err) { console.warn('No se pudo cerrar confirmación', err); }
      }
      if (shareConfirmAcceptBtn) shareConfirmAcceptBtn.textContent = 'Aceptar';
      if (shareConfirmCancelBtn) shareConfirmCancelBtn.textContent = 'Cancelar';
    }

    function showShareConfirm(message, options = {}) {
      if (!shareConfirmModal || !shareConfirmMessageEl || !shareConfirmAcceptBtn || !shareConfirmCancelBtn) {
        return Promise.resolve(window.confirm(message));
      }
      if (shareConfirmResolver) {
        hideShareConfirm(false);
      }
      shareConfirmMessageEl.textContent = message || '¿Confirmar acción?';
      shareConfirmAcceptBtn.textContent = options.acceptText || 'Aceptar';
      shareConfirmCancelBtn.textContent = options.cancelText || 'Cancelar';
      shareConfirmModal.classList.remove('hidden');
      shareConfirmModal.setAttribute('aria-hidden', 'false');
      document.body.classList.add('overflow-hidden');
      return new Promise((resolve) => {
        shareConfirmResolver = resolve;
        requestAnimationFrame(() => {
          try { shareConfirmAcceptBtn.focus(); }
          catch (err) { console.warn('No se pudo enfocar confirmación', err); }
        });
      });
    }

    if (shareConfirmAcceptBtn) {
      shareConfirmAcceptBtn.addEventListener('click', () => hideShareConfirm(true));
    }
    if (shareConfirmCancelBtn) {
      shareConfirmCancelBtn.addEventListener('click', () => hideShareConfirm(false));
    }
    if (shareConfirmModal) {
      shareConfirmModal.addEventListener('click', (event) => {
        if (event.target === shareConfirmModal) {
          hideShareConfirm(false);
        }
      });
    }
    document.addEventListener('keydown', (event) => {
      if (event.key === 'Escape' && shareConfirmModal && !shareConfirmModal.classList.contains('hidden') && shareConfirmResolver) {
        event.preventDefault();
        hideShareConfirm(false);
      }
    });

    function setShareFollowUser(on) {
      shareFollowUser = !!on;
      if (shareLocateBtn) {
        if (shareFollowUser) shareLocateBtn.classList.add('active');
        else shareLocateBtn.classList.remove('active');
      }
      updateShareLocateButton();
    }

    function hasShareDestination() {
      return !!(shareCurrentDestination
        && typeof shareCurrentDestination.lat === 'number'
        && typeof shareCurrentDestination.lng === 'number');
    }

    function updateShareDestinationButton() {
      if (!shareDestinationBtn) return;
      shareDestinationBtn.classList.toggle('hidden', !hasShareDestination());
    }

    function hasShareUserLocation() {
      return !!(userMarker && typeof userMarker.getLatLng === 'function' && userMarker.getLatLng());
    }

    function updateShareLocateButton() {
      if (!shareLocateBtn) return;
      const available = hasShareUserLocation();
      shareLocateBtn.disabled = !available;
      shareLocateBtn.classList.toggle('disabled', !available);
      shareLocateBtn.setAttribute('aria-disabled', available ? 'false' : 'true');
      shareLocateBtn.title = available
        ? 'Centrar el mapa en la ubicación del viajero'
        : 'Esperando la ubicación en tiempo real…';
      if (!available) {
        shareLocateBtn.classList.remove('active');
      } else if (shareFollowUser) {
        shareLocateBtn.classList.add('active');
      }
    }

    function ensureMap() {
      if (map) return;
      map = L.map('shareMap').setView([10.423999, -75.549297], 13);
      L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
        maxZoom: 19,
        attribution: '&copy; OpenStreetMap'
      }).addTo(map);
      map.on('dragstart', () => setShareFollowUser(false));
      map.on('zoomstart', () => setShareFollowUser(false));
      updateShareDestinationButton();
      setShareFollowUser(true);
      updateShareLocateButton();
    }

    function focusShareMapOnUser(zoomHint = 16) {
      if (!map || !userMarker) return false;
      const latlng = userMarker.getLatLng();
      if (!latlng) return false;
      setShareFollowUser(true);
      const targetZoom = Math.max(map.getZoom() || zoomHint, zoomHint);
      try { map.flyTo(latlng, targetZoom, { animate: true, duration: 0.8 }); }
      catch (err) {
        try { map.setView(latlng, targetZoom); }
        catch (e) { console.warn('No se pudo centrar en la ubicación compartida:', e); }
      }
      return true;
    }

    function focusShareMapOnDestination(zoomHint = 17) {
      if (!map || !hasShareDestination()) return false;
      const { lat, lng } = shareCurrentDestination;
      const target = [lat, lng];
      setShareFollowUser(false);
      const targetZoom = Math.max(map.getZoom() || zoomHint, zoomHint);
      try { map.flyTo(target, targetZoom, { animate: true, duration: 0.8 }); }
      catch (err) {
        try { map.setView(target, targetZoom); }
        catch (e) { console.warn('No se pudo centrar en el destino compartido:', e); }
      }
      if (shareDestMarker) {
        const openPopup = () => {
          try { shareDestMarker.openPopup(); }
          catch (err) { console.warn('No se pudo abrir el destino compartido:', err); }
        };
        if (map && typeof map.once === 'function') {
          map.once('moveend', openPopup);
        }
        openPopup();
      }
      return true;
    }

    function setConnectionStatus(message, isError = true) {
      if (!connectionStatusEl) return;
      if (!message) {
        connectionStatusEl.classList.add('hidden');
        connectionStatusEl.textContent = '';
        connectionStatusEl.classList.remove('text-red-500', 'text-emerald-600');
        connectionStatusEl.classList.add('text-slate-500');
        return;
      }
      connectionStatusEl.textContent = message;
      connectionStatusEl.classList.remove('hidden');
      connectionStatusEl.classList.remove('text-slate-500', 'text-red-300', 'text-emerald-300', 'text-red-500', 'text-emerald-600');
      connectionStatusEl.classList.add(isError ? 'text-red-500' : 'text-emerald-600');
    }

    function playEmergencySound() {
      try {
        const AudioCtx = window.AudioContext || window.webkitAudioContext;
        if (!AudioCtx) return;
        if (!emergencyAudioCtx) {
          emergencyAudioCtx = new AudioCtx();
        }
        if (emergencyAudioCtx.state === 'suspended') {
          emergencyAudioCtx.resume();
        }
        const duration = 1.1;
        const osc = emergencyAudioCtx.createOscillator();
        const gain = emergencyAudioCtx.createGain();
        osc.type = 'triangle';
        osc.frequency.setValueAtTime(880, emergencyAudioCtx.currentTime);
        gain.gain.setValueAtTime(0.0001, emergencyAudioCtx.currentTime);
        gain.gain.exponentialRampToValueAtTime(0.35, emergencyAudioCtx.currentTime + 0.05);
        gain.gain.exponentialRampToValueAtTime(0.0001, emergencyAudioCtx.currentTime + duration);
        osc.connect(gain).connect(emergencyAudioCtx.destination);
        osc.start();
        osc.stop(emergencyAudioCtx.currentTime + duration);
      } catch (err) {
        console.warn('No se pudo reproducir la alerta de emergencia', err);
      }
    }

    function ensureShareSpeechRecognition() {
      if (shareSpeechRecognition) return true;
      const SpeechRecognition = window.SpeechRecognition || window.webkitSpeechRecognition;
      if (!SpeechRecognition) return false;
      shareSpeechRecognition = new SpeechRecognition();
      shareSpeechRecognition.lang = 'es-ES';
      shareSpeechRecognition.interimResults = false;
      shareSpeechRecognition.maxAlternatives = 1;
      shareSpeechRecognition.continuous = true;
      shareSpeechRecognition.addEventListener('start', () => {
        shareSpeechListening = true;
        if (shareVoiceBtn) {
          shareVoiceBtn.classList.add('recording');
          shareVoiceBtn.textContent = '⏹';
        }
      });
      shareSpeechRecognition.addEventListener('end', () => {
        const stoppedManually = shareVoiceManualStop;
        shareSpeechListening = false;
        if (shareVoiceBtn && stoppedManually) {
          shareVoiceBtn.classList.remove('recording');
          shareVoiceBtn.textContent = '🎤';
        }
        if (!stoppedManually) {
          setTimeout(() => {
            if (!shareVoiceManualStop) {
              try { shareSpeechRecognition.start(); }
              catch (err) { console.warn('No se pudo continuar el dictado compartido', err); }
            }
          }, 180);
        } else {
          shareVoiceManualStop = false;
        }
      });
      shareSpeechRecognition.addEventListener('result', (event) => {
        const transcript = Array.from(event.results)
          .map(result => (result[0] && result[0].transcript) ? result[0].transcript : '')
          .join(' ')
          .trim();
        if (transcript) {
          messageInput.value = transcript;
          sendMessage(false);
        } else {
          setConnectionStatus('No se detectó voz clara. Intenta otra vez.', true);
        }
      });
      shareSpeechRecognition.addEventListener('error', (event) => {
        shareVoiceManualStop = true;
        const message = event && event.error === 'not-allowed'
          ? 'Permiso de micrófono denegado para esta pestaña.'
          : 'No se pudo iniciar el dictado. Intenta de nuevo.';
        setConnectionStatus(message, true);
      });
      return true;
    }

    function handleShareVoiceButton() {
      if (!shareVoiceBtn) return;
      if (!ensureShareSpeechRecognition()) {
        if (!shareSpeechUnsupportedNotified) {
          setConnectionStatus('Tu navegador no soporta dictado por voz. Prueba con Chrome o Edge.', true);
          shareSpeechUnsupportedNotified = true;
        }
        return;
      }
      if (!shareSpeechRecognition) return;
      try {
        if (shareSpeechListening) {
          shareVoiceManualStop = true;
          shareSpeechRecognition.stop();
        } else {
          shareVoiceManualStop = false;
          shareSpeechRecognition.start();
        }
      } catch (err) {
        shareSpeechListening = false;
        shareVoiceBtn.classList.remove('recording');
        shareVoiceBtn.textContent = '🎤';
        setConnectionStatus('No se pudo iniciar el dictado: ' + err.message, true);
      }
    }

    function formatRouteSummary(route) {
      if (!route) return 'Ruta en preparación…';
      const parts = [];
      if (route.name) parts.push(route.name);
      const distance = formatDistanceKm(route.distance_km || route.distanceKm);
      if (distance) parts.push(distance);
      const durations = route.mode_durations || route.modeDurations;
      const profileKey = route.profile || 'driving';
      if (durations && typeof durations === 'object') {
        // Se omite mostrar la duración principal para evitar duplicar la información del chip de modos.
      }
      return parts.join(' · ') || 'Ruta en preparación…';
    }

    function formatLastUpdate(ts) {
      if (!ts) return 'Sin actualizaciones aún';
      const now = Math.floor(Date.now() / 1000);
      const diff = Math.max(0, now - ts);
      if (diff < 5) return 'Actualizada hace instantes';
      if (diff < 60) return `Actualizada hace ${diff} s`;
      const mins = Math.floor(diff / 60);
      if (mins < 60) return `Actualizada hace ${mins} min`;
      const hours = Math.floor(mins / 60);
      return `Actualizada hace ${hours} h`;
    }

    function renderMessages(list) {
      if (!messagesEl) return;
      const safeList = Array.isArray(list) ? list : [];
      const previousIdsRaw = messagesEl.dataset.renderIds || '';
      const previousIds = previousIdsRaw
        ? previousIdsRaw.split(',').map((value) => Number(value) || 0)
        : [];
      const previousIdSet = new Set(previousIds);
      const signature = JSON.stringify(safeList.map((msg) => [
        msg.id || 0,
        msg.sender || '',
        msg.text || '',
        msg.emergency ? 1 : 0,
        msg.ts || 0,
      ]));
      if (messagesEl.dataset.renderSignature === signature) {
        return;
      }
      messagesEl.dataset.renderSignature = signature;
      messagesEl.innerHTML = '';
      if (!safeList.length) {
        const empty = document.createElement('div');
        empty.className = 'text-sm text-slate-500 text-center';
        empty.textContent = 'Aún no hay mensajes en esta ruta.';
        messagesEl.appendChild(empty);
        messagesEl.dataset.renderIds = '';
        return;
      }
      const fragment = document.createDocumentFragment();
      const nextIds = [];
      safeList.forEach((msg) => {
        const wrap = document.createElement('div');
        const senderIsOwner = msg.sender === 'owner';
        const messageId = Number(msg.id || 0) || 0;
        nextIds.push(messageId);
        const isNew = messageId !== 0 && !previousIdSet.has(messageId);
        wrap.className = `share-row ${senderIsOwner ? 'owner' : 'guest'}${isNew ? ' fade-in' : ''}`;
        const avatar = document.createElement('div');
        avatar.className = 'share-avatar';
        avatar.textContent = senderIsOwner ? '🧭' : '👥';
        const bubble = document.createElement('div');
        bubble.className = `share-bubble ${senderIsOwner ? 'owner' : 'guest'}`;
        if (msg.emergency) bubble.classList.add('emergency');
        const name = msg.display_name || (msg.sender === 'owner' ? (OWNER_NAME || 'Viajero') : (CONTACT_NAME || 'Contacto'));
        const time = msg.ts ? new Date(msg.ts * 1000).toLocaleTimeString('es-CO', { hour: '2-digit', minute: '2-digit' }) : '';
        const header = document.createElement('div');
        header.className = 'share-bubble-header';
        header.textContent = `${name}${time ? ' · ' + time : ''}${msg.emergency ? ' · 🚨 Emergencia' : ''}`;
        const body = document.createElement('div');
        body.className = 'share-bubble-body';
        if (msg.emergency) {
          body.classList.add('font-semibold');
        }
        body.textContent = msg.text || '';
        bubble.appendChild(header);
        bubble.appendChild(body);
        if (senderIsOwner) {
          wrap.appendChild(bubble);
          wrap.appendChild(avatar);
        } else {
          wrap.appendChild(avatar);
          wrap.appendChild(bubble);
        }
        fragment.appendChild(wrap);
      });
      messagesEl.appendChild(fragment);
      messagesEl.dataset.renderIds = nextIds.join(',');
      messagesEl.scrollTop = messagesEl.scrollHeight;
    }

    function notifyNewMessages(list) {
      if (!list || !list.length) return;
      const maxId = list.reduce((acc, msg) => Math.max(acc, msg.id || 0), lastMessageId);
      if (lastMessageId !== 0) {
        list.forEach((msg) => {
          if (msg.emergency && msg.id && msg.id > lastMessageId) {
            playEmergencySound();
          }
        });
      }
      if (maxId > lastMessageId) {
        lastMessageId = maxId;
      } else if (lastMessageId === 0) {
        lastMessageId = maxId;
      }
    }

    function computeShareDisplayRadius(reportedAccuracy) {
      if (!reportedAccuracy || reportedAccuracy <= 0) return 12;
      return Math.max(10, Math.min(reportedAccuracy, 15));
    }

    function cloneShareRoutePayload(route) {
      if (!route) return null;
      try {
        return JSON.parse(JSON.stringify(route));
      } catch (err) {
        return route;
      }
    }

    function updateMapState(state) {
      ensureMap();
      const route = state.route || {};
      if (routeLayer && (!route.coords || !Array.isArray(route.coords) || !route.coords.length)) {
        try { map.removeLayer(routeLayer); }
        catch (err) { console.warn(err); }
        routeLayer = null;
        hasFitRoute = false;
      }
      if (shareDestMarker) {
        try { map.removeLayer(shareDestMarker); }
        catch (err) { console.warn(err); }
      }
      shareDestMarker = null;
      shareCurrentDestination = null;
      updateShareDestinationButton();
      if (route.coords && Array.isArray(route.coords) && route.coords.length) {
        const coords = route.coords.map((p) => [p.lat, p.lng]);
        if (routeLayer && typeof routeLayer.setLatLngs === 'function') {
          try { routeLayer.setLatLngs(coords); }
          catch (err) { console.warn('No se pudo actualizar la ruta compartida:', err); }
        } else {
          routeLayer = L.polyline(coords, { color: '#38bdf8', weight: 6, opacity: 0.9 }).addTo(map);
        }
        if (!hasFitRoute) {
          const bounds = L.latLngBounds(coords);
          map.fitBounds(bounds.pad(0.18));
          hasFitRoute = true;
        }
      }

      if (route && route.to && typeof route.to.lat === 'number' && typeof route.to.lng === 'number') {
        shareCurrentDestination = {
          lat: route.to.lat,
          lng: route.to.lng,
          name: route.to.name || 'Destino'
        };
        try {
          shareDestMarker = L.marker([shareCurrentDestination.lat, shareCurrentDestination.lng], {
            title: shareCurrentDestination.name
          }).addTo(map).bindPopup(`<b>${shareCurrentDestination.name}</b>`);
        } catch (err) {
          console.warn('No se pudo mostrar el destino compartido', err);
          shareDestMarker = null;
        }
      }
      updateShareDestinationButton();

      const loc = state.last_location;
      if (loc && typeof loc.lat === 'number' && typeof loc.lng === 'number') {
        const latlng = [loc.lat, loc.lng];
        if (userMarker) {
          userMarker.setLatLng(latlng);
        } else {
          userMarker = L.marker(latlng, { title: OWNER_NAME || 'Viajero' }).addTo(map)
            .bindPopup('<b>Ubicación del viajero</b>');
        }
        const shareRadius = computeShareDisplayRadius(loc.accuracy);
        if (accuracyCircle) {
          accuracyCircle.setLatLng(latlng).setRadius(shareRadius);
        } else {
          accuracyCircle = L.circle(latlng, { radius: shareRadius, color: '#60a5fa', opacity: 0.35, fillOpacity: 0.08 }).addTo(map);
        }
        const shouldCenter = shareFollowUser || !hasFitRoute;
        if (shouldCenter) {
          if (hasFitRoute) {
            try { map.panTo(latlng, { animate: true, duration: 0.7 }); }
            catch (err) { console.warn('No se pudo animar el mapa', err); }
          } else {
            try { map.flyTo(latlng, Math.max(map.getZoom() || 14, 14), { animate: true, duration: 0.9 }); }
            catch (err) {
              try { map.setView(latlng, 14); }
              catch (e) { console.warn('No se pudo centrar mapa compartido', e); }
            }
          }
        }
        updateShareLocateButton();
      } else {
        if (userMarker) {
          try { map.removeLayer(userMarker); }
          catch (err) { console.warn('No se pudo quitar el marcador compartido', err); }
          userMarker = null;
        }
        if (accuracyCircle) {
          try { map.removeLayer(accuracyCircle); }
          catch (err) { console.warn('No se pudo quitar el círculo de precisión', err); }
          accuracyCircle = null;
        }
        updateShareLocateButton();
      }
    }

    function setComposerDisabled(disabled) {
      if (disabled) {
        composer.classList.add('opacity-50');
      } else {
        composer.classList.remove('opacity-50');
      }
      if (messageInput) messageInput.disabled = disabled;
      if (sendBtn) sendBtn.disabled = disabled;
      if (emergencyBtn) emergencyBtn.disabled = disabled;
      if (shareVoiceBtn) {
        shareVoiceBtn.disabled = disabled;
        if (disabled) shareVoiceBtn.classList.add('disabled');
        else shareVoiceBtn.classList.remove('disabled');
        if (disabled && shareSpeechListening && shareSpeechRecognition) {
          shareVoiceManualStop = true;
          try { shareSpeechRecognition.stop(); } catch (err) { console.warn('No se pudo detener dictado', err); }
        }
      }
    }

    function applyState(data) {
      viewerRole = data.viewer_role || 'guest';
      const ownerLabel = data.owner_name || OWNER_NAME || 'Viajero';
      const contactLabel = data.share_name || CONTACT_NAME || 'Contacto';
      const previouslyActive = shareSessionActive;
      shareGuestBlocked = !!(data.guest_blocked && viewerRole !== 'owner');
      shareSessionActive = !!data.active;

      participantsEl.textContent = `Conversación entre ${ownerLabel} y ${contactLabel}.`;
      viewerRoleEl.textContent = viewerRole === 'owner' ? 'Estás visualizando como: Viajero principal' : 'Estás visualizando como: Contacto de confianza';

      if (guestNoticeEl) {
        if (shareGuestBlocked) {
          guestNoticeEl.textContent = 'El seguimiento finalizó. Pide al viajero que comparta una nueva ruta si necesitas continuar.';
          guestNoticeEl.classList.remove('hidden');
        } else {
          guestNoticeEl.textContent = '';
          guestNoticeEl.classList.add('hidden');
        }
      }

      if (map) {
        try {
          if (shareGuestBlocked) {
            map.dragging.disable();
            map.touchZoom.disable();
            map.doubleClickZoom.disable();
            map.scrollWheelZoom.disable();
            map.boxZoom.disable();
            map.keyboard.disable();
          } else {
            map.dragging.enable();
            map.touchZoom.enable();
            map.doubleClickZoom.enable();
            map.scrollWheelZoom.enable();
            map.boxZoom.enable();
            map.keyboard.enable();
          }
        } catch (err) {
          console.warn('No se pudo actualizar la interacción del mapa compartido', err);
        }
      }

      const activeForViewer = !!data.active && !shareGuestBlocked;
      const summaryText = shareGuestBlocked ? 'Seguimiento finalizado' : formatRouteSummary(data.route);
      routeSummaryEl.textContent = summaryText;
      if (shareDurationsEl) {
        shareDurationsEl.innerHTML = '';
        const durations = !shareGuestBlocked && data.route
          ? (data.route.mode_durations || data.route.modeDurations)
          : null;
        if (durations && typeof durations === 'object') {
          const fragment = document.createDocumentFragment();
          SHARE_MODE_ORDER.forEach((mode) => {
            const info = durations[mode];
            if (!info) return;
            const labelText = typeof info.formatted === 'string' && info.formatted
              ? info.formatted
              : formatMinutesToLabel(info.minutes);
            if (!labelText) return;
            const config = getShareModeConfig(mode);
            const chip = document.createElement('div');
            chip.className = 'mode-chip';
            const label = document.createElement('span');
            label.textContent = `${config.icon} ${config.label}`;
            const value = document.createElement('span');
            value.textContent = labelText;
            chip.append(label, value);
            fragment.appendChild(chip);
          });
          if (fragment.childNodes.length) {
            shareDurationsEl.appendChild(fragment);
            shareDurationsEl.classList.remove('hidden');
          } else {
            shareDurationsEl.classList.add('hidden');
          }
        } else {
          shareDurationsEl.classList.add('hidden');
        }
      }
      if (shareGuestBlocked) {
        document.title = 'Ruta finalizada';
      } else {
        document.title = data.route && data.route.name ? `Ruta compartida · ${data.route.name}` : 'Ruta compartida en vivo';
      }

      if (shareGuestBlocked) {
        setConnectionStatus('El enlace se desactivó porque la ruta terminó.', false);
      } else if (data.history_restricted) {
        setConnectionStatus('El historial ya no está disponible para contactos. Solo el viajero puede revisarlo.', false);
      } else {
        setConnectionStatus('');
      }

      lastShareUpdateTs = typeof data.last_update === 'number' ? data.last_update : null;
      if (activeForViewer) {
        updateShareLiveStatus();
        liveStatusEl.classList.remove('status-ended', 'status-pending');
        liveStatusEl.classList.add('status-live');
        setComposerDisabled(false);
        startShareStatusTimer(true);
      } else {
        stopShareStatusTimer();
        if (liveStatusEl) {
          if (shareGuestBlocked || !data.active) {
            const suffix = lastShareUpdateTs ? ` · ${formatLastUpdate(lastShareUpdateTs)}` : '';
            liveStatusEl.textContent = `Ruta finalizada${suffix}`;
          } else if (lastShareUpdateTs) {
            liveStatusEl.textContent = formatLastUpdate(lastShareUpdateTs);
          } else {
            liveStatusEl.textContent = 'Ruta finalizada';
          }
          liveStatusEl.classList.remove('status-live', 'status-pending');
          liveStatusEl.classList.add('status-ended');
        }
        setComposerDisabled(true);
      }

      if (viewerRole === 'owner') {
        stopBtn.classList.remove('hidden');
        stopBtn.disabled = !data.active;
      } else {
        stopBtn.classList.add('hidden');
      }

      if (emergencyBtn) {
        if (viewerRole === 'owner') {
          emergencyBtn.classList.remove('hidden');
          emergencyBtn.disabled = !activeForViewer;
        } else {
          emergencyBtn.classList.add('hidden');
        }
      }

      currentMessages = Array.isArray(data.messages) ? data.messages.slice() : [];
      if (data.history_restricted || shareGuestBlocked) {
        currentMessages = [];
        lastMessageId = 0;
      }
      notifyNewMessages(currentMessages);
      renderMessages(currentMessages);
      if (shareGuestBlocked && messagesEl) {
        messagesEl.innerHTML = '<div class="text-xs text-slate-500 text-center py-6">El viajero finalizó el seguimiento. El historial permanece privado.</div>';
        delete messagesEl.dataset.renderSignature;
        delete messagesEl.dataset.renderIds;
      } else if (data.history_restricted && messagesEl) {
        messagesEl.innerHTML = '<div class="text-xs text-slate-500 text-center py-6">El chat se ocultó para proteger tu privacidad. Solo el viajero principal puede ver el historial.</div>';
        delete messagesEl.dataset.renderSignature;
        delete messagesEl.dataset.renderIds;
      }

      const nextRouteState = cloneShareRoutePayload(data.route);
      const nextLocationState = data.last_location ? { ...data.last_location } : null;
      const mapState = { route: nextRouteState, last_location: nextLocationState };
      if (shareGuestBlocked && shareLastMapState) {
        if (!mapState.route && shareLastMapState.route) {
          mapState.route = cloneShareRoutePayload(shareLastMapState.route);
        }
        if (!mapState.last_location && shareLastMapState.last_location) {
          mapState.last_location = { ...shareLastMapState.last_location };
        }
      }
      shareLastMapState = {
        route: mapState.route ? cloneShareRoutePayload(mapState.route) : null,
        last_location: mapState.last_location ? { ...mapState.last_location } : null,
      };
      updateMapState(mapState);

      if (viewerRole === 'owner' && previouslyActive && !shareSessionActive && !shareCloseScheduled) {
        scheduleShareWindowClose('state_update', 'Ruta compartida finalizada.');
      }
    }

    async function fetchState() {
      if (shareGuestBlocked) {
        if (pollingTimer) {
          clearInterval(pollingTimer);
          pollingTimer = null;
        }
        return;
      }
      try {
        const res = await fetch(stateEndpoint, { cache: 'no-store' });
        const data = await res.json().catch(() => ({}));
        if (res.status === 410) {
          shareGuestBlocked = true;
          applyState(data || {});
          if (pollingTimer) {
            clearInterval(pollingTimer);
            pollingTimer = null;
          }
          return;
        }
        if (!res.ok) {
          throw new Error(res.status === 404 ? 'Ruta no disponible o finalizada.' : 'Error consultando el estado.');
        }
        applyState(data);
      } catch (err) {
        setConnectionStatus(err.message || 'Error de conexión');
      }
    }

    async function sendMessage(emergency = false) {
      if (shareGuestBlocked) return;
      let text = (messageInput.value || '').trim();
      if (!text && !emergency) return;
      if (!text && emergency) {
        text = 'Necesito ayuda urgente.';
      }
      const payload = { text, emergency };
      sendBtn.disabled = true;
      emergencyBtn.disabled = true;
      if (shareVoiceBtn) shareVoiceBtn.disabled = true;
      try {
        const res = await fetch(messageEndpoint, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload)
        });
        const data = await res.json();
        if (!res.ok) {
          throw new Error(data.error || 'No se pudo enviar el mensaje.');
        }
        messageInput.value = '';
        currentMessages.push(data.message);
        notifyNewMessages(currentMessages);
        renderMessages(currentMessages);
        setConnectionStatus('Mensaje enviado', false);
      } catch (err) {
        setConnectionStatus(err.message || 'Error enviando mensaje');
      } finally {
        sendBtn.disabled = false;
        emergencyBtn.disabled = false;
        if (shareVoiceBtn && !shareVoiceBtn.classList.contains('disabled')) {
          shareVoiceBtn.disabled = false;
        }
      }
    }

    if (shareVoiceBtn) {
      shareVoiceBtn.addEventListener('click', handleShareVoiceButton);
    }

    sendBtn.addEventListener('click', () => sendMessage(false));
    emergencyBtn.addEventListener('click', async () => {
      const confirmEmergency = await showShareConfirm('¿Deseas marcar este mensaje como emergencia? Se enviará resaltado en rojo y con alerta.', { acceptText: 'Enviar emergencia', cancelText: 'Cancelar' });
      if (!confirmEmergency) return;
      await sendMessage(true);
    });
    messageInput.addEventListener('keydown', (ev) => {
      if (ev.key === 'Enter' && !ev.shiftKey) {
        ev.preventDefault();
        sendMessage(false);
      }
    });

    stopBtn.addEventListener('click', async () => {
      const confirmed = await showShareConfirm('¿Finalizar el seguimiento compartido?', { acceptText: 'Finalizar', cancelText: 'Cancelar' });
      if (!confirmed) return;
      stopBtn.disabled = true;
      try {
        const res = await fetch(stopEndpoint, { method: 'POST' });
        if (!res.ok) {
          const data = await res.json().catch(() => ({}));
          throw new Error(data.error || 'No se pudo finalizar la ruta.');
        }
        shareStopNotified = true;
        setConnectionStatus('Seguimiento finalizado.', false);
        await fetchState();
        cleanupShareSession('manual_stop');
        if (viewerRole === 'owner') {
          scheduleShareWindowClose('manual_stop', 'Ruta compartida finalizada.');
        }
      } catch (err) {
        setConnectionStatus(err.message || 'Error al finalizar la ruta');
      } finally {
        stopBtn.disabled = false;
      }
    });

    if (shareLocateBtn) {
      shareLocateBtn.addEventListener('click', () => {
        if (!focusShareMapOnUser()) {
          setConnectionStatus('Ubicación en tiempo real aún no disponible.', false);
        } else {
          setConnectionStatus('', false);
        }
      });
    }

    if (shareDestinationBtn) {
      shareDestinationBtn.addEventListener('click', () => {
        if (!focusShareMapOnDestination()) {
          console.warn('Destino compartido aún no disponible.');
        }
      });
    }

    function notifyShareEnded(reason = 'window_closed') {
      if (shareStopNotified) return;
      if (viewerRole !== 'owner') return;
      shareStopNotified = true;
      shareSessionActive = false;
      const payload = JSON.stringify({ reason });
      let sent = false;
      if (navigator.sendBeacon) {
        try {
          const blob = new Blob([payload], { type: 'application/json' });
          sent = navigator.sendBeacon(stopEndpoint, blob);
        } catch (err) {
          sent = false;
        }
      }
      if (!sent) {
        try {
          fetch(stopEndpoint, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: payload,
            keepalive: true,
          }).catch(() => {});
        } catch (err) {
          // ignore
        }
      }
    }

    function cleanupShareSession(reason = 'window_closed') {
      const wasActive = shareSessionActive;
      shareSessionActive = false;
      if (pollingTimer) {
        clearInterval(pollingTimer);
        pollingTimer = null;
      }
      stopShareStatusTimer();
      if (wasActive) {
        notifyShareEnded(reason);
      }
    }

    ensureMap();
    if (INITIAL_SHARE_STATE && typeof INITIAL_SHARE_STATE === 'object') {
      try {
        applyState(INITIAL_SHARE_STATE);
      } catch (err) {
        console.warn('No se pudo aplicar el estado inicial de la compartición:', err);
      }
    }
    fetchState();
    pollingTimer = setInterval(fetchState, 1500);
    window.addEventListener('pagehide', (event) => {
      cleanupShareSession(event && event.persisted ? 'pagehide' : 'pagehide');
    });
    window.addEventListener('beforeunload', (event) => {
      const shouldWarn = viewerRole === 'owner' && shareSessionActive && !shareGuestBlocked && !shareStopNotified;
      if (shouldWarn) {
        const message = 'Si cierras esta pestaña, la ruta compartida se finalizará.';
        event.preventDefault();
        event.returnValue = message;
        return message;
      }
      cleanupShareSession('beforeunload');
      return undefined;
    });
    window.addEventListener('unload', () => cleanupShareSession('unload'));
  </script>
</body>
</html>
"""


@app.route("/share/<token>")
def share_view(token: str):
    # ✅ En vez de leer solo de memoria, usamos el helper que
    #    sabe reconstruir la sesión desde la base de datos
    session_data = get_share_session_or_404(token)

    # Opcional pero útil: construir un payload completo para el JS del template
    payload, _ = build_share_payload_for_viewer(session_data, session.get("user_id"))

    return render_template_string(
        SHARE_TEMPLATE,
        token=token,
        owner_name=session_data.get("owner_name"),
        share_name=session_data.get("share_name"),
        # lo puedes usar en el template como window.SHARE_SESSION, etc.
        share_json=json.dumps(payload, ensure_ascii=False),
    )

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, debug=True)