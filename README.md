# Pointage Wi-Fi — MVP

Prototype de pointage basé sur un événement d'authentification Wi-Fi d'entreprise. Le système reçoit un identifiant professionnel fourni par le contrôleur Wi-Fi/RADIUS après une authentification réussie, puis enregistre une arrivée. Il ne scanne pas le réseau, ne collecte pas les adresses MAC et ne suit pas les téléphones en continu.

## Principes de déploiement

- Informer les salariés et faire valider le dispositif par les responsables RH/juridiques selon les règles applicables.
- Utiliser des comptes Wi-Fi nominatifs (idéalement 802.1X/RADIUS) ; ne jamais déduire une identité d'une adresse MAC.
- Transmettre uniquement `employee_id` et l'heure de l'événement via un webhook signé.
- Protéger le tableau de bord par un jeton administrateur, limiter la rétention et restreindre les accès aux données.
- Prévoir un moyen de corriger les oublis et les erreurs de pointage.

## Démarrage

Prérequis : Python 3.11+

```bash
python -m venv .venv
source .venv/bin/activate  # Windows : .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env
# Remplacer les secrets dans .env avant démarrage
uvicorn app.main:app --reload
```

Ouvrir http://127.0.0.1:8000. La documentation API est disponible sur `/docs` en développement.

## Configuration

Créer deux secrets distincts (ex. `python -c 'import secrets; print(secrets.token_urlsafe(32))'`) et les renseigner dans `.env` :

- `WEBHOOK_SECRET` : clé HMAC SHA-256 partagée avec l'intégration Wi-Fi.
- `ADMIN_TOKEN` : jeton d'accès au tableau de bord/API RH.
- `DATABASE_PATH` : chemin de la base SQLite (défaut `./attendance.db`).
- `APP_TIMEZONE` : fuseau IANA utilisé pour les dates de pointage (défaut `UTC`, ex. `Africa/Abidjan`).

## Intégration Wi-Fi

Configurer le contrôleur/RADIUS pour appeler `POST /webhooks/wifi/connected` après authentification réussie. Envoyer un JSON `{"employee_id":"E-1042","occurred_at":"2026-12-03T08:02:00Z"}`. La signature est l'en-tête `X-Signature: sha256=<hex HMAC du corps JSON exact>` et `X-Event-Id` est un identifiant unique d'événement. L'intégration doit utiliser HTTPS et un réseau de confiance.

Le système n'accepte pas les événements anonymes ou les identifiants d'appareil comme identité du salarié. Les événements répétés du même salarié le même jour local sont dédupliqués.

## API

- `POST /webhooks/wifi/connected` : webhook signé du contrôleur Wi-Fi.
- `GET /api/attendance?date=YYYY-MM-DD` : liste des arrivées du jour (en-tête `Authorization: Bearer <ADMIN_TOKEN>`).
- `GET /health` : état de santé sans données personnelles.

Ce MVP ne remplace pas un système RH réglementaire : il faut définir les règles de correction, la rétention, les sauvegardes et les contrôles d'accès avant un usage réel.
