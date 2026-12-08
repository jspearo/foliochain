# foliochain

Homework for the course "Budoucnost je tady: AI agenti" (robot_dreams / Labaverse, Oct–Dec 2026).
Follows up on [folio](https://github.com/jspearo/folio) (homework #3, accounting assistant) and is meant to
replace it later.

- Assignments: [docs/assignments/](docs/assignments/README.md)
- Analysis and plan: [docs/analysis.md](docs/analysis.md)
- Rules for agents: [AGENTS.md](AGENTS.md)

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
