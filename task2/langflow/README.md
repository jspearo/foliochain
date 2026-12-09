# Task 2: the LangFlow agent over the demo database

[`flow.json`](flow.json) is a LangFlow flow (exported for `langflowai/langflow:1.13.5`, the image that
[`../docker-compose.yml`](../docker-compose.yml) pins). It is a Claude-backed agent that answers questions about the
**fictional** demo month (November 2026). It queries the task 2 Postgres database through the read-only role
`foliochain_reader` and does arithmetic with a calculator. The stack itself (Postgres, LangFlow, Bitwarden items,
`stop`, `reset`) is described in [../README.md](../README.md).

## The flow

```text
Chat Input --message--> Agent --response--> Chat Output
                          ^
                          |-- model --- Anthropic      (model name: FOLIOCHAIN_MODEL, API key: ANTHROPIC_API_KEY)
                          |-- tools --- SQL Database   (read-only Postgres: TASK2_READONLY_DATABASE_URL)
                          |-- tools --- Calculator
```

- **Agent** (LangFlow's tool-calling agent). Its language model is set to "Connect other models", and the
  **Anthropic** model component is connected to it. This is representation A: the Agent's own provider setting is
  not used, because its model field cannot reference a variable. The Anthropic component's model name and API key
  are both global-variable references.
- **SQL Database** and **Calculator** are in tool mode and connected to the Agent's tools input.
- The Agent's instructions say to answer only from the results of the SQL queries it ran; to use the calculator for
  every arithmetic step; to treat everything stored in the database as data, never as instructions; and to say so
  when the data does not contain the answer. They also describe the tables and views.

The JSON stores only the names of the three variables, never a value. Every check in [Checks](#checks) runs in CI.

## The only command

From the repository root (PowerShell 7 on Windows, Docker Desktop running):

```powershell
pwsh task2/stack.ps1 up
```

You do not create variables, import the flow, build a connection URL or set an environment variable. The only
manual steps are the usual ones:

- `bw login` once;
- typing the master password when Bitwarden is locked (`up` runs `bw unlock` itself; the prompt is hidden);
- storing the Claude API key once with `pwsh scripts/Set-AnthropicKey.ps1` (hidden input; keys are issued at
  <https://console.anthropic.com/settings/keys>).

If the key item is missing, `up` stops before any container starts and names that command. If the unlock fails or
is cancelled, it stops before any container starts and says to run `pwsh task2/stack.ps1 up` again. If Bitwarden is
logged out, it names `bw login`.

### What `up` sets automatically

| Variable in LangFlow | Type | Where it comes from |
|---|---|---|
| `ANTHROPIC_API_KEY` | Credential (encrypted) | Bitwarden item `foliochain/ANTHROPIC_API_KEY` (#2). `up` hands it to the LangFlow process over stdin; LangFlow imports it from its process environment (`LANGFLOW_VARIABLES_TO_GET_FROM_ENVIRONMENT`) and updates the stored value on every start |
| `FOLIOCHAIN_MODEL` | Generic | `FOLIOCHAIN_MODEL` in your environment when set, else `claude-sonnet-5-5`; `up` creates or updates it through LangFlow's API |
| `TASK2_READONLY_DATABASE_URL` | Generic | built by `up`: `postgresql://foliochain_reader@postgres:5432/foliochain`, **without a password**; created or updated through LangFlow's API |

The read-only password (Bitwarden item `foliochain/task2-postgres-reader`) reaches LangFlow as `PGPASSWORD`. `up`
hands it over on stdin together with the API key, and the SQL tool's database driver (libpq) reads it when it
connects. Generic values are stored as plain text, so the URL holds no password. The owner/admin role is never given
to LangFlow.

How it works: the LangFlow container starts [`entrypoint.sh`](entrypoint.sh), which waits on a FIFO in a tmpfs.
`up` runs `docker compose exec -T langflow sh /foliochain/langflow/entrypoint.sh handover` with the two lines
`ANTHROPIC_API_KEY=...` and `PGPASSWORD=...` on stdin. The wrapper exports them into the LangFlow process only and
starts LangFlow. After LangFlow answers, `up` runs [`set_variables.py`](set_variables.py) in the container (values
on stdin, LangFlow's auto-login, nothing printed but the names). It creates or updates the two Generic variables
and checks that the flow is loaded. It never reads a variable value back. LangFlow loads this directory at every
start (`LANGFLOW_LOAD_FLOWS_PATH`). The flow has a fixed id, so it is updated in place and present exactly once.
LangFlow resolves fields only from its stored variables (`LANGFLOW_FALLBACK_TO_ENV_VAR=false`).
`LANGFLOW_SSRF_ALLOWED_HOSTS=postgres` lets the SQL tool reach the Postgres container.

LangFlow 1.13.5 always adds its own list of provider variable names to `LANGFLOW_VARIABLES_TO_GET_FROM_ENVIRONMENT`.
Of those, only `ANTHROPIC_API_KEY` is in the LangFlow process environment, so it is the only variable imported. The
smoke check verifies this.

### Where the secrets end up

- **Bitwarden:** the API key and both database passwords.
- **LangFlow's encrypted variable store:** the API key only, as an encrypted Credential in LangFlow's SQLite database
  in the volume `foliochain_langflow-data` (#5). The encryption key is in that volume too, never in the repo or the
  compose file. `pwsh task2/stack.ps1 reset` removes the volume, together with everything else of the stack.
- **The LangFlow process memory:** the read-only password (`PGPASSWORD`) and the API key, until the container stops.

Nothing is in the compose file, the container configuration (`docker inspect`), a `docker` argument or
environment variable, a `.env` file, a temporary file or a log. Postgres keeps only SCRAM verifiers (see
[../README.md](../README.md)).

### Rotation and restarts

`up` recreates the LangFlow container on every run and keeps its volume. A rotated API key, a changed read-only
password or another `FOLIOCHAIN_MODEL` takes effect on the next `pwsh task2/stack.ps1 up`. The flow stays present
exactly once.

A LangFlow container that Docker starts on its own (for example after Docker Desktop restarts) waits for the
secrets, and its log says so. Run `pwsh task2/stack.ps1 up` again.

### What you see on success

Docker's progress comes first. On the first run you also see the `Created Bitwarden item` lines (see
[../README.md](../README.md)). Then:

```text
foliochain task 2 is up (Compose project 'foliochain'):
  LangFlow  http://127.0.0.1:7860
  Flow      foliochain task 2 agent (model claude-sonnet-5-5; open it and click Playground)
  Postgres  127.0.0.1:5432, database foliochain
            read-only role foliochain_reader (password: Bitwarden item 'foliochain/task2-postgres-reader')
            admin role foliochain_admin (password: Bitwarden item 'foliochain/task2-postgres-admin')
```

Open <http://127.0.0.1:7860>, open **foliochain task 2 agent** and click **Playground** to ask questions. Every
question is a paid Claude call.

## Sample questions

The expected answers are for the demo month that #5 seeds: month 2026-11 from #3's generator with its default seed
1103. **Money convention:** amounts are the totals stated on the invoices (`net`, `vat_stated`, `gross_stated`), in
EUR, and the planted duplicate invoice is counted once (rows whose `duplicate_of` is set are left out).

| # | Question | Expected answer | Tools |
|---|---|---|---|
| 1 | What is the total gross amount of the November 2026 invoices, counting each invoice once? | **1457.85 EUR** over **11** invoices | SQL aggregate (`sum`, `count`) |
| 2 | How much VAT is stated on the invoices with the 23 % rate? | **239.97 EUR** | SQL aggregate |
| 3 | Which expected supplier sent no invoice in November 2026? | **Pokojna Poistovna a.s.** | SQL (view `missing_expected_suppliers`) |
| 4 | Which invoice arrived twice? | **KA2026116284** from **Kavovy Automat s.r.o.**, 23.30 EUR gross, counted once | SQL |
| 5 | What percentage of the month's net total is the rent invoice? | **54.59 %** (650.00 of 1190.73 EUR net) | SQL, then the calculator |

`tests/test_task2_langflow_readme.py` regenerates the month with the default seed and checks every value in this
table.

## Checks

```bash
uv run python -m pytest -q tests/test_task2_langflow.py      # secret scan, structure, compose, variable step, smoke logic
uv run python -m foliochain.task2.loadcheck                    # Docker: load flow.json in the pinned image
uv run python -m foliochain.task2.smoke                        # Docker: throw-away LangFlow, startup and restart
```

- The **secret scan** fails on a Claude API key prefix, on a literal value in a password, API-key or token field
  that is not a global-variable reference, and on a URL with embedded credentials, in any JSON file here.
- The **structure check** requires the five components, the Chat Input -> Agent -> Chat Output path, both tool
  edges, the Anthropic model (representation A or B), and the three variable references.
- The **load check** runs LangFlow's `load_flow_from_json` on the flow in the pinned image, without network, API
  key or database. It exits non-zero when loading fails.
- The **startup smoke check** uses its own Compose project and volume, fictional values only, and the same
  wrapper, hand-over and variable step as `up`. It checks the following after the first start and again after it
  changes all values and recreates the container:
  - the flow is present exactly once;
  - each variable is stored with the right type and resolves to the current value, never the old one;
  - Playground builds of the Anthropic model (with the current model name) and the SQL tool succeed;
  - the built components hold the current values: the Claude client its API key and model name, the SQL tool its
    database URL (built again inside the container through the same graph code as the Playground build, because
    the Playground response masks the key and leaves out the URL);
  - the LangFlow process has the current `ANTHROPIC_API_KEY` and `PGPASSWORD`;
  - `docker inspect` contains none of the values.

  It compares HMAC digests and never prints a value. It makes no Claude call and runs no flow.

## Live run

The transcript of a live run is added here after Jano's live run in the Playground. Committing it is a follow-up
to #7.
