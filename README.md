# Airtime Vending Service

Agents in the field top up customer phones through this service. It takes a vend
request, calls a telecom operator to deliver the airtime, and keeps the books.

The operator is unreliable. The books are not allowed to be.

---

## What this document covers

| | |
|---|---|
| **How to run it, and the tests** | [Running it](#running-it) · [Tests](#tests) |
| **The operator's failure modes, and how each is handled** | [Handling the operator's failures](#handling-the-operators-failures) |
| **What I deliberately did not build** | [What I deliberately did not build](#what-i-deliberately-did-not-build) |
| **Two more weeks, in priority order** | [Two more weeks](#two-more-weeks-in-priority-order) |
| **Where I used AI tooling, and what it got wrong** | [AI tooling](#ai-tooling-and-what-it-got-wrong) |
| **What I am unhappy with** | [What I am unhappy with](#what-i-am-unhappy-with) |

The rest is the design: the [ledger](#money-flow), the
[vend state machine](#the-vend-state-machine), the
[subscriber's eight seconds](#the-subscribers-eight-seconds), the
[USSD channel](#the-ussd-channel), and
[what holds it together](#architecture-cqrs).

---

## Running it

```bash
docker compose up
```

That brings up **both** the telecom operator and this service. The operator
ships with the scaffold; put it at `./operator` and this file needs no edits:

```
cloud-interactive/
├── operator/          <- the scaffold's operator (Dockerfile + source)
├── src/
└── docker-compose.yaml
```

If it lives elsewhere, or ships as an image, that is one environment variable
rather than a file change:

```bash
OPERATOR_CONTEXT=../scaffold/operator docker compose up
OPERATOR_IMAGE=ghcr.io/example/operator:1.4 docker compose up
```

`make up` checks for it first and prints these options rather than failing with
`path ./operator not found`.

To run this service against an operator already running on the host:

```bash
OPERATOR_BASE_URL=http://host.docker.internal:8080 docker compose up --no-deps vending
```

### `.env` and compose

Compose auto-loads `.env` from the project directory, so the rule for whether a
variable is interpolated into the container is:

> **Interpolate it when the correct value is the same on the host and in the
> container. Hardcode it when the two must differ.**

`DATABASE_URL` is interpolated — `${DATABASE_URL:-…}` — because the value is the
same in both places: `./data/vending.db`, which is where the durable volume is
mounted. Change it in `.env` and the container follows. The directory is created
automatically, so it works on a host that has no `./data` yet.

`OPERATOR_BASE_URL` is **not** interpolated. On the host it is
`http://localhost:8080`; in the container the operator is `http://operator:8080`
on the compose network. Interpolating the host value would point the container at
*itself* — every vend would get `connect_refused` and be refunded in full, with
nothing obviously wrong. So compose sets it directly.

Two compose-only knobs are named `COMPOSE_LOG_FORMAT` and `COMPOSE_LOG_LEVEL`
rather than `LOG_*` for the same reason: the container defaults to JSON logs
while a developer running locally usually wants text, and a bare `LOG_FORMAT` in
`.env` would silently override the container's.

`.env` is not in the repo. Nothing requires it — every default below is the
default in the code, and `docker compose up` works without one.

Docs at `http://localhost:8000/docs`. Without Docker:

```bash
make install && make test && make run
```

### Configuration

Every setting is an environment variable with a working default, so the service
runs with none of them set. All of them are read in one place,
[`src/config.py`](src/config.py) — there is no `os.getenv` anywhere else in the
codebase.

`.env` is not in the repo. If you create one, `docker compose` picks it up
automatically for the variables it interpolates (see
[`.env` and compose](#env-and-compose)); outside a container, pass it explicitly
with `docker run --env-file .env`, or export the variables before `uvicorn`. A
copy-pasteable starting point is at the end of this section.

#### Required variables — the service refuses to start without them

Most settings are tuning knobs whose defaults this service owns and can defend.
**Three are not.** They are facts about the deployment, and a plausible-looking
default for any of them fails *quietly* — which is the worst way for a service
that moves money to be wrong:

| Variable | What a silent default costs |
|---|---|
| `DATABASE_URL` | The ledger lands outside the durable volume and is lost on the next restart. *This actually happened during development — see [what I am unhappy with](#what-i-am-unhappy-with).* |
| `OPERATOR_BASE_URL` | Defaults to `localhost`, so every vend is classified `connect_refused` and refunded, while the service reports itself healthy and does nothing useful. |
| `GATEWAY_BUDGET_SECONDS` | Imposed on us by the gateway, not chosen by us. Guessing it means either exceeding the gateway's patience or cutting subscribers off early. |

Without them the app raises `MissingConfiguration` **during startup, before the
port is opened** — so a misconfigured deployment fails loudly instead of serving
traffic it cannot handle. Every missing variable is reported at once, with the
reason it matters:

```
src.config.MissingConfiguration: 3 required environment variable(s) not set:

  DATABASE_URL
      where the ledger lives. A wrong default can silently put the books
      outside the durable volume, and they are lost on the next restart
  ...
These describe the deployment and cannot be guessed. Set them, or set
APP_ENV=development to fall back to the documented defaults locally.
```

A blank value counts as missing — an empty variable is a misconfiguration, not a
deliberate empty string.

| Variable | Default | What it does |
|---|---|---|
| `API_KEY` | *none* | Shared key for the vending API, presented as `X-API-Key`. |
| `OPS_API_KEY` | *none* | Shared key for `/ops`. **Must differ from `API_KEY`.** |
| `APP_ENV` | `production` | `production` enforces the three above. `development`, `dev` or `test` falls back to the documented defaults, so a bare checkout still runs — that is what `make run` sets. |

Validation is deferred to startup rather than to import, so reading the OpenAPI
schema or importing the app in a test never depends on a configured environment.
`docker compose up` supplies all three, so it is unaffected.

#### The subscriber's budget

| Variable | Default | What it does |
|---|---|---|
| `GATEWAY_BUDGET_SECONDS` | `8` | What the gateway allows for a whole request. We do not control this; we are held to it. |
| `SUBSCRIBER_DEADLINE_SECONDS` | `6` | How much of that budget we spend before answering. The remainder is headroom for the gateway hop and serialisation, so we are never the reason a session is cut. |

**Validated at startup, and fatal if wrong:**

```
SUBSCRIBER_DEADLINE_SECONDS  <  GATEWAY_BUDGET_SECONDS
OPERATOR_TIMEOUT_SECONDS     >  SUBSCRIBER_DEADLINE_SECONDS
```

The first stops us answering after the gateway has already hung up. The second
looks wrong until you see that the operator timeout governs the *detached* call,
which outlives the reply — setting it below the deadline would throw away answers
we had already paid to wait for. A config that violates either fails to boot
rather than misbehaving quietly.

#### USSD channel

| Variable | Default | What it does |
|---|---|---|
| `USSD_SESSION_TTL_SECONDS` | `120` | How long a subscriber may pause between keypresses before the session is considered abandoned. Pushed out by every callback. Real gateways cut the session near 180s; this is the window in which we will still resume one. |
| `USSD_SHARED_SECRET` | *empty* | Guards `/ussd`, as an `X-USSD-Secret` header **or** a `?key=` query parameter. Empty means the endpoint is **open**, which is only safe behind an IP allowlist — the service warns at startup. Deliberately separate from `API_KEY`. |
| `USSD_AGENT_PREFIX` | `MSISDN-` | Subscribers are identified by their number; this prefixes it to form the agent id holding their float, e.g. `MSISDN-2348031234567`. |

#### Operator

| Variable | Default | What it does |
|---|---|---|
| `OPERATOR_BASE_URL` | `http://localhost:8080` | Where the operator is. Under compose this is set to `http://operator:8080` by `docker-compose.yaml`, not from here. |
| `OPERATOR_TIMEOUT_SECONDS` | `10` | How long a single operator call may run. Longer than the subscriber deadline on purpose — see above. |
| `DETACHED_GRACE_SECONDS` | `15` | On shutdown, how long to let in-flight detached calls finish before abandoning them to the reconciler. |
| `OPERATOR_READY_TIMEOUT_SECONDS` | `30` | How long a **background** TCP probe keeps looking for the operator's port, so the logs say when it came up. Runs off the startup path, so it never delays this service becoming available. `0` disables it. |

#### Reconciliation

| Variable | Default | What it does |
|---|---|---|
| `RECONCILER_ENABLED` | `true` | Runs the background sweeper. Set `false` on API replicas when running a dedicated worker, so several sweepers do not compete for the same vends. |
| `RECONCILE_INTERVAL_SECONDS` | `15` | How often the sweeper wakes. |
| `RECONCILE_STUCK_AFTER_SECONDS` | `30` | How long before an unresolved vend is considered stuck and eligible for a sweep. This is the crash window: it must exceed `OPERATOR_TIMEOUT_SECONDS` so a call still in flight is not swept. |
| `RECONCILE_MAX_ATTEMPTS` | `8` | Attempts before a vend is parked for a human, **still holding its money**. |
| `RECONCILE_BATCH_SIZE` | `50` | Vends examined per sweep. |
| `RECONCILE_BACKOFF_BASE_SECONDS` | `5` | First retry delay. Doubles each attempt. |
| `RECONCILE_BACKOFF_CAP_SECONDS` | `300` | Ceiling on that backoff. An ambiguous operator is usually a struggling one; hammering it makes that worse for everyone. |

#### Storage and limits

| Variable | Default | What it does |
|---|---|---|
| `DATABASE_URL` | `sqlite+aiosqlite:///./data/vending.db` | SQLAlchemy async URL. Postgres: `postgresql+asyncpg://user:pass@host/db`. **The ledger lives here — it must outlive the container.** Read from `.env` by both the service and `docker-compose.yaml`; `./data` is where the durable volume is mounted, and the directory is created automatically if it does not exist. |
| `MIN_VEND_KOBO` | `5000` | Smallest vend, in kobo. `5000` = NGN 50.00. |
| `MAX_VEND_KOBO` | `5000000` | Largest vend, in kobo. `5000000` = NGN 50,000.00. |

#### Logging

| Variable | Default | What it does |
|---|---|---|
| `LOG_LEVEL` | `INFO` | Standard Python levels. |
| `LOG_FORMAT` | `text` | `text` is readable in a terminal; `json` emits one object per line for a log aggregator. Same fields either way. Compose defaults this to `json`. |

#### Compose-only

These are read by `docker-compose.yaml`, not by the service. They exist so the
scaffold can live anywhere without editing the compose file.

| Variable | Default | What it does |
|---|---|---|
| `OPERATOR_CONTEXT` | `./operator` | Build context for the scaffold's operator. |
| `OPERATOR_IMAGE` | `airtime-operator:local` | Use a prebuilt operator image instead of building one. |
| `OPERATOR_PORT` | `8080` | Host port for the operator. |
| `VENDING_PORT` | `8000` | Host port for this service. |
| `COMPOSE_LOG_FORMAT` | `json` | Sets the container's `LOG_FORMAT`. Named distinctly because compose auto-loads `.env` for substitution, and a bare `LOG_FORMAT` there would silently override the compose value. |
| `COMPOSE_LOG_LEVEL` | `INFO` | Sets the container's `LOG_LEVEL`, same reasoning. |

#### Authentication

Every route that touches money or reveals a balance is behind a shared API key,
presented as an `X-API-Key` header. **Two keys, not one:**

| Key | Guards | Why separate |
|---|---|---|
| `API_KEY` | `/agents/*`, `/vends/*` | The vending API. |
| `OPS_API_KEY` | `/ops/*` | These endpoints can settle or refund a parked vend — they move real money on a human's say-so. Being able to *submit* a vend is not the authority to declare one *delivered*, so a leaked kiosk credential cannot resolve vends in someone's favour. |

```bash
make keys >> .env          # two fresh keys, ready to paste
curl -H "X-API-Key: $API_KEY" localhost:8000/vends
```

Open by design: `/health`, so an orchestrator can ask without a credential, and
the OpenAPI documents — every route they describe is behind a key anyway.

The details that matter:

- **The comparison is `hmac.compare_digest`.** A naive `==` on a shared secret
  returns as soon as it finds a differing byte, so how long it takes leaks how
  much of the key was right — enough, over many attempts, to recover it a byte
  at a time.
- **A missing key and a wrong key are indistinguishable** — same status, same
  message. Telling them apart says which half of the problem an attacker has
  solved.
- **The key is never logged**, not even a prefix. A log file is read by more
  people than the secret store is, and a prefix is a head start. Asserted by
  `test_the_key_is_never_written_to_the_logs`.
- **The guard is declared on the router**, not on each route, so a new endpoint
  is protected by default rather than by the author remembering.
  `test_the_route_table_here_covers_every_real_route` fails if a route appears
  that the authentication tests do not cover.
- **Both keys are required at startup** and must be at least 32 characters —
  `API_KEY=test` in a production environment file is a realistic accident, and a
  weak key is worse than a missing one because it looks configured. They must
  also differ from each other, which the service enforces rather than trusts.
- **`docker compose` refuses to start without them.** They are `${API_KEY:?…}`,
  so compose fails with a message rather than substituting an empty string.
  There is deliberately no default, because a default API key is not a key.

#### A `.env` to start from

Every value below is the default, so this file changes nothing until you edit it.

```bash
# --- authentication (REQUIRED) ---
# Generate real ones with: openssl rand -hex 32   (or: make keys)
# The two must differ, and each must be at least 32 characters.
API_KEY=replace-me-openssl-rand-hex-32-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
OPS_API_KEY=replace-me-openssl-rand-hex-32-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb

# production (the default) requires the five variables marked REQUIRED below.
# development falls back to the documented defaults instead.
APP_ENV=production

# --- the subscriber's budget (relationships are validated at startup) ---
# REQUIRED: imposed on us by the gateway, not chosen by us.
GATEWAY_BUDGET_SECONDS=8
SUBSCRIBER_DEADLINE_SECONDS=6

# --- USSD channel ---
USSD_SESSION_TTL_SECONDS=120
# Guards /ussd, as an X-USSD-Secret header or a ?key= query parameter. Leave it
# empty ONLY if /ussd is restricted by IP at the edge.
USSD_SHARED_SECRET=
USSD_AGENT_PREFIX=MSISDN-

# --- operator ---
# REQUIRED. 'localhost' is for running outside a container; under compose the
# service reaches the operator at http://operator:8080, from docker-compose.yaml.
OPERATOR_BASE_URL=http://localhost:8080
OPERATOR_TIMEOUT_SECONDS=10
DETACHED_GRACE_SECONDS=15
OPERATOR_READY_TIMEOUT_SECONDS=30

# --- reconciliation ---
RECONCILER_ENABLED=true
RECONCILE_INTERVAL_SECONDS=15
RECONCILE_STUCK_AFTER_SECONDS=30
RECONCILE_MAX_ATTEMPTS=8
RECONCILE_BATCH_SIZE=50
RECONCILE_BACKOFF_BASE_SECONDS=5
RECONCILE_BACKOFF_CAP_SECONDS=300

# --- storage and limits (kobo: 5000 = NGN 50.00) ---
# REQUIRED. The same path on the host and in the container: under compose ./data
# is the mounted volume, so the ledger survives a restart. Created if missing.
DATABASE_URL=sqlite+aiosqlite:///./data/vending.db
MIN_VEND_KOBO=5000
MAX_VEND_KOBO=5000000

# --- logging ---
LOG_LEVEL=INFO
LOG_FORMAT=text
```

### A vend, end to end

```bash
curl -X POST localhost:8000/agents \
  -H "X-API-Key: $API_KEY" -H 'content-type: application/json' \
  -d '{"agent_id":"AGT-001","name":"Ada'\''s Kiosk, Yaba"}'

curl -X POST localhost:8000/agents/AGT-001/topup \
  -H "X-API-Key: $API_KEY" -H 'content-type: application/json' \
  -d '{"amount_kobo":1000000}'

curl -X POST localhost:8000/vends \
  -H "X-API-Key: $API_KEY" -H 'content-type: application/json' \
  -d '{"agent_id":"AGT-001","msisdn":"08031234567","amount_kobo":50000,"client_reference":"kiosk-1-0001"}'
```

`201` delivered · `202` outcome not yet known (money held) · `200` replay of an
earlier request

The third case is the interesting one: a `202` means we answered inside the
subscriber's budget while the operator was still working. Poll `GET /vends/{id}`
— it will usually be resolved within a second or two, by the detached call
rather than by reconciliation.

## Tests

```bash
make test        # everything
make test-fast   # skips the one that boots a real server
```

### The USSD channel

Two ways, and they cover different things.

**In-process — no running service needed:**

```bash
make ussd-test        # tests/test_ussd.py + tests/test_ussd_security.py
```

36 tests: the whole menu, gateway retries, double taps, a slow operator, lost
and expired sessions, the credential, and the state machine on its own with no
database at all.

**Against a running service, the way a gateway does it:**

```bash
make ussd                        # all 11 scenarios
make ussd SCENARIO=double_tap    # just one
make ussd VERBOSE=1              # show every callback and reply
```

Real sockets, real form encoding, real concurrency, and a ledger check after
each scenario. `make ussd` reads the keys from `.env`, so run `make keys >> .env`
first and start the service. See [Driving it](#driving-it) for what each scenario
forces.

### The duplicate-vend test

`tests/test_no_duplicate_vends.py`. The property is proved **four ways**, at
increasing cost and realism, because any one of them being wrong costs money:

| | What it proves |
|---|---|
| `test_concurrent_identical_requests_produce_exactly_one_vend` | 2, 8 and 25 identical requests in flight at once against the app. |
| `test_a_slow_operator_widens_the_window_but_not_the_outcome` | The same, with the operator held open so the race window is as wide as it gets. |
| `test_the_database_itself_refuses_a_second_claim` | Application logic bypassed entirely: six writers, one key. The unique constraint decides, not the code. |
| `test_real_server_real_parallelism_still_yields_one_vend` | A real uvicorn process, real sockets, a real operator stub, and 30 OS threads released simultaneously through a barrier. The others interleave on one event loop; this one does not. |

Each asserts the same four things:

```
exactly one vend row        - the customer is charged once
exactly one delivery call   - the customer receives airtime once
exactly one debit           - the agent pays once
the books balance           - and it is all accounted for
```

The last variant is the strongest: it counts the delivery instructions that
actually reached a real operator process over a real socket. If duplicate
suppression were broken anywhere between the HTTP layer and the unique index,
that counter would read more than one.

## Money flow

Every naira movement is one of four double-entry transfers. This is the complete set.

```
top-up            DEBIT  cash:bank            CREDIT agent_float:{id}
vend accepted     DEBIT  agent_float:{id}     CREDIT suspense:in_flight
  ├─ delivered    DEBIT  suspense:in_flight   CREDIT operator_payable
  ├─ failed       DEBIT  suspense:in_flight   CREDIT agent_float:{id}
  └─ unknown      (nothing moves — the money stays in suspense)
```

`UNKNOWN` posting nothing is the point. The money is already off the agent's
float and sitting in an account that is counted, reported at `/ops/suspense`,
and reconciled until resolved.

**Accounting identity, checkable at any moment:**

```
cash:bank  ==  Σ agent_float  +  suspense:in_flight  +  operator_payable
```

### Debits equal credits — in the schema, not in the code

You should not have to read Python to know this is a double-entry ledger. Read
the DDL:

```sql
CREATE TABLE ledger_transfers (
    id                  VARCHAR(64) NOT NULL PRIMARY KEY,
    reason              VARCHAR(40) NOT NULL,
    vend_id             VARCHAR(64),
    total_debits_kobo   INTEGER NOT NULL,
    total_credits_kobo  INTEGER NOT NULL,
    created_at          DATETIME NOT NULL,

    CONSTRAINT ck_transfer_debits_equal_credits
        CHECK (total_debits_kobo = total_credits_kobo),   -- <-- the rule
    CONSTRAINT ck_transfer_moves_value
        CHECK (total_debits_kobo > 0),
    CONSTRAINT ck_transfer_reason_valid
        CHECK (reason IN ('AGENT_TOPUP','VEND_RESERVED','VEND_DELIVERED','VEND_REFUNDED'))
);

CREATE TABLE ledger_entries (
    id           VARCHAR(64) NOT NULL PRIMARY KEY,
    transfer_id  VARCHAR(64) NOT NULL REFERENCES ledger_transfers (id),
    account      VARCHAR(128) NOT NULL,
    side         VARCHAR(6) NOT NULL,
    amount_kobo  INTEGER NOT NULL,

    -- Generated, never written: it cannot disagree with side and amount.
    signed_kobo  INTEGER NOT NULL GENERATED ALWAYS AS
                 (CASE WHEN side = 'DEBIT' THEN amount_kobo ELSE -amount_kobo END) STORED,

    vend_id      VARCHAR(64),
    reason       VARCHAR(40) NOT NULL,
    created_at   DATETIME NOT NULL,

    CONSTRAINT ck_entry_amount_positive CHECK (amount_kobo > 0),
    CONSTRAINT ck_entry_side_valid      CHECK (side IN ('DEBIT','CREDIT'))
);
```

`signed_kobo` exists so the invariant is a query rather than an argument:

```sql
-- Must return no rows, always.
SELECT transfer_id FROM ledger_entries
GROUP BY transfer_id HAVING SUM(signed_kobo) <> 0;

-- And across the whole book:
SELECT SUM(signed_kobo) FROM ledger_entries;   -- must be 0
```

Direction lives in `side`; magnitude lives in `amount_kobo`, always positive. One
representation per concept, and `signed_kobo` is derived from both by the
database rather than written alongside them.

**Four layers hold the rule**, so no single mistake breaks the books:

| Layer | What it stops |
|---|---|
| `TransferDraft.__post_init__` | An unbalanced transfer cannot be *constructed* in Python. |
| `CHECK (total_debits_kobo = total_credits_kobo)` | A header cannot *declare* unequal sides. |
| `trg_entry_within_declared_transfer` | An entry cannot take a transfer *past* what its header declared. |
| Read-back assert in `ledger.post()` | The entries actually written must net to zero before commit. |

The first is convenience. The other three hold even when the application is
wrong, and the last two also hold against someone with a `psql` prompt.

### History cannot be rewritten

```sql
CREATE TRIGGER trg_entries_are_immutable BEFORE UPDATE ON ledger_entries
BEGIN SELECT RAISE(ABORT, 'ledger entries are append-only: post a reversing transfer instead'); END;
```

`UPDATE` and `DELETE` are refused on both `ledger_entries` and
`ledger_transfers`. A mistake is corrected by posting a reversing transfer, never
by editing the past. A ledger you can edit is not evidence.

### Validation: structural at the edge, business in the handler

Two layers, deliberately separated:

| | Enforces | Why there |
|---|---|---|
| **Pydantic schema** | positive integer kobo, a safe agent id, something shaped like a phone number, a usable idempotency key | Properties of the protocol. They never change between deployments. |
| **Command handler** | `MIN_VEND_KOBO`, `MAX_VEND_KOBO`, agent exists, sufficient float | Configuration and state. A deployment tightens these without changing the API contract. |

At the schema layer:

- `amount_kobo` is `StrictInt`, `gt=0`, `le=2**53-1`. Zero is not a vend and a
  negative amount would run the ledger backwards. The upper bound is where a
  JSON number stops being exactly representable in a JavaScript client — above
  it the value may already have been corrupted before it reached us, so we
  refuse rather than store a number we cannot trust.
- `agent_id` is pattern-constrained to `^[A-Za-z0-9][A-Za-z0-9._-]*$`. It becomes
  part of a ledger account name, `agent_float:{id}` — a colon would make that
  ambiguous, and an id like `agent_float:AGT-1` could collide with a real
  account. **An agent id must never be able to reshape the books.**
- `extra="forbid"`. By default Pydantic silently drops unknown fields, so
  `{"amount_kobo": 500, "amount_naira": 5}` — or simply misspelling
  `amount_kobo` — would be answered with success while the field the caller
  cared about was thrown away. For a request that moves money, silence is the
  wrong answer to "I do not understand this".
- `str_strip_whitespace`, so `"   "` collapses to empty and fails `min_length`.
  A whitespace-only idempotency key is never mistaken for a value.
- `resolution` is `Literal["DELIVERED", "FAILED"]`. Settle or refund; there is no
  third answer, and the schema says so rather than a handler discovering it.

The same rules apply to **path and query parameters**, not just bodies:

| | Constraint |
|---|---|
| `{agent_id}` in a path | the same pattern as the body — an agent id must never reshape a ledger account name, wherever it arrives from |
| `{vend_id}` in a path | character set and length bounded. A well-formed but unknown id still gets an honest `404`; what this stops is quotes, control characters and 500-character values that would be written to the log in full before anything looked at them |
| `?status=` | typed as the `VendStatus` enum. It used to return `200` with an empty list for a typo — which reads as *"nothing is unresolved"*, a dangerous answer to give an operator who asked the wrong question |
| `?limit=` on `/ops/reconcile` | bounded `1..500`. Unbounded, `?limit=-5` reached SQLite as `LIMIT -1`, which means **no** limit — a negative value swept the entire backlog in one request, and `?limit=0` was falsy and silently became the configured batch size |
| `?limit=`, `?offset=` elsewhere | bounded |

The constraints are declared **once** and applied in two forms, because
`Annotated[str, Field(...)]` validates a body and is *silently ignored* on a path
parameter — FastAPI wants them on `Path(...)`. The broken form looks identical to
the working one and simply lets everything through, so
`test_path_constraints_are_actually_enforced` checks the form itself rather than
trusting a review.

Schema rejections use the **same error envelope** as application errors —
`code`, `message`, `context`, `request_id` — so a caller only has to understand
one shape, and can quote one id when reporting a problem. Every bad field is
reported at once; fixing them one round trip at a time is its own small cruelty.

```json
{
  "code": "validation_error",
  "message": "5 field(s) failed validation",
  "context": {"fields": [
    {"field": "agent_id", "problem": "String should match pattern '^[A-Za-z0-9][A-Za-z0-9._-]*$'", ...},
    {"field": "amount_kobo", "problem": "Input should be greater than 0", ...}
  ]},
  "request_id": "req_complaint_9"
}
```

### Money is integer kobo, everywhere

Every money column is `INTEGER` — asserted structurally by
`test_every_money_column_in_the_schema_is_an_integer`, which walks the metadata
rather than trusting a code review.

Floating point is refused at both boundaries rather than coerced:

- **Inbound**, money fields are `StrictInt`. Plain `int` would quietly accept
  `500.0` and turn it into `500` — a float that got within one coercion of a
  balance — and would accept `true` as `1`, since `bool` subclasses `int` in
  Python. Both now get a `422`.
- **Outbound**, if the operator reports a float amount we refuse it rather than
  round it. `int(500.7)` would silently pick `500`; we do not know whether it
  meant `500` or `501`. Giving up the discrepancy check for that vend is a
  small, *visible* loss. Asserting a number we invented is not.
- `Money` itself rejects floats and bools, as the last line of defence.

## The vend state machine

```
PENDING ──dispatch──> DISPATCHING ──┬──> DELIVERED   (terminal, settled)
   │                                ├──> FAILED      (terminal, refunded)
   └──abandon──> FAILED             └──> UNKNOWN
                                          │
                      ┌───────────────────┼───────────────────┐
                      v                   v                   v
                  DELIVERED            FAILED          MANUAL_REVIEW
                                                              │
                                                ┌─────────────┴────────────┐
                                                v                          v
                                            DELIVERED                   FAILED
```

Transitions not on this diagram are refused at the domain layer. A `DELIVERED`
vend can never become `FAILED`; money moves exactly once.

`MANUAL_REVIEW` is **not a write-off.** The money is still in suspense, the vend
is still on the books, and it is surfaced for a human. Resolving it requires an
actor and a note recording the evidence.

`UNKNOWN` is reached two ways, and they mean different things operationally even
though they mean the same thing to the books: the operator gave an ambiguous
answer, or it gave *no* answer before the subscriber's deadline and the call is
still running. The second resolves itself in seconds. See below.

### In flight, succeeded and failed are stored values — never inferred

`vends.status` is a column with an enumerated `CHECK`, not a state reconstructed
from which timestamps happen to be null:

```sql
CONSTRAINT ck_vend_status_valid CHECK (status IN
    ('PENDING','DISPATCHING','DELIVERED','FAILED','UNKNOWN','MANUAL_REVIEW'))
```

`resolved_at`, `dispatched_at` and `updated_at` exist for *reporting* — how long
something took, how stale it is — and nothing reads them to decide what state a
vend is in. `claim_unresolved` does use `updated_at`, but only to decide whether
an already-`UNKNOWN` vend is due for another look; the state itself always comes
from the column.

The ledger says the same thing independently, without joining to `vends` at all:

| Entries for a vend | What happened |
|---|---|
| `VEND_RESERVED` only | **In flight** — money in `suspense:in_flight` |
| `VEND_RESERVED` + `VEND_DELIVERED` | **Succeeded** — suspense discharged to `operator_payable` |
| `VEND_RESERVED` + `VEND_REFUNDED` | **Failed** — suspense returned to the agent |

Two independent records that must agree, and
`test_the_three_outcomes_are_distinguishable_without_timestamps` reads both with
every timestamp column discarded to prove they do.

---

## The subscriber's eight seconds

The gateway allows **eight seconds** for the whole request. The operator has no
such manners. So the dispatch path answers two parties on two different clocks,
and what happens in the gap between them is the crux of this design.

```
txn: mark DISPATCHING, commit      <- evidence that a call is about to happen
---- no transaction held ----
start the operator call as a task
wait for it — but only for what is left of the subscriber's deadline
  ├─ answered in time   -> apply the real outcome, reply definitively (201)
  └─ deadline expired   -> park as UNKNOWN, reply NOW (202),
                           and let the call keep running detached
---- new transaction ----
txn: apply the outcome, commit
```

### The rule

> **The deadline bounds how long we _wait_. It never bounds how long the
> operator _gets_.**

We stop waiting. We do not stop the call. When it lands — a second later or nine
— it applies its outcome through exactly the same code path it would have used
had it been quick. The subscriber has already been answered and is gone.

### Budget

| | | |
|---|---|---|
| `GATEWAY_BUDGET_SECONDS` | 8s | What we are held to. Not ours to change. |
| `SUBSCRIBER_DEADLINE_SECONDS` | 6s | What we spend before replying. |
| *headroom* | 2s | The gateway hop, serialisation, and margin. We are never the reason a session is cut. |
| `OPERATOR_TIMEOUT_SECONDS` | 10s | **Longer than the deadline, deliberately.** |

That last row looks wrong until you see the point: the operator timeout governs
the *detached* call, which outlives the reply. Setting it below the deadline
would throw away answers we had already paid to wait for. Both orderings are
validated at startup — a config that could answer after the gateway has hung up,
or that kills a call before it can finish, fails to boot.

The deadline starts when the **request arrives**, not when the operator is
called, so validation and the ledger write are spent from our budget rather than
the subscriber's. That is the correct way round, and
`test_the_deadline_is_measured_from_arrival_not_from_the_operator_call` holds it.

### What the subscriber is told

`202`, with the money held:

> The operator has not confirmed within the time available for this session. The
> amount is held against this vend and will be settled or refunded once the
> operator responds — **do not retry this vend**.

"Do not retry" is advice, not a defence. The defence is the idempotency key: a
subscriber who retries anyway gets the same vend back, with no second delivery
and no second debit.

### Defending it: the four things we could have done at the deadline

**Refund and tell them it failed.** The operator may still deliver. Then the
customer has airtime, the agent has their money back, and the loss is ours. This
is the single most expensive mistake available, and a timeout is the most common
way to make it.

**Settle and tell them it worked.** The airtime may never arrive. The agent has
paid for nothing, discovers it from an angry customer, and stops using us. Worse
than the first mistake, because it destroys the relationship rather than just
the margin.

**Cancel the call and reconcile later.** This is the tempting one, and it is
strictly worse than doing nothing. Cancelling an HTTP request does not un-vend
airtime — the operator may well process it anyway. So you get the *possible
delivery* regardless, and you throw away the one cheap thing that would have
told you about it. You have manufactured an ambiguity and then paid a
reconciliation query to resolve the ambiguity you made.

**Stop waiting; let the call finish.** ← what we do. The money is held in
suspense, the subscriber keeps their session, and the answer that was already on
its way still arrives and still settles the vend.

Measured against an operator deliberately made to take 12 seconds, with the
budget at 8 and the deadline at 6:

```
subscriber answered in 6.09s      status=UNKNOWN, NGN 500.00 held in suspense
                                  "…the amount is held … do not retry this vend"
operator replied at ~12s          DELIVERED, operator_reference=OP-SLOW-4471
vend resolved                     settled, books balanced, suspense back to 0.00

audit trail:
  VEND_SUBMITTED -> VEND_DISPATCHING -> VEND_DEADLINE_EXCEEDED -> VEND_DELIVERED
  ledger: VEND_RESERVED x2 legs, VEND_DELIVERED x2 legs
```

**Zero reconciliation queries, exactly one delivery attempt.** The answer that
resolved the vend was the one already in flight when we answered the subscriber.

Reconciliation has not gone away. It is now the *fallback* — for when the
process dies before the detached call lands — rather than the primary path for
every slow vend. That distinction matters at volume: an operator having a bad
minute would otherwise turn every request into a reconciliation job.

### Why not defer every vend and always return 202?

Because most vends are fast, and an agent standing in front of a customer wants
to be told "done" in one round trip. Making every vend a two-step lookup to
protect against the slow minority is a worse product. We wait when waiting is
cheap and stop when it is not.

### The details that make it hold

- **No reconciliation attempt is charged at the deadline.** The operator was not
  ambiguous; it simply had not replied. Burning an attempt would push the vend
  toward manual review for something it was never given a chance to answer.
- **The sweeper backs off past the in-flight window** (`operator_timeout + 5s`).
  Asking "what happened to X?" while X is still happening wastes a query and
  invites a confusing answer.
- **Transitions are compare-and-set.** Three writers can now race for one vend:
  a detached call landing, a reconciliation sweep, and an operator callback. The
  status update only matches while the vend is still in the state we read, so
  the loser backs off before posting anything. Two settlements for one vend is
  not a scenario we rely on the ledger to catch — though the suspense account's
  non-negative constraint would catch it anyway.
- **Shutdown drains in-flight calls** for `DETACHED_GRACE_SECONDS` before
  abandoning them. Anything abandoned is still on disk as `UNKNOWN` with its
  money in suspense, which is exactly what reconciliation exists to resolve.

### And the ordering rules that were already there

1. **Never hold a database transaction across a network call.** A 30-second
   operator would otherwise hold a write lock for 30 seconds and stall every
   other agent.

2. **Commit the intent before the call.** If the process is killed mid-flight,
   the vend is on disk as `DISPATCHING`. Without that commit, a crash looks
   identical to a vend that was never sent — while the customer may already have
   their airtime.

That distinction drives recovery:

| On-disk state after a crash | What it proves | What the reconciler does |
|---|---|---|
| `PENDING` | The operator was **never called** | Dispatch it — safe |
| `DISPATCHING` | The operator **may have delivered** | **Query**, never re-send |

We never blind-retry a vend that might already be delivered, even though we send
a stable idempotency key. The key only protects us if the operator honours it,
and an unreliable operator is exactly the one whose guarantees should not be
taken on faith.

## The USSD channel

A subscriber dials a short code on a feature phone. Every keypress is a separate
HTTP callback from the gateway, each one carrying the **entire** input history so
far. The reply is the whole screen they see — there is no second chance to
correct it and no callback to send later.

```
POST /ussd     Content-Type: application/x-www-form-urlencoded
               sessionId=AT-9f3a&serviceCode=*384#&phoneNumber=2348031234567&text=1*0807...*500*1

200 OK         Content-Type: text/plain
               CON <show this, expect more input>
               END <show this, session over>
```

### The menu

```
<dial>                    CON Welcome to Airtime
                              1. Buy airtime   2. Check balance
1                         CON Enter the number to top up
                              or press 1 for your own number
1*08079998877             CON Enter amount in naira
1*08079998877*500         CON Send NGN 500.00 airtime to
                              2348079998877?   1. Confirm   2. Cancel
1*08079998877*500*1       END Airtime sent to 2348079998877. Amount NGN 500.00.
```

The state machine in [`src/domain/ussd.py`](src/domain/ussd.py) is pure — no
database, no HTTP, no clock. Given a position and a keypress it returns the next
screen and the next position, so every branch of the menu is testable without a
server. That matters because the branches are where subscribers get stuck.

### One session, one vend

The gateway retries any callback whose response it did not receive, and a
subscriber who sees nothing happen taps *Confirm* again. Both arrive as
**byte-identical** callbacks. Neither may vend twice, and it is held by two
independent layers:

| Layer | What it catches |
|---|---|
| **Reply cache** — `(last_text → last_reply)` per session | A repeat of the exact same input returns the stored screen. The state machine never re-runs, so the confirm step never vends again. |
| **Vend idempotency** — `client_reference = ussd:{sessionId}` | Anything that slips past the cache lands on the *same* vend, through the machinery that already protects the HTTP API. No second mechanism to keep in step. |

Either alone would do. Both means a miss in one is caught by the other — the
same shape as duplicate suppression on `/vends`, where a live run showed the
database index catching what the application lookup missed.

Idempotency is per **session**, not per subscriber: a second dial is a second
vend, which is what the subscriber intends.

### Eight seconds, and a slow operator

The same rule as the HTTP API, and for the same reason:

> **The deadline bounds how long we _wait_. It never bounds how long the
> operator gets.**

Measured against an operator deliberately taking 9 seconds:

```
subscriber answered in 6.10s
END Your request is being confirmed. NGN 500.00 is held and you will get an
    SMS shortly. Do not try again.
```

Never *"sent"*, never *"failed"*. The money sits in `suspense:in_flight`, the
detached operator call resolves the vend exactly as it would have done, and the
subscriber keeps their session. Claiming failure here would be a lie the
reconciler then contradicts by taking the money; claiming success would charge
them for airtime that may never arrive.

`Do not try again` is advice, not a defence. The defence is that redialling
creates a new session id and a new vend, while a gateway retry of *this* session
returns the stored screen.

### Losing the session

Two different situations, treated differently:

**The subscriber walks away.** The session expires (`USSD_SESSION_TTL_SECONDS`,
pushed out by every callback) and is purged. A late callback for an expired
session gets `END Your session timed out` — ending is honest, where silently
restarting would show a main menu to someone who thought they were confirming.

**We lose the state.** A restart, a deploy, an instance that has never seen this
session. Here the position is *rebuilt* by replaying the gateway's accumulated
text, so a subscriber mid-flow sees the screen they expected rather than being
dropped back to the main menu. Only the **position** is rebuilt — whether a vend
already happened is never inferred from text, because inferring it would vend
twice. That lives in the session row and the idempotency key.

### Why `/ussd` always returns 200

A gateway reads the body, not the status. A `4xx` or `5xx` shows the subscriber a
network error instead of anything we wrote, so **every** outcome — including a
refusal, an unregistered number, or an unhandled exception — is a `200` whose
body begins with `END`.

### Its own credential

`/ussd` carries `USSD_SHARED_SECRET`, accepted as an `X-USSD-Secret` header **or**
a `?key=` query parameter, because a gateway is configured with a URL and most
cannot attach arbitrary headers. It is deliberately *not* `API_KEY`: a leaked
gateway URL should not also be a credential for the vending API.

Leaving it unset makes the endpoint open, which is only safe behind an IP
allowlist. That is a decision rather than an oversight — a gateway that cannot
present a credential has to be restricted by network, and refusing to start would
leave a service that cannot be integrated at all. The service warns loudly at
startup when none is configured.

### Starting it

`/ussd` is part of the same service — there is nothing extra to run. It needs one
variable beyond the usual set:

```bash
USSD_SHARED_SECRET=$(openssl rand -hex 16)     # or leave unset; see below
```

```bash
docker compose up                               # the whole system
make run                                        # or locally, defaults applied
```

**A subscriber must have float before they can vend.** They are identified by
their number, prefixed to form an agent id — `2348031234567` becomes
`MSISDN-2348031234567` (`USSD_AGENT_PREFIX`). Create and fund it once:

```bash
curl -X POST localhost:8000/agents \
  -H "X-API-Key: $API_KEY" -H 'content-type: application/json' \
  -d '{"agent_id":"MSISDN-2348031234567","name":"Subscriber"}'

curl -X POST localhost:8000/agents/MSISDN-2348031234567/topup \
  -H "X-API-Key: $API_KEY" -H 'content-type: application/json' \
  -d '{"amount_kobo":1000000}'
```

Without it the menu still walks, and the confirm step ends with
`END Your balance is NGN 0.00. You need NGN 500.00 for this. Please top up.`

### Trying it by hand

Five callbacks, one per keypress, each carrying the whole input history. The
`sessionId` is yours to invent; reuse it across the five, and change it to dial
again.

```bash
S=AT-$RANDOM                      # one session
U=$USSD_SHARED_SECRET             # omit -H if no secret is configured

ussd() {
  curl -s -X POST localhost:8000/ussd -H "X-USSD-Secret: $U" \
    -d "sessionId=$S" -d 'serviceCode=*384#' \
    -d 'phoneNumber=2348031234567' --data-urlencode "text=$1"
  echo
}

ussd ''                           # CON Welcome to Airtime / 1. Buy airtime ...
ussd '1'                          # CON Enter the number to top up ...
ussd '1*08079998877'              # CON Enter amount in naira
ussd '1*08079998877*500'          # CON Send NGN 500.00 airtime to ... 1. Confirm
ussd '1*08079998877*500*1'        # END Airtime sent to 2348079998877 ...
```

Two worth trying deliberately:

```bash
ussd '1*08079998877*500*1'        # the same confirm again -> identical screen,
                                  # and still exactly one vend
ussd '1*08079998877*500*2'        # cancel instead -> END Cancelled. Nothing charged.
```

Then check the books, which is the real test of any of it:

```bash
curl -s localhost:8000/vends -H "X-API-Key: $API_KEY"
curl -s localhost:8000/ops/trial-balance -H "X-API-Key: $OPS_API_KEY"
```

### Driving it

```bash
python ussd-gateway/driver.py --scenario all \
  --base http://localhost:8000 \
  --api-key "$API_KEY" --ops-key "$OPS_API_KEY" --ussd-secret "$USSD_SHARED_SECRET"
```

**The scaffold's own `ussd-gateway/driver.py` was not in the working directory**,
so this is a stand-in built from the contract in the brief. Eleven scenarios,
each a failure seen on live short codes, and each followed by a ledger check —
because a screen that says the right thing while the books say something else is
the failure this whole service exists to prevent.

| Scenario | What it forces |
|---|---|
| `happy` | The whole menu to a delivered vend |
| `gateway_retry` | The gateway resends a confirm it got no answer for |
| `double_tap` | Two identical confirms in flight at once |
| `retry_storm` | *Every* callback duplicated, confirm hit six times concurrently |
| `slow_operator` | The operator outlives the gateway's patience |
| `cancel` | Changing their mind at the confirm screen |
| `bad_amount` / `bad_number` | Fat fingers must re-prompt, not end the session |
| `lost_session` | A restart mid-flow |
| `separate_sessions` | Two dials are two vends |
| `unknown_choice` | An option that is not on the menu |

Where the real driver's scenarios differ, the service should not need to change:
the behaviours asserted are the contract — one session one vend, never claim an
outcome we do not have, answer inside the budget — not the wording.

```
11/11 scenarios passed
vends: 9   sessions: 14
sessions that produced more than one vend: none
operator delivery instructions: 9   any sent twice: none
```

## Handling the operator's failures

Sixteen distinct shapes, each named, classified, and carrying its own
justification, in [`src/application/ports/failures.py`](src/application/ports/failures.py).
That file is the whole answer to "which failure is this and how do we treat it?"
— the adapter only detects shapes; it never decides what one means.

### Provably not delivered — refund the agent immediately (3)

| Shape | The operator | Why this is a proof, not a guess |
|---|---|---|
| `connect_refused` | TCP never established | No request bytes can be sent before a connection exists. The only network failure that proves non-delivery. |
| `rejected_bad_request` | 400 / 404 / 422 on deliver | The instruction was refused at the door; it never entered their vending pipeline. |
| `rejected_by_operator` | 2xx with `REJECTED` / `DECLINED` / `INVALID_MSISDN` | A positive, cited statement of non-delivery, in their own words. |

### Outcome genuinely unknown — money stays in suspense (13)

| Shape | The operator | Why not decided |
|---|---|---|
| **`response_timeout`** | **request sent, no reply in time** | **The dangerous one — see below.** |
| `connection_reset` | dropped after the request went out | Tells us exactly as much as a timeout: nothing. |
| `server_error` | 5xx | A 500 can be raised *after* the vend is written and before the response is composed. The status describes their response, not their side effects. |
| `rate_limited` | 429 | Almost certainly rejected at the edge. Almost certainly is not proof. |
| `not_authenticated` | 401 / 403 | Very likely pre-processing, but we cannot prove where the check sits in their pipeline. |
| `duplicate_reference` | 409 | Usually means the *first* attempt succeeded — closer to delivered than failed. Still not a basis for settling. |
| `malformed_body` | 2xx, unparseable | HTTP success is not vend success. |
| `unmapped_status` | 2xx, status we don't know | A new operator status must never be read as either outcome by default. |
| `success_without_reference` | 2xx `SUCCESS`, no transaction id | A success we cannot cite is one we cannot defend in a dispute or match to their settlement file. |
| `still_processing` | 2xx `PENDING` / `PROCESSING` | The operator is telling us the outcome doesn't exist yet. The most honest unknown there is. |
| `no_record_on_query` | 404 on **query** | Cannot distinguish "never delivered" from "no longer retained". |
| `transport_error` | other transport failure | Cannot establish whether the instruction was acted on. |
| `adapter_exception` | *our* bug | A bug on our side says nothing about theirs. Costs a query, not a wrong refund. |

The split is deliberately asymmetric. A shape is only `FAILED` when non-delivery
is a property of the **mechanism**, not an inference about likelihood. `UNKNOWN`
is a large bucket, and that is not indecision: every unknown has a defined way
out, whereas a wrong `FAILED` silently refunds airtime a customer is holding and
nothing ever catches it.

Note `404` appears in both tables. On a delivery instruction it is definitive;
on a *query* it is not. Same status code, different meaning, decided by which
endpoint it came from.

### The shape is a stored value, not prose

`vends.last_failure_shape` is its own column with an enumerated `CHECK`, cleared
on a clean delivery. That matters because the operational question is rarely
"what happened to vend X" — it is "what is the **one** problem holding up these
forty vends":

```json
GET /ops/suspense
"by_failure_shape": { "not_authenticated": { "count": 41, "amount_kobo": 2050000 } }
```

That is one incident with one fix, not forty judgement calls. Grouping by an
error *message* would have made it a `LIKE` query over prose; grouping by a value
makes it a `GROUP BY`. `/ops/review-queue` groups the same way.

### The timeout that committed on the operator's side

This is the case the requirement calls out, and it is why `UNKNOWN` exists as a
first-class state rather than an error branch.

The vend has already committed operator-side. The airtime is on the customer's
phone. We never heard. Every signal available to us is identical to a vend that
never happened.

**We do not resolve it by guessing.** Concretely:

1. The money is already in `suspense:in_flight` — debited from the agent at
   accept time, not yet given to anyone.
2. Nothing posts. Not a settlement, not a refund.
3. The vend goes to `UNKNOWN`, which is a stored state with an owner, not a
   null.
4. Reconciliation **asks** — `GET /vend/{reference}` — and never re-sends. We
   pass a stable idempotency key, but an unreliable operator is exactly the one
   whose idempotency guarantees should not be taken on faith.
5. Whatever the operator says is applied through the same `apply_outcome` path
   as a fast answer. A settlement or a refund, never a coin-flip.
6. If the operator will not say, the vend escalates to a human **still holding
   its money**.

`test_silent_delivery_is_never_refunded` drives exactly this: the fake delivers
successfully but reports a connection reset. The assertion is that the agent is
**not** refunded and the vend settles once the query reveals the truth.

`tests/test_failure_shapes_end_to_end.py` goes further. It builds the app around
the **real** `HttpOperatorClient` and simulates only the socket, then drives all
thirteen reachable shapes through the whole production path — HTTP mapping,
outcome application, ledger posting, reconciliation, escalation. For each one it
asserts the vend ends terminal or owned, the classification matches the table
above, nothing is stranded, the books balance, and

```
cash:bank == Σ agent_float + suspense:in_flight + operator_payable
```

still holds. That is the requirement stated as a test rather than as a paragraph.

### Nothing is stranded

Every vend is in a state that is terminal, or owned by exactly one of two
resolution routes:

| State | Owner | How it leaves |
|---|---|---|
| `PENDING` | reconciler | Provably never sent → dispatch it |
| `DISPATCHING` | reconciler | May have been sent → query it |
| `UNKNOWN` | reconciler | Query, with exponential backoff |
| `MANUAL_REVIEW` | a person | `POST /ops/vends/{id}/resolve` |
| `DELIVERED` / `FAILED` | — | terminal; money has moved exactly once |

Three things enforce this rather than merely describing it:

- **`MANUAL_REVIEW` is reachable from every non-terminal state.** A state that
  cannot escalate is a state a vend can be stranded in. Asserted by
  `test_every_unresolved_state_can_reach_a_human`.
- **The escalation backstop.** Any vend that has spent its attempt budget goes to
  a person on the next touch, whatever state it is in. This closes the one real
  stranding this design could produce: attempts used to be counted only on the
  *query* path, so a vend that kept failing before its state changed would be
  retried by the sweeper forever and never escalate. Every reconciliation touch
  now spends budget, committed before the work that might fail.
- **`GET /ops/stranded`.** Derived from first principles rather than by re-running
  the sweeper's own query: every non-terminal vend must be in a state one of the
  two routes owns. `every_vend_has_a_path_forward` must always be `true`. A new
  `VendStatus` added without wiring it into a route shows up here instead of
  silently accumulating money.

### The resolution mechanism — the door, and what should come through it

Built: `GET /ops/review-queue` is the worklist. Each item carries what a person
needs without going digging — the MSISDN and operator reference to look up, the
amount held, the failure shape that defeated the automatic attempt, and a link to
the full audit trail. `POST /ops/vends/{id}/resolve` applies the judgement,
requiring an `actor` and a `note` recording the evidence, and running through the
identical money movements as an automatic resolution.

Not built, and this is where it should go:

- **Ingest the operator's settlement file.** The real resolution for almost every
  parked vend. Operators publish a daily file of what they actually delivered;
  matching our `operator_reference` and vend id against it resolves the queue in
  bulk with no human judgement at all. This is the single highest-value thing to
  build next, and the review queue exists to be drained by it rather than by
  people.
- **Operator callbacks.** If the scaffold supports webhooks, a late callback is
  just another `apply_outcome` call. Terminal vends already ignore duplicates and
  transitions are compare-and-set, so the plumbing is done — it needs an endpoint
  and signature verification.
- **An ops UI over the queue.** The API is shaped for it; today it is curl.
- **Ageing alerts.** Oldest unresolved vend, and `MANUAL_REVIEW` count by failure
  shape. `not_authenticated` piling up is a credentials incident, not fifty
  individual judgement calls — fix the credential and the pending queries resolve
  every affected vend correctly with no manual work at all.

The last point is the general shape of the argument: because nothing was guessed,
these vends are still *resolvable*. Had we refunded them on a timeout, there
would be nothing left to fix.

## Retry safety

The idempotency key is `(agent_id, client_reference)`, unique in the database —
so two concurrent replays cannot both win a read-then-write race.

- Replay with the **same** body → returns the original vend, `200`, no second
  delivery and no second debit.
- Replay with a **different** body → `409`. Returning the old result would claim
  a request succeeded that was never executed.
- MSISDNs are normalised first, so `08031234567` and `+234 803 123 4567` are one
  request, not two.
- Keys are scoped per agent; two kiosks may both use `txn-1`.

---

## Guarantees, and the tests that hold them

| Guarantee | Test |
|---|---|
| An ambiguous outcome refunds nothing and settles nothing | `test_unknown_holds_the_money_and_refunds_nothing` |
| Silent delivery is discovered, not refunded | `test_silent_delivery_is_never_refunded` |
| A possibly-delivered vend is never re-sent | `test_reconciliation_queries_it_never_redelivers` |
| Exhausted retries park money, never write it off | `test_exhausted_attempts_park_the_money_never_write_it_off` |
| Crash before dispatch is completed; crash during is queried | `test_crash_before_dispatch_is_finished_not_abandoned`, `test_crash_during_dispatch_is_queried_never_resent` |
| Concurrent duplicates create exactly one vend | `test_concurrent_duplicates_create_exactly_one_vend` |
| The same naira cannot fund two vends | `test_float_cannot_be_spent_twice_concurrently` |
| Books balance under every operator behaviour | `test_books_balance_under_a_mixed_workload` |
| A vend is settled **or** refunded, never both | `test_every_naira_is_in_exactly_one_place` |
| Late/duplicate answers never move money twice | `test_settled_vend_ignores_a_late_operator_answer` |
| A slow operator never costs the subscriber their session | `test_a_slow_operator_does_not_cost_the_subscriber_their_session` |
| A detached call settles the vend with no reconciliation | `test_the_detached_call_settles_the_vend_with_no_reconciliation` |
| A late rejection still refunds in full | `test_a_late_rejection_refunds_the_agent` |
| A fast operator still gets a definitive answer | `test_a_fast_operator_still_gets_a_definitive_answer` |
| The deadline spends no reconciliation attempt | `test_the_deadline_does_not_spend_a_reconciliation_attempt` |
| The sweeper leaves an in-flight call alone | `test_the_sweeper_leaves_an_in_flight_call_alone` |
| Shutdown drains in-flight calls; what it abandons stays safe | `test_shutdown_drains_in_flight_calls`, `test_shutdown_abandons_calls_it_cannot_wait_for` |
| The DDL itself states debits = credits | `test_the_schema_states_that_debits_equal_credits` |
| A header declaring unequal sides is refused | `test_a_header_declaring_unequal_sides_is_refused` |
| No entry can unbalance its transfer, even via raw SQL | `test_an_entry_cannot_take_its_transfer_out_of_balance` |
| Every transfer, and the whole book, nets to zero | `test_the_signed_column_makes_the_balance_rule_a_sql_query` |
| The ledger cannot be edited or deleted | `test_history_cannot_be_rewritten` |
| Every money column is an integer | `test_every_money_column_in_the_schema_is_an_integer` |
| A JSON float never becomes a balance | `test_a_non_integer_amount_is_refused_on_the_wire` |
| The three outcomes are distinguishable with no timestamps | `test_the_three_outcomes_are_distinguishable_without_timestamps` |
| Every failure shape maps to its documented classification | `test_each_wire_behaviour_maps_to_its_shape` |
| Only provable non-delivery is ever classified FAILED | `test_only_provable_non_delivery_is_classified_failed` |
| A timeout after an operator-side commit is never called a failure | `test_a_timeout_after_the_operator_committed_is_never_called_a_failure` |
| Every shape, through the **real** adapter, leaves no naira unaccounted for | `test_no_shape_leaves_money_unaccounted_for` |
| The committed timeout is held for a human, not guessed | `test_the_committed_timeout_is_held_for_a_human_not_guessed` |
| The background sweep escalates, then stops claiming the vend | `test_the_background_sweep_escalates_and_then_lets_go` |
| The failure shape is groupable as a value | `test_the_failure_shape_is_a_value_not_prose` |
| No vend is ever stranded, under any failure shape | `test_nothing_is_stranded_under_every_failure_shape` |
| A vend that burns its budget escalates rather than looping | `test_a_vend_that_burns_its_budget_is_escalated_not_retried_forever` |
| Every unresolved state can reach a human | `test_every_unresolved_state_can_reach_a_human` |
| **Concurrent identical requests cannot duplicate a vend** — four ways | `tests/test_no_duplicate_vends.py` |
| One vend id recovers the whole story from the logs | `test_one_vend_id_recovers_the_whole_story` |
| The trace survives into the detached operator call | `test_the_request_id_reaches_the_detached_operator_call` |
| Money movements are stated in the log line, not implied | `test_the_money_movement_is_stated_not_implied` |
| The service refuses to start on a half-configured environment | `tests/test_required_config.py` |
| Zero, negative and non-integer amounts are refused at the edge | `tests/test_schema_validation.py` |
| An agent id can never reshape a ledger account name | `test_an_agent_id_that_could_reshape_the_books_is_refused` |
| An unknown field is refused, not silently dropped | `test_an_unknown_field_is_refused_not_ignored` |
| Nothing invalid ever reaches the ledger | `test_nothing_invalid_ever_reaches_the_ledger` |
| Path and query parameters are validated, not just bodies | `tests/test_path_and_query_validation.py` |
| No route that touches money is reachable without a key | `test_no_route_that_touches_money_is_open` |
| A vending key cannot reach `/ops`, and an ops key cannot vend | `test_a_vending_key_cannot_reach_ops`, `test_an_ops_key_cannot_vend` |
| The key never reaches the logs, not even a prefix | `test_the_key_is_never_written_to_the_logs` |
| A gateway retry of confirm does not vend twice | `test_a_gateway_retry_of_confirm_does_not_vend_twice` |
| A double-tapped confirm does not vend twice | `test_a_double_tapped_confirm_does_not_vend_twice` |
| Every callback retried still produces one vend | `test_every_callback_retried_still_produces_one_vend` |
| A slow operator does not cost the subscriber the session | `test_a_slow_operator_does_not_cost_the_subscriber_the_session` |
| A retry *during* the held window is not a second vend | `test_a_retry_during_the_held_window_is_not_a_second_vend` |
| A lost session is rebuilt from the gateway's history | `test_a_lost_session_is_rebuilt_from_the_gateways_history` |
| An expired session ends rather than silently restarting | `test_an_expired_session_ends_rather_than_silently_restarting` |
| The gateway secret does not open the vending API | `test_the_gateway_secret_does_not_open_the_vending_api` |
| The path-parameter annotation form cannot silently regress | `test_path_constraints_are_actually_enforced` |

Two invariants are asserted after **every** integration test, via
`assert_books_balance`: total debits equal total credits, cached balances agree
with a full replay of the entries, and the suspense account agrees with the set
of open vends.

---

## Architecture (CQRS)

A hard split, not just naming.

```
src/
  domain/          money, ledger posting rules, the vend state machine   (no I/O)
  application/
    commands/      state changes — one transaction, emits events
    queries/       reads — projections only, never the write tables
    ports/         the operator contract
  infrastructure/
    db/            schema and sessions
    repositories/  persistence
    projections/   read models
    operator/      the HTTP adapter
    workers/       the reconciliation sweeper
  api/             HTTP surface
```

- **Commands** change state, run in one transaction, emit domain events, and
  return only an acknowledgement.
- **Queries** never change state and read only projections.
- Projections are applied in the same transaction as the command, so an agent
  who gets a `201` can immediately read their own vend back. Moving to async
  projection later means changing where `project_vend` is called, not the read API.
- Everything is wired in one composition root (`src/container.py`).

**Database-enforced invariants** — these hold even if application code is wrong:

- `total_debits_kobo = total_credits_kobo` — debits equal credits, in the DDL.
- `trg_entry_within_declared_transfer` — no entry can unbalance its transfer.
- `trg_entries_are_immutable` / `_undeletable` — the ledger is append-only.
- `account_balances.balance_kobo >= 0` — an agent physically cannot overspend.
  A bug becomes a failed write, not a silent shortfall.
- `ledger_entries.amount_kobo > 0` — direction lives in `side`, never in a sign.
- `vends.status IN (...)` — the state vocabulary is enumerated, not free text.
- unique `(agent_id, client_reference)` — a replay cannot become a second vend.

The `CHECK` lists are generated from the Python enums at import time, so a new
vend state or transfer reason cannot drift out of sync with the schema.

---

## Logging: the three-in-the-morning case

The question someone will actually ask is *"what happened to vend `vnd_9f3a…`?"*,
and they will ask it of a log file, at night, without having read this codebase.

**One id, one grep, the whole story:**

```bash
grep 'vend_id=vnd_9f3a' service.log     # text format
make trace VEND=vnd_9f3a                 # under compose, either format
```

```
11:36:58  vend accepted and float reserved      vend_event=accepted held_in=suspense:in_flight amount_kobo=50000
11:36:58  calling operator                      vend_event=operator_called idempotency_key=vnd_9f3a
11:37:04  subscriber budget spent before …      vend_event=deadline_exceeded budget_s=6.0
11:37:04  vend request answered                 vend_event=answered status=UNKNOWN
11:37:07  operator replied                      vend_event=operator_replied outcome=DELIVERED elapsed_ms=9011
11:37:07  vend settled                          vend_event=settled money=suspense:in_flight -> operator_payable
```

Six lines: accepted, sent, budget spent, subscriber answered honestly, operator
replied nine seconds later, settled. No guessing about what happened, and no
digging.

What makes that work:

- **Context is bound once, near the edge.** `request_id`, `vend_id`, `agent_id`
  and `client_reference` attach to everything logged underneath — *including
  inside the detached operator call*, because asyncio copies the context when a
  task is created. Without that, a 3am trace would stop at the deadline, exactly
  where it gets interesting. Pinned by
  `test_the_request_id_reaches_the_detached_operator_call`.
- **Access-log lines mention a vend only inside `path=`**, so `grep 'vend_id='`
  returns the narrative and not the polling noise.
- **Every money movement is stated, not implied**:
  `money=suspense:in_flight -> agent_float:AGT-1`. "Where did the naira go" is
  answerable from the line itself.
- **A held vend says where the money is and what happens next**:
  `held_in=suspense:in_flight failure_shape=response_timeout attempt=2 of_max=8
  recheck_in_s=20`. A parked one names the endpoint to resolve it.
- **The caller's `X-Request-Id` is honoured**, echoed in the response header, and
  included in error bodies. An agent quotes one string and it finds everything.
- **`LOG_FORMAT=json`** emits one object per line for a log aggregator; `text`
  stays readable in a terminal. Same fields either way, so
  `jq 'select(.vend_id == "vnd_9f3a")'` is the same query.
- **MSISDNs are masked** (`234803***4567`). A log file is read by more people
  than the audit API is, and the vend id is what you actually need. The full
  number stays available through `/vends/{id}/audit`.

`tests/test_logging.py` asserts the story has no gaps, rather than trusting that
it still works. It breaks the moment a handler stops binding context — which is
otherwise the kind of regression nobody notices until the night they need it.

## Operations

| Endpoint | Purpose |
|---|---|
| `GET /ops/suspense` | **Alert on this.** Money in limbo: how much, whose, how long. Should trend to zero. |
| `GET /ops/trial-balance` | Every account plus the debits-equal-credits proof. `balanced: false` means stop and investigate. |
| `GET /ops/drift` | Cached balances vs a full replay of the entries. |
| `GET /ops/review-queue` | The human worklist: parked vends, with what is needed to resolve each. |
| `GET /ops/stranded` | Proof that every unresolved vend has a route out. Must always be `true`. |
| `GET /vends/{id}/audit` | Every event and ledger entry a vend caused — "where did my money go?", answered from storage alone. |
| `POST /ops/reconcile` | Force a sweep. |
| `POST /ops/vends/{id}/reconcile` | Force one vend, ignoring backoff. |
| `POST /ops/vends/{id}/resolve` | Human resolution of a parked vend. Requires actor and evidence. |

Worth watching alongside the suspense balance: the rate of
`VEND_DEADLINE_EXCEEDED` events. A rise means the operator is slowing down and
more vends are being answered optimistically-held rather than definitively — the
books stay correct, but the subscriber experience is degrading before anything
else shows it.

In a real deployment these sit behind an internal route or an admin scope.

---

## Wiring the scaffold

Two pieces of the scaffold were not in the working directory when this was
built. Both are isolated so that supplying the real thing is a small edit rather
than a redesign.

### The USSD gateway driver

`ussd-gateway/driver.py` here is a **stand-in**, written from the contract
described in the brief — form-encoded `sessionId`/`serviceCode`/`phoneNumber`/
`text` in, `CON`/`END` plain text out, which is the standard convention. The
endpoint implements that contract; if the real driver's scenarios differ, the
behaviours it asserts should not need to: one session one vend, never claim an
outcome we do not have, answer inside the budget.

### The operator service

Not present either, so **two constants** in
`src/infrastructure/operator/http_client.py` are placeholders, both marked
`SCAFFOLD`:

1. `DELIVER_PATH` / `QUERY_PATH` — the endpoint paths.
2. `_STATUS_MAP` — the operator's status vocabulary mapped to ours.

Nothing else changes. Everything above the port is contract-independent, and the
mapping policy is already correct in shape:

- Only a positively-stated success with a citable reference is `DELIVERED`.
- Only a positive rejection is `FAILED`.
- Timeouts, 5xx, unparseable bodies, unrecognised statuses → `UNKNOWN`.
- Failure to establish a TCP connection → `FAILED`, since no request bytes can
  have been sent. This is the only network error treated as definitive.
- A `404` on *query* is `UNKNOWN`, not `FAILED` — "no record" may mean never
  delivered, or merely not retained, and refunding on it would be a guess.

`tests/test_operator_adapter.py` pins all of this against a real httpx transport.

The fake operator in `tests/fakes/operator.py` is **test-only**. Production has
exactly one operator implementation — the HTTP adapter — and no in-process
stand-in is reachable from the main code path.

---

## What I deliberately did not build

Each of these was a decision, not an oversight. The rule I applied: build what
protects the money, describe what protects the business.

**Per-agent identity.** There is now shared-key authentication, with `/ops` on a
separate key — see [Authentication](#authentication). What is still missing is
*who*: every kiosk presents the same secret, so the service can tell an
authorised caller from an unauthorised one but not one agent from another. That
matters for the `actor` recorded against a manual resolution, and for revoking a
single compromised kiosk without rotating everyone. Per-agent credentials, and
`/ops` restricted to an internal network rather than only a key, are the real
answer.

**The settlement-file reconciler.** The brief said the resolution mechanism could
be left for later, and this is the piece I left. It is also the single most
valuable thing to build next — see below. The door is held open deliberately: the
review queue exists, `operator_reference` is stored on every settled vend, and
`apply_outcome` is idempotent, so ingest is a matching loop and a call, not a
redesign.

**Operator callbacks.** Same reasoning, and the plumbing is already done —
terminal vends ignore late outcomes and transitions are compare-and-set. It needs
an endpoint and signature verification, both of which depend on a contract I do
not have.

**Alembic migrations.** `Base.metadata.create_all` only. Correct for a service
whose first deployment this is; wrong the day after. I would not ship a second
version without it, particularly given the ledger triggers, which `create_all`
installs but cannot evolve.

**Postgres.** SQLite with WAL, because it makes the whole thing run with
`docker compose up` and no external dependency. The schema is portable and the
concurrency tests are honest about what they prove — see
[what I am unhappy with](#what-i-am-unhappy-with).

**A metrics exporter.** `/ops/suspense`, `/ops/stranded` and `/ops/drift` are the
numbers worth alerting on, and they are exposed as JSON. Wiring them to
Prometheus or OpenTelemetry is plumbing that would tell you nothing about whether
the numbers are the right ones. Choosing *which* numbers matter was the part I
thought was worth doing.

**Rate limiting and per-agent quotas.** Real, and orthogonal. An agent cannot
overspend their float, which is the limit that protects money; the rest protects
capacity.

**Multi-operator routing and multi-currency.** `OperatorClient` is a port, so a
second operator is a second adapter and a routing decision. Building the routing
before there is a second operator would be guessing at its shape. Money is
hard-coded to integer kobo; multi-currency means a currency on every account and
every amount, and doing it speculatively would have made every signature worse
for no present benefit.

**Automatic correction of amount discrepancies.** If the operator reports
delivering a different amount than we reserved, the vend settles for what we
committed and the discrepancy is logged and flagged. It is not auto-corrected,
because a correction is a reversing transfer against a real counterparty and
that is a decision with a person behind it.

**An ops UI.** The API is shaped for one. Today it is `curl`.

**SMS confirmation for held USSD vends.** The subscriber is told "you will get
an SMS shortly", and no SMS is sent — there is no SMS provider in this exercise.
The vend still resolves correctly and the money is never lost, but the promise in
that screen is currently made by the copy and kept by nothing. Wiring it is one
adapter and a hook on the settle/refund path, which is why the message says it;
shipping without it would mean the screen has to say something vaguer and less
useful.

---

## Two more weeks, in priority order

Ordered by what removes the most risk soonest, not by what is most interesting.

**1. Wire the real operator, and delete my guesses. (Day 1)**
Two constants in `http_client.py` are inferred: the endpoint paths and
`_STATUS_MAP`. Until they are real, my sixteen failure shapes are a hypothesis.
Everything below is speculative work on top of an unverified assumption, so
nothing else starts until this is done and the adapter tests are rewritten
against observed behaviour rather than imagined behaviour.

**2. Postgres, row locks, and Alembic. (Days 2–4)**
SQLite serialises writes, which is why the concurrency tests pass and also why
they prove less than they appear to. On Postgres, `reserve_for_vend` takes
`SELECT ... FOR UPDATE` on the agent's balance row, and the ledger triggers
become `CONSTRAINT TRIGGER ... DEFERRABLE INITIALLY DEFERRED` so the balance
check fires once per transaction instead of once per leg. Then re-run the
30-thread test against real parallelism and see what it finds.

**3. The settlement-file reconciler. (Days 5–7)**
The real drain for the manual queue. Operators publish a daily file of what they
actually delivered; matching it against `operator_reference` and vend id resolves
almost every parked vend in bulk with no human judgement. This is what turns
`MANUAL_REVIEW` from a growing queue into a genuinely rare exception, and it is
the highest-value thing in this list after the two that unblock it.

**4. Move the reconciler out of process, with a real lease. (Days 8–9)**
Today it runs in-process and `claim_unresolved` does not actually *claim* —
two API replicas would both sweep the same vends. The compare-and-set guard makes
that safe but wasteful. A `locked_until` column and a proper claim query, plus a
separate worker deployment, so the API can scale horizontally.

**5. Per-agent credentials. (Day 10)**
Shared-key authentication is in place, with `/ops` on its own key. The next step
is identity: a credential per agent, so a single kiosk can be revoked without
rotating everyone, and so the `actor` on a manual resolution is trustworthy
rather than self-reported. Plus `/ops` on an internal-only route, so the key is
the second line of defence rather than the only one.

**6. Metrics and alerts. (Days 11–12)**
Export what `/ops/*` already computes: suspense balance, age of the oldest
unresolved vend, review-queue depth grouped by failure shape, and
`drift_detected`. Alert on suspense that stops trending to zero, and on any
`by_failure_shape` bucket that spikes — that is an operator incident before it is
forty individual problems.

**7. Operator callbacks. (Day 13)**
If the operator supports webhooks, a late callback resolves a vend in
milliseconds instead of on the next sweep. Small once 1 and 2 are done.

**8. A load test against the real operator. (Day 14)**
Find the actual concurrency ceiling and the real distribution of failure shapes
under load, then tune the deadline, the backoff, and `RECONCILE_MAX_ATTEMPTS`
against measurements instead of against my judgement.

Deliberately not in the two weeks: the ops UI, multi-operator routing, and
multi-currency. None of them reduce the risk of losing money.

---

## AI tooling, and what it got wrong

I built this with **Claude Code** (Anthropic), working interactively rather than
by generating and accepting. It wrote most of the code, all of the first-draft
docstrings, and all of the test scaffolding. The design decisions — three
outcomes instead of two, suspense as a first-class state, query-before-retry,
committing the `DISPATCHING` marker before the network call — came out of the
back-and-forth, and I kept the ones I could defend.

Where it was genuinely good: mechanical breadth. The sixteen-shape failure table,
the parametrised adapter tests, and the schema constraints are the kind of
thorough-but-tedious work it does faster and more completely than I would, and
having it enumerate every shape forced me to actually decide the classification
of each one rather than handle the three I thought of.

### The one that mattered

Writing the operator adapter, it produced:

```python
return Money(int(raw))   # raw is whatever the operator put in the JSON
```

If the operator reports `500.7`, `int()` silently truncates to `500` and that
number goes into a balance. **No test failed. No error was raised.** It reads
completely fine — you have to be specifically looking for it to see it.

I caught it by not reading the code at all. Instead of reviewing the function I
ran the boundaries through it:

```
50000    -> Money(kobo=50000)
500.7    -> Money(kobo=500)     <-- a float silently became money
'500.7'  -> None
500.0    -> Money(kobo=500)
```

The same probe found a second one immediately: the API accepted the JSON float
`500.0` and the boolean `true` as money, because Pydantic's plain `int` coerces
both. Both are now refused — `StrictInt` on the wire, and floats rejected outright
in the adapter rather than rounded, on the grounds that giving up the discrepancy
check for one vend is a small *visible* loss and asserting an invented number is
not.

The lesson I took: for anything touching money, review by probing behaviour, not
by reading. Plausible-looking code is exactly what this tooling is best at
producing, and `int(raw)` is plausible-looking code.

### The second most instructive

Asked for an escalation backstop so no vend could be retried forever, it wrote
the backstop correctly — and the state machine it had written earlier had no
`DISPATCHING → MANUAL_REVIEW` edge, so the escalation it had just built could
never fire. The test returned `409`. It had built a safety mechanism and left the
door it needed closed, in two files it had written itself. Local correctness,
no global view.

A similar shape: it was confidently wrong that SQLAlchemy orders `INSERT`s by
foreign-key metadata. It orders them by mapper *relationships*, so ledger entries
were inserted before their transfer header and hit the FK constraint. That one at
least failed loudly on the first integration run.

### How I worked around it

Nothing about money was accepted on a read-through. Every guarantee is asserted
somewhere a mistake fails a test — debits equal credits enforced by the database
rather than by the code that writes to it, money columns checked to be `INTEGER`
by walking the schema, and the duplicate-vend property proved four separate ways
including against a real server. The pattern is deliberate: assume the code is
wrong and make the environment refuse it.

---

## What I am unhappy with

**The USSD contract is inferred too, though less riskily.** The scaffold's
`ussd-gateway/driver.py` was not present, so the wire format comes from the
brief rather than from a document I could read. The contract itself is
standard and unambiguous — form-encoded in, `CON`/`END` out — so I am far more
confident here than about the operator below. What I cannot claim is that my
eleven scenarios are *their* eleven scenarios.

**The operator taxonomy is a hypothesis, not an observation.** The scaffold's
operator was not in the working directory, so sixteen failure shapes, their
classifications, and `_STATUS_MAP` are reasoned from how operators behave rather
than from how *this* one behaves. The reasoning is sound and the structure is
right — an unrecognised response falls through to `UNKNOWN`, which is safe — but I
am presenting inferred behaviour with more confidence than inferred behaviour
deserves, and that bothers me more than anything else here.

**The concurrency tests prove less than they look like they prove.** SQLite
serialises writes. The 30-thread test against a real uvicorn process is genuine
OS-level parallelism at the HTTP layer, but underneath it the database is doing
the hardest part by refusing to be concurrent at all. On Postgres the same test
would exercise a materially different code path — one without
`SELECT ... FOR UPDATE`, which I have not written. I believe the design is
correct there; I have not demonstrated it.

**Authentication is a shared key, not an identity.** This was absent entirely and
is now a shared `X-API-Key`, split into a vending key and an ops key so a kiosk
credential cannot settle a parked vend. That closes the hole I was most
uncomfortable with. It is still not *identity*: every kiosk presents the same
secret, so the `actor` on a manual resolution remains self-reported, and
rotating a key means rotating it everywhere at once. Per-agent credentials and
an audit trail tied to a real person are the next step, not this one.

**Projections run inside the command transaction.** Pragmatic — a caller can read
their own write immediately, which matters for an agent standing in front of a
customer — but it couples write latency to projection cost and means the read
model cannot be rebuilt without contending with live writes. `rebuild_all` exists
and is honest about being a full rebuild. It is the CQRS seam I would most likely
regret at volume.

**`claim_unresolved` does not claim.** The name is a lie. It selects; it does not
lease. Two sweepers would both pick up the same vends, and only the
compare-and-set guard stops that being a double-settlement. Safe by accident of a
lower layer rather than correct by design, which is exactly the kind of thing I
have been criticising the operator for.

**Some ops queries are O(accounts) round trips.** `GetTrialBalance` and
`GetDriftReport` loop per account rather than aggregating in one statement. Fine
at four accounts and one agent; embarrassing at ten thousand agents, which is one
account each.

**The README is long.** I would rather that than leave the reasoning implicit,
since the reasoning is most of the work here — but a reviewer should not have to
read eight hundred lines to find the argument, which is why the contents table at
the top exists.

**Validation that was only half done.** I added Pydantic constraints to request
bodies and reported them as complete. Path and query parameters were still bare
`str` and `int`: `/agents/agent_float:X/topup` sailed through the rule its own
request body would have rejected, and `?limit=-5` on the reconciliation sweep
reached SQLite as `LIMIT -1` — no limit at all. The trap underneath it is worth
knowing: `Annotated[str, Field(...)]` validates a body and is **silently ignored**
on a path parameter. My first fix used exactly that form, and the probe that was
supposed to confirm it still showed `404`s where I expected `422`s. The
constraints now live in one place and are applied in both forms, with a test that
fails if that regresses.

**A status-code bug that only appeared under real concurrency.** `replayed` was
checked before resolvedness, so a replay of a vend that was still in flight
returned `200`. Sequential tests never saw it — the original always resolved
before the retry arrived. Firing 40 concurrent duplicates at a running service
made it the *common* case: 39 of 40 got `200` with `status: DISPATCHING`, so a
caller treating `200` as terminal would have told the customer the airtime had
landed while the operator had not yet answered. It contradicted a principle I had
written a test for. Fixed, and now covered by
`test_a_replay_of_an_in_flight_vend_reports_it_as_unresolved`.

**A defect I introduced and only caught while documenting.** The operator
readiness probe was originally awaited in the startup path. With no operator
reachable it held the listening socket closed for its full 30-second timeout —
`/health` did not answer, and under compose the container would have looked dead
to its own healthcheck. I had written "never fatal" in the docstring and believed
it, because it is not fatal; it is merely blocking, which for an orchestrator is
nearly as bad. It is now a background task and
`test_startup_is_not_blocked_by_an_absent_operator` holds it there. The
uncomfortable part is that I wrote the anti-pattern into a file whose docstring
argues against coupling availability to a dependency.

**Small things I noticed and left.** `_escalate` takes untyped `session, row`
parameters. `Money` is used inside the domain but plain `int` crosses most
repository boundaries, so the value object stops at a seam it should probably
cross. The full suite takes about a minute, dominated by the real-server test —
`make test-fast` skips it, which is a workaround rather than a fix.
