from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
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

# Personnel list supplied by the user. Employee IDs are the printed row numbers.
ROSTER_NAMES = [
    "FAROUK", "TONY", "ISSAK", "MBAYE", "DAN MARC", "DANYLO",
    "OBOUNOU BERTRAND", "DAVID", "TASTY BEKALE", "IBOUANGA GLENN", "KIMO",
    "TOHNDA STEPHAN", "ANDREH", "WILFRIED", "DAVID ANGA", "AIME-FLORICE",
    None, None, None, "SOFI", "LUC", "SALIF", "RIVERY MINKO", "EPHREUM",
    "JUNIOR ALUMINIUM", "CORNEIL (CONYE)", "RANDY", None, None, None,
    "BARRY", "ANTOINE", "JISCARD", "ALI", "YANNICK", "CLAINCY", "JEFRY",
    "BILLET KEVIN", "HANS MARTIAL", "DONALD", None, "JIMMY", "IKAPI TCHARLY",
    "MABIALA CYNEL JOCELYN", "LUMINGO", "TERRANCE", "NGUEMA PRINCE", "ROSNY",
    "MARVIN", "DJELISSA", "CAROLINE", "STEPHAN (showroom)", "MARY (showroom)",
    "JOHN LE BAPTIST (JB)", "AHMED DRIVER", "JEAN CLAUDE TATY", "EMME",
    "TEDDY (TIJAN)", "ABDOUL", "FRANCK-AIME", "CHARLES", "JORYS", "JORDY",
    None, None, None,
]
ROSTER = {
    str(number): {"employee_id": str(number), "name": name, "label": name or f"À compléter — n°{number}"}
    for number, name in enumerate(ROSTER_NAMES, start=1)
}


class WifiEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    employee_id: str = Field(min_length=1, max_length=EMPLOYEE_ID_MAX_LENGTH)
    occurred_at: datetime
    event_type: Literal["connected", "disconnected"] = "connected"


class ManualPunch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    employee_id: str = Field(min_length=1, max_length=EMPLOYEE_ID_MAX_LENGTH)
    employee_name: str | None = Field(default=None, max_length=120)
    event_type: Literal["arrival", "departure"]
    occurred_at: datetime
    operator: str = Field(min_length=1, max_length=100)
    note: str = Field(default="", max_length=500)


class SignatureSubmission(BaseModel):
    model_config = ConfigDict(extra="forbid")
    employee_id: str = Field(min_length=1, max_length=EMPLOYEE_ID_MAX_LENGTH)
    event_type: Literal["arrival", "departure"]
    attendance_date: date
    signer: str = Field(min_length=1, max_length=100)
    signature_data: str = Field(min_length=1, max_length=100_000)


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
                employee_id TEXT NOT NULL, attendance_date TEXT NOT NULL,
                first_seen_at TEXT NOT NULL, PRIMARY KEY (employee_id, attendance_date)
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
                note TEXT NOT NULL DEFAULT '',
                employee_name TEXT,
                signature_data TEXT,
                signer TEXT
            )"""
        )
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(attendance_events)")}
        for name, sql_type in (("employee_name", "TEXT"), ("signature_data", "TEXT"), ("signer", "TEXT")):
            if name not in columns:
                conn.execute(f"ALTER TABLE attendance_events ADD COLUMN {name} {sql_type}")
        conn.execute(
            """INSERT OR IGNORE INTO attendance_events
               (employee_id, event_type, occurred_at, source, event_id, employee_name)
               SELECT employee_id, 'arrival', first_seen_at, 'wifi',
                      'legacy:' || employee_id || ':' || attendance_date, NULL
               FROM attendance"""
        )


app = FastAPI(title="Pointage Wi-Fi", version="3.0.0")


@app.on_event("startup")
def startup() -> None:
    initialize_database()


def require_admin(authorization: str | None) -> None:
    if authorization is None or not hmac.compare_digest(authorization, f"Bearer {ADMIN_TOKEN}"):
        raise HTTPException(status_code=401, detail="Authentification requise")


def normalized_employee_id(value: str) -> str:
    if value != value.strip() or any(ord(char) < 32 for char in value):
        raise HTTPException(status_code=400, detail="Identifiant salarié invalide")
    return value


def normalized_timestamp(value: datetime) -> tuple[str, str]:
    if value.tzinfo is None or value.utcoffset() is None:
        raise HTTPException(status_code=400, detail="occurred_at doit inclure un fuseau horaire")
    utc_value = value.astimezone(timezone.utc)
    return utc_value.isoformat(timespec="seconds").replace("+00:00", "Z"), utc_value.astimezone(APP_TIMEZONE).date().isoformat()


def roster_name(employee_id: str) -> str | None:
    entry = ROSTER.get(employee_id)
    return entry["name"] if entry else None


def insert_event(
    *, employee_id: str, event_type: Literal["arrival", "departure"], occurred_at: str,
    source: Literal["wifi", "manual"], event_id: str | None = None,
    operator: str | None = None, note: str = "", employee_name: str | None = None,
) -> tuple[int | None, bool]:
    with database() as conn:
        try:
            cursor = conn.execute(
                """INSERT INTO attendance_events
                   (employee_id,event_type,occurred_at,source,event_id,operator,note,employee_name)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (employee_id, event_type, occurred_at, source, event_id, operator, note, employee_name),
            )
            return cursor.lastrowid, False
        except sqlite3.IntegrityError:
            if event_id is not None:
                row = conn.execute("SELECT id FROM attendance_events WHERE event_id=?", (event_id,)).fetchone()
                if row is not None:
                    return row["id"], True
            raise


