# Úloha 3 — Tvorba agenta s nástrojmi

## Zadanie v skratke

Agent postavený na frameworku (vlastný, LangChain/LangGraph, Microsoft Agent Framework alebo OpenAI
Agents SDK), ktorý používa nástroje a na otázky odpovedá cez LLM. Typ agenta: ReAct, Plan-Execute alebo
vlastný workflow. Nástroje sú na vlastný výber (príklady: databázy rôznych druhov, vyhľadávače, Wikipedia,
Gmail, Wolfram Alpha); odporúča sa zvážiť MCP namiesto nástrojov viazaných na framework. Odovzdáva sa
zdrojový kód, ideálne ako odkaz na repo na GitHube. Maximum 100 bodov.

## Čo z toho vyplýva

| Požiadavka | Ako ju splníme |
|---|---|
| framework zo zoznamu | LangChain / LangGraph (Jano 08.12.2026) |
| typ agenta | ReAct na otázky, vlastný workflow (graf) na mesačné spracovanie — ako folio |
| nástroje podľa vlastného výberu | nástroje folio: zber dokladov z e-mailu, súbory, DB dokladov, kontrola úplnosti |
| „zvážte MCP namiesto framework-specific toolov“ | súbory cez oficiálny MCP server `filesystem`, ďalšie nástroje ako vlastný MCP server; LangChain ich načíta cez MCP adaptér |
| odpovedá na dotazy cez LLM | Claude cez `langchain-anthropic` |
| zdrojový kód, odkaz na GitHub | `uloha3/` v tomto repe |

Rozbor: [../analyza.md](../analyza.md#úloha-3).
