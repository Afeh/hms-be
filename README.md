# hms-be

Backend for the hospital management system: FastAPI modular monolith plus a Celery
worker over MongoDB. The design, data model and endpoint contract are in
[docs/Backend Plan and API Refrence.md](docs/Backend%20Plan%20and%20API%20Refrence.md).

## Stack

Python 3.12, FastAPI, Pydantic v2, Motor (async PyMongo), Celery + Redis, uv for
dependency management, ruff and `mypy --strict` for checks.

## Setup

```bash
uv sync                      # creates .venv from uv.lock
cp .env.example .env         # optional; every value has a local default
```

MongoDB must run as a single-node replica set because multi-document transactions
are required (patient merge, versioned entries, ID counters). Redis is needed for
the worker, the session cache and rate limits.

Start the project-local replica set on port 27018 (the MongoDB Windows service on
27017 is standalone and cannot run transactions):

```bash
mkdir -p .mongo/data
"/c/Program Files/MongoDB/Server/9.0/bin/mongod.exe" \
  --replSet rs0 --port 27018 --bind_ip 127.0.0.1 \
  --dbpath "$(cygpath -w "$PWD/.mongo/data")" \
  --logpath "$(cygpath -w "$PWD/.mongo/mongod.log")" &
```

The first time only, initiate the set:

```bash
uv run python - <<'PY'
from pymongo import MongoClient

client = MongoClient("mongodb://127.0.0.1:27018/?directConnection=true")
client.admin.command(
    "replSetInitiate",
    {"_id": "rs0", "members": [{"_id": 0, "host": "127.0.0.1:27018"}]},
)
print(client.admin.command("hello")["isWritablePrimary"])
PY
```

The data directory is `.mongo/` (gitignored). Stop it with Ctrl-C in the terminal
that started it, or `taskkill //PID <pid> //F`.

Redis has no native Windows build in this setup, so use the `redis-server` that
is already installed in WSL Ubuntu. WSL shuts the distro down when idle, which
stops Redis too, so keep the VM alive with `sleep infinity`:

```bash
wsl -d Ubuntu -u root --exec bash -c "service redis-server start; exec sleep infinity"
```

Verify both dependencies (expected: `"status":"ok"`):

```bash
wsl -d Ubuntu -e redis-cli ping            # PONG
curl -s http://127.0.0.1:8000/api/v1/health/ready
```

If you use a different Redis (Docker, Memurai, etc.), point `REDIS_URL` in `.env`
at it instead.

## Run

```bash
uv run uvicorn app.main:app --reload          # API on http://127.0.0.1:8000
uv run celery -A app.worker worker -l info    # worker
uv run celery -A app.worker beat -l info      # scheduled queues
```
- The OpenAPI contract (`openapi.json` at the repo root) is generated from the
  installed routes, so commit it and regenerate it with
  `uv run python scripts/export_openapi.py` whenever a route changes.

## Browser sessions (cookies)

`POST /api/v1/auth/login` returns the token pair in JSON and also sets two
HttpOnly cookies: `hms_access_token` and `hms_refresh_token`. Authenticated
routes accept either `Authorization: Bearer <token>` or the access cookie, so a
browser client can omit the header entirely.

- `POST /api/v1/auth/refresh` rotates the pair using the refresh cookie and
  replaces both cookies. Non-browser clients may send
  `{"refresh_token": "rt_..."}` in the body instead.
- `POST /api/v1/auth/logout` revokes the session when it can identify one and
  expires both cookies.
- The refresh cookie is capped by the session's absolute lifetime (8 hours by
  default), not just the 30-day refresh-token TTL.

Cookie settings:

```bash
# AUTH_COOKIE_SECURE=true            # default: off locally, on in staging/production
AUTH_COOKIE_SAMESITE=lax             # access cookie
# AUTH_REFRESH_COOKIE_SAMESITE=none  # default: none where Secure is on, else lax
# AUTH_COOKIE_DOMAIN=
```

For a browser frontend, enable CORS credentials on the server and send requests
with `credentials: "include"` (fetch) or `withCredentials: true` (Axios). With
`SameSite=None`, HTTPS and `AUTH_COOKIE_SECURE=true` are required.

