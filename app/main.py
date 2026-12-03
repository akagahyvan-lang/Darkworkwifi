from __future__ import annotations

import hashlib
import hmac
import os
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Iterator, Literal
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
    # `event_type` is optional so existing connect-only router integrations keep working.
    event_type: Literal["connected", "disconnected"] = "connected"


class ManualPunch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    employee_id: str = Field(min_length=1, max_length=EMPLOYEE_ID_MAX_LENGTH)
    event_type: Literal["arrival", "departure"]
    occurred_at: datetime
    operator: str = Field(min_length=1, max_length=100)
    note: str = Field(default="", max_length=500)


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
        conn.execute(
            """CREATE TABLE IF NOT EXISTS attendance_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                employee_id TEXT NOT NULL,
                event_type TEXT NOT NULL CHECK (event_type IN ('arrival', 'departure')),
                occurred_at TEXT NOT NULL,
                source TEXT NOT NULL CHECK (source IN ('wifi', 'manual')),
                event_id TEXT UNIQUE,
                operator TEXT,
                note TEXT NOT NULL DEFAULT ''
            )"""
        )
        # Preserve arrivals recorded by the first MVP when upgrading its database.
        conn.execute(
            """INSERT OR IGNORE INTO attendance_events
               (employee_id, event_type, occurred_at, source, event_id)
               SELECT employee_id, 'arrival', first_seen_at, 'wifi',
                      'legacy:' || employee_id || ':' || attendance_date
               FROM attendance"""
        )


app = FastAPI(title="Pointage Wi-Fi", version="2.0.0")


@app.on_event("startup")
def startup() -> None:
    initialize_database()


def require_admin(authorization: str | None) -> None:
    expected = f"Bearer {ADMIN_TOKEN}"
    if authorization is None or not hmac.compare_digest(authorization, expected):
        raise HTTPException(status_code=401, detail="Authentification requise")


def normalized_employee_id(value: str) -> str:
    if value != value.strip() or any(ord(char) < 32 for char in value):
        raise HTTPException(status_code=400, detail="Identifiant salarié invalide")
    return value


def normalized_timestamp(value: datetime) -> tuple[str, str]:
    if value.tzinfo is None or value.utcoffset() is None:
        raise HTTPException(status_code=400, detail="occurred_at doit inclure un fuseau horaire")
    utc_value = value.astimezone(timezone.utc)
    timestamp = utc_value.isoformat(timespec="seconds").replace("+00:00", "Z")
    local_day = utc_value.astimezone(APP_TIMEZONE).date().isoformat()
    return timestamp, local_day


