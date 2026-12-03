from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Iterator
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

load_dotenv()


def required_secret(name: str) -> str:
    value = os.getenv(name, "")
    if len(value) < 32 or value.lower() in {"change-me", "changeme", "your-secret-here"}:
        raise RuntimeError(f"Set {name} in .env to a random secret of at least 32 characters")
    return value


WEBHOOK_SECRET = required_secret("WEBHOOK_SECRET").encode("utf-8")
ADMIN_TOKEN = required_secret("ADMIN_TOKEN")
DATABASE_PATH = Path(os.getenv("DATABASE_PATH", "./attendance.db"))
try:
    APP_TIMEZONE = ZoneInfo(os.getenv("APP_TIMEZONE", "UTC"))
except ZoneInfoNotFoundError as exc:
    raise RuntimeError("APP_TIMEZONE must be a valid IANA timezone, e.g. Africa/Abidjan") from exc

MAX_BODY_BYTES = 16_384
EMPLOYEE_ID_MAX_LENGTH = 80


class WifiEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    employee_id: str = Field(min_length=1, max_length=EMPLOYEE_ID_MAX_LENGTH)
    occurred_at: datetime


@contextmanager
def database() -> Iterator[sqlite3.Connection]:
    DATABASE_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DATABASE_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def initialize_database() -> None:
    with database() as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            """CREATE TABLE IF NOT EXISTS attendance (
                employee_id TEXT NOT NULL,
                attendance_date TEXT NOT NULL,
                first_seen_at TEXT NOT NULL,
                PRIMARY KEY (employee_id, attendance_date)
            )"""
        )


app = FastAPI(title="Pointage Wi-Fi", version="1.0.0")


@app.on_event("startup")
def startup() -> None:
    initialize_database()


