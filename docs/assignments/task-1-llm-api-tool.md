# Task 1: LLM API + tool

## The assignment in brief

A Python script that calls an LLM API, lets the model use a tool (for example a calculation function)
and returns the tool result to the model for its answer. The deliverable is the source code, ideally as a link
to a GitHub repo. Maximum 100 points.

## What it means for us

| Requirement | How we meet it |
|---|---|
| Python script | `src/foliochain/task1/`, run with one command |
| calls an LLM API | Claude API through the official `anthropic` SDK |
| uses a tool (e.g. a calculation function) | own tool (tool use) from the folio domain: VAT calculation, invoice totals |
| returns the result to the LLM | the tool result goes back to the model as `tool_result`, the model writes the answer from it |
| source code, GitHub link | repo `foliochain`, task README |

Analysis: [../analysis.md](../analysis.md#task-1).
