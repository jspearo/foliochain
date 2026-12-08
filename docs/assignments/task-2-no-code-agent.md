# Task 2: No-code agent

## The assignment in brief

An agent in a no-code platform (n8n or LangFlow) that works with a database, uses tools and answers questions
through an LLM. The deliverable is the JSON definition of the workflow. Maximum 100 points.

## What it means for us

| Requirement | How we meet it |
|---|---|
| a no-code platform | LangFlow only (Jano, 2026-12-08) |
| works with a database | Postgres with the invoices of the fictional demo month (like the folio demo) |
| uses tools | database query as an agent tool, calculator, optionally a month completeness check |
| answers questions through an LLM | Claude as the agent's chat model |
| JSON workflow definition | LangFlow flow export in the repo, verified by loading it in CI |

Analysis: [../analysis.md](../analysis.md#task-2).