def require_admin(authorization: str | None) -> None:
    expected = f"Bearer {ADMIN_TOKEN}"
    if authorization is None or not hmac.compare_digest(authorization, expected):
        raise HTTPException(status_code=401, detail="Authentification requise")


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/webhooks/wifi/connected")
async def wifi_connected(
    request: Request,
    x_signature: str = Header(default=""),
    x_event_id: str = Header(default=""),
) -> dict[str, object]:
    # The event ID is required for the gateway's own delivery/retry tracking.
    if not x_event_id or len(x_event_id) > 200 or any(ord(char) < 32 for char in x_event_id):
        raise HTTPException(status_code=400, detail="X-Event-Id manquant ou invalide")

    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_BODY_BYTES:
            raise HTTPException(status_code=413, detail="Corps de requête trop volumineux")
        chunks.append(chunk)
    body = b"".join(chunks)

    expected_signature = "sha256=" + hmac.new(WEBHOOK_SECRET, body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(x_signature, expected_signature):
        raise HTTPException(status_code=401, detail="Signature invalide")

    try:
        event = WifiEvent.model_validate_json(body)
    except (ValidationError, ValueError):
        raise HTTPException(status_code=400, detail="Événement JSON invalide") from None

    employee_id = event.employee_id
    if employee_id != employee_id.strip() or any(ord(char) < 32 for char in employee_id):
        raise HTTPException(status_code=400, detail="Identifiant salarié invalide")
    if event.occurred_at.tzinfo is None or event.occurred_at.utcoffset() is None:
        raise HTTPException(status_code=400, detail="occurred_at doit inclure un fuseau horaire")

    event_utc = event.occurred_at.astimezone(timezone.utc)
    local_date = event_utc.astimezone(APP_TIMEZONE).date().isoformat()
    timestamp_utc = event_utc.isoformat(timespec="seconds").replace("+00:00", "Z")

    with database() as conn:
        cursor = conn.execute(
            """INSERT INTO attendance (employee_id, attendance_date, first_seen_at)
               VALUES (?, ?, ?)
               ON CONFLICT(employee_id, attendance_date) DO NOTHING""",
            (employee_id, local_date, timestamp_utc),
        )
        row = conn.execute(
            "SELECT first_seen_at FROM attendance WHERE employee_id = ? AND attendance_date = ?",
            (employee_id, local_date),
        ).fetchone()

    return {
        "status": "recorded" if cursor.rowcount == 1 else "already_recorded",
        "attendance_date": local_date,
        "first_seen_at": row["first_seen_at"],
    }


@app.get("/api/attendance")
def list_attendance(
    date_filter: date | None = None,
    authorization: str | None = Header(default=None),
) -> dict[str, object]:
    require_admin(authorization)
    day = (date_filter or datetime.now(APP_TIMEZONE).date()).isoformat()
    with database() as conn:
        rows = conn.execute(
            """SELECT employee_id, attendance_date, first_seen_at
               FROM attendance WHERE attendance_date = ?
               ORDER BY first_seen_at, employee_id""",
            (day,),
        ).fetchall()
    return {"date": day, "timezone": str(APP_TIMEZONE), "records": [dict(row) for row in rows]}


@app.get("/", response_class=HTMLResponse)
def dashboard() -> str:
    return DASHBOARD


DASHBOARD = r"""<!doctype html>
<html lang="fr">
<head>
  <meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Pointage Wi-Fi</title>
  <style>
    body{font:16px system-ui,sans-serif;max-width:900px;margin:3rem auto;padding:0 1rem;color:#172033;background:#f6f8fb}
    h1{margin-bottom:.25rem}.muted{color:#596579}.panel{background:white;border:1px solid #dce2eb;border-radius:12px;padding:1.25rem;margin:1rem 0}
    label{display:block;font-weight:600;margin:.6rem 0 .25rem}input,button{font:inherit;padding:.65rem;border:1px solid #b8c2d1;border-radius:7px}
    input{max-width:100%;box-sizing:border-box}button{background:#164f9b;color:white;border:0;cursor:pointer;margin-top:1rem}
    table{width:100%;border-collapse:collapse;margin-top:1rem}th,td{text-align:left;padding:.7rem;border-bottom:1px solid #e5e9ef}
    .error{color:#a32121}.row{display:flex;gap:1rem;align-items:end;flex-wrap:wrap}
  </style>
</head>
<body>
  <h1>Pointage Wi-Fi</h1><p class="muted">Arrivées enregistrées après authentification au Wi-Fi de l'entreprise.</p>
  <section class="panel">
    <p><strong>Accès réservé au personnel autorisé.</strong> Le jeton est gardé uniquement en mémoire dans cet onglet.</p>
    <div class="row"><div><label for="token">Jeton administrateur</label><input id="token" type="password" autocomplete="off" size="44"></div>
    <div><label for="day">Date</label><input id="day" type="date"></div></div>
    <button id="load">Afficher les pointages</button><p id="message" role="status" class="muted"></p>
    <div id="results"></div>
  </section>
  <p class="muted">Utilisez des comptes Wi-Fi nominatifs et informez les salariés du fonctionnement, des accès aux données et de leur durée de conservation.</p>
<script>
  const day = document.querySelector('#day');
  day.value = new Date().toISOString().slice(0, 10);
  document.querySelector('#load').addEventListener('click', async () => {
    const message = document.querySelector('#message');
    const results = document.querySelector('#results');
    message.textContent = 'Chargement…'; results.replaceChildren();
    try {
      const response = await fetch(`/api/attendance?date=${encodeURIComponent(day.value)}`, {
        headers: {Authorization: `Bearer ${document.querySelector('#token').value}`}
      });
      const data = await response.json();
      if (!response.ok) throw new Error(data.detail || 'Erreur de chargement');
      const table = document.createElement('table');
      const header = table.createTHead().insertRow();
      ['Identifiant salarié', 'Date', 'Première connexion'].forEach(text => { const th = document.createElement('th'); th.textContent = text; header.appendChild(th); });
      const body = table.createTBody();
      data.records.forEach(record => {
        const row = body.insertRow();
        [record.employee_id, record.attendance_date, record.first_seen_at].forEach(value => { row.insertCell().textContent = value; });
      });
      results.appendChild(table);
      message.textContent = `${data.records.length} pointage(s) — fuseau : ${data.timezone}`;
    } catch (error) { message.textContent = error.message; message.className = 'error'; }
  });
</script>
</body></html>"""
