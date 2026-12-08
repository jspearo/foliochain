# Rozbor zadaní a plán implementácie

Stav 08.12.2026. Zadania: [zadania/](zadania/README.md). Vzor: [jspearo/folio](https://github.com/jspearo/folio)
(účtovný asistent z domácej úlohy #3 iného kurzu: Claude Code + subagenti + skills + skripty v `tools/`).
Zámer Jana: to isté, čo robí folio, postaviť na LangChain / LangGraph a Claude API; úlohy 1 a 2 sú menšie kroky
k tomu istému.

## Spoločné pre všetky tri úlohy

| Téma | Rozhodnutie / návrh | Stav |
|---|---|---|
| Jazyk | Python 3.12+, `uv`, `ruff`, `pytest` (úloha 1 žiada Python, LangChain je v Pythone, folio je v Pythone) | návrh, kostra v tomto PR |
| LLM | Claude API, SDK `anthropic` (úloha 1), `langchain-anthropic` (úloha 3), uzly Anthropic v n8n a LangFlow (úloha 2) | Jano 08.12.2026 |
| Model | jedna premenná `FOLIOCHAIN_MODEL`, predvolene `claude-opus-5-5` (aktuálny predvolený model Claude API); lacnejší `claude-sonnet-5-5` alebo `claude-haiku-5-5` je voľba Jana | otázka 4 |
| Kľúč API | kredit Claude API z predplatného Claude Business Team Premium (Jano 08.12.2026); `ANTHROPIC_API_KEY` uloží skript do Bitwardenu so skrytým vstupom a pri behu ho načíta do prostredia procesu, nikdy na disk ani do repa (pravidlo „žiadne ručné kroky“, vzor `infra/draco3/gh-secret-bw.ps1` v jopec-ops) | issue „secrets“ |
| Náklady | každé volanie API je platené; testy v CI API nevolajú (mock klienta), živý beh spúšťa Jano. Odhad pre demo mesiac (~15 dokladov, vision na každý): rádovo desiatky centov za beh s Opus 5.5 (4/20 USD za 1M tokenov vstup/výstup, cenník v skille claude-api k 03.11.2026; neoverené na reálnom behu) | odhad |
| Dáta | len **vymyslené** dáta: generátor demo mesiaca prevzatý z folio `tools/make_demo_month.py` (fiktívna firma, dodávatelia z `config/expected-monthly.example.yaml`, nastražené výnimky). Rovnaký mesiac používajú všetky úlohy | issue „demo data“ |
| Odovzdanie | lektor dostane odkaz na GitHub; súkromné repo nevidí | otázka 1 |
| Implementácia | slučka `claude-agent` (antares): issue → `agent:spec` → `spec:ready` → `agent:go` → PR `claude/*` → review → rola merge | ako VitKeep |

## Úloha 1

**Zadanie:** Python skript zavolá LLM API, použije nástroj (napr. výpočtovú funkciu) a vráti výsledok späť LLM.

**Rozbor:**

- Hodnotí sa zjavne mechanika tool use: definícia nástroja, model požiada o volanie, kód nástroj vykoná,
  výsledok ide späť ako `tool_result`, model napíše konečnú odpoveď. Preto **ručná slučka** cez Messages API,
  nie `tool_runner` SDK, ktorý by kľúčový krok skryl. Slučka je krátka a v kóde čitateľná.
- „Výpočtová funkcia“: z domény folio — výpočet DPH a súčtov faktúr demo mesiaca (`Decimal`, sadzby SK DPH),
  prípadne druhý nástroj na kontrolu úplnosti mesiaca podľa `expected-monthly`. Model počítať nemá, počíta nástroj.
- Výstup skriptu ukáže celý priebeh (otázka → `tool_use` s parametrami → výsledok nástroja → odpoveď), aby lektor
  videl, že výsledok sa vrátil LLM. Voliteľne `--verbose` vypíše surové bloky.
- Bezpečnosť: vstup nástroja validovaný proti schéme (`strict: true`), chyba nástroja ide späť ako `is_error`.
- Pozor na API (skill claude-api, 08.12.2026): `claude-opus-5-5` neprijme vynútený `tool_choice` (`any`/`tool`),
  len `auto`; thinking sa nedá vypnúť, ovláda sa `effort`; `stop_reason` kontrolovať pred čítaním obsahu
  (`refusal`, `max_tokens`).

**Výstup:** `uloha1/` (skript + nástroje), testy s falošným klientom (bez siete), README s ukážkou behu.

## Úloha 2

**Zadanie:** agent v no-code platforme, pracuje s databázou, používa nástroje, odpovedá cez LLM.
Formát: JSON s definíciou workflow „pro N8N a LangFlow“.

**Rozbor:**

- Formulácia „pro N8N a LangFlow“ pripúšťa obe čítania (jedna z nich alebo obe). Návrh: **obe**, ten istý agent
  dvakrát — porovnanie je samo o sebe hodnota a dáta aj otázky sú spoločné. Otázka 2.
- Databáza: PostgreSQL s faktúrami demo mesiaca (n8n nemá natívny uzol pre SQLite; Postgres podporujú obe platformy).
  Schéma a seed v repe (`uloha2/db/`), naplnené z generátora demo dát.
- **n8n:** Chat Trigger → AI Agent (tools agent) + Anthropic Chat Model + nástroje: Postgres (dotaz na faktúry,
  len čítanie, používateľ DB s právom `SELECT`), Calculator, prípadne sub-workflow „kontrola úplnosti mesiaca“.
  Pamäť konverzácie (Window Buffer Memory).
- **LangFlow:** Agent + Anthropic model + SQL Database tool (ten istý Postgres, read-only) + Calculator.
- JSON exporty bez tajomstiev: n8n ukladá len odkaz na credential (meno/ID), kľúč API ani heslo DB do JSON nesmú.
  Kontrola v CI (grep na `sk-ant-`, heslá).
- Prevádzka na skúšku: `docker compose` (n8n, LangFlow, Postgres) lokálne u Jana alebo na VM v LAN — otázka 3.
- Agent slučky v kontajneri UI neklikne: JSON píše a overuje **importom** (n8n CLI `import:workflow`
  v kontajneri, LangFlow načítanie flow cez API alebo `load_flow_from_json`) v CI. Živý beh s Claude robí Jano.

**Výstup:** `uloha2/n8n/workflow.json`, `uloha2/langflow/flow.json`, `uloha2/docker-compose.yml`, seed DB,
README so screenshotom ukážky (screenshot do Nextcloudu/README odkaz, nie binárka v repe — alebo výnimka, otázka 6).

## Úloha 3

**Zadanie:** agent cez framework (LangChain / LangGraph), pracuje s nástrojmi, odpovedá cez LLM;
„zvážte MCP namiesto framework-specific toolov“.

**Rozbor — folio preložené do LangGraph:**

| folio (Claude Code) | foliochain (LangGraph) |
|---|---|
| `CLAUDE.md` orchestrátor | `StateGraph` mesačného spracovania: uzly = kroky, stav = mesiac, cesty, výsledky |
| subagenti (`email-processor`, `completeness-checker`, …) | uzly grafu; kde treba úsudok, ReAct pod-agent (`create_react_agent`) s vlastnými nástrojmi |
| skills (`rename-accounting-docs`, …) | systémové prompty uzlov v `prompts/` |
| skripty `tools/*.py` (deterministické) | nástroje vo **vlastnom MCP serveri** `folio-tools` (FastMCP), LangChain ich načíta cez `langchain-mcp-adapters` |
| MCP `filesystem` (oficiálny, sandbox na `vystup/`) | ten istý server, rovnako sandboxovaný, cez MCP adaptér |
| Claude vision na PDF/JPG | `document`/`image` bloky v `ChatAnthropic` |
| ľudské brány (`_todecide/`, kontrola párovania, odoslanie) | `interrupt()` v LangGraph + checkpointer; odoslanie e-mailu agent nikdy nespustí |
| kanban dashboard | mimo rozsahu (prípadne neskôr) |

- **Typ agenta:** vlastný workflow (graf) pre mesačné spracovanie + **ReAct** agent na otázky nad výsledkom
  („Čo chýba za november?“, „Koľko som zaplatil za telco?“). Obe zadanie pripúšťa a pokrývajú dva typy zo zoznamu.
- **Nástroje zo zoznamu zadania:** databáza (File — doklady na disku cez MCP filesystem; SQL — index dokladov
  v SQLite), Gmail/e-mail (zber príloh; v demo režime z priečinka `.eml` tou istou cestou kódu ako IMAP, ako folio).
- **Rozsah pre úlohu (návrh):** zber z e-mailu (demo `.eml`, voliteľne IMAP len na čítanie) → klasifikácia
  a premenovanie (vision) → kontrola úplnosti → otázky nad mesiacom → zabalenie. Skeny (rozrezanie), bankové
  párovanie a odosielanie e-mailu sú mimo rozsahu prvej verzie — otázka 5.
- **Bezpečnosť:** obsah dokladov a e-mailov je nedôveryhodný vstup (prompt injection); MCP filesystem len na
  pracovný priečinok; nástroje bez mazania; IMAP `readonly`.
- Riziko: `langchain-mcp-adapters` a `langchain-anthropic` sa rýchlo menia; verzie pripnuté v `uv.lock`,
  presné API overí špecifikácia proti dokumentácii (nie z pamäti).

**Výstup:** `uloha3/` (graf, ReAct agent, MCP server `folio-tools`, CLI), testy s falošným modelom
(`FakeListChatModel` / mock), demo beh na vymyslenom mesiaci, README s architektúrou.

## Issues (na špecifikáciu)

| Issue | Závisí od | Poznámka |
|---|---|---|
| [foliochain#1](https://github.com/jspearo/foliochain/issues/1) Rozhodnutie: zadania, cieľ, stack, otvorené otázky | — | `decision`, `needs:jd` |
| [foliochain#2](https://github.com/jspearo/foliochain/issues/2) Kľúč Claude API: skript Bitwarden → prostredie behu | — | jeden príkaz pre Jana |
| [foliochain#3](https://github.com/jspearo/foliochain/issues/3) Demo dáta: generátor vymysleného mesiaca (z folio) | — | spoločné pre 1–3 |
| [foliochain#4](https://github.com/jspearo/foliochain/issues/4) Úloha 1: skript s tool use | [foliochain#2](https://github.com/jspearo/foliochain/issues/2), [foliochain#3](https://github.com/jspearo/foliochain/issues/3) | |
| [foliochain#5](https://github.com/jspearo/foliochain/issues/5) Úloha 2: databáza + docker compose (Postgres, n8n, LangFlow) | [foliochain#3](https://github.com/jspearo/foliochain/issues/3) | |
| [foliochain#6](https://github.com/jspearo/foliochain/issues/6) Úloha 2: workflow n8n | [foliochain#5](https://github.com/jspearo/foliochain/issues/5) | |
| [foliochain#7](https://github.com/jspearo/foliochain/issues/7) Úloha 2: flow LangFlow | [foliochain#5](https://github.com/jspearo/foliochain/issues/5) | |
| [foliochain#8](https://github.com/jspearo/foliochain/issues/8) Úloha 3: MCP server `folio-tools` | [foliochain#3](https://github.com/jspearo/foliochain/issues/3) | |
| [foliochain#9](https://github.com/jspearo/foliochain/issues/9) Úloha 3: graf mesačného spracovania (LangGraph) | [foliochain#2](https://github.com/jspearo/foliochain/issues/2), [foliochain#8](https://github.com/jspearo/foliochain/issues/8) | |
| [foliochain#10](https://github.com/jspearo/foliochain/issues/10) Úloha 3: ReAct agent na otázky nad mesiacom | [foliochain#9](https://github.com/jspearo/foliochain/issues/9) | |
| Odovzdanie: README pre lektora, verejné repo alebo prístup | všetky | robí Jano, bez issue |

## Otvorené otázky pre Jana

Aj v [foliochain#1](https://github.com/jspearo/foliochain/issues/1) (otázky 7 a 8 navyše: poradie úloh 2/3, screenshoty).

1. Lektor potrebuje vidieť repo: zverejniť `foliochain` (bez tajomstiev a reálnych dát) alebo pozvať lektora?
2. Úloha 2: n8n **aj** LangFlow, alebo stačí jedna platforma?
3. Kde má bežať n8n, LangFlow a Postgres na skúšku: tvoj Windows (Docker Desktop) alebo VM v LAN?
4. Model pre živé behy: `claude-opus-5-5` (predvolený) alebo lacnejší Sonnet 5.5 / Haiku 5.5, kvôli rozpočtu?
5. Úloha 3: stačí demo režim (vymyslený mesiac, `.eml` z priečinka), alebo aj skutočný IMAP firemnej schránky?
   A bankové párovanie a skeny teraz, alebo neskôr?
6. Jazyk README pre lektora (kurz je český): slovensky, česky, alebo anglicky?