The access cookie stays `SameSite=Lax`; the refresh cookie defaults to
`SameSite=None` whenever cookies are Secure, because a frontend served from a
different site (for example Vercel app + Fly API) otherwise loses the cookie on
every refresh call and the browser session ends when the access token expires.
Browsers that block third-party cookies entirely still drop it, so a frontend and
API on the same registrable domain (or a same-origin `/api` proxy) is the durable
setup.

## Seeding (local development)

Apply migrations and seed initial tenants for local development and login:

```bash
uv run mgm migrate               # applies database migrations
uv run python scripts/seed.py    # seeds acme and beta tenants with admin identities
```

The seed script is idempotent and safe to run repeatedly. It creates:
- Two tenants: `Acme Hospital` (slug: `acme`, America/New_York) and `Beta Clinic` (slug: `beta`, Europe/London)
- Default tenant configurations and five role templates per tenant
- Hospital Administrator identities: `admin@acme.example` and `admin@beta.example`
- One login per person, all with password `Password123!` and MFA disabled. Roles are
  shared permissions; the account identifies the person.

To create only the platform superuser and add hospitals through the platform API,
run migrations first, then use the dedicated seed mode. Do not run
`scripts/seed.py` for this flow; it creates the Acme and Beta demo tenants:

```bash
uv run mgm migrate
uv run python scripts/seed_platform.py --superuser-only \
  --email admin@example.com --given Your --family Name
```

The script generates and prints a password once if `--password` is omitted; save
it securely. Configure `.env` with the target `MONGODB_URI` and
`MONGODB_DATABASE` before running either command. Start the API, log in to the
platform realm, then create a tenant (the `admin` field is optional):

```powershell
$login = Invoke-RestMethod -Method Post `
  -Uri http://127.0.0.1:8000/api/v1/platform/auth/login `
  -ContentType application/json `
  -Body (@{ email = "admin@example.com"; password = "<saved-password>" } | ConvertTo-Json)
$token = $login.data.access_token

$tenant = Invoke-RestMethod -Method Post `
  -Uri http://127.0.0.1:8000/api/v1/platform/tenants `
  -Headers @{ Authorization = "Bearer $token" } `
  -ContentType application/json `
  -Body (@{
    name = "Example Hospital"
    slug = "example-hospital"
    code = "EXH"
    country = "NG"
    timezone = "Africa/Lagos"
    plan = "starter"
  } | ConvertTo-Json)
