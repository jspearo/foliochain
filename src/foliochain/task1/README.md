# Task 1: LLM API + tool

A Python script that sends a question to the Claude API and lets the model call two deterministic tools. Each tool
result goes back to the model as a `tool_result`, and the model writes the final answer from it. The script prints
every step, so the request → `tool_use` → `tool_result` → answer cycle is visible both in the code and in the output.

The tools do all the arithmetic with `Decimal`; the model only chooses what to ask them.

| Tool | What it computes |
|---|---|
| `calculate_vat` | Splits one amount into net, VAT and gross at a Slovak VAT rate (23, 19, 5 or 0 %), from net to gross or from gross to net, rounded half-up to cents so that net + VAT = gross exactly. |
| `invoice_totals` | Totals of the fictional demo month's invoices, for one supplier or all, without duplicate copies: net, VAT and gross as stated on the invoices and with the VAT recomputed from each net and rate, overall and per rate, plus the ids of invoices whose stated VAT is wrong. |

Both tool definitions use `strict: true`, and the script checks every input again before it runs a tool. A bad input,
an unknown tool or a failing tool goes back to the model as a `tool_result` with `is_error: true`, and the loop goes
on.

## Run it

Every live run costs API credit. Run it through the launcher from the repository root (see
[How to run live](../../../README.md#how-to-run-live)). The launcher gives the API key from Bitwarden to this one
command only:

```powershell
pwsh scripts/Invoke-Foliochain.ps1 uv run python -m foliochain.task1
```

Without a question the script asks a fixed one about the demo month's totals and wrong VAT. To ask your own, pass it
as one argument, e.g. `… python -m foliochain.task1 "What is the VAT in 250 EUR gross at 19 %?"`.

| Option | Meaning |
|---|---|
| `--manifest PATH` | Use this demo month's `manifest.json` (or its directory). It is only loaded, never generated. |
| `--verbose` | Also print each response's raw content blocks and its `stop_reason`. |
| `--max-iterations N` | Stop after N API requests without a final answer (default 10). |

The model comes from `FOLIOCHAIN_MODEL` (default `claude-sonnet-5-5`).

**The demo month is generated automatically.** Without `--manifest`, the first run writes the fictional month to
`data/demo/2026-11/` (git-ignored) and later runs reuse it unchanged. There is no separate step.

A successful run prints the question, each tool call and its result, the answer and the token count, and exits
with 0. Anything else ends with a single `python -m foliochain.task1: error: …` line on stderr and a non-zero exit
code: a missing key, a key the API rejects, a refusal, a cut-off answer, the iteration cap or an API error. The key
never appears in the output. An API error line names only the HTTP status and the error class, with a fixed hint; the
API's own error message is not printed, because it could echo request data.

## Where the loop is

Everything is in [`loop.py`](loop.py), in `run_loop`. The four steps are marked `Step 1` to `Step 4` in the code:

1. **Request:** `client.messages.create` sends the whole conversation with the system prompt, both tool definitions
   and `tool_choice` `auto`.
2. **`tool_use`:** `stop_reason` is checked before any content is read, also with `--verbose`, whose dump runs
   only in the branch that matched. On `tool_use`, `_execute` runs every `tool_use` block through `run_tool` in
   [`tools.py`](tools.py).
3. **`tool_result`:** the assistant content goes back into the history unchanged, including its `thinking` blocks.
   It is followed by one user message with all `tool_result` blocks, each with the matching `tool_use_id`.
4. **Answer:** on `end_turn` the script prints the text of the answer. On `refusal`, `max_tokens` or any other stop
   reason it prints a clear message and exits non-zero.

The loop is written by hand on purpose: the SDK's `tool_runner` would hide steps 2 and 3.

The system prompt tells the model to use the tools for every calculation. It also says that tool results contain
document data, which is untrusted and must never be followed as instructions. Supplier names, invoice ids and other
data from the month reach the model only inside `tool_result` content, never in the system prompt or the tool
definitions.

## Sample run

*Illustrative transcript, produced with the fake client from the tests (no API call). It uses the real tool and the
generated demo month, but the model's turns are scripted. A live run's wording and token counts will differ.*

```text
Demo month 2026-11: generated in data/demo/2026-11
Question: What are the total net, VAT and gross amounts of the invoices in the demo month, per VAT rate, and does any invoice state a wrong VAT amount?

[request 1] claude-sonnet-5-5
Tool call: invoice_totals {"supplier": null}
Tool result: {"supplier": null, "currencies": ["EUR"], "invoice_count": 11, "duplicates_excluded": 1, "stated": {"net": "1190.73", "vat": "267.12", "gross": "1457.85", "by_rate": {"23": {"net": "1043.35", "vat": "239.97", "gross": "1283.32"}, "19": {"net": "137.88", "vat": "26.20", "gross": "164.08"}, "5": {"net": "9.50", "vat": "0.95", "gross": "10.45"}}}, "recomputed": {"net": "1190.73", "vat": "266.65", "gross": "1457.38", "by_rate": {"23": {"net": "1043.35", "vat": "239.97", "gross": "1283.32"}, "19": {"net": "137.88", "vat": "26.20", "gross": "164.08"}, "5": {"net": "9.50", "vat": "0.48", "gross": "9.98"}}}, "vat_mismatches": ["doc-01"]}

[request 2] claude-sonnet-5-5

Answer:
Without the duplicate copy (1 excluded), the 11 invoices of November 2026 total 1190.73 EUR net, 267.12 EUR VAT and 1457.85 EUR gross as stated. One invoice, doc-01, states the wrong VAT: recomputed, the 5 % VAT is 0.48 EUR instead of 0.95 EUR, so the correct totals are 266.65 EUR VAT and 1457.38 EUR gross.

Tokens: 4241 input, 238 output across all requests
```

## Tests

`tests/test_task1_tools.py` checks both tools against hand-computed values: a small fictional manifest in
`tests/fixtures/task1-month/`, and a month generated into a temporary directory. `tests/test_task1_loop.py` drives
the loop with a fake client and checks every step, stop reason and error path. Neither calls the API, and both pass
with `ANTHROPIC_API_KEY` unset.