def validate_signature_data(value: str) -> str:
    match = re.fullmatch(r"data:image/png;base64,([A-Za-z0-9+/]+={0,2})", value)
    if match is None:
        raise HTTPException(status_code=400, detail="Signature PNG invalide")
    try:
        decoded = base64.b64decode(match.group(1), validate=True)
    except ValueError:
        raise HTTPException(status_code=400, detail="Signature PNG invalide") from None
    if not decoded.startswith(b"\x89PNG\r\n\x1a\n") or len(decoded) > 75_000:
        raise HTTPException(status_code=400, detail="Signature vide ou trop volumineuse")
    return value


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/api/roster")
def get_roster(authorization: str | None = Header(default=None)) -> dict[str, object]:
    require_admin(authorization)
    return {"employees": list(ROSTER.values())}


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
    expected = "sha256=" + hmac.new(WEBHOOK_SECRET, body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(x_signature, expected):
        raise HTTPException(status_code=401, detail="Signature invalide")
    try:
        event = WifiEvent.model_validate_json(body)
    except (ValidationError, ValueError):
        raise HTTPException(status_code=400, detail="Événement JSON invalide") from None
    employee_id = normalized_employee_id(event.employee_id)
    timestamp, local_day = normalized_timestamp(event.occurred_at)
    punch_type: Literal["arrival", "departure"] = "arrival" if event.event_type == "connected" else "departure"
    row_id, duplicate = insert_event(
        employee_id=employee_id, event_type=punch_type, occurred_at=timestamp,
        source="wifi", event_id=x_event_id, employee_name=roster_name(employee_id),
    )
    return {"status": "duplicate" if duplicate else "recorded", "id": row_id,
            "employee_id": employee_id, "event_type": punch_type,
            "attendance_date": local_day, "occurred_at": timestamp}


@app.post("/webhooks/wifi/event")
async def wifi_event(request: Request, x_signature: str = Header(default=""),
                     x_event_id: str = Header(default="")) -> dict[str, object]:
    return await receive_wifi_event(request, x_signature, x_event_id)


@app.post("/webhooks/wifi/connected")
async def wifi_connected(request: Request, x_signature: str = Header(default=""),
                         x_event_id: str = Header(default="")) -> dict[str, object]:
    return await receive_wifi_event(request, x_signature, x_event_id)


@app.post("/api/punches")
def create_manual_punch(punch: ManualPunch, authorization: str | None = Header(default=None)) -> dict[str, object]:
    require_admin(authorization)
    employee_id = normalized_employee_id(punch.employee_id)
    operator = punch.operator.strip()
    if not operator:
        raise HTTPException(status_code=400, detail="Le nom de l'opérateur est obligatoire")
    timestamp, local_day = normalized_timestamp(punch.occurred_at)
    employee_name = (punch.employee_name or "").strip() or roster_name(employee_id)
    if employee_name is not None and (len(employee_name) > 120 or any(ord(char) < 32 for char in employee_name)):
        raise HTTPException(status_code=400, detail="Nom du salarié invalide")
    row_id, _ = insert_event(employee_id=employee_id, event_type=punch.event_type,
                             occurred_at=timestamp, source="manual", operator=operator,
                             note=punch.note.strip(), employee_name=employee_name)
    return {"status": "recorded", "id": row_id, "employee_id": employee_id,
            "employee_name": employee_name, "event_type": punch.event_type,
            "attendance_date": local_day, "occurred_at": timestamp, "source": "manual"}


@app.post("/api/signatures")
def save_signature(submission: SignatureSubmission,
                   authorization: str | None = Header(default=None)) -> dict[str, object]:
    require_admin(authorization)
    employee_id = normalized_employee_id(submission.employee_id)
    signer = submission.signer.strip()
    if not signer:
        raise HTTPException(status_code=400, detail="Le nom du signataire est obligatoire")
    image = validate_signature_data(submission.signature_data)
    with database() as conn:
        events = conn.execute(
            "SELECT id, occurred_at FROM attendance_events WHERE employee_id=? AND event_type=? ORDER BY occurred_at",
            (employee_id, submission.event_type),
        ).fetchall()
        matching = []
        for event in events:
            value = datetime.fromisoformat(event["occurred_at"].replace("Z", "+00:00"))
            if value.astimezone(APP_TIMEZONE).date() == submission.attendance_date:
                matching.append(event)
        if not matching:
            raise HTTPException(status_code=404, detail="Aucun pointage correspondant à signer pour cette date")
        event_id = matching[0]["id"] if submission.event_type == "arrival" else matching[-1]["id"]
        conn.execute("UPDATE attendance_events SET signature_data=?, signer=? WHERE id=?",
                     (image, signer, event_id))
    return {"status": "signed", "id": event_id, "employee_id": employee_id,
            "event_type": submission.event_type, "attendance_date": submission.attendance_date.isoformat()}


@app.get("/api/attendance")
def list_attendance(date_filter: date | None = None,
                    authorization: str | None = Header(default=None)) -> dict[str, object]:
    require_admin(authorization)
    day = date_filter or datetime.now(APP_TIMEZONE).date()
    with database() as conn:
        rows = conn.execute(
            """SELECT id, employee_id, event_type, occurred_at, source, operator, note,
                      employee_name, signature_data, signer
               FROM attendance_events ORDER BY occurred_at, employee_id"""
        ).fetchall()
    records = []
    for row in rows:
        value = datetime.fromisoformat(row["occurred_at"].replace("Z", "+00:00"))
        if value.astimezone(APP_TIMEZONE).date() == day:
            record = dict(row)
            record["employee_name"] = record["employee_name"] or roster_name(record["employee_id"])
            records.append(record)
    return {"date": day.isoformat(), "timezone": str(APP_TIMEZONE), "records": records}


@app.get("/", response_class=HTMLResponse)
def dashboard() -> str:
    return DASHBOARD


DASHBOARD = r"""<!doctype html>
<html lang="fr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Pointage journalier</title><style>
:root{font:15px system-ui,sans-serif;color:#172033;background:#f4f6fa}*{box-sizing:border-box}body{max-width:1250px;margin:2rem auto;padding:0 1rem}
h1{margin-bottom:.2rem}.muted{color:#596579}.panel{background:#fff;border:1px solid #dce2eb;border-radius:12px;padding:1.2rem;margin:1rem 0}
label{display:block;font-weight:600;margin:.55rem 0 .25rem}input,select,textarea,button{font:inherit;padding:.6rem;border:1px solid #b8c2d1;border-radius:7px}
input,select,textarea{width:100%}button{background:#164f9b;color:#fff;border:0;cursor:pointer;margin-top:1rem}button.secondary{background:#43536a}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:.8rem}.bar{display:flex;gap:.8rem;align-items:end;flex-wrap:wrap}.bar>div{min-width:190px}
.table-wrap{overflow:auto}table{width:100%;border-collapse:collapse;margin-top:1rem;background:#fff}th,td{text-align:left;padding:.55rem;border:1px solid #e1e6ee;vertical-align:middle}th{background:#eef2f8;white-space:nowrap}
.signature{width:105px;height:48px;object-fit:contain;display:block}.empty{color:#8993a3}.error{color:#a32121}.success{color:#17643a}canvas{width:100%;height:130px;border:1px dashed #7e8da3;border-radius:7px;touch-action:none;background:#fff}
.sig-actions{display:flex;gap:.6rem;flex-wrap:wrap}.sig-actions button{margin-top:.6rem}.num{width:44px}.badge{display:inline-block;padding:.18rem .45rem;border-radius:1rem;background:#e8f2ff}.badge.departure{background:#fff0df}
@media(max-width:650px){body{padding:0 .5rem}.panel{padding:.8rem}table{font-size:.82rem}th,td{padding:.35rem}}
</style></head><body>
<h1>Pointage journalier du personnel</h1><p class="muted">Liste du personnel, arrivées/départs et signatures SIG IN / SIG OUT.</p>
<section class="panel"><h2>Accès administrateur</h2><label for="token">Jeton administrateur</label><input id="token" type="password" autocomplete="off" placeholder="Jeton ADMIN_TOKEN"></section>
<section class="panel"><h2>Saisie manuelle</h2><p class="muted">À utiliser si le routeur ou le courant est indisponible. En cas de panne du serveur, notez les heures sur papier puis reportez-les après le rétablissement.</p>
<form id="manual-form"><div class="grid"><div><label for="employee">Personnel (liste fournie)</label><select id="employee" required></select></div>
<div><label for="employee-name">Nom (pour les lignes à compléter)</label><input id="employee-name" maxlength="120" placeholder="Nom/prénom"></div>
<div><label for="event-type">Pointage</label><select id="event-type"><option value="arrival">IN — Arrivée</option><option value="departure">OUT — Départ</option></select></div>
<div><label for="occurred-at">Date et heure réelles</label><input id="occurred-at" type="datetime-local" required></div>
<div><label for="operator">Opérateur</label><input id="operator" required maxlength="100" autocomplete="name"></div></div>
<label for="note">Motif / commentaire</label><textarea id="note" rows="2" maxlength="500" placeholder="Ex. panne de courant"></textarea>
<button type="submit">Enregistrer le pointage</button><p id="form-message" role="status" class="muted"></p></form></section>
<section class="panel"><h2>Signature SIG IN / SIG OUT</h2><p class="muted">Choisir le salarié et le type puis signer dans la zone. La signature est associée au premier IN ou au dernier OUT de la journée sélectionnée.</p>
<div class="grid"><div><label for="sig-employee">Personnel</label><select id="sig-employee"></select></div><div><label for="sig-type">Signature</label><select id="sig-type"><option value="arrival">SIG IN</option><option value="departure">SIG OUT</option></select></div><div><label for="signer">Nom du signataire</label><input id="signer" maxlength="100" autocomplete="name"></div></div>
<label for="signature-pad">Signer ici (doigt ou souris)</label><canvas id="signature-pad" aria-label="Zone de signature"></canvas>
<div class="sig-actions"><button id="clear-signature" type="button" class="secondary">Effacer</button><button id="save-signature" type="button">Enregistrer la signature</button></div><p id="sig-message" role="status" class="muted"></p></section>
<section class="panel"><h2>Feuille journalière</h2><div class="bar"><div><label for="day">Date du pointage</label><input id="day" type="date"></div><button id="load" type="button" class="secondary">Actualiser</button><button id="print" type="button" class="secondary">Imprimer</button></div>
<p id="list-message" role="status" class="muted"></p><div id="results" class="table-wrap"></div></section>
<p class="muted">Les signatures sont des données personnelles : limitez l’accès et la durée de conservation. Les connexions Wi-Fi ne prouvent pas à elles seules la présence au poste.</p>
<script>
const employees=[]; const token=()=>document.querySelector('#token').value; const day=document.querySelector('#day');
const localDate=d=>`${d.getFullYear()}-${String(d.getMonth()+1).padStart(2,'0')}-${String(d.getDate()).padStart(2,'0')}`;
day.value=localDate(new Date()); const now=new Date(); document.querySelector('#occurred-at').value=`${localDate(now)}T${String(now.getHours()).padStart(2,'0')}:${String(now.getMinutes()).padStart(2,'0')}`;
function auth(){return {Authorization:`Bearer ${token()}`}}
function fillSelect(select){select.replaceChildren(); employees.forEach(e=>{const opt=document.createElement('option');opt.value=e.employee_id;opt.textContent=`${String(e.employee_id).padStart(2,'0')} — ${e.label}`;select.appendChild(opt)})}
async function loadRoster(){const response=await fetch('/api/roster',{headers:auth()});const data=await response.json();if(!response.ok)throw new Error(data.detail||'Impossible de charger la liste');employees.splice(0,employees.length,...data.employees);fillSelect(document.querySelector('#employee'));fillSelect(document.querySelector('#sig-employee'));}
function signatureCell(record){const cell=document.createElement('td');if(record?.signature_data){const img=document.createElement('img');img.className='signature';img.alt=`Signature de ${record.signer||'salarié'}`;img.src=record.signature_data;cell.appendChild(img);const caption=document.createElement('small');caption.textContent=record.signer||'';cell.appendChild(caption)}else{cell.textContent='À signer';cell.className='empty'}return cell}
async function loadRecords(){const message=document.querySelector('#list-message'),results=document.querySelector('#results');message.textContent='Chargement…';message.className='muted';results.replaceChildren();try{
if(!employees.length)await loadRoster();const response=await fetch(`/api/attendance?date=${encodeURIComponent(day.value)}`,{headers:auth()});const data=await response.json();if(!response.ok)throw new Error(data.detail||'Erreur de chargement');
const grouped=new Map();data.records.forEach(r=>{if(!grouped.has(r.employee_id))grouped.set(r.employee_id,[]);grouped.get(r.employee_id).push(r)});
const table=document.createElement('table'),head=table.createTHead().insertRow();['N°','Noms et prénoms','IN','SIG IN','OUT','SIG OUT'].forEach(t=>{const th=document.createElement('th');th.textContent=t;head.appendChild(th)});const body=table.createTBody();
employees.forEach(e=>{const events=grouped.get(e.employee_id)||[];const arrivals=events.filter(r=>r.event_type==='arrival');const departures=events.filter(r=>r.event_type==='departure');const first=arrivals[0],last=departures[departures.length-1];const row=body.insertRow();row.insertCell().textContent=String(e.employee_id).padStart(2,'0');row.insertCell().textContent=events.find(r=>r.employee_name)?.employee_name||e.label;row.insertCell().textContent=first?new Date(first.occurred_at).toLocaleTimeString('fr-FR',{hour:'2-digit',minute:'2-digit'}):'—';row.appendChild(signatureCell(first));row.insertCell().textContent=last?new Date(last.occurred_at).toLocaleTimeString('fr-FR',{hour:'2-digit',minute:'2-digit'}):'—';row.appendChild(signatureCell(last));});results.appendChild(table);message.textContent=`${data.records.length} événement(s) — ${employees.length} lignes du personnel — fuseau : ${data.timezone}`;
}catch(error){message.textContent=error.message;message.className='error'}}
document.querySelector('#load').addEventListener('click',loadRecords);document.querySelector('#print').addEventListener('click',()=>window.print());
document.querySelector('#employee').addEventListener('change',()=>{const e=employees.find(x=>x.employee_id===document.querySelector('#employee').value);document.querySelector('#employee-name').value=e?.name||''});
document.querySelector('#manual-form').addEventListener('submit',async ev=>{ev.preventDefault();const message=document.querySelector('#form-message');message.textContent='Enregistrement…';message.className='muted';try{const e=employees.find(x=>x.employee_id===document.querySelector('#employee').value);const response=await fetch('/api/punches',{method:'POST',headers:{...auth(),'Content-Type':'application/json'},body:JSON.stringify({employee_id:e.employee_id,employee_name:document.querySelector('#employee-name').value||null,event_type:document.querySelector('#event-type').value,occurred_at:new Date(document.querySelector('#occurred-at').value).toISOString(),operator:document.querySelector('#operator').value,note:document.querySelector('#note').value})});const data=await response.json();if(!response.ok)throw new Error(data.detail||'Erreur');message.textContent='Pointage enregistré.';message.className='success';day.value=data.attendance_date;await loadRecords()}catch(error){message.textContent=error.message;message.className='error'}});
const canvas=document.querySelector('#signature-pad'),ctx=canvas.getContext('2d');let drawing=false,ink=false;
function resizeCanvas(){const rect=canvas.getBoundingClientRect(),ratio=window.devicePixelRatio||1;const image=ink?canvas.toDataURL():null;canvas.width=Math.max(1,rect.width*ratio);canvas.height=Math.max(1,rect.height*ratio);ctx.setTransform(ratio,0,0,ratio,0,0);ctx.lineWidth=2.2;ctx.lineCap='round';ctx.lineJoin='round';ctx.strokeStyle='#172033';if(image){const img=new Image();img.onload=()=>ctx.drawImage(img,0,0,rect.width,rect.height);img.src=image}}
function point(ev){const r=canvas.getBoundingClientRect();return{x:ev.clientX-r.left,y:ev.clientY-r.top}}
canvas.addEventListener('pointerdown',ev=>{ev.preventDefault();canvas.setPointerCapture(ev.pointerId);drawing=true;ink=true;const p=point(ev);ctx.beginPath();ctx.moveTo(p.x,p.y)});canvas.addEventListener('pointermove',ev=>{if(!drawing)return;const p=point(ev);ctx.lineTo(p.x,p.y);ctx.stroke()});for(const name of ['pointerup','pointercancel','lostpointercapture'])canvas.addEventListener(name,()=>drawing=false);
window.addEventListener('resize',resizeCanvas);setTimeout(resizeCanvas,0);
document.querySelector('#clear-signature').addEventListener('click',()=>{ctx.clearRect(0,0,canvas.width,canvas.height);ink=false;document.querySelector('#sig-message').textContent='Signature effacée.'});
document.querySelector('#save-signature').addEventListener('click',async()=>{const message=document.querySelector('#sig-message');try{if(!ink)throw new Error('Veuillez signer dans la zone avant de valider.');const response=await fetch('/api/signatures',{method:'POST',headers:{...auth(),'Content-Type':'application/json'},body:JSON.stringify({employee_id:document.querySelector('#sig-employee').value,event_type:document.querySelector('#sig-type').value,attendance_date:day.value,signer:document.querySelector('#signer').value,signature_data:canvas.toDataURL('image/png')})});const data=await response.json();if(!response.ok)throw new Error(data.detail||'Erreur');message.textContent='Signature enregistrée.';message.className='success';ink=false;ctx.clearRect(0,0,canvas.width,canvas.height);await loadRecords()}catch(error){message.textContent=error.message;message.className='error'}});
loadRoster().then(loadRecords).catch(e=>{document.querySelector('#list-message').textContent=e.message;document.querySelector('#list-message').className='error'});
</script></body></html>"""
