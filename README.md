# Pointage Wi-Fi — MVP

Prototype de pointage déclenché par les événements d'authentification Wi-Fi de l'entreprise. Il reçoit des identifiants professionnels nominatifs via un webhook signé après une connexion ou une déconnexion, et propose une interface pour les pointages manuels.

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

## Connexion au routeur / contrôleur Wi-Fi

Le projet ne peut pas se connecter directement sans connaître le modèle, le firmware et l'API du routeur. Ne mettez pas les identifiants administrateur du routeur dans le navigateur. Configurez plutôt le contrôleur, le serveur RADIUS ou un connecteur de confiance pour transmettre des événements au serveur de pointage, par HTTPS. Le connecteur doit faire correspondre l'identité Wi-Fi nominative au `employee_id` interne.

`POST /webhooks/wifi/event` accepte les événements de connexion et déconnexion :

```json
{"employee_id":"E-1042","event_type":"connected","occurred_at":"2026-12-03T08:02:00Z"}
```

Pour le départ, envoyer `"event_type":"disconnected"`. En-têtes obligatoires :

- `X-Event-Id` : identifiant unique de l'événement, qui rend les tentatives de livraison répétées idempotentes.
- `X-Signature` : `sha256=<hex HMAC-SHA256 du corps JSON exact>`, calculé avec `WEBHOOK_SECRET`.

Un événement `connected` devient une arrivée ; `disconnected` devient un départ. L'ancien endpoint `/webhooks/wifi/connected` reste disponible pour les intégrations existantes et traite toujours une connexion comme une arrivée. L'intégration du routeur varie selon le fabricant ; testez notamment la stabilité des événements de déconnexion et les reconnexions automatiques.

## Saisie manuelle

La page `/` contient un formulaire pour saisir une arrivée ou un départ avec l'identifiant salarié, la date/heure réelle, le nom de l'opérateur et un motif facultatif. Les saisies sont marquées « Manuel » dans le journal ; elles nécessitent le jeton administrateur et sont visibles dans le même historique que les événements Wi-Fi. L'API `POST /api/punches` sert à ce formulaire. Consultez `GET /api/attendance?date=YYYY-MM-DD` avec `Authorization: Bearer <ADMIN_TOKEN>`.

Si la panne de courant éteint aussi le serveur ou le réseau, l'interface web ne sera pas disponible pendant la panne. Utilisez alors une feuille de présence ou un appareil autonome, puis reportez les heures réelles dans le formulaire après le rétablissement ; ne saisissez pas l'heure de rétablissement comme heure de présence. Pour conserver une saisie immédiatement pendant une panne, hébergez le service et le réseau local sur une alimentation de secours (UPS) et testez ce fonctionnement.

## Sécurité et exploitation

- Utilisez HTTPS, protégez les secrets et limitez l'accès réseau à l'interface et au webhook.
- Ne transmettez pas de MAC, numéro de téléphone ou autre identifiant d'appareil.
- Restreignez l'accès au journal ; prévoyez une politique de conservation, des sauvegardes et une procédure de correction/contestation.
- `/health` ne renvoie que l'état de santé. Le jeton d'administration est gardé en mémoire dans l'onglet du tableau de bord, pas dans le stockage persistant du navigateur.
