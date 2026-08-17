# Déploiement production — VM Azure Ubuntu 24.04 (B1s, 1 GB RAM)

Déploiement **sans Docker** : venv Python + systemd + nginx.

Utilisateur recommandé : **`casabourse`** (non-root).  
Chemin projet : **`/home/casabourse/casa-bourse-api`**.  
Base SQLite : **`/home/casabourse/casa-bourse-api/data/cote.db`**.

## Prérequis RAM

- 1 worker uvicorn uniquement (`--workers 1`)
- `requirements-prod.txt` utilise `uvicorn` (sans `[standard]`) pour limiter la RAM
- Prévoir ~300–500 MB pour l'app ; laisser de la marge pour nginx + OS sur 1 GB

---

## 1. Mise à jour système

```bash
sudo apt update && sudo apt upgrade -y
```

## 2. Paquets

```bash
sudo apt install -y python3 python3-venv python3-pip git nginx ufw
python3 --version   # viser 3.11+
```

## 3. Utilisateur et répertoire

```bash
sudo adduser --disabled-password --gecos "" casabourse
sudo mkdir -p /home/casabourse/casa-bourse-api
sudo chown -R casabourse:casabourse /home/casabourse/casa-bourse-api
```

Transférer le code (git clone ou scp/rsync) dans `/home/casabourse/casa-bourse-api`.

## 4. Environnement Python

```bash
sudo -u casabourse bash -lc '
  cd /home/casabourse/casa-bourse-api
  python3 -m venv venv
  ./venv/bin/pip install --upgrade pip
  ./venv/bin/pip install -r requirements-prod.txt
'
```

## 5. Configuration `.env`

```bash
sudo -u casabourse cp /home/casabourse/casa-bourse-api/.env.example /home/casabourse/casa-bourse-api/.env
sudo -u casabourse nano /home/casabourse/casa-bourse-api/.env
```

Exemple production :

```env
ENVIRONMENT=production
CASA_BOURSE_DB_PATH=/home/casabourse/casa-bourse-api/data/cote.db
CASA_BOURSE_SKIP_SCHEDULER=0
LOG_LEVEL=INFO
PORT=8000
```

Créer le dossier data :

```bash
sudo -u casabourse mkdir -p /home/casabourse/casa-bourse-api/data
```

## 6. Service systemd

```bash
sudo cp /home/casabourse/casa-bourse-api/deploy/casa-bourse-api.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable casa-bourse-api
sudo systemctl start casa-bourse-api
sudo systemctl status casa-bourse-api
```

Commande exécutée par systemd :

```bash
/home/casabourse/casa-bourse-api/venv/bin/uvicorn app.main:app \
  --host 0.0.0.0 --port 8000 --workers 1
```

**Pas de `--reload`.**

## 7. Vérification locale

```bash
curl -s http://127.0.0.1:8000/health | jq .
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8000/docs
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8000/openapi.json
```

En production : `/docs` et `/openapi.json` doivent renvoyer **404**.

Journal :

```bash
sudo journalctl -u casa-bourse-api -f
```

## 8. nginx (reverse proxy)

```bash
sudo tee /etc/nginx/sites-available/casa-bourse-api <<'EOF'
server {
    listen 80;
    server_name _;

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
EOF

sudo ln -sf /etc/nginx/sites-available/casa-bourse-api /etc/nginx/sites-enabled/
sudo rm -f /etc/nginx/sites-enabled/default
sudo nginx -t && sudo systemctl reload nginx
```

Test :

```bash
curl -s http://127.0.0.1/health
```

## 9. Pare-feu UFW

```bash
sudo ufw allow OpenSSH
sudo ufw allow 80/tcp
sudo ufw allow 443/tcp
sudo ufw enable
sudo ufw status
```

## 10. HTTPS (optionnel, si nom de domaine)

```bash
sudo apt install -y certbot python3-certbot-nginx
sudo certbot --nginx -d votre-domaine.example
```

---

## Persistance SQLite

| Élément | Chemin |
| --- | --- |
| Base active | `/home/casabourse/casa-bourse-api/data/cote.db` |
| Backups | `/home/casabourse/casa-bourse-api/backups/` |

La base est créée au premier scrape. Ne pas la committer (`.gitignore`).

## Sauvegarde automatique

```bash
chmod +x /home/casabourse/casa-bourse-api/deploy/backup.sh
sudo -u casabourse crontab -e
```

Ajouter (tous les jours à 16h00, après la clôture) :

```cron
0 16 * * * CASA_BOURSE_APP_DIR=/home/casabourse/casa-bourse-api /home/casabourse/casa-bourse-api/deploy/backup.sh >> /home/casabourse/casa-bourse-api/backups/backup.log 2>&1
```

Variables optionnelles pour `backup.sh` :

- `CASA_BOURSE_DB_PATH`
- `CASA_BOURSE_BACKUP_DIR`
- `CASA_BOURSE_BACKUP_RETAIN_DAYS` (défaut 14)

---

## Développement local (Swagger)

```bash
cp .env.example .env
# ENVIRONMENT=development dans .env
./venv/bin/uvicorn app.main:app --reload --port 8000
```

Docs : http://localhost:8000/docs

## Production vs développement

| Variable | Dev | Prod |
| --- | --- | --- |
| `ENVIRONMENT` | `development` | `production` |
| `/docs` | ✅ | ❌ (404) |
| `/openapi.json` | ✅ | ❌ (404) |
| `/` | → `/docs` | → `/health` |

## MADEX et fallback WafaBourse

- **MASI** : disponible via WafaBourse (fallback habituel).
- **MADEX** : souvent **indisponible** quand seul WafaBourse répond → `GET /indices/madex` renvoie **503** avec un message explicite.

## Mise à jour de l'application

```bash
sudo systemctl stop casa-bourse-api
sudo -u casabourse bash -lc '
  cd /home/casabourse/casa-bourse-api
  git pull
  ./venv/bin/pip install -r requirements-prod.txt
'
sudo systemctl start casa-bourse-api
```
