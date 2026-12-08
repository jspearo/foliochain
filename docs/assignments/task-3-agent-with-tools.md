# Task 3: Agent with tools

## The assignment in brief

An agent built on a framework (own, LangChain/LangGraph, Microsoft Agent Framework or OpenAI Agents SDK)
that uses tools and answers questions through an LLM. Agent type: ReAct, Plan-Execute or a custom workflow.
Tools are our choice (examples: various databases, search engines, Wikipedia, Gmail, Wolfram Alpha); the
assignment suggests considering MCP instead of framework-specific tools. The deliverable is the source code,
ideally as a link to a GitHub repo. Maximum 100 points.

## What it means for us

| Requirement | How we meet it |
|---|---|
| a framework from the list | LangChain / LangGraph (Jano, 2026-12-08) |
| agent type | ReAct for questions, custom workflow (graph) for monthly processing, like folio |
| tools of our choice | folio tools: collecting documents from e-mail, files, document DB, completeness check |
| "consider MCP instead of framework-specific tools" | files through the official `filesystem` MCP server, other tools as our own MCP server; LangChain loads them through the MCP adapter |
| answers questions through an LLM | Claude through `langchain-anthropic` |
| source code, GitHub link | `src/foliochain/task3/` in this repo |

Analysis: [../analysis.md](../analysis.md#task-3).
