# BuiltByNicko AI

## Run locally

From this directory, use Python 3.11–3.14.

```sh
python3 -m venv .venv
. .venv/bin/activate
pip install .
cp .env.example .env
uvicorn app.main:app --no-proxy-headers --no-access-log
python -m unittest discover -s tests
```

In `frontend`, run `npm ci` and `npm run start`. The default AI URL is
`http://localhost:8000`. Set `VITE_AI_API_URL` at frontend build time for another
origin and add the frontend origin to `AI_ORIGINS`. Visit `/ai`, `/schedule`,
or `/inquiry` directly. Demo mode reads the public knowledge base when present and simulates
working-hour slots. Demo submissions do not retain contact details or call
calendar, verification, or email providers.

## Public knowledge and model

Supply the reviewed public knowledge file at `data/knowledge_base.json`.
The loader supports the portfolio export and the `documents` format shown in
`data/demo_knowledge.json`. For the portfolio export it indexes profile,
technology experience, employment, projects, education, and FAQ records.
Each document needs a stable slug
`id`, `category`, `title`, `text`, and `source`. Optional fields are
`url`, `project`, `technologies`, `employer`, and `updated` (ISO date).
Keep each record to a single topic and preserve relevant employment and project
relationships in its metadata and text. Split longer records at topic
boundaries. Review the text for private contact details, compensation,
confidential projects, and unpublished employment records before ingestion.

```sh
python -m app.knowledge --check
# Set AI_DEMO=false and OPENAI_API_KEY in .env.
python -m app.knowledge
```

The importer uses only the fixed public filename and hashes records with
the embedding model name. SQLite stores persistent vectors and metadata.
Retrieval ranks by cosine similarity and boosts exact title, employer,
project, and technology matches. This linear scan is sized for a small public
portfolio. Re-run ingestion after edits or an embedding model change.
Live mode requires OpenAI credentials and a populated index. Check access to
the configured models on the deployment account. Live startup loads the
OpenAI tokenizer and needs access to the tokenizer asset on first use unless
it is already cached. Set `TIKTOKEN_CACHE_DIR` to a persistent cache when needed.

The model selects public evidence and structures evaluations. The server
renders professional answers from stored source excerpts and exposes approved
links. Server-side routes own booking and inquiry writes. NDJSON streams the
validated response after the model finishes, so the first text can take one
provider round trip. Scope filters, bounded context, per-IP and session
throttles, usage limits, timeouts and a persistent daily token circuit breaker
limit abuse. Set the daily token ceiling for your selected models and budget.
This is a token ceiling rather than an invoice-based spending cap. Provider
errors conservatively retain their reservation. Look for structured usage,
validation, latency, and confirmation logs. Keep access logs disabled or omit
request data and credentials from your proxy log format.

## Calendar and inquiries

To use Zapier MCP, set `ZAPIER_MCP_URL` in the backend's secrets. Set
`CALENDAR_ID` to the dedicated booking calendar ID and `INQUIRY_RECIPIENT`
to the fixed email address for inquiry notifications. The Zapier server
needs Google Calendar and Gmail connections. The backend uses Find Busy
Periods in Calendar, Create Detailed Event, and Send Email. Zapier event
descriptions and inquiry emails include the local reference for reconciliation.
Live submissions require `AI_DEMO=false` and the live setup above.

For direct Google Calendar and SMTP delivery, leave `ZAPIER_MCP_URL` empty.

Use a dedicated Google booking calendar. Enable Calendar API and grant a
server-side OAuth refresh token with the Google Calendar
`calendar.freebusy` / `calendar.events.freebusy` scopes as appropriate for
your availability calendars, plus `calendar.events.owned` for insert access
to the dedicated owned calendar. Configure the matching OAuth client and
calendar IDs. `CALENDAR_BUSY_IDS` can include other calendars available
under the free/busy grant. Set timezone, office hours, notice, window, buffers
and per-kind duration overrides in `.env`.

Set both Turnstile keys for live confirmation and restrict the widget to the
production frontend hostname. The backend verifies each token. This provides
bot mitigation. It does not verify mailbox ownership. The service uses
session-bound reviews, rechecks availability and reserves overlapping times
transactionally before calling Google. If Google times out or the worker is
interrupted, the reservation stays blocked. Reconcile the Google event with
the SQLite action ID before releasing an uncertain or pending reservation.
Events inserted independently in Google can race the API. A dedicated
calendar with a single application writer reduces that race.

