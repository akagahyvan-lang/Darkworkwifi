# Pointage Wi-Fi — MVP

Prototype de pointage déclenché par les événements d'authentification Wi-Fi de l'entreprise. La page `/` affiche une feuille journalière reprenant les 66 lignes du personnel fournies (les lignes « À compléter » restent modifiables lors d'une saisie manuelle), les heures IN/OUT et les signatures SIG IN/SIG OUT. L'interface permet aussi les pointages manuels en cas d'indisponibilité du Wi-Fi.

**Le système ne détecte pas automatiquement les téléphones.** Il ne scanne pas le réseau, ne collecte pas les adresses MAC et ne suit pas les appareils en continu. L'intégration suppose des comptes Wi-Fi nominatifs (idéalement 802.1X/RADIUS) et un contrôleur capable d'envoyer des événements. Une connexion/déconnexion ne prouve pas nécessairement la présence effective au poste. Informez les salariés, faites valider le dispositif par RH/juridique et définissez les règles de conservation et de correction.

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

Ouvrir http://127.0.0.1:8000. Documentation API : http://127.0.0.1:8000/docs. Le serveur refuse de démarrer si les secrets ne font pas au moins 32 caractères. Générer chaque valeur avec :

```bash
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

Configurez `APP_TIMEZONE` dans `.env` avec un fuseau IANA (par ex. `Africa/Abidjan`). Les dates du journal suivent ce fuseau et les heures sont stockées en UTC. SQLite est fourni pour le prototype ; prévoyez une base et des sauvegardes adaptées en production.

## Feuille et signatures

- La liste est numérotée de 1 à 66, selon les numéros de votre feuille. Les noms et les lignes à compléter sont préremplis. Pour les postes vides, choisissez la ligne et renseignez le nom.
- La feuille regroupe les événements du jour en **IN, SIG IN, OUT, SIG OUT**. L'heure IN affichée est la première arrivée du jour ; l'heure OUT, le dernier départ.
- La zone de signature accepte le doigt ou la souris. Choisissez le salarié et SIG IN ou SIG OUT, indiquez le nom du signataire puis enregistrez. Une signature est attachée au premier événement IN ou au dernier événement OUT correspondant à la date locale choisie.
- Les événements provenant du Wi-Fi n'ont pas de signature : ils sont affichés « À signer » jusqu'à la saisie de la signature. Le formulaire de pointage manuel peut être utilisé pour une arrivée/départ non reçu par le contrôleur.
- Le bouton Imprimer permet d'obtenir la feuille du jour.

Les signatures sont des données personnelles ; limitez leur accès, sécurisez les sauvegardes et définissez une durée de conservation. Pour modifier la liste de personnel, mettez à jour `ROSTER_NAMES` dans `app/main.py`. Lors du pointage via Wi-Fi, `employee_id` doit correspondre au numéro de la ligne (par exemple `"1"` pour FAROUK) pour que le nom soit reconnu.

## Connexion au routeur / contrôleur Wi-Fi

Le projet ne peut pas se connecter directement sans connaître le modèle, le firmware et l'API du routeur. Ne mettez pas les identifiants administrateur du routeur dans le navigateur. Configurez plutôt le contrôleur, le serveur RADIUS ou un connecteur de confiance pour transmettre des événements au serveur de pointage, par HTTPS.

`POST /webhooks/wifi/event` accepte une connexion ou une déconnexion :

```json
{"employee_id":"1","event_type":"connected","occurred_at":"2026-12-03T08:02:00Z"}
```

Pour le départ, envoyer `"event_type":"disconnected"`. En-têtes obligatoires : `X-Event-Id` (identifiant unique) et `X-Signature: sha256=<HMAC-SHA256 hex du corps JSON exact>`, calculé avec `WEBHOOK_SECRET`. L'ancien endpoint `/webhooks/wifi/connected` reste disponible et traite l'événement comme une arrivée.

## API / secours

- `GET /api/roster` : liste des salariés (jeton administrateur requis).
- `POST /api/punches` : saisie manuelle d'une arrivée ou d'un départ.
- `POST /api/signatures` : rattache SIG IN/SIG OUT au pointage de la journée.
- `GET /api/attendance?date=YYYY-MM-DD` : événements et signatures, avec `Authorization: Bearer <ADMIN_TOKEN>`.
- `GET /health` : état de santé sans données personnelles.

Si la panne de courant éteint aussi le serveur ou le réseau, l'interface web ne sera pas disponible. Notez alors les heures sur papier ou un appareil autonome, puis reportez-les après le rétablissement ; ne saisissez pas l'heure de rétablissement comme heure de présence. Une alimentation de secours (UPS) pour le serveur et le réseau peut maintenir l'application disponible, à tester avant usage.

Utilisez HTTPS, protégez les secrets et limitez l'accès réseau à l'interface et au webhook. Prévoyez une procédure de correction/contestation, des sauvegardes et des règles d'accès/conservation des données.
