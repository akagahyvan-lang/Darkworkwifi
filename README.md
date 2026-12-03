# Pointage Wi-Fi — MVP

Prototype de pointage déclenché par un événement d'authentification Wi-Fi d'entreprise. Le système reçoit un identifiant professionnel fourni par le contrôleur Wi-Fi/RADIUS après une authentification réussie, puis enregistre une première arrivée par salarié et par journée locale.

**Ce projet ne détecte pas automatiquement les téléphones.** Il ne scanne pas le réseau, ne collecte pas les adresses MAC et ne suit pas les appareils en continu. L'intégration suppose des comptes Wi-Fi nominatifs (idéalement 802.1X/RADIUS) et une information claire des salariés. Faites valider le dispositif par vos responsables RH/juridiques selon les règles applicables.

## Démarrage

Prérequis : Python 3.11+

```bash
python -m venv .venv
source .venv/bin/activate  # Windows : .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env
# Remplacer les deux secrets par des valeurs aléatoires différentes
uvicorn app.main:app --reload
```

Ouvrir http://127.0.0.1:8000. Documentation API : http://127.0.0.1:8000/docs.

Le serveur refuse de démarrer si les secrets ne font pas au moins 32 caractères. Générer chaque valeur avec :

```bash
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

Configurer `APP_TIMEZONE` avec un fuseau IANA approprié (par exemple `Africa/Abidjan` ou `Europe/Paris`). Les pointages sont groupés selon cette date locale ; les heures sont conservées en UTC. SQLite sert au prototype, pas nécessairement à un déploiement multi-instance.

## Connecter le Wi-Fi

Configurer le contrôleur Wi-Fi/RADIUS pour appeler `POST /webhooks/wifi/connected` après authentification réussie. Envoyer un JSON similaire à :

```json
{"employee_id":"E-1042","occurred_at":"2026-12-03T08:02:00Z"}
```

En-têtes requis :

- `X-Event-Id` : identifiant de l'événement fourni par le contrôleur (utilisé pour le suivi des livraisons côté intégration).
- `X-Signature` : `sha256=<hex HMAC-SHA256 du corps JSON exact>`, calculé avec `WEBHOOK_SECRET`.

Exemple de signature pour une intégration de confiance :

```python
import hashlib, hmac
signature = "sha256=" + hmac.new(secret.encode(), body_bytes, hashlib.sha256).hexdigest()
```

Utiliser HTTPS, garder le secret hors du dépôt et limiter l'accès réseau à l'endpoint webhook. Ne transmettez pas de MAC, numéro de téléphone, SSID ou autres identifiants d'appareil. La validation est idempotente par salarié et date : les connexions suivantes le même jour ne changent pas l'heure initiale. Un retour `already_recorded` signifie que l'arrivée était déjà enregistrée.

## API et interface

- `POST /webhooks/wifi/connected` : événement signé du contrôleur.
- `GET /api/attendance?date=YYYY-MM-DD` : pointages, avec `Authorization: Bearer <ADMIN_TOKEN>`.
- `GET /health` : état de santé sans données personnelles.
- `/` : tableau de bord simple, jeton conservé en mémoire dans l'onglet.

Avant tout usage réel, définir la durée de conservation, les procédures de correction/contestation, les personnes autorisées et les sauvegardes. Protéger l'interface derrière HTTPS et un accès réseau approprié. Ce MVP n'est pas à lui seul un système RH réglementaire ; une connexion Wi-Fi ne prouve pas nécessairement une présence effective au poste.