def insert_event(
    *, employee_id: str, event_type: Literal["arrival", "departure"], occurred_at: str,
    source: Literal["wifi", "manual"], event_id: str | None = None,
    operator: str | None = None, note: str = "",
) -> tuple[int | None, bool]:
    with database() as conn:
        try:
            cursor = conn.execute(
                """INSERT INTO attendance_events
                   (employee_id, event_type, occurred_at, source, event_id, operator, note)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (employee_id, event_type, occurred_at, source, event_id, operator, note),
            )
            return cursor.lastrowid, False
        except sqlite3.IntegrityError:
            if event_id is None:
                raise
            row = conn.execute(
                "SELECT id FROM attendance_events WHERE event_id = ?", (event_id,)
            ).fetchone()
            if row is not None:
                return row["id"], True
            raise


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


async def receive_wifi_event(request: Request, x_signature: str, x_event_id: str) -> dict[str, object]:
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

    employee_id = normalized_employee_id(event.employee_id)
    timestamp, local_day = normalized_timestamp(event.occurred_at)
    punch_type: Literal["arrival", "departure"] = (
        "arrival" if event.event_type == "connected" else "departure"
    )
    row_id, duplicate = insert_event(
        employee_id=employee_id, event_type=punch_type, occurred_at=timestamp,
        source="wifi", event_id=x_event_id,
    )
    return {
        "status": "duplicate" if duplicate else "recorded",
        "id": row_id,
        "employee_id": employee_id,
        "event_type": punch_type,
        "attendance_date": local_day,
        "occurred_at": timestamp,
    }


@app.post("/webhooks/wifi/event")
async def wifi_event(
    request: Request,
    x_signature: str = Header(default=""),
    x_event_id: str = Header(default=""),
) -> dict[str, object]:
    """Receive signed connected/disconnected events from a trusted Wi-Fi controller."""
    return await receive_wifi_event(request, x_signature, x_event_id)


@app.post("/webhooks/wifi/connected")
async def wifi_connected(
    request: Request,
    x_signature: str = Header(default=""),
    x_event_id: str = Header(default=""),
) -> dict[str, object]:
    """Backward-compatible connect-only endpoint from the first MVP."""
    return await receive_wifi_event(request, x_signature, x_event_id)


@app.post("/api/punches")
def create_manual_punch(
    punch: ManualPunch,
    authorization: str | None = Header(default=None),
) -> dict[str, object]:
    require_admin(authorization)
    employee_id = normalized_employee_id(punch.employee_id)
    operator = punch.operator.strip()
    if not operator:
        raise HTTPException(status_code=400, detail="Le nom de l'opérateur est obligatoire")
    timestamp, local_day = normalized_timestamp(punch.occurred_at)
    row_id, _ = insert_event(
        employee_id=employee_id, event_type=punch.event_type, occurred_at=timestamp,
        source="manual", operator=operator, note=punch.note.strip(),
    )
    return {
        "status": "recorded", "id": row_id, "employee_id": employee_id,
        "event_type": punch.event_type, "attendance_date": local_day,
        "occurred_at": timestamp, "source": "manual",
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
            """SELECT id, employee_id, event_type, occurred_at, source, operator, note
               FROM attendance_events
               WHERE substr(occurred_at, 1, 10) = ?
               ORDER BY occurred_at, employee_id""",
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
    :root{font:16px system-ui,sans-serif;color:#172033;background:#f4f6fa}*{box-sizing:border-box}
    body{max-width:1100px;margin:2.5rem auto;padding:0 1rem}h1{margin-bottom:.3rem}.muted{color:#596579}
    .panel{background:white;border:1px solid #dce2eb;border-radius:12px;padding:1.25rem;margin:1rem 0}
    label{display:block;font-weight:600;margin:.6rem 0 .25rem}input,select,textarea,button{font:inherit;padding:.65rem;border:1px solid #b8c2d1;border-radius:7px}
    input,select,textarea{width:100%}button{background:#164f9b;color:white;border:0;cursor:pointer;margin-top:1rem}button.secondary{background:#43536a}
    .grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:.8rem}table{width:100%;border-collapse:collapse;margin-top:1rem}
    th,td{text-align:left;padding:.7rem;border-bottom:1px solid #e5e9ef;vertical-align:top}th{background:#f8f9fc}
    .error{color:#a32121}.success{color:#17643a}.bar{display:flex;gap:.8rem;align-items:end;flex-wrap:wrap}.bar>div{min-width:190px}
    .badge{display:inline-block;padding:.2rem .55rem;border-radius:1rem;background:#e8f2ff}.badge.departure{background:#fff0df}
    @media(max-width:650px){table{font-size:.87rem}th,td{padding:.45rem}}
  </style>
</head>
<body>
  <h1>Pointage Wi-Fi</h1>
  <p class="muted">Suivi des arrivées et départs, avec saisie manuelle en cas d'indisponibilité du Wi-Fi.</p>
  <section class="panel">
    <h2>Accès administrateur</h2>
    <p class="muted">Le jeton est gardé uniquement en mémoire dans cet onglet et n'est pas enregistré dans le navigateur.</p>
    <label for="token">Jeton administrateur</label><input id="token" type="password" autocomplete="off">
  </section>
  <section class="panel">
    <h2>Saisie manuelle / correction</h2>
    <p class="muted">Saisir l'heure réelle de l'événement. Les entrées manuelles sont identifiées et attribuées à l'opérateur.</p>
    <form id="manual-form">
      <div class="grid">
        <div><label for="employee">Identifiant salarié</label><input id="employee" required maxlength="80" autocomplete="off"></div>
        <div><label for="event-type">Type de pointage</label><select id="event-type"><option value="arrival">Arrivée</option><option value="departure">Départ</option></select></div>
        <div><label for="occurred-at">Date et heure réelles</label><input id="occurred-at" type="datetime-local" required></div>
        <div><label for="operator">Nom de l'opérateur</label><input id="operator" required maxlength="100" autocomplete="name"></div>
      </div>
      <label for="note">Motif / commentaire (facultatif)</label><textarea id="note" rows="2" maxlength="500" placeholder="Ex. panne de courant, Wi-Fi indisponible"></textarea>
      <button type="submit">Enregistrer le pointage manuel</button><p id="form-message" role="status" class="muted"></p>
    </form>
  </section>
  <section class="panel">
    <h2>Journal des pointages</h2>
    <div class="bar"><div><label for="day">Date (heure locale)</label><input id="day" type="date"></div><button id="load" class="secondary">Actualiser</button></div>
    <p id="list-message" role="status" class="muted"></p><div id="results"></div>
  </section>
  <p class="muted">Les connexions/déconnexions du routeur ne prouvent pas à elles seules la présence au poste. Informez les salariés et définissez les règles de correction, d'accès et de conservation des données.</p>
<script>
  const localDate = (d = new Date()) => `${d.getFullYear()}-${String(d.getMonth()+1).padStart(2,'0')}-${String(d.getDate()).padStart(2,'0')}`;
  const token = () => document.querySelector('#token').value;
  const day = document.querySelector('#day'); day.value = localDate();
  const localDateTime = document.querySelector('#occurred-at');
  const now = new Date(); localDateTime.value = `${localDate(now)}T${String(now.getHours()).padStart(2,'0')}:${String(now.getMinutes()).padStart(2,'0')}`;

  async function loadRecords() {
    const message = document.querySelector('#list-message'), results = document.querySelector('#results');
    message.textContent = 'Chargement…'; message.className = 'muted'; results.replaceChildren();
    try {
      const response = await fetch(`/api/attendance?date=${encodeURIComponent(day.value)}`, {headers:{Authorization:`Bearer ${token()}`}});
      const data = await response.json(); if (!response.ok) throw new Error(data.detail || 'Erreur de chargement');
      const table = document.createElement('table'), head = table.createTHead().insertRow();
      ['Salarié','Événement','Heure','Source','Opérateur','Commentaire'].forEach(text => {const th=document.createElement('th');th.textContent=text;head.appendChild(th)});
      const body=table.createTBody();
      data.records.forEach(record => {
        const row=body.insertRow(); row.insertCell().textContent=record.employee_id;
        const type=row.insertCell(), badge=document.createElement('span'); badge.className=`badge ${record.event_type}`;
        badge.textContent=record.event_type==='arrival'?'Arrivée':'Départ'; type.appendChild(badge);
        row.insertCell().textContent=new Date(record.occurred_at).toLocaleTimeString('fr-FR',{hour:'2-digit',minute:'2-digit'});
        row.insertCell().textContent=record.source==='wifi'?'Routeur Wi-Fi':'Manuel';
        row.insertCell().textContent=record.operator||'—'; row.insertCell().textContent=record.note||'—';
      });
      results.appendChild(table); message.textContent=`${data.records.length} événement(s) — fuseau : ${data.timezone}`;
    } catch(error) {message.textContent=error.message;message.className='error'}
  }
  document.querySelector('#load').addEventListener('click',loadRecords);
  document.querySelector('#manual-form').addEventListener('submit',async event=>{
    event.preventDefault(); const message=document.querySelector('#form-message'); message.textContent='Enregistrement…'; message.className='muted';
    try {
      const localValue=localDateTime.value;
      if(!localValue) throw new Error('Choisissez la date et l’heure du pointage.');
      const response=await fetch('/api/punches',{method:'POST',headers:{'Content-Type':'application/json',Authorization:`Bearer ${token()}`},
        body:JSON.stringify({employee_id:document.querySelector('#employee').value,event_type:document.querySelector('#event-type').value,
          occurred_at:new Date(localValue).toISOString(),operator:document.querySelector('#operator').value,note:document.querySelector('#note').value})});
      const data=await response.json(); if(!response.ok) throw new Error(data.detail||'Erreur lors de l’enregistrement');
      message.textContent=`Pointage ${data.event_type==='arrival'?'d’arrivée':'de départ'} enregistré pour ${data.employee_id} à ${new Date(data.occurred_at).toLocaleString('fr-FR')}.`;
      message.className='success'; day.value=data.attendance_date; await loadRecords();
    } catch(error) {message.textContent=error.message;message.className='error'}
  });
</script>
</body></html>"""
