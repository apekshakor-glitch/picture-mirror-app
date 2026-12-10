# DaRI AI Picture Mirror — Intern Onboarding, Development & Deployment Guide

Welcome to **DaRI AI Picture Mirror** (`dariai.in` / `gaming.dariai.in`). This guide is the complete handover reference for running the project locally, developing features safely, running tests, and deploying updates to production on AWS ECS Fargate.

---

## 1. Architecture & Repository Overview

### System Architecture
```text
Browser (www/)
   │
   ▼  HTTPS (https://dariai.in / https://gaming.dariai.in)
AWS Application Load Balancer
   │
   ▼  Port 8000
ECS Fargate Container (FastAPI + Uvicorn + StaticFiles)
   ├──► OpenAI API (Server-side proxy via /api/ai/chat & /api/ai/images)
   ├──► AWS RDS PostgreSQL (Users, Tournaments, Settings, Challenges)
   └──► Amazon S3 (Challenge images & 24h reuse archive)
```

### Repository Map
```text
dariai-picture-mirror/
├── app/
│   ├── main.py                     # FastAPI app factory, CORS, cache headers, static mount
│   ├── core/
│   │   ├── config.py               # Pydantic settings (.env loader & DB URI builder)
│   │   └── logging.py              # Structured logging with secret redaction
│   ├── db/
│   │   ├── base.py                 # SQLAlchemy DeclarativeBase
│   │   └── session.py              # SQLAlchemy engine, SessionLocal, get_db, readiness ping
│   ├── models/                     # SQLAlchemy ORM models (Player, AppSetting, Challenge, etc.)
│   ├── schemas/                    # Pydantic request/response schemas
│   ├── services/                   # Business logic (auth_service, s3_service, tournament_stats)
│   └── api/routes/
│       ├── ai.py                   # /api/ai/chat & /api/ai/images server-side OpenAI proxy
│       ├── auth.py                 # Google OAuth, email login/signup, /api/key management
│       ├── challenges.py           # /api/challenges S3 upload, fetch, 24h reuse lifecycle
│       ├── health.py               # /health, /health/ready, /health/s3
│       ├── pictures.py             # /api/v1/pictures placeholder routes
│       ├── players.py              # /api/players profiles, events, admin role updates
│       └── tournaments.py          # /api/tournaments lobby, brackets, match referee, redaction
├── alembic/
│   ├── env.py                      # Reads SQLAlchemy URI from app.core.config.get_settings()
│   └── versions/                   # Database migrations (001_initial..., 002_game_schema)
├── www/                            # Frontend web app (served directly by FastAPI at /)
│   ├── index.html                  # Main HTML shell (holds ?v= cache-buster for app.js)
│   ├── app.js                      # All frontend game modes, tournament UI, auth, API calls
│   ├── style.css                   # Stylesheet
│   ├── mobile-adapter.js           # Mobile layout helpers
│   └── challenges.html             # Challenge viewer page
├── tests/                          # Offline pytest test suite (mocked DB/S3/HTTP)
├── ecs/
│   ├── task-definition.json        # ECS Fargate task template (<AWS_ACCOUNT_ID> placeholder)
│   └── iam-task-role-policy.json   # S3 permissions for the ECS task role
├── scripts/                        # PowerShell deployment & diagnostic scripts
├── Dockerfile                      # Python 3.12-slim non-root container (port 8000)
├── entrypoint.sh                   # Runs `alembic upgrade head` (when DB_HOST set) + uvicorn
├── requirements.txt                # Pinned Python dependencies
├── .env.example                    # Template for local environment variables
├── .dockerignore                   # Excludes .env, .git, tests/, .venv from container images
└── .gitignore                      # Prevents committing .env, credentials, caches
```

---

## 2. Prerequisites