Inquiries are stored in the independent SQLite database. Optionally set all
`SMTP_*` credentials and the fixed `INQUIRY_RECIPIENT`. Notifications contain
the record reference only. For operator review, query the `actions` table
from a restricted shell, filtering on `category='opportunity'` and
`status='confirmed'`. Contact data resides in `record`. Restrict the volume
to service operators, use encryption at rest and define data and backup
retention before public launch. Apply the same retention to logs. No public
inquiry-listing or calendar-event listing API is exposed.

## Deploy

### GitHub Actions and DigitalOcean

Publish this `ai-service` directory as the root of its GitHub repository.
The workflow deploys the `production` branch and also supports a manual run
from that branch. Set these GitHub Actions settings:

| Setting | Type | Value |
| --- | --- | --- |
| `SSH_PRIVATE_KEY` | Secret | Private key authorized on the droplet |
| `AI_DEPLOY_HOST` | Variable | Droplet IP or hostname |
| `AI_SSH_KNOWN_HOSTS` | Variable | OpenSSH known_hosts entry for that host, verified against the droplet's SSH host key |
| `AI_DEPLOY_USER` | Variable | Docker-capable SSH user, defaults to `root` |

On the droplet, create the service directories and place the live backend
configuration at `/opt/builtbynicko-ai/.env`, readable by the deployment user
only. Include the OpenAI, Zapier, Turnstile, and origin settings for live mode.

```bash
sudo install -d -m 0750 /opt/builtbynicko-ai
sudo install -d -m 0700 -o 10001 -g 10001 /opt/builtbynicko-ai/state
```

Before the first live start, index the reviewed public knowledge base into
the same state directory. With a service image available on the droplet, run
the following with its actual tag and the absolute path to the reviewed file:

```bash
docker run --rm --env-file /opt/builtbynicko-ai/.env \
  -e AI_DATABASE=/service/state/service.sqlite3 \
  --mount type=bind,source=/opt/builtbynicko-ai/state,target=/service/state \
  --mount type=bind,source=/absolute/path/knowledge_base.json,target=/service/data/knowledge_base.json,readonly \
  builtbynicko-ai:COMMIT_SHA python -m app.knowledge
```

The workflow builds and tests the image in GitHub Actions, transfers it
over SSH, joins the `builtbynicko-app` Docker network, and checks live health
on the droplet. The frontend container reaches `http://builtbynicko-ai:8000`
on that network. Its Node server forwards requests from the portfolio's
same-origin `/ai-api` route. The host loopback mapping remains available during
the rollout. If the AI health check fails, the workflow restores the previous
container when one exists.

### Docker runtime

Build the Docker image from this directory. Mount a private persistent data
volume writable by UID 10001, and inject configuration through the runtime
secret store. Mount the reviewed public knowledge file for ingestion at
`/service/data/knowledge_base.json` and run `python -m app.knowledge` against
the same volume before starting live mode. Use one worker and one replica.
Sessions and rate limits are in memory. Multiple replicas require a shared
session and throttling store and coordinated booking reservations.

Serve the public frontend over HTTPS and forward NDJSON without buffering.
Uvicorn currently uses the connecting peer for IP throttling, so requests
forwarded by the frontend share that container's IP limit. Session throttling
still applies per session. Per-visitor IP throttling through a proxy requires
a trusted forwarding configuration that matches the public ingress.

## API

All routes start with `/api/v1`. `GET /health` reports the mode. Send the
server-issued `X-Session` header on subsequent requests. `POST /chat` and
`POST /chat/stream` accept `message` and optional `mode` (`chat`, `job`,
`project`). The stream emits newline-delimited JSON text chunks and a final
structured result with `done: true`. `POST /chat/reset` clears server
conversation context.

`GET /scheduler/types` and `GET /opportunities/types` supply form options.
`GET /scheduler/availability` accepts `date`, `zone` and `kind`.
Each workflow accepts data at `POST /{scheduler,opportunities}/booking-intent`
and returns a reviewed summary and a 15-minute, session-bound token.
Send that token with `confirmed: true`, `consent: true`, and the Turnstile
`verification` token to its `/confirm` endpoint.
