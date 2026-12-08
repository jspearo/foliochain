# Úloha 1 — LLM API + nástroj

## Zadanie v skratke

Python skript, ktorý zavolá LLM API, nechá model použiť nástroj (napríklad výpočtovú funkciu)
a výsledok nástroja vráti modelu na odpoveď. Odovzdáva sa zdrojový kód, ideálne ako odkaz na repo na GitHube.
Maximum 100 bodov.

## Čo z toho vyplýva

| Požiadavka | Ako ju splníme |
|---|---|
| Python skript | `uloha1/` v tomto repe, spúšťaný jedným príkazom |
| volá LLM API | Claude API cez oficiálne SDK `anthropic` |
| použije nástroj (napr. výpočtovú funkciu) | vlastný nástroj (tool use) z domény folio, napr. výpočet DPH alebo súčet faktúr |
| vráti odpoveď späť LLM | výsledok nástroja ide ako `tool_result` späť modelu, model z neho napíše odpoveď |
| zdrojový kód, odkaz na GitHub | repo `foliochain`, README úlohy |

Rozbor: [../analyza.md](../analyza.md#úloha-1).