Install these tools on your development machine:
1. **Python 3.12 or 3.13** (`python --version`)
2. **Git** (`git --version`)
3. **Node.js** (`node --version`) — used for fast JS syntax validation (`node --check www/app.js`)
4. **Docker Desktop** (`docker --version`) — needed for running a local PostgreSQL container and building ECS deployment images
5. **AWS CLI v2** (`aws --version`) — needed only when interacting with AWS ECR/ECS/S3

---

## 3. Running the Project Locally (First-Time Setup)

### Step 1: Clone & Create a Virtual Environment
```powershell
git clone https://github.com/apekshakor-glitch/picture-mirror-app.git
cd picture-mirror-app

# Windows PowerShell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
```
*(If PowerShell blocks script execution, run `Set-ExecutionPolicy -ExecutionPolicy RemoteSigned -Scope CurrentUser` once.)*

On macOS / Linux:
```bash
python3 -m venv .venv
source .venv/bin/activate
```

### Step 2: Install Python Dependencies
```powershell
python -m pip install --upgrade pip
pip install -r requirements.txt
```

### Step 3: Start a Local PostgreSQL Database
> **Important:** The default `DB_HOST` in `.env.example` points to the AWS RDS instance (`dariai-picture-mirror-dev.c7em0as8esn6.ap-south-2.rds.amazonaws.com`), which sits inside a private AWS VPC and **cannot be reached directly from your laptop** without a VPN or SSM bastion tunnel.

For local development, start a local Postgres container with Docker:
```powershell
docker run -d `
  --name dariai-local-postgres `
  -e POSTGRES_USER=postgres `
  -e POSTGRES_PASSWORD=postgres `
  -e POSTGRES_DB=postgres `
  -p 5432:5432 `
  postgres:16
```

### Step 4: Configure `.env`
Copy `.env.example` to `.env` (**never commit `.env`**):
```powershell
copy .env.example .env
```
Update `.env` for local development:
```ini
APP_ENV=development
APP_HOST=0.0.0.0
APP_PORT=8000
LOG_LEVEL=INFO

# Local PostgreSQL (matches the Docker container above)
DB_HOST=localhost
DB_PORT=5432
DB_NAME=postgres
DB_USER=postgres
DB_PASSWORD=postgres

# Optional: fallback OpenAI key for local testing (or set via Admin Settings UI)
OPENAI_API_KEY=sk-...

# AWS / S3 (only needed if testing live S3 uploads locally)
AWS_REGION=ap-south-2
S3_BUCKET_NAME=dari-ai-picture-mirror-dev

# Allowed browser origins
CORS_ORIGINS=http://localhost:8000,http://127.0.0.1:8000

# Google OAuth (get dev credentials from team lead if testing Google Sign-In)
GOOGLE_CLIENT_ID=your_google_client_id_here.apps.googleusercontent.com
GOOGLE_CLIENT_SECRET=your_google_client_secret_here
```

### Step 5: Run Database Migrations
Apply Alembic migrations to your local database:
```powershell
python -m alembic upgrade head
```

### Step 6: Start the FastAPI Server
```powershell
uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
```

Open in your browser:
- **Game UI:** http://localhost:8000/
- **Swagger API Docs:** http://localhost:8000/docs
- **Health Check:** http://localhost:8000/health
- **DB Readiness:** http://localhost:8000/health/ready

### Becoming a Local Admin
All newly signed-up accounts automatically receive `role = "participant"` (enforced on the backend in `app/api/routes/auth.py` and `app/api/routes/players.py`). To grant yourself admin access in your **local** database for testing Admin Settings or Tournament management:
```powershell
docker exec -it dariai-local-postgres psql -U postgres -d postgres -c "UPDATE players SET role='admin' WHERE email='your-email@example.com';"
```

---

## 4. Key Design Patterns & Rules for Developers

Before editing code, keep these architectural rules in mind:

