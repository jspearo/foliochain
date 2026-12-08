# Analysis of the assignments and implementation plan

As of 2026-12-08. Assignments: [assignments/](assignments/README.md). Model project:
[jspearo/folio](https://github.com/jspearo/folio) (accounting assistant from homework #3 of another course:
Claude Code + subagents + skills + scripts in `tools/`).
Jano's intent: build what folio does on LangChain / LangGraph and the Claude API; tasks 1 and 2 are smaller
steps toward it. Later foliochain should be used for real and replace folio; the course tasks run on a
fictional demo month only.

## Common to all three tasks

| Topic | Decision / proposal | Status |
|---|---|---|
| Language | Python 3.12+, `uv`, `ruff`, `pytest` (task 1 requires Python, LangChain and folio are Python) | skeleton in place |
| Project language | everything in the repo is English (code, docs, README for the lecturer) | Jano 2026-12-08 |
| LLM | Claude API: `anthropic` SDK (task 1), `langchain-anthropic` (task 3), Anthropic model component in LangFlow (task 2) | Jano 2026-12-08 |
| Model | one variable `FOLIOCHAIN_MODEL`, default `claude-sonnet-5-5` | Jano 2026-12-08 |
| API key | Claude API credit from the Claude Business Team Premium subscription; a script stores `ANTHROPIC_API_KEY` in Bitwarden with hidden input, a launcher puts it into the environment of the child process only, never on disk or in the repo (pattern `infra/draco3/gh-secret-bw.ps1` in jopec-ops): [`scripts/Set-AnthropicKey.ps1`](../scripts/Set-AnthropicKey.ps1) stores it, [`scripts/Invoke-Foliochain.ps1`](../scripts/Invoke-Foliochain.ps1) runs a command with it, Python reads it through `foliochain.config` | [foliochain#2](https://github.com/jspearo/foliochain/issues/2) |
| Cost | every API call is paid; tests and CI never call the API (fake client), Jano starts live runs. Cost per demo-month run is measured on the first live run | estimate pending |
| Data | **fictional** data only: demo-month generator ported from folio `tools/make_demo_month.py` (fictional company, suppliers from `config/expected-monthly.example.yaml`, planted exceptions). All tasks use the same month | [foliochain#3](https://github.com/jspearo/foliochain/issues/3) |
| Runtime | Docker Desktop on Jano's Windows (LangFlow, Postgres); the Proxmox host has no spare capacity | Jano 2026-12-08 |
| Submission | the repo is public; the lecturer gets the GitHub link | done |
| Screenshots | no images in the repo; READMEs show runs as text transcripts | Jano 2026-12-08 |
| Implementation | `claude-agent` loop (antares): issue → `agent:spec` → `spec:ready` → `agent:go` → PR `claude/*` → review → merge role | like VitKeep |

## Task 1

**Assignment:** a Python script calls an LLM API, uses a tool (e.g. a calculation function) and returns the
result to the LLM.

**Analysis:**

- What is graded is clearly the tool-use mechanics: tool definition, the model asks for a call, the code runs the
  tool, the result goes back as `tool_result`, the model writes the final answer. Hence a **manual loop** over the
  Messages API, not the SDK `tool_runner`, which would hide the key step. The loop is short and readable.
- "Calculation function" from the folio domain: VAT and invoice totals over the demo month (`Decimal`,
  Slovak VAT rates), optionally a second tool checking month completeness against `expected-monthly`.
  The model does not calculate; the tool does.
- The script output shows the whole flow (question → `tool_use` with input → tool result → answer), so the
  lecturer sees the result went back to the LLM. `--verbose` prints raw blocks.
- Safety: tool input validated against the schema (`strict: true`); a tool error goes back as `is_error`.
- API notes (to verify against current docs in the spec): `tool_choice` `auto` is enough; check `stop_reason`
  before reading content (`refusal`, `max_tokens`).

**Output:** `src/foliochain/task1/` (script + tools), tests with a fake client (no network), README with a sample run.

## Task 2

**Assignment:** an agent in a no-code platform that works with a database, uses tools and answers through an LLM.
Deliverable: JSON workflow definition.

**Analysis:**

- Platform: **LangFlow only** (Jano 2026-12-08).
- Database: PostgreSQL with the demo-month invoices, schema and seed in the repo (`task2/db/`), filled from the
  demo-data generator. The agent uses a read-only role (`SELECT` only).
- **LangFlow:** Agent + Anthropic model + SQL Database tool (read-only Postgres) + Calculator, chat input/output.
- The JSON export holds no secrets: the API key and DB password are LangFlow global variables, not values in the
  JSON. CI check (grep for `sk-ant-`, passwords).
- Runtime: `docker compose` (LangFlow, Postgres) on Jano's Windows with Docker Desktop, ports on localhost.
- The loop agent cannot click a UI: it writes the JSON and verifies it by **loading** it in CI (LangFlow API or
  `load_flow_from_json` in the container). The live run with Claude is done by Jano.

**Output:** `task2/langflow/flow.json`, `task2/docker-compose.yml`, DB seed, README with a text transcript of a run.

## Task 3

**Assignment:** an agent built with a framework (LangChain / LangGraph) that uses tools and answers through an
LLM; "consider MCP instead of framework-specific tools".

**Analysis: folio translated to LangGraph**

| folio (Claude Code) | foliochain (LangGraph) |
|---|---|
| `CLAUDE.md` orchestrator | `StateGraph` for monthly processing: nodes = steps, state = month, paths, results |
| subagents (`email-processor`, `completeness-checker`, …) | graph nodes; where judgement is needed, a ReAct sub-agent with its own tools |
| skills (`rename-accounting-docs`, …) | node system prompts in `prompts/` |
| scripts `tools/*.py` (deterministic) | tools in **our own MCP server** `folio-tools` (FastMCP), loaded by LangChain through `langchain-mcp-adapters` |
| `filesystem` MCP (official, sandboxed) | the same server, sandboxed the same way, through the MCP adapter |
| Claude vision on PDF/JPG | `document`/`image` blocks in `ChatAnthropic` |
| human gates (`_todecide/`, matching review, sending) | `interrupt()` in LangGraph + checkpointer; the agent never sends e-mail |
| kanban dashboard | out of scope (maybe later) |

- **Agent type:** custom workflow (graph) for monthly processing + **ReAct** agent for questions about the result
  ("What is missing for November?", "How much did I pay for telco?"). Both are allowed and cover two types from the list.
- **Tools from the assignment's list:** database (files on disk through MCP filesystem; SQL index of documents in
  SQLite), e-mail (collecting attachments; in demo mode from a folder of `.eml` files through the same code path a
  read-only IMAP source would use, like folio).
- **Scope for the course:** demo month only: collect from e-mail (`.eml`) → classify and rename (vision) →
  completeness check → questions about the month → package. Real IMAP, scans, bank matching and sending
  e-mail come later, when foliochain is to replace folio.
- **Safety:** document and e-mail content is untrusted input (prompt injection); MCP filesystem confined to the
  working directory; no delete tools; IMAP `readonly` when it comes.
- Risk: `langchain-mcp-adapters` and `langchain-anthropic` change fast; versions pinned in `uv.lock`, exact APIs
  verified in the spec against docs, not from memory.

**Output:** `src/foliochain/task3/` (graph, ReAct agent, MCP server `folio-tools`, CLI), tests with a fake model,
demo run on the fictional month, README with the architecture.

## Issues

| Issue | Depends on | Note |
|---|---|---|
| [foliochain#1](https://github.com/jspearo/foliochain/issues/1) Decision: assignments, goal, stack | — | `decision` |
| [foliochain#2](https://github.com/jspearo/foliochain/issues/2) Claude API key: Bitwarden → run environment | — | one command for Jano |
| [foliochain#3](https://github.com/jspearo/foliochain/issues/3) Demo data: fictional month generator (from folio) | — | shared by tasks 1–3 |
| [foliochain#4](https://github.com/jspearo/foliochain/issues/4) Task 1: script with tool use | [foliochain#2](https://github.com/jspearo/foliochain/issues/2), [foliochain#3](https://github.com/jspearo/foliochain/issues/3) | |
| [foliochain#5](https://github.com/jspearo/foliochain/issues/5) Task 2: database + docker compose (Postgres, LangFlow) | [foliochain#3](https://github.com/jspearo/foliochain/issues/3) | |
| [foliochain#6](https://github.com/jspearo/foliochain/issues/6) Task 2: n8n workflow | — | closed, LangFlow only |
| [foliochain#7](https://github.com/jspearo/foliochain/issues/7) Task 2: LangFlow flow | [foliochain#5](https://github.com/jspearo/foliochain/issues/5) | |
| [foliochain#8](https://github.com/jspearo/foliochain/issues/8) Task 3: MCP server `folio-tools` | [foliochain#3](https://github.com/jspearo/foliochain/issues/3) | |
| [foliochain#9](https://github.com/jspearo/foliochain/issues/9) Task 3: monthly processing graph (LangGraph) | [foliochain#2](https://github.com/jspearo/foliochain/issues/2), [foliochain#8](https://github.com/jspearo/foliochain/issues/8) | |
| [foliochain#10](https://github.com/jspearo/foliochain/issues/10) Task 3: ReAct agent for questions about the month | [foliochain#9](https://github.com/jspearo/foliochain/issues/9) | |
| Submission: README for the lecturer | all | Jano, no issue |
