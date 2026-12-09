# Task 2 runtime: Postgres with the demo month, and LangFlow

The no-code agent of task 2 works on a Postgres database that holds the **fictional** demo month
(see [Demo month](../README.md#demo-month)). LangFlow runs next to it. Both run in Docker Desktop on Windows, and
their ports are bound to `127.0.0.1` only. One PowerShell command starts, stops or resets everything. The LangFlow
flow (an agent with Claude, a SQL tool on the read-only role and a calculator) is in [langflow/](langflow/README.md);
`up` loads it and sets its variables.

## What you need

- PowerShell 7 (`pwsh`), Docker Desktop (running), and the [Bitwarden CLI](https://bitwarden.com/help/cli/) (`bw`).
- **The only manual steps:** `bw login` once, storing the Claude API key once with `pwsh scripts/Set-AnthropicKey.ps1`
  (see [../README.md](../README.md)), and typing the master password when `bw unlock` asks for it (the script runs
  `bw unlock` itself when the vault is locked). No environment variable and no `.env` file is needed.
  (Only if Bitwarden ever holds two items with the same name, `repair` asks which one to keep.)

## The actions

Run them from the repository root.

**Start** (first run: creates the Bitwarden items, downloads the images and loads the demo month; every run
recreates the LangFlow container, hands it the Claude API key and the read-only password over stdin and sets the
flow's variables, see [langflow/README.md](langflow/README.md)):

```powershell
pwsh task2/stack.ps1 up
```

On success you see (the two `Created` lines only on the first run, and Docker's progress in between):

```text
Created Bitwarden item 'foliochain/task2-postgres-admin' with a new random password; it was read back and matches.
Created Bitwarden item 'foliochain/task2-postgres-reader' with a new random password; it was read back and matches.
Starting Postgres and LangFlow (Compose project 'foliochain'); the first run downloads the images ...
foliochain task 2 is up (Compose project 'foliochain'):
  LangFlow  http://127.0.0.1:7860
  Flow      foliochain task 2 agent (model claude-sonnet-5-5; open it and click Playground)
  Postgres  127.0.0.1:5432, database foliochain
            read-only role foliochain_reader (password: Bitwarden item 'foliochain/task2-postgres-reader')
            admin role foliochain_admin (password: Bitwarden item 'foliochain/task2-postgres-admin')
```

`up` is also the plain `pwsh task2/stack.ps1`. It waits up to 300 seconds until Postgres accepts the read-only login
with its Bitwarden password, LangFlow answers on its port and the flow's variables are set (`-ReadyTimeoutSeconds`
changes the limit). Each
check gets the time left until that limit (at least 5 seconds); a `docker exec` that hangs is stopped then, so `up`
always ends.

**Stop** (keeps the data):

```powershell
pwsh task2/stack.ps1 stop
```

On success you see:

```text
Stopped: no foliochain container is running; volumes foliochain_postgres-data and foliochain_langflow-data are kept. Start again with: pwsh task2/stack.ps1 up
```

Running it again says `The foliochain stack is already stopped; ...`, and without any stack
`No foliochain stack exists (Compose project 'foliochain'); nothing to stop.`

**Reset** (removes the containers and both volumes, so the next `up` loads the demo month again; the Bitwarden items
stay):

```powershell
pwsh task2/stack.ps1 reset
```

On success you see:

```text
Reset: every container and volume of Compose project 'foliochain' is removed; the Bitwarden items are kept. The next pwsh task2/stack.ps1 up loads the demo month again.
```

Running it again says `Nothing to reset: Compose project 'foliochain' has no container and no volume.`

**Repair the Bitwarden items** (only when `up` stops with `Run: pwsh task2/stack.ps1 repair`, i.e. on duplicate items,
an item that is not a Login item, an item without a password, or a password with characters other than printable
ASCII; needs no Docker):

```powershell
pwsh task2/stack.ps1 repair
```

With duplicates it lists them (id and last change only, never contents) and asks for the number of the one to keep.
On success you see, for example:

```text
Repaired Bitwarden item 'foliochain/task2-postgres-admin': 1 item(s) moved to the Bitwarden trash.
Bitwarden item 'foliochain/task2-postgres-reader' is fine; nothing to repair.
Run pwsh task2/stack.ps1 up: it sets the database roles to the Bitwarden passwords.
```

An item without a usable password gets a new random password (read back and checked). An item that is not a Login
item (e.g. a secure note) is replaced by a new Login item with the same name, a new random password (read back and
checked) and the old item's notes, custom fields, folder and collections; the old item goes to the Bitwarden trash,
where it stays restorable with everything else it held. Duplicates and replaced items go to the trash only after the
kept item holds a usable password, and `repair` then checks that exactly that Login item is left. Healthy items are never written, so running it again says
`Nothing to repair; pwsh task2/stack.ps1 up can use the Bitwarden items as they are.`

`stop` and `reset` never use Bitwarden; `repair` never uses Docker. Every action checks its own result and ends with
a `foliochain:` error message and a non-zero exit code if something is missing or fails (for example "The Docker
engine is not running", "Bitwarden CLI is not logged in. Run bw login once", or which container is still running).

## URLs, ports and roles

| What | Address | Override |
|---|---|---|
| LangFlow | <http://127.0.0.1:7860> | `FOLIOCHAIN_LANGFLOW_PORT` |
| Postgres | `127.0.0.1:5432`, database `foliochain` | `FOLIOCHAIN_POSTGRES_PORT` |

The ports are bound to `127.0.0.1`, so nothing outside the PC reaches them. To use another port, set the variable
before `up`, e.g. `$env:FOLIOCHAIN_POSTGRES_PORT = '15432'; pwsh task2/stack.ps1 up` (names in
[.env.example](../.env.example)). `FOLIOCHAIN_TASK2_PROJECT` replaces the fixed Compose project name `foliochain`;
it is for tests only.

| Role | Bitwarden item (password field of a Login item) | May |
|---|---|---|
| `foliochain_admin` | `foliochain/task2-postgres-admin` | everything (owner of the tables, superuser) |
| `foliochain_reader` | `foliochain/task2-postgres-reader` | log in to `foliochain` and `SELECT` the three tables and three views below, nothing else |

The read-only role is for the agents. Its sessions start read-only (`default_transaction_read_only = on`), but that
is only a guard: its privileges alone keep it read-only. Even after `SET default_transaction_read_only = off` or
`SET SESSION CHARACTERISTICS AS TRANSACTION READ WRITE`, `INSERT`, `UPDATE`, `DELETE`, `TRUNCATE`, `CREATE TABLE`,
`CREATE TEMP TABLE` and `CREATE SCHEMA` fail with SQLSTATE `42501`, and so does creating, writing, truncating or
removing a large object (`lo_creat`, `lo_create`, `lo_from_bytea`, `lo_put`, `lowrite`, `lo_truncate`,
`lo_truncate64`, `lo_unlink`), which would store data without any table or schema privilege. It cannot connect to
the other databases. Like every Postgres role, it can still change its own password and its own session defaults
(`ALTER ROLE foliochain_reader ...`); no privilege takes that away. The next `up` sets its password back to the
Bitwarden one.

## Passwords: Bitwarden only, never plaintext at rest

`up` runs `bw sync` first and decides everything from the synced vault. For each item: exactly one item → its
password is reused (never overwritten); no item → a random 32-character password is generated, stored in a new item
(item JSON over stdin), read back and checked before Docker is touched; anything doubtful (duplicate items, an item
that is not a Login item, an item without a password, a failed lookup or sync) → the script stops and creates or
replaces nothing; for duplicates, items that are not Login items and unusable passwords it names `pwsh task2/stack.ps1 repair` (see above), never a manual vault edit. The Bitwarden
session stays in the script's memory and reaches `bw` only through its environment.

Docker keeps a container's `environment` in plaintext in its configuration (`docker inspect`), even after it stops,
so no password is ever passed that way. Instead:

1. The compose file contains no password. The Postgres image needs a first superuser password to initialise; it reads
   it from `/proc/sys/kernel/random/uuid`, a fresh random value nobody ever knows.
2. On a fresh volume the image loads `db/schema.sql`, `db/roles.sql` and `db/seed.sql`. The read-only role has no
   password yet, so it cannot log in.
3. After start, `stack.ps1` computes a SCRAM-SHA-256 verifier of each Bitwarden password (new random salt) and sends
   `ALTER ROLE … PASSWORD 'SCRAM-SHA-256$…'` to `psql` over `docker exec` stdin. The plaintext never reaches Postgres,
   so it cannot end up in the server log, the WAL or the data volume. This also updates the roles when a Bitwarden
   password changed.
4. To check the login, the plaintext goes once over `docker exec` stdin into a short-lived `psql` inside the
   container, which logs in over TCP.

[`db/pg_hba.conf`](db/pg_hba.conf) requires SCRAM for every TCP connection (`host all all all scram-sha-256`): a login
from the host without a password, or with a wrong one, fails for every role, and every stored password
(`pg_authid.rolpassword`) is a `SCRAM-SHA-256$` verifier. Only the Unix socket inside the container trusts local
users; it is reachable only through `docker exec`.

What may persist: the Bitwarden vault items and the SCRAM verifiers in `pg_authid`. The plaintext scan
([`foliochain.task2.scan`](../src/foliochain/task2/scan.py)) checks that no password is anywhere else: `docker
inspect` of every project container and image, `docker logs`, the exported container filesystems (`docker export`),
the contents of the project volumes, and the host files a run creates. It reports only "value #N found in ...", and
every line it prints (including file, container and volume names, host paths and unreadable-file errors) has each
value replaced by `<value #N>`; a directory it cannot list is an error. The integration test runs it after `up` and
after `stop`, with the Claude API key (a fictional one in the test) among the scanned values. LangFlow's database
connection keeps this scan passing: the read-only password and the API key reach the LangFlow process only over
`docker exec` stdin (never `environment`, `env_file` or build args), the URL LangFlow stores has no password, and
the API key is stored only encrypted (see [langflow/README.md](langflow/README.md)).

## Database: schema and mapping from the manifest

[`db/schema.sql`](db/schema.sql) defines the tables; [`db/seed.sql`](db/seed.sql) is generated from #3's demo month
(month `2026-11`, seed `1103`) by `uv run python -m foliochain.task2.seed write` and committed, so the host needs only
Docker. The loader reads the month through `foliochain.demo.build_month`, and the expected-supplier catalogue
(`expected-monthly.yaml`) that the manifest references. Money columns are `numeric(12, 2)`; amounts are copied
exactly, never through floats.

| Manifest or catalogue element | Table and columns |
|---|---|
| each entry of every document collection (`documents`), duplicates included | one `documents` row; `source_collection` = the collection name |
| `documents[].id`, `supplier_id`, `invoice_number`, `currency`, `format`, `file`, `email` | `document_id`, `supplier_id` (FK), `invoice_number`, `currency`, `format`, `file`, `email_file` |
| `documents[].issue_date`, `delivery_date`, `due_date` | `issue_date`, `delivery_date`, `due_date` |
| `documents[].net`, `vat_rate`, `vat`, `gross` (as stated on the document) | `net`, `vat_rate`, `vat_stated`, `gross_stated` |
| net × `vat_rate` rounded half-up (`expected_vat` on a `wrong_vat` document) | `vat_corrected`, `gross_corrected` = `net` + `vat_corrected` |
| `documents[].exceptions`, `duplicate_of` | `exceptions` (text array), `duplicate_of` (nullable FK to `documents`) |
| `suppliers[]` referenced by documents, plus every catalogue supplier | one `suppliers` row per id: `name`, `category`, `default_vat_rate`, `expected`, `address`, `email`, `web`, `ico`, `dic`, `ic_dph`, `iban` (a catalogue-only supplier has only the catalogue fields) |
| catalogue `suppliers[]` (`expected-monthly.yaml`) | one `expected_suppliers` row: `supplier_id` (FK), `position` (catalogue order), `invoice_prefix`, `net_min`, `net_max` |
| `missing` | not stored: it is the query "expected suppliers without a document" (view `missing_expected_suppliers`) |
| `totals`, `expected_totals` | not stored: sums over `documents` without duplicates (views `month_totals`, `vat_by_rate`) |
| `company`, `emails`, `month`, `seed`, `schema_version` | not loaded (the agent answers questions about the documents) |

**Expected row counts** (reported by `uv run python -m foliochain.task2.seed expected`, from the manifest and the
catalogue only, never from the seed):

- `documents` = the number of entries in all document collections, duplicates included (2026-11: 12, one of them a
  duplicate);
- `suppliers` = the number of distinct ids among the documents' `supplier_id`s and the catalogue ids (2026-11: 11 =
  10 expected suppliers, including the one without a document, + 1 unexpected supplier);
- `expected_suppliers` = the number of catalogue entries (2026-11: 10).

The same report has every manifest total (`totals`, `expected_totals`, overall and per VAT rate) and the `missing`
set; the DB check compares the database with these values.

### Example queries

Totals with stated VAT and with corrected VAT, both without duplicates (or `SELECT * FROM month_totals`):

```sql
SELECT sum(net) AS net, sum(vat_stated) AS vat_stated, sum(gross_stated) AS gross_stated,
       sum(vat_corrected) AS vat_corrected, sum(gross_corrected) AS gross_corrected
FROM documents
WHERE duplicate_of IS NULL;
```

```text
   net   | vat_stated | gross_stated | vat_corrected | gross_corrected
---------+------------+--------------+---------------+-----------------
 1190.73 |     267.12 |      1457.85 |        266.65 |         1457.38
```

VAT per rate (or `SELECT * FROM vat_by_rate`):

```sql
SELECT vat_rate, sum(net) AS net, sum(vat_stated) AS vat_stated, sum(vat_corrected) AS vat_corrected
FROM documents
WHERE duplicate_of IS NULL
GROUP BY vat_rate
ORDER BY vat_rate;
```

```text
 vat_rate |   net   | vat_stated | vat_corrected
----------+---------+------------+---------------
     0.05 |    9.50 |       0.95 |          0.48
     0.19 |  137.88 |      26.20 |         26.20
     0.23 | 1043.35 |     239.97 |        239.97
```

Expected suppliers without a document (or `SELECT * FROM missing_expected_suppliers`):

```sql
SELECT e.supplier_id, s.name
FROM expected_suppliers AS e
JOIN suppliers AS s USING (supplier_id)
WHERE NOT EXISTS (SELECT 1 FROM documents AS d WHERE d.supplier_id = e.supplier_id)
ORDER BY e.position;
```

```text
 supplier_id |          name
-------------+------------------------
 insurance   | Pokojna Poistovna a.s.
```

## Checks

Everything runs in CI (job `task2` in [ci.yml](../.github/workflows/ci.yml)); locally:

```bash
uv run python -m pytest -q                       # seed loader, freshness, scan, repo checks, Pester suites
uv run python -m foliochain.task2.seed check     # committed seed equals fresh output
pwsh -NoProfile -Command "Invoke-Pester -Path tests/powershell/Stack.Tests.ps1"   # stack.ps1 with fake bw + docker
uv run python -m foliochain.task2.dbcheck        # Docker on Linux: throw-away Postgres against the manifest
FOLIOCHAIN_DOCKER_TESTS=1 uv run python -m pytest -q tests/test_task2_docker.py  # Docker: up, stop, up, reset
uv run python -m foliochain.task2.loadcheck      # Docker: the LangFlow flow loads in the pinned image
uv run python -m foliochain.task2.smoke          # Docker: LangFlow startup and restart with fictional values
```

The LangFlow checks are described in [langflow/README.md](langflow/README.md#checks).

The **DB check** starts only Postgres under its own Compose project (`foliochain-check-<random>`, throw-away volumes,
a free port), with random passwords delivered as `stack.ps1` does and never printed. It waits for the seed (180 s,
`--timeout`; a probe that hangs is stopped at that limit, but not before 5 s), checks every table's row count, both
totals and VAT per rate with SQL aggregates, the missing suppliers, the read-only role, the password and SCRAM
rules, and runs the plaintext scan. It removes its containers and volumes on success, failure and interruption,
checks that the fixed-name `foliochain` project is unchanged, and exits non-zero naming what differs. The **integration test** runs `stack.ps1 up`, `stop`, `up`, `reset` with real
Docker and a fake `bw` under a unique project and free ports, runs the plaintext scan after `up` and after `stop`,
and always removes what it created.

To scan a project by hand, pipe the values to it, one per line (never as arguments, never via a file):
`<command that prints the values> | uv run python -m foliochain.task2.scan --project <name> [--path <dir>]`. It
prints only where a value was found, never the value.