### A. Never Call OpenAI Directly from the Browser
- The frontend (`www/app.js`) **must always** route AI requests through the FastAPI backend:
  - Chat / prompt generation / vision scoring: `POST /api/ai/chat`
  - Image generation: `POST /api/ai/images`
- Calling `https://api.openai.com` from browser JavaScript causes CORS failures and exposes the API key.
- `GET /api/key` intentionally returns `"api_key": "server-managed"` — never return the raw secret key to clients.
- On the server (`resolve_openai_api_key` in `app/api/routes/ai.py`), the OpenAI key is resolved from:
  1. PostgreSQL `app_settings` row (`key = "openai_api_key"`), saved via Admin Settings (`POST /api/key`).
  2. Fallback to the `OPENAI_API_KEY` environment variable.

### B. Anti-Cheat Rules (Never Leak Hidden Prompts)
- **Never** pass `hiddenPrompt` or `cleanPrompt` to `console.log`, `console.warn`, or client-side GET URLs whose failed network logs print the prompt in DevTools Console.
- In tournament matches (`app/api/routes/tournaments.py`), `GET /api/tournaments/{id}/matches/{match_id}` and `GET /api/tournaments/{id}` pass subrounds through `_redact_active_match_prompts()`, clearing `hiddenPrompt` while `sub.status != "done"`. Preserve this behavior when modifying tournament endpoints.

### C. Frontend Cache Busting (`www/index.html`)
- `app/main.py` disables caching on `/` and `/index.html`, while browsers and CDNs cache `app.js`.
- Whenever you modify `www/app.js`, **always bump the version query parameter** in `www/index.html` (e.g. `<script src="app.js?v=YYYYMMDD_01"></script>`).

### D. Database Schema Changes
1. Add or update SQLAlchemy models under `app/models/`.
2. Ensure any new model is imported in `app/models/__init__.py` so Alembic detects it.
3. Generate a migration: `python -m alembic revision --autogenerate -m "describe change"`.
4. Preview SQL safely: `python -m alembic upgrade head --sql`.
5. Apply locally: `python -m alembic upgrade head`.
   *(In production ECS, `entrypoint.sh` automatically runs `alembic upgrade head` on container startup.)*

---

## 5. Verification Before Every Commit

Always run both checks before committing or deploying:

```powershell
# 1. Verify frontend JavaScript syntax (catches missing braces / syntax errors)
node --check www/app.js

# 2. Run the offline pytest suite (mocked DB, S3, and OpenAI HTTP client)
python -m pytest -v
```

### Running the Full Container Locally (Pre-Deploy Smoke Test)
```powershell
docker build -t dariai-picture-mirror:local .
docker run --rm -p 8000:8000 --env-file .env --name dariai-local-app dariai-picture-mirror:local
```
Verify at http://localhost:8000/health.

---

## 6. Production Deployment (AWS ECR & ECS Fargate)

Production runs on **AWS ECS Fargate** in region **`ap-south-2` (Hyderabad)**:
- **AWS Account ID:** `568199007541`
- **ECR Repository:** `568199007541.dkr.ecr.ap-south-2.amazonaws.com/dariai-picture-mirror:latest`
- **ECS Cluster:** `DariAi-cluster-dev`
- **ECS Service:** `dariai-picture-mirror-service`
- **S3 Bucket:** `dari-ai-picture-mirror-dev`
- **Live Domains:** `https://dariai.in` and `https://gaming.dariai.in`

### Standard Deployment Workflow

#### 1. Verify, Commit, and Push Code to GitHub
```powershell
node --check www/app.js
python -m pytest -v
git status
git add <changed-files>
git commit -m "Clear description of change"
git push origin main
```
*(Double-check `git status` so `.env` or untracked scratch files are never committed.)*

#### 2. Log into Amazon ECR
```powershell
aws ecr get-login-password --region ap-south-2 | docker login --username AWS --password-stdin 568199007541.dkr.ecr.ap-south-2.amazonaws.com
```
*(Note: Ensure your AWS CLI profile has permissions for `ecr`, `ecs`, and `logs` — configure via `aws configure` or `aws login`.)*

