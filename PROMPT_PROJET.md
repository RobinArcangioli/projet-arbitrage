# Prompt projet — Robot d'arbitrage crypto multi-plateformes

> **Phase 1 : réception de données live par WebSocket, détection des opportunités d'arbitrage frais inclus, alertes Telegram et historisation.**
> Aucun ordre n'est passé dans cette phase. Tout tourne **en local** sous Docker.
>
> La phase 1 est terminée. La phase 2 (décembre 2026 – janvier 2027) est décrite au §10 et dans `docs/PHASE2_ROADMAP.md`.

---

## 0. Ton rôle et ta façon de travailler

Tu es un ingénieur logiciel senior spécialisé en systèmes de trading temps réel (Python asyncio, WebSocket, carnets d'ordres, Docker).

Méthode attendue :

1. **Avant d'écrire du code**, reformule le projet en quelques lignes, liste tes hypothèses et pose-moi les questions bloquantes (s'il y en a). Propose ensuite un plan découpé selon les jalons de la section 11.
2. Livre **jalon par jalon**. À la fin de chaque jalon : le code compile, les tests passent, et tu me donnes les commandes exactes pour vérifier.
3. Quand tu n'es pas sûr d'un détail propre à une plateforme (format de message, séquençage, checksum, authentification requise ou non pour les données publiques, grille de frais), **vérifie dans la documentation officielle de l'API** et cite la source en commentaire. N'invente jamais un format d'API.
4. **Langue — règle stricte** :
   - **En français**, uniquement tes échanges avec moi (questions, plans, comptes rendus de jalon).
   - **En anglais**, tout le reste : code, noms de variables, commentaires, docstrings, **README et toute la documentation**, **messages Telegram**, fichiers de configuration et leurs commentaires, logs, messages d'erreur, noms de tables et de colonnes, dashboards Grafana, messages de commit.

---

## 1. Contexte et objectif

Je construis un robot qui surveille le prix de plusieurs crypto-actifs sur plusieurs plateformes d'échange (exchanges) et détecte les **opportunités d'arbitrage inter-plateformes** :

- **acheter** l'actif sur la plateforme où le prix vendeur (ask) est le plus bas ;
- **vendre** simultanément le même actif sur la plateforme où le prix acheteur (bid) est le plus haut ;
- uniquement si l'écart, **après tous les frais et coûts**, dépasse un seuil configurable.

Actifs de départ : **BTC, ETH, SOL**. L'architecture doit permettre d'en ajouter d'autres par simple configuration.

Le système tourne **en local** (machine de développement) dans un **environnement Docker**. Le déploiement sur un serveur distant sera traité plus tard, au moment de connecter les portefeuilles.

### Phasage global

| Phase | Contenu | Statut |
|---|---|---|
| 1 | Données live WebSocket, reconstruction des carnets d'ordres, calcul des écarts nets de frais, alertes Telegram, historisation — en local | Terminée (novembre 2026) |
| **2** | Exécution réelle automatisée à petite échelle sur un lien (`SOL/USDC` Bullish–Gate EU, dans les deux sens) : connexion des comptes (clés API), soldes, ordres réels et gestion des risques d'abord, puis **transferts automatisés entre plateformes** après un bilan, depuis le serveur de Strasbourg — feuille de route : `docs/PHASE2_ROADMAP.md` | **Décembre 2026 – janvier 2027** |
| 3 | Montée en taille, plusieurs liens, exploitation en production | Plus tard |

---

## 2. Périmètre de la phase 1

### Inclus
- Connexion aux **flux WebSocket publics** de carnets d'ordres (order books) de plusieurs plateformes.
- Reconstruction et maintien fiable des carnets d'ordres (snapshot + mises à jour, contrôle de séquence / checksum).
- Normalisation des symboles et des devises de cotation.
- Modèle de frais configurable par plateforme.
- Moteur de détection d'opportunités **sur la profondeur réelle du carnet** (pas seulement le meilleur prix).
- **Alertes uniquement via Telegram**, avec anti-spam.
- Historisation des opportunités sous forme d'**intervalle [seuil : différence maximale observée] + durée** (voir 3.5).
- Métriques et supervision (Prometheus/Grafana).
- Mode enregistrement / rejeu des messages bruts pour tester et analyser.
- Environnement Docker complet exécutable en local.

