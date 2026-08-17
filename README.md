# Casa Bourse API

API REST Python (FastAPI) pour la **cote publique** de la Bourse de Casablanca (BVC), plus une lecture **factuelle** d’indicateurs techniques sur l’historique local.

Les cours sont en **différé de 15 minutes**. Ce n’est pas le flux officiel temps réel de la CSE, ni un conseil d'investissement, ni un ordre d'achat ou de vente.

**Déploiement production (VPS, systemd)** : voir [DEPLOY.md](DEPLOY.md).

## Installation (développement)

```bash
python -m venv .venv
# Windows
.venv\Scripts\activate
# Linux
source .venv/bin/activate

pip install -r requirements-dev.txt
cp .env.example .env
```

## Lancer en local

```bash
# .env : ENVIRONMENT=development
uvicorn app.main:app --reload --port 8000
```

Docs interactives : http://localhost:8000/docs

## Lancer en production

```bash
pip install -r requirements-prod.txt
# .env : ENVIRONMENT=production
uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1
```

**Pas de `--reload` en production.** Swagger désactivé si `ENVIRONMENT=production`.

## Configuration (.env)

Copier `.env.example` → `.env`. Variables :

| Variable | Défaut | Description |
| --- | --- | --- |
| `ENVIRONMENT` | `development` | `production` désactive `/docs` et `/openapi.json` |
| `CASA_BOURSE_DB_PATH` | `data/cote.db` | Chemin SQLite |
| `CASA_BOURSE_SKIP_SCHEDULER` | `0` | `1` = pas de scrape planifié |
| `LOG_LEVEL` | `INFO` | Niveau de log Python |
| `PORT` | `8000` | Port documenté (systemd) |

## Ce que la page BVC contient vraiment

Cible : [marche-actions-listing](https://www.casablanca-bourse.com/fr/live-market/marche-actions-listing)

1. **Pas de tableau HTML statique.** Le site est une app **Next.js**. Un GET simple reçoit d’abord une page challenge **F5/TSPD** (`/TSPD/?type=18`), sans `__NEXT_DATA__`.
2. Une fois le challenge passé (navigateur réel), la cote est chargée en JSON :
   - `GET /_next/data/{buildId}/fr/live-market/marche-actions-listing.json`
   - widget `bourse_data_listing:marches-actions`
3. Indices : `GET /api/proxy/fr/api/bourse/dashboard/grouped_index_watch`
4. Historique émetteur : `GET /api/proxy/fr/api/bourse_data/instrument_history`

Si le WAF BVC bloque le scraper, l’API bascule sur **WafaBourse** (même cote CSE, différé 15 min).

Rafraîchissement : **toutes les 10 minutes** (cache TTL 10 min).

## Historisation

SQLite (`CASA_BOURSE_DB_PATH`, défaut `data/cote.db`) :

| Table | Grain | Contenu |
| --- | --- | --- |
| `quotes` | snapshot intra-jour | audit de chaque scrape |
| `daily_bars` | 1 ligne / action / séance | barres quotidiennes |
| `indices_historique` | 1 ligne / indice / séance | MASI, MADEX |

Couverture : `GET /health` → `historique.n_seances`.

## Endpoints principaux

```bash
curl http://localhost:8000/health
curl http://localhost:8000/actions
curl http://localhost:8000/actions/IAM
curl http://localhost:8000/actions/IAM/indicateurs
curl http://localhost:8000/actions/IAM/analyse
curl "http://localhost:8000/backtest/IAM?strategie=mm_cross"
curl http://localhost:8000/indices/masi
curl http://localhost:8000/indices/madex   # 503 si fallback WafaBourse seul
```

## Tests

```bash
# Windows
set CASA_BOURSE_SKIP_SCHEDULER=1
# Linux
export CASA_BOURSE_SKIP_SCHEDULER=1
pytest -q
```

## Limites et avertissements

- **Ceci n’est pas un conseil en investissement.**
- Backtests **rétrospectifs** — ne garantissent rien pour l’avenir.
- **MADEX** indisponible via fallback WafaBourse (503 explicite).
- Cote **différée 15 min**, usage **personnel / éducatif**.
- Respecter les CGU de [casablanca-bourse.com](https://www.casablanca-bourse.com) et WafaBourse.