#### 3. Build for `linux/amd64` and Push to ECR
> **Important:** ECS Fargate runs on `linux/amd64`. Always pass `--platform linux/amd64` (especially on Apple Silicon or multi-arch Docker Desktop setups).

```powershell
docker buildx build --platform linux/amd64 -t 568199007541.dkr.ecr.ap-south-2.amazonaws.com/dariai-picture-mirror:latest --load .
docker push 568199007541.dkr.ecr.ap-south-2.amazonaws.com/dariai-picture-mirror:latest
```

#### 4. Force New ECS Deployment & Wait for Stability
```powershell
aws ecs update-service `
  --cluster DariAi-cluster-dev `
  --service dariai-picture-mirror-service `
  --force-new-deployment `
  --region ap-south-2

aws ecs wait services-stable `
  --cluster DariAi-cluster-dev `
  --services dariai-picture-mirror-service `
  --region ap-south-2
```

*(If you modified environment variables, IAM roles, CPU/memory, or Secrets Manager bindings in `ecs/task-definition.json`, run `.\scripts\update_and_deploy.ps1` or `.\scripts\deploy_ecs.ps1 -AwsAccountId "568199007541"` so a new Task Definition revision is registered before updating the service.)*

#### 5. Post-Deploy Verification Checklist
```powershell
# Health check
Invoke-RestMethod https://dariai.in/health

# Confirm new frontend cache-buster version is served
(Invoke-WebRequest https://dariai.in/ -UseBasicParsing).Content -match 'app\.js\?v='

# Confirm key status (should return has_key: true and "server-managed")
Invoke-RestMethod https://dariai.in/api/key
```
Also inspect ECS task status with:
```powershell
.\scripts\check_deployment.ps1
```
And check container logs in AWS CloudWatch under log group `/ecs/dariai-picture-mirror` (`ap-south-2`).

---

## 7. Updating Production Secrets & OpenAI API Keys

- **Database Password (`DB_PASSWORD`):** Managed in AWS Secrets Manager (`dariai/rds/password-*`) referenced in `ecs/task-definition.json`. Never hardcode it in code or `task-definition.json`.
- **OpenAI API Key:**
  - Editing your local `.env` **does not** affect production (`.dockerignore` excludes `.env`).
  - To rotate the OpenAI API key on the live site without redeploying: sign in as an **Admin** on `https://dariai.in` / `https://gaming.dariai.in`, open **Settings**, and save the new `sk-...` key. It saves directly into PostgreSQL `app_settings` and takes effect immediately.

---

## 8. Troubleshooting Common Issues

| Symptom | Cause | Fix |
|---|---|---|
| `node --check www/app.js` fails with `'}' expected` | Unclosed block or brace typo in `www/app.js` | Fix syntax at the reported line before pushing/deploying. |
| Browser still runs old JS after ECS deploy | Cached `app.js` | Bump `?v=YYYYMMDD_XX` in `www/index.html`, rebuild & redeploy. |
| Live `/api/ai/chat` or `/api/ai/images` returns `401 invalid_api_key` | Expired/invalid key stored in production `app_settings` | Update the OpenAI key in live Admin **Settings** UI (not local `.env`). |
| Local `uvicorn` / `alembic` hangs or times out connecting to DB | `.env` still points to private AWS RDS host | Point `DB_HOST=localhost` to local Docker Postgres, or tunnel via SSM. |
| ECS task fails on startup with `exec format error` | Docker image built for ARM instead of x86_64 | Rebuild with `docker buildx build --platform linux/amd64 ... --load .`. |
| `docker login` to ECR fails on Windows credential helper | Windows Docker credential helper stub issue | Run `.\scripts\refresh_ecr_auth.ps1` or use `.\scripts\deploy_ecs.ps1`. |