### Exclus (strictement)
- **Aucun passage d'ordre**, aucun code qui envoie un ordre, même désactivé.
- **Aucune clé API privée** nécessaire : la phase 1 n'utilise que des données publiques.
- Aucun transfert de fonds.
- Aucun déploiement sur serveur distant.

---

## 3. Modèle d'arbitrage à implémenter

### 3.1 Principe
L'arbitrage visé est **à inventaire pré-positionné** : on suppose que des fonds sont déjà présents des deux côtés (devise de cotation sur la plateforme d'achat, actif sur la plateforme de vente). Les deux jambes s'exécutent simultanément ; **aucun transfert entre plateformes n'a lieu pendant l'arbitrage** (un transfert prendrait trop de temps). Le rééquilibrage des inventaires est un coût amorti, modélisé par un paramètre.

Le calcul porte sur chaque actif et **chaque paire ordonnée de plateformes (A = achat, B = vente)**, dans les deux sens.

### 3.2 Calcul pour une taille donnée
Pour une quantité `Q` (en unités de l'actif) :

```
prix_achat  = VWAP des asks de A pour remplir Q
prix_vente  = VWAP des bids de B pour remplir Q

coût_achat     = prix_achat × Q × (1 + taker_fee_A)
produit_vente  = prix_vente × Q × (1 − taker_fee_B) × taux_conversion(quote_B → quote_A)
coût_rééquil.  = coût_achat × rebalancing_cost_bps / 10 000

profit_net     = produit_vente − coût_achat − coût_rééquil.
profit_net_bps = profit_net / coût_achat × 10 000
```

- Utiliser les **frais taker** (les deux jambes sont des ordres au marché / agressifs).
- Utiliser `Decimal` (ou des entiers en ticks) pour tous les prix, quantités et frais — **jamais de float** pour les calculs financiers.
- Respecter les contraintes de marché de chaque plateforme (pas de prix, pas de quantité, montant minimum) récupérées via l'API REST publique : une opportunité sous le minimum n'est pas valide.

### 3.3 Différence de référence et taille optimale
- La **différence** d'une opportunité est le `profit_net_bps` calculé pour une **taille de référence** configurable (`reference_trade_size_quote`, ex. 5 000 USDT). C'est cette valeur qui est comparée au seuil et qui sert à construire l'intervalle enregistré (3.5).
- En complément, calculer la **taille maximale rentable** : parcourir simultanément les niveaux asks de A et bids de B tant que le prix marginal de vente net de frais reste supérieur au prix marginal d'achat frais inclus, plafonné par `max_trade_size_quote`. Retourner cette taille et le profit net associé (information affichée dans l'alerte et historisée).

### 3.4 Filtres de fiabilité (anti faux positifs)
Une opportunité n'est valide que si :
- les deux carnets sont **frais** (âge < `max_book_age_ms`, basé sur l'heure de réception locale) ;
- les deux carnets sont **cohérents** (non croisés, séquence/checksum OK, pas en cours de resynchronisation) ;
- la différence reste ≥ seuil pendant au moins `min_persistence_ms` ;
- `profit_net_bps ≥ min_net_profit_bps` **et** `profit_net ≥ min_net_profit_quote`.

### 3.5 Cycle de vie et enregistrement d'une opportunité
Une opportunité est identifiée par `(actif, plateforme_achat, plateforme_vente)`.

- **Début** : premier instant où la différence de référence atteint le seuil (`min_net_profit_bps`).
- **Suivi** : tant qu'elle reste au-dessus du seuil, on met à jour la **différence maximale observée** (et l'instant où elle a été atteinte).
- **Fin** : dernier instant où la différence est au-dessus du seuil. Une interruption plus courte que `close_grace_ms` (ex. 200 ms) ne termine pas l'opportunité, pour éviter de découper une même opportunité en plusieurs morceaux.
- Une opportunité dont la durée est inférieure à `min_persistence_ms` n'est **ni enregistrée ni alertée**.

