# foliochain

Homework for the course "Budoucnost je tady: AI agenti" (robot_dreams / Labaverse, Oct–Dec 2026).
Follows up on [folio](https://github.com/jspearo/folio) (homework #3, accounting assistant) and is meant to
replace it later.

- Assignments: [docs/assignments/](docs/assignments/README.md)
- Analysis and plan: [docs/analysis.md](docs/analysis.md)
- Rules for agents: [AGENTS.md](AGENTS.md)
- Task 1, a script with Claude tool use: [src/foliochain/task1/](src/foliochain/task1/README.md)
- Task 3, the monthly processing graph (LangGraph, MCP tools) and the ReAct agent that answers questions about a
  processed month: [src/foliochain/task3/](src/foliochain/task3/README.md)

The work is tracked in the issues of this repo; implementation runs through the `claude-agent` loop.

## How to run live

Live runs call the Claude API, and **every live run costs API credit**; tests and CI never call it. The API key
lives in Bitwarden and only the launched command gets it: it is never in a file or in the repo. You need
PowerShell 7 (`pwsh`) and the [Bitwarden CLI](https://bitwarden.com/help/cli/) (`bw`). The standalone `bw.exe` is
preferred; npm's `bw.cmd` also works, and the scripts then refuse an item name with characters that `cmd.exe` would
interpret (anything other than letters, digits, spaces and `_ . , : / \ @ + = ~ -`).

1. **Once:** log in to the Bitwarden CLI with `bw login`. This is the only manual Bitwarden step; when the vault is
   locked, the scripts run `bw unlock` and `bw` asks for the master password itself.
2. **Store the key** (and again whenever it changes). Get a key at <https://console.anthropic.com/settings/keys>
   (the script prints the link too), run the command and paste the key into the hidden prompt:

   ```powershell
   pwsh scripts/Set-AnthropicKey.ps1
   ```

   On success you see (`updated` instead of `created` on later runs):

   ```text
   Bitwarden item 'foliochain/ANTHROPIC_API_KEY' created; the key was read back and matches.
   ```

   Both scripts accept `-ItemName` for another item, but only names that start with `foliochain/`, so a typo cannot
   overwrite or trash an unrelated vault item.

   If Bitwarden has more than one item with that name, both scripts stop without changing anything and point to
   `pwsh scripts/Set-AnthropicKey.ps1 -RemoveDuplicates`. That run lists the items (id and last change only), asks
   which one to keep, stores the key in it, moves the others to the Bitwarden trash and checks that one is left.

3. **Run** a command through the launcher. It puts `ANTHROPIC_API_KEY` into the environment of that command only
   and exits with its exit code:

   ```powershell
   pwsh scripts/Invoke-Foliochain.ps1 uv run python -c "from foliochain import config; print(config.model(), config.api_key())"
   ```

   On success you see the model and a redacted key, never the key itself:

   ```text
   claude-sonnet-5-5 ApiKey(<redacted>)
   ```

   The live runs use the same form, e.g. `pwsh scripts/Invoke-Foliochain.ps1 uv run python -m foliochain.task1 …`
   or `pwsh scripts/Invoke-Foliochain.ps1 docker compose up`. `FOLIOCHAIN_MODEL` selects another model (default
   `claude-sonnet-5-5`); see [.env.example](.env.example).

**Check the Bitwarden setup** on a new machine, or after updating `bw` or PowerShell. This needs no API key and costs
no API credit; the only prompt is `bw`'s master password prompt when the vault is locked:

```powershell
pwsh scripts/Test-FoliochainBitwarden.ps1
```

It uses a throw-away item `foliochain/selftest-<random>` with fictional keys and never reads or changes your key
item. It stores and updates a key in that item, reads it back, runs the launcher with a child that checks it got that
key and no `BW_SESSION`, and moves the item to the Bitwarden trash. On success you see one line (`bw.exe` or
`batch file bw.cmd through cmd.exe`, and `already unlocked` when `BW_SESSION` was set):

```text
foliochain self-test passed: bw (bw.exe, vault unlocked by bw unlock --raw) stored, updated and read back a fictional key; the launcher passed it to its child without BW_SESSION and returned the child's exit code; the test item was moved to the trash.
```

Anything else ends with a `foliochain:` error message and a non-zero exit code.

## Task 2 runtime

Postgres with the demo month and LangFlow, started, stopped and reset with one PowerShell command each
(`pwsh task2/stack.ps1 up|stop|reset`); the database passwords and the Claude API key come from Bitwarden. See
[task2/README.md](task2/README.md). The LangFlow agent (Claude, a read-only SQL tool and a calculator), which `up`
loads ready to use, is described in [task2/langflow/README.md](task2/langflow/README.md).

## Demo month

All tasks work on one **fictional** accounting month: invoices (PDF and photographed-receipt JPG), the `.eml`
e-mails that carry them, the expected monthly suppliers and a `manifest.json` with the ground truth, including
planted exceptions (a missing supplier, a duplicate invoice, a wrong VAT amount and an unexpected supplier). The same
month and seed always give byte-identical files. Every name, address, identifier and amount is made up: ICO, DIC and
IBAN deliberately fail their checksums, and all e-mail addresses and URLs use the reserved `.example` domain.

Tasks generate the month themselves through the Python API, so nobody has to run anything first:

```python
from foliochain.demo import ensure_month

manifest = ensure_month("2026-11", "data/demo/2026-11")  # generates it, or reuses a matching complete month
```

`generate_month` writes into an empty or new directory, `load_manifest` reads a generated month into typed objects
(`Decimal` amounts, `datetime.date` dates) and rejects a manifest with malformed paths or dangling references.
For developers, `uv run python -m foliochain.demo --month 2026-11`
does the same as `ensure_month` and prints a summary; the output goes to `data/demo/<month>/` (git-ignored, never
committed), `--out` and `--seed` override the directory and the seed.

`manifest.json` (sorted keys, amounts as decimal strings) has these top-level keys:

- `month`, `seed`, `schema_version`, and `expected_suppliers_file` (the copied `expected-monthly.yaml`);
- `company`: the buyer on every document; `suppliers`: every supplier that appears, with `expected: true/false`;
- `documents`: one entry per document file (supplier, invoice number, dates, net, VAT rate, VAT, gross, the e-mail
  that carries it, `exceptions`, `duplicate_of`, and `expected_vat` on a `wrong_vat` document);
- `emails`: each `.eml` with from, to, subject, date and the attached document ids (empty for a newsletter);
- `missing`: expected suppliers without an invoice;
- `totals` and `expected_totals`: net, VAT and gross, overall and per VAT rate, without duplicates.

`totals` sum the amounts **stated** on the documents (including the planted wrong VAT), for reporting invoice totals;
`expected_totals` use the VAT recomputed as net × rate rounded half-up, for checking a VAT calculation.