$tenant.data.tenant.id
```

To provision a hospital administrator at the same time, include an `admin` object
with `email`, `name` (`given` and `family`), `role_key: "hospital_admin"` and a
password of at least 12 characters in the tenant request. The generated platform
superuser is not automatically a hospital member in `--superuser-only` mode.

| Person | Email | Role |
| --- | --- | --- |
| Maya Chen | `maya.chen@acme.example` | Doctor |
| James Okafor | `james.okafor@acme.example` | Doctor |
| Daniel Osei | `daniel.osei@acme.example` | Nurse |
| Grace Mensah | `grace.mensah@acme.example` | Nurse |
| Aisha Bello | `aisha.bello@acme.example` | Nurse |
| Priya Nair | `priya.nair@acme.example` | Records Clerk |
| Samuel Adeyemi | `samuel.adeyemi@acme.example` | Medical Director |
| Amelia Hart | `amelia.hart@beta.example` | Doctor |
| Ethan Cross | `ethan.cross@beta.example` | Doctor |
| Noah Bennett | `noah.bennett@beta.example` | Nurse |
| Isla Morgan | `isla.morgan@beta.example` | Nurse |
| Sofia Reyes | `sofia.reyes@beta.example` | Records Clerk |
| Liam Foster | `liam.foster@beta.example` | Medical Director |

Docs are at `/docs`, the schema at `/openapi.json`, and the probes at
`/api/v1/health/live` and `/api/v1/health/ready`.

## Migrations

Migrations are versioned, forward-only Python scripts in `migrations/`, applied by
the `mgm` runner against the database in `Settings`: no second env file, no
at-startup index build.

```bash
uv run mgm new add_patient_indexes    # creates migrations/0002_add_patient_indexes.py
uv run mgm migrate                    # applies every pending revision
```

A schema change ships as a migration plus the matching Pydantic model change in
the same pull request; a wrong migration is corrected by a new revision, not a
rollback. Every migration runs inside `run_as_system`, and the applied revision
and reason are logged and stored in the `_migrations` collection.

## Visit images (Cloudflare R2)

Visit images are uploaded through the API to a private R2 bucket. The API accepts
one `multipart/form-data` request, stores the image and creates its metadata; reads
use short-lived presigned download URLs.

1. Create a private R2 bucket (for example `hms-documents`).
2. Create an R2 API token with **Object Read & Write** for that bucket.
3. Set the values in `.env`:

```bash
STORAGE_ENDPOINT=https://<ACCOUNT_ID>.r2.cloudflarestorage.com
STORAGE_BUCKET=hms-documents
STORAGE_ACCESS_KEY=<R2_ACCESS_KEY_ID>
STORAGE_SECRET_KEY=<R2_SECRET_ACCESS_KEY>
STORAGE_REGION=auto
```

No bucket CORS rule is needed for uploads. If the frontend fetches presigned
download URLs with JavaScript or draws them to a canvas, allow `GET` from the
frontend origin.

The upload flow is:

1. `POST /api/v1/visits/{visit_id}/attachments` with `file` and optional `caption`
   as multipart form fields. The API validates the type and size, uploads the
   object to R2 and returns the stored attachment metadata.
2. `GET /api/v1/visits/{visit_id}/attachments` lists images with short-lived
   download URLs. Use `GET .../{attachment_id}/url` to refresh an expired one.

```bash
curl -X POST \
  -H "Authorization: Bearer $ACCESS_TOKEN" \
  -F "file=@./wound-left-arm.jpg;type=image/jpeg" \
  -F "caption=Wound on left forearm" \
  "$API/api/v1/visits/$VISIT_ID/attachments"
```

Accepted types are JPEG, PNG, WebP and HEIC, up to 10 MiB by default. The tenant
is part of every object key (`t/{tenant_id}/patients/...`) and the bucket must stay
private. Uploading and reading require `document:capture` and `document:read`;
images can only be added while the visit is open.

## Checks

```bash
uv run ruff format .
uv run ruff check .
uv run mypy
uv run lint-imports
uv run pytest
MONGODB_URI='mongodb://127.0.0.1:27018/?replicaSet=rs0' uv run pytest -m integration
```

`lint-imports` enforces that nothing outside `app/db/` imports the MongoDB driver:
the tenancy guard cannot be bypassed by grabbing a collection.

## Layout

```
app/
  main.py                FastAPI app and uvicorn bootstrap
  worker.py              Celery app and the TenantTask base class
  api/
    deps.py              request-scoped resources
    routing.py           the router that applies the envelope
    v1/
      router.py          mounts every route module under the prefix
      routes/            one module per resource
  core/
    config.py            pydantic-settings env schema
    context.py           contextvars tenant/user context
    errors.py            exception handlers that emit the envelope
    logging.py           JSON logs with request and tenant IDs
    middleware.py        request ID and context
  db/
    tenancy.py           tenant guard, document base, system context
    repository.py        TenantRepository CRUD primitives
    client.py            connection registry
    cache.py             Redis client factory
  models/                stored document shapes
  schemas/               request and response bodies
  services/              business logic
  utils/                 small helpers (cursors)
  templates/             email and document templates
docs/                    design, API reference and issue tickets
tests/
```

Every route returns the four-key envelope (`status`, `status_code`, `message`,
`data`) and takes its success message from the route declaration:

```python
@router.get("/live")
@response_message("API is live")
async def live() -> dict[str, LiveHealth]: ...
```

## Next

Work is broken into tickets in [docs/issues/](docs/issues/README.md), starting
with M0 foundations and M1 tenancy and identity. Authentication, permissions and
the tenant-config module are M1 in the plan;
until then the request context carries a request ID but no tenant, and
`TenantCollection` refuses to run.
