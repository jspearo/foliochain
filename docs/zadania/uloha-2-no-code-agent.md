# Úloha 2 — Tvorba no-code agenta

## Zadanie v skratke

Agent v no-code platforme (n8n, LangFlow), ktorý pracuje s databázou, používa nástroje a na otázky
odpovedá cez LLM. Odovzdáva sa JSON s definíciou workflow pre n8n a LangFlow. Maximum 100 bodov.

## Čo z toho vyplýva

| Požiadavka | Ako ju splníme |
|---|---|
| ľubovoľná no-code platforma | n8n aj LangFlow (formát hovorí „pro N8N a LangFlow“) — otázka pre Jana, či obe |
| pracuje s databázou | databáza faktúr z vymysleného mesiaca (ako demo folio) |
| používa nástroje | dotaz do DB ako nástroj agenta, výpočet, prípadne kontrola úplnosti mesiaca |
| odpovedá na dotazy cez LLM | Claude ako chat model agenta |
| JSON s definíciou workflow | export workflow z n8n a flow z LangFlow v repe, overený importom |

Rozbor: [../analyza.md](../analyza.md#úloha-2).