**Chaque opportunité est enregistrée sous la forme :**

```
intervalle = [seuil : différence maximale observée]   (en bps nets de frais)
durée      = fin − début                              (en millisecondes)
```

Exemple : `BTC | achat MEXC → vente Bybit | [10 bps : 34 bps] | 2 400 ms`.

- Le **seuil** enregistré est celui en vigueur au moment de l'opportunité (il peut changer dans la configuration ; l'historique doit rester juste).
- La différence maximale est **nette de frais** ; on enregistre aussi, pour information, la différence brute (avant frais) au même instant.

---

## 4. Plateformes, actifs et devises

### 4.1 Plateformes (configurables)
Plateformes retenues : **Binance, OKX, Bybit, Bitstamp, Bitfinex, Phemex, MEXC**. Démarrer avec au minimum **5 plateformes activées**.
- Chaque plateforme est activable/désactivable dans la configuration.
- Indique-moi dans le README, pour chacune, la référence de la documentation WebSocket utilisée.
- Points d'attention à vérifier dans la documentation officielle :
  - **Phemex** : certaines valeurs de prix et de quantité peuvent être transmises sous forme d'entiers à facteur d'échelle propre à chaque marché — vérifier et convertir correctement ;
  - **MEXC** : vérifier le format actuel des flux WebSocket spot (l'API a évolué au fil des versions) et les limites d'abonnements par connexion ;
  - pour toutes : limites de connexions et d'abonnements, fréquence de ping exigée.

### 4.2 Actifs et devises de cotation
- Actifs : `BTC`, `ETH`, `SOL` (extensible).
- Devises de cotation possibles : `USDT`, `USDC`, `USD`, `EUR`, `CHF` selon disponibilité sur chaque plateforme.
- Récupérer automatiquement au démarrage la liste des marchés existants (via REST) et ne souscrire qu'aux paires réellement disponibles.

### 4.3 Normalisation des devises
- Regrouper les devises en **familles comparables** (ex. `USD_LIKE` = USD, USDT, USDC ; `EUR` ; `CHF`).
- Les comparaisons **dans la même devise exacte** sont prioritaires.
- Les comparaisons **entre devises d'une même famille** (ex. BTC/USDT vs BTC/USDC) utilisent un **taux de conversion live** (ex. carnet USDC/USDT) et appliquent un **coussin de sécurité** configurable (`cross_quote_buffer_bps`). Ces opportunités sont marquées `cross_quote: true` dans les alertes et la base.
- Comparaisons entre familles différentes (USD vs EUR vs CHF) : désactivées par défaut, activables plus tard.

---

## 5. Architecture technique

### 5.1 Stack
- **Python 3.12+**, `asyncio` + `uvloop`.
- **ccxt** pour les métadonnées de marché (REST) et, en v1, pour les flux WebSocket de carnets (`watch_order_book`, fonctionnalités « pro » incluses dans le paquet ccxt) **derrière une interface interne** `MarketDataConnector`, afin de pouvoir remplacer plus tard un connecteur par une implémentation native (bibliothèque `websockets`) si la latence ou la fiabilité l'exige.
- `pydantic` v2 + `pydantic-settings` (configuration validée), `orjson`, `structlog` (logs JSON).
- `prometheus-client` (métriques), `httpx` (API Telegram).
- PostgreSQL 16 (avec `asyncpg` ou SQLAlchemy 2 async) pour l'historisation.
- Outils : `uv` (dépendances), `ruff`, `mypy`, `pytest`, `pytest-asyncio`.

### 5.2 Structure de projet suggérée
```
projet-arbitrage/
├── docker-compose.yml
├── Dockerfile
├── .env.example
├── Makefile
├── README.md
├── config/
│   ├── config.yaml
│   └── fees.yaml
├── monitoring/
│   ├── prometheus.yml
│   └── grafana/ (datasources + dashboards provisionnés)
├── migrations/
├── scripts/
│   ├── record.py
│   └── replay.py
├── src/arbitrage/
│   ├── __main__.py
│   ├── config.py
│   ├── models.py            # OrderBook, BookLevel, Opportunity, ...
│   ├── connectors/
│   │   ├── base.py          # interface MarketDataConnector
│   │   ├── ccxt_connector.py
│   │   └── native/          # connecteurs natifs éventuels
│   ├── orderbook/
│   ├── normalization/       # symboles, familles de devises, conversion
│   ├── fees.py
│   ├── engine/              # détection, VWAP, taille optimale, cycle de vie
│   ├── alerts/
│   │   └── telegram.py
│   ├── storage/
│   ├── metrics.py
│   └── health.py
└── tests/
    ├── unit/
    ├── integration/
    └── fixtures/            # messages WS enregistrés
```

### 5.3 Flux de données
```
Connecteurs WS ──► Carnets d'ordres normalisés (en mémoire)
                         │  (événement à chaque mise à jour)
                         ▼
                 Moteur de détection (uniquement l'actif concerné, toutes paires de plateformes)
                         │
              ┌──────────┼───────────────┐
              ▼          ▼               ▼
          Telegram  Historisation    Métriques
```
- Le moteur est **piloté par événements** : à chaque mise à jour d'un carnet, il ne recalcule que l'actif concerné.
- L'envoi Telegram et l'écriture en base sont **asynchrones et non bloquants** (files internes) : une lenteur de Telegram ou de PostgreSQL ne doit jamais ralentir la réception des données.

---

## 6. Spécifications détaillées

### 6.1 Connecteurs WebSocket
- Interface commune : `start()`, `stop()`, flux d'événements `OrderBookUpdate` normalisés, état de santé.
- Profondeur configurable (ex. 20 niveaux).
- **Reconnexion automatique** avec backoff exponentiel + jitter, ping/heartbeat, détection des flux muets (aucun message depuis X secondes → reconnexion).
- **Resynchronisation** sur trou de séquence ou checksum invalide ; pendant la resynchro, le carnet est marqué invalide et exclu du calcul.
- Respect des limites de débit (rate limits) REST pour les snapshots.
- Horodatages conservés : heure plateforme (si fournie) et heure de réception locale (monotone + UTC).

### 6.2 Carnet d'ordres
- Structure efficace (bids triés décroissants, asks croissants), `Decimal`.
- Méthodes : meilleur bid/ask, VWAP pour une quantité ou un montant, parcours des niveaux, âge, validité.
- Détection d'un carnet croisé (bid ≥ ask sur la même plateforme) → invalide + resynchro.

### 6.3 Modèle de frais
- Fichier `config/fees.yaml` : pour chaque plateforme, `taker`, `maker`, éventuellement surcharges par marché, avec **URL source** et **date de vérification**.
- Remplis-le à partir des grilles officielles (niveau de volume le plus bas) et marque clairement les valeurs à vérifier.
- **L'application refuse de démarrer** si une plateforme activée n'a pas de frais définis.
- Paramètre `rebalancing_cost_bps` (coût amorti du rééquilibrage des inventaires, frais de retrait inclus).
- Prévoir en phase 2 la récupération des frais réels du compte via l'API authentifiée (interface prête, non implémentée).

### 6.4 Moteur de détection
- Implémente exactement la section 3.
- Pour chaque opportunité, calcule : spread brut, frais par jambe, coût de conversion, coût de rééquilibrage, profit net (montant et bps) à la taille de référence **et** la taille maximale rentable.
- Gère le cycle de vie (début, suivi du maximum, fin avec `close_grace_ms`) décrit en 3.5.
- Doit traiter une mise à jour en **moins de 1 ms** en moyenne pour 3 actifs × 7 plateformes (à mesurer et exposer en métrique).

### 6.5 Alertes — Telegram uniquement
- **Seul canal d'alerte : Telegram** (bot token + chat_id via `.env`). Pas de console, pas de Discord, pas d'e-mail. Les logs applicatifs restent dans les logs Docker, mais ne sont pas des alertes.
- Les messages Telegram sont **rédigés en anglais** (gabarits de messages regroupés dans un seul module).
- L'application refuse de démarrer si `TELEGRAM_BOT_TOKEN` ou `TELEGRAM_CHAT_ID` est absent. Une commande `make telegram-test` envoie un message de test.
- **Deux messages par opportunité** :
  1. à l'**ouverture** (dès que `min_persistence_ms` est atteint) ;
  2. à la **clôture**, avec l'intervalle `[seuil : différence maximale]` et la durée.
- **Anti-spam** : pour une même clé `(actif, achat, vente)`, pas de nouvelle alerte d'ouverture pendant `cooldown_s` après une clôture. Si plusieurs opportunités s'enchaînent pendant ce délai, elles sont quand même toutes enregistrées en base.
- Respecter les limites de débit de l'API Telegram : file d'envoi avec débit limité, et en cas de réponse 429, attendre le délai indiqué (`retry_after`) avant de réessayer. Une panne Telegram ne doit jamais faire tomber le robot.
- Alertes système, également sur Telegram : plateforme déconnectée depuis plus de X secondes, carnet invalide de façon prolongée, démarrage/arrêt du service.
- Format des messages (chiffres fictifs, à titre d'exemple) :

```
🟢 ARB OPEN BTC | net +0.14% | +6.95 USDT on 5,000 USDT (reference size)
BUY   MEXC   BTC/USDT  VWAP 97,000.00  (taker 0.05%)
SELL  Bybit  BTC/USDT  VWAP 97,300.00  (taker 0.10%)
Gross +0.31% | Fees −0.15% | Rebalancing −0.02%
Max profitable size: 0.38 BTC | Book age: 120 ms / 85 ms
Requires: USDT on MEXC, BTC on Bybit
```

```
⚪ ARB CLOSED BTC | MEXC → Bybit
Range: [0.10% : 0.34%] (threshold : max observed, net of fees)
Duration: 2.4 s | Peak at 14:02:31.512 UTC | Max profitable size at peak: 0.52 BTC
```

### 6.6 Historisation (PostgreSQL)
- Table `opportunities` — une ligne par opportunité terminée, construite autour de l'**intervalle et de la durée** :
  - identification : `id`, `asset`, `buy_exchange`, `buy_symbol`, `sell_exchange`, `sell_symbol`, `cross_quote` ;
  - **intervalle** : `threshold_bps` (borne basse = seuil en vigueur) et `max_net_bps` (borne haute = différence nette maximale observée) ; optionnellement exposé aussi sous forme d'une colonne `numrange` PostgreSQL ;
  - **durée** : `started_at`, `ended_at`, `duration_ms` ;
  - contexte du pic : `max_at`, `gross_bps_at_max`, `reference_size_quote`, `max_profitable_size`, `max_profit_quote`, prix VWAP et frais utilisés au pic.
- Table `spread_samples` : échantillonnage **à 1 Hz** de la différence nette de référence par `(actif, achat, vente)`, même sous le seuil, pour analyser la fréquence et l'amplitude réelles des écarts.
- Table `connector_events` : connexions, déconnexions, resynchronisations.
- Migrations versionnées. Politique de rétention configurable pour `spread_samples`.
- Prévoir une requête/vue de synthèse : nombre d'opportunités, durée médiane et maximale, distribution de `max_net_bps`, par actif et par paire de plateformes.

### 6.7 Observabilité
- Endpoint HTTP `/health` (vivant + plateformes connectées) et `/metrics` (Prometheus).
- Métriques : messages reçus par plateforme, latence plateforme → réception, âge des carnets, reconnexions, resynchronisations, temps de calcul du moteur, opportunités en cours, meilleur écart net courant par paire, état de la file Telegram.
- Dashboard Grafana **provisionné en code**.
- Logs JSON structurés, niveau configurable.

### 6.8 Enregistrement et rejeu
- `scripts/record.py` : enregistre les messages bruts WebSocket (fichiers compressés, horodatés).
- `scripts/replay.py` : rejoue ces fichiers dans le moteur à vitesse réelle ou accélérée, sans réseau. Sert aux tests d'intégration et à l'ajustement des seuils. En rejeu, les alertes Telegram sont désactivées par défaut (option pour les activer).

---

## 7. Configuration (exemple)

`config/config.yaml` :
```yaml
app:
  log_level: INFO
  mode: alert_only          # phase 1 : seul mode autorisé

exchanges:
  binance:  { enabled: true }
  okx:      { enabled: true }
  bybit:    { enabled: true }
  phemex:   { enabled: true }
  mexc:     { enabled: true }
  bitstamp: { enabled: true }
  bitfinex: { enabled: false }

assets: [BTC, ETH, SOL]
quotes: [USDT, USDC, USD, EUR, CHF]

quote_families:
  USD_LIKE: { members: [USD, USDT, USDC], reference: USDT, cross_quote_buffer_bps: 5 }
  EUR:      { members: [EUR] }
  CHF:      { members: [CHF] }
cross_family_comparison: false

detection:
  order_book_depth: 20
  max_book_age_ms: 1500
  min_net_profit_bps: 10           # seuil = borne basse de l'intervalle enregistré
  min_net_profit_quote: 5          # en devise de référence
  min_persistence_ms: 300
  close_grace_ms: 200
  reference_trade_size_quote: 5000
  max_trade_size_quote: 50000
  rebalancing_cost_bps: 2

alerts:
  telegram:
    send_on_open: true
    send_on_close: true
    cooldown_s: 60
    max_messages_per_minute: 20
    disconnect_alert_after_s: 30

storage:
  spread_sample_hz: 1
  spread_samples_retention_days: 30
```

Toute la configuration est validée au démarrage (pydantic) ; une erreur de configuration arrête le service avec un message clair. Les secrets (`TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, mot de passe PostgreSQL) ne sont **jamais** dans `config.yaml`, uniquement dans `.env` (ignoré par git).

---

## 8. Docker et exécution en local

- `Dockerfile` multi-étapes, image slim, **utilisateur non-root**, `HEALTHCHECK`.
- `docker-compose.yml` avec les services :
  - `engine` (le robot) ;
  - `postgres` (volume nommé persistant) ;
  - `prometheus` et `grafana` (profil `monitoring`).
- `restart: unless-stopped`, rotation des logs (`json-file`, `max-size`, `max-file`), réseau interne.
- Ports publiés **uniquement sur `127.0.0.1`** (Grafana, Prometheus, `/health`, `/metrics`, PostgreSQL pour consultation).
- Fuseau horaire **UTC** partout. Signaler dans le README que l'horloge de la machine doit être synchronisée (NTP) pour que les mesures de latence soient fiables.
- `.env.example` documenté, `Makefile` : `make up`, `make down`, `make logs`, `make test`, `make record`, `make replay`, `make telegram-test`, `make db-shell`.
- README : prérequis (Docker Engine ou Docker Desktop, plugin compose), création du bot Telegram et récupération du `chat_id`, démarrage, consultation des opportunités en base et dans Grafana.
- Le déploiement sur serveur distant est **hors périmètre** pour l'instant, mais rien dans le code ne doit dépendre de la machine locale (chemins, réseau) afin de pouvoir déployer plus tard la même configuration compose.

---

## 9. Qualité et tests

- Typage complet, `mypy` sans erreur, `ruff` propre.
- **Tests unitaires** :
  - VWAP, taille maximale rentable et profit net sur des carnets construits à la main avec **résultats calculés à la main** ;
  - frais, conversion de devise, coussin cross-quote, coût de rééquilibrage ;
  - filtres (carnet périmé, carnet croisé, persistance insuffisante, montant minimum) ;
  - cycle de vie : calcul correct de l'intervalle `[seuil : max]` et de la durée, effet de `close_grace_ms`, opportunité trop courte non enregistrée ;
  - anti-spam et file Telegram (client Telegram simulé, y compris réponse 429).
- **Tests d'intégration** : rejeu de fixtures de messages réels enregistrés → reconstruction correcte des carnets ; trou de séquence → resynchro ; scénario connu → exactement une opportunité en base avec l'intervalle et la durée attendus, et les deux messages Telegram (ouverture + clôture) envoyés au client simulé.
- Arrêt propre (SIGTERM) : fermeture des WebSocket, clôture et enregistrement des opportunités en cours, vidage des files Telegram et d'écriture.

---

## 10. Phase 2 (décembre 2026 – janvier 2027)

*Section révisée le 2026-12-02 : la phase 2 passe directement aux ordres réels et inclut les transferts automatisés (D27). Révisée le 2026-12-07 : lien `SOL/USDC` entre Bullish et Gate EU (D35), exécution depuis Strasbourg (D36), trading seul d'abord, transferts automatisés dans un second temps (D37). Détail complet : `docs/PHASE2_ROADMAP.md`.*

Composants à implémenter en phase 2 :
- `BalanceProvider` : soldes par plateforme et par devise ;
- `ExecutionGateway` : envoi des deux jambes ;
- `TransferGateway` (second temps, jalon 2.6) : retraits vers l'autre plateforme et suivi jusqu'au crédit du dépôt ;
- `RiskManager` : allocation maximale par plateforme, perte maximale journalière, budget de frais de transfert, **kill switch** ;
- modes `alert_only` → `live`, sans mode `paper` ; seul le propriétaire du projet active les ordres réels et les transferts.

Principes de sécurité : clés API dédiées avec **droit de trading**, puis **droit de retrait** pour les transferts ; liste blanche d'IP limitée à l'IP du serveur ; retraits limités, par la liste blanche d'adresses de chaque plateforme, aux adresses de dépôt de l'autre plateforme ; montants plafonnés par le moteur ; secrets via Docker secrets.

---

## 11. Jalons de livraison

1. **Socle** : structure du projet, configuration validée, logs, Docker/compose, Makefile, CI locale (lint + tests), un premier connecteur (Binance) avec carnets BTC/ETH/SOL et métriques de base.
2. **Multi-plateformes** : connecteurs OKX, Bybit, Phemex, MEXC, Bitstamp (Bitfinex en option), découverte des marchés, normalisation des symboles et familles de devises, conversion live.
3. **Moteur** : frais, VWAP, taille maximale rentable, filtres, cycle de vie avec intervalle `[seuil : max]` et durée, tests unitaires exhaustifs.
4. **Telegram et historisation** : alertes d'ouverture et de clôture, anti-spam, gestion des limites Telegram, PostgreSQL + migrations, vue de synthèse.
5. **Observabilité et outils** : Prometheus, dashboard Grafana, `/health`, enregistrement/rejeu, tests d'intégration.
6. **Documentation** : README complet d'installation et d'utilisation en local, vérification de bout en bout.

---

## 12. Critères d'acceptation

- `make up` démarre l'ensemble en local ; `/health` répond OK ; un message Telegram de démarrage est reçu.
- En moins de 60 s, carnets BTC, ETH et SOL reçus et valides sur au moins 5 plateformes (visible dans les métriques).
- Coupure réseau simulée d'une plateforme → reconnexion automatique, resynchro du carnet, **aucune fausse alerte** pendant l'interruption (carnet exclu tant qu'invalide ou périmé) et une alerte système Telegram si la coupure dépasse le délai configuré.
- Tous les tests unitaires et d'intégration passent (`make test`).
- Le rejeu d'une fixture contenant un écart connu produit exactement une opportunité en base, avec l'intervalle `[seuil : max]` et la durée attendus, ainsi que les deux messages Telegram correspondants.
- Les opportunités et les échantillons d'écart sont consultables en base et dans Grafana.
- Aucun code d'envoi d'ordre ni aucune clé privée de plateforme dans le projet.

---

## 13. À me signaler pendant le développement

- Toute limite d'API publique rencontrée (authentification requise, restrictions géographiques, limites de connexions).
- Les écarts de latence mesurés entre plateformes depuis la machine locale.
- Toute hypothèse que tu as dû faire faute d'information.
