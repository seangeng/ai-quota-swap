# Changelog

## 0.1.6

Multi-provider fleet capacity and routing, OpenCode & Gemini CLI ledger ingestion, `qswap codex run` parallel sessions, M5 wait-vs-switch & lifecycle hooks, and Workmesh menu bar integration.

- `qswap where [--json]` and `qswap route [--task KIND] [--caller PROVIDER] [--exclude LIST] [--require-cli] [--json]` report multi-provider fleet capacity and subscription ROI (`roi.multiplier` vs monthly plan cost) across Claude Code, Codex, OpenCode (`opencode.db`), Gemini CLI, Antigravity (dual Gemini + Claude/GPT pools), Grok Bot, and installed coding agents (Cursor, Copilot, Windsurf, Amp, Aider, Cline), ranking providers by task affinity, remaining headroom, and reset/credit expiry urgency. Every `where`, `route`, and menu bar refresh writes a secret-free `~/.ai-quota-swap/fleet_status.json` (mode `0600`).
- The menu bar adds an **Other AI tools** section and a **Workmesh** submenu showing live delegation pool state, sharing level, and quick toggles.
- `qswap usage` and the 7-day menu bar chart now ingest OpenCode (`opencode.db` `session_message`) and Gemini CLI (`~/.gemini/tmp/*/chats/session-*.json`) read-only alongside Claude Code and Codex, with bundled Gemini and DeepSeek API pricing (`--provider opencode|gemini`).
- `qswap codex run ACCOUNT [-- ARGS...]` (M2c) runs `codex` in an isolated per-account `CODEX_HOME` for parallel Codex sessions without touching the live `~/.codex/auth.json`, syncing refreshed tokens back on exit.
- Wait-vs-switch (`autoswitch.waitMinutes`, `autoswitch.waitMinHeadroomPct`) holds a switch when the active account resets soon and the best alternate is tight, emitting `no-switch` (`reason: "wait-for-reset"`).
- Lifecycle shell hooks (`hooks.onSwitch`, `hooks.onLimit`, `hooks.onReset`) run user commands asynchronously with sanitized `QSWAP_*` environment variables (skipped in `--dry-run`).
- `qswap api check ACCOUNT` checks a saved Claude Console key with a free token count. Add `--inference` to send one short, billable-if-accepted message. The menu shows the reason for a failed inference check and labels local spend separately from the monthly budget.

## 0.1.5

Two small changes, and the API-key switch checked against a newer Claude Code.

- `qswap login` says when a new login ends in less than 21 days, and suggests signing out of claude.ai before running it again. A sign-in usually lasts about a month, but two made a minute apart have come out at 27 and 29 days, and a token refresh never moves the date. The date may follow the claude.ai session in the browser; that is not confirmed.
- `qswap run N -- --resume ID --fork-session` on an API key gives the fork a session id of its own and records it, so `qswap usage` counts the fork on the key. Claude Code refuses `--session-id` beside `--resume` or `--continue` without `--fork-session`, so those launches still get none.
- The API-key switch and `qswap run` on a key were run against Claude Code 2.1.330 in a throwaway home with made-up keys, in interactive sessions too. A running session follows a switch between keys about a second after it, `--settings` wins over a key line in the user settings, and the session id `qswap run` passes is on every transcript line. `docs/design/api-key-sessions.md` and `CONTRIBUTING.md` say what was seen and what is still untested: a real claude.ai login underneath, Remote Control, Windows.

The qswap package on PyPI is 0.1.5 too and asks for ai-quota-swap 0.1.5 or newer.

## 0.1.4

One fix, for a fault that 0.1.2 introduced.

- The active account's saved login follows Claude Code's token refreshes again. Since 0.1.2, qswap kept the saved copy when its end date was later than the live login's, to protect a login renewed with `qswap login`. Claude Code recomputes that date on every refresh and it comes out up to a second earlier, so after the first refresh qswap took the saved copy for a newer sign-in, stopped updating it, and wrote `Kept account N's saved login` to the log on every check. The saved copy was put right again by the next switch away from the account. The date now has to be more than 5 minutes later to count as a newer sign-in, and the line is written once.

The qswap package on PyPI is 0.1.4 too and asks for ai-quota-swap 0.1.4 or newer.

## 0.1.3

One experimental feature: a long-lived token as the backup of a login, so a login that ends no longer takes its account out of rotation.

- Experimental: `qswap add-token --backup-for N` keeps a setup-token from `claude setup-token` as the backup of login N. It stands by while the login works and stands in once the login needs re-login. Adding one sends one small request to check that the token is that account's: the token's usage and reset times must agree with the login's. `--unverified` saves it when there is nothing to compare, never when they disagree.
- While a backup stands by it is not read and auto-switch does not use it. While it stands in, it takes the login's place, first in line when the active login ends, and its usage is read from a one-token request at the normal polling pace.
- After `qswap login N`, auto-switch moves from the backup back to the login at its next check (`its login works again`).
- `list`, `status`, the dashboard, the menu bar and the auto log show `backup for #3 work · standing by` (or `standing in`) and `token ends about Nov 23, 2027`. A login that needs re-login says its backup covers it. In `--json`, rows gain `backupFor` and `backupAccountNumber`, `usageStatus` can be `standing_by`, and a switch can have the trigger `backup-return`.
- `qswap switch N` to a login that needs re-login names its backup. `qswap remove` of the login leaves the backup as an ordinary setup-token account. `qswap export` and `qswap import` carry the link. `qswap doctor` warns about a backup whose login is gone, a second backup for one login, and a backup within a month of a year old. The menu bar posts one notice when a backup starts standing in.
- Limits: a setup-token only does inference, so usage resets, Remote Control and claude.ai connectors have not been checked on it, and the feature has been tested against stand-ins, not yet against a real token. Nothing changes for anyone who adds no backup.
- The menu bar pictures, the hero and the menu recording in the docs show the 0.1.2 menu.

The qswap package on PyPI is 0.1.3 too and asks for ai-quota-swap 0.1.3 or newer.

## 0.1.2

Renewing a saved login takes one command or one click. Auto-switch knows when the machine is offline and when a login is about to end. Seven open issues are closed.

### Logins

- New: `qswap login N` signs a saved Claude Code account in again in the browser and saves the new login to its slot. The active login and running sessions are left alone. When N is the active account, its new login becomes the live one too, as after a switch. `qswap login` with no account renews every login that needs re-login or ends within 7 days, and `--all` renews every one.
- The browser must be signed in to claude.ai as that account, or signed out. A sign-in that lands on another account saves nothing and says who signed in.
- Messages about an account that needs re-login now name `qswap login N`. `/login` in Claude Code followed by `qswap add` still works.
- `qswap import` says to use a moved login on one machine only, and names `qswap login N` for signing in on another. Each renewal replaces a login, so two machines that share one copy soon leave one of them needing re-login. The troubleshooting page no longer suggests importing a working login from another machine.
- `qswap login` has been tested against a stand-in for `claude auth login`, not yet against a real sign-in.

### Auto-switch

- Auto-switch knows when the machine is offline. It holds without failing over, says `offline since 02:14, waiting for the network`, and writes one log line when that starts and one when it ends. It used to write a line for every failed read and a "dead refresh token?" warning every minute, and count the failures toward a failover.
- A usage read that fails without reaching the server says what failed in the log: `network (dns)`, `network (connection refused)`, `network (unreachable)` or `network (tls)`.
- The "dead refresh token?" warning is written once per hold, and only when the usage host answers.
- The log says when an account stops being readable, why, and the command that fixes it, and again when it can be read.
- A token refresh by qswap logs how long the server says the login lasts, next to its saved end date.
- Auto-switch watches each saved login's end date. An account whose login ends within 2 hours, or whose date has passed, is picked last. The active account is left 15 minutes before its login ends when another account has room (`its login ends in 12m; qswap login 3 renews it`). `autoswitch.watchLoginExpiry` turns this off.
- Two auto-switch engines started with different `--include-api-key-accounts` flags no longer take an API key in and out. The engine with keys off wins: it leaves the key once, and the other engine moves to no API key while the first one runs and says why once (#15).
- With `resets.beforeSwitch` on and `resets.threshold` 100, a reset usable only once a limit is reached now holds the switch until the limit, where auto mode spends it. A refused claim moves on at once. At any other threshold nothing changes, and `qswap config` says so when the two settings are combined that way (#24).
- Codex (experimental): the same offline handling, and its failure line names the account.

### Menu bar

- "Sign in again" lists the saved logins, the ones due first, and runs the same browser sign-in as `qswap login N`. Clicking the waiting row cancels it.
- A notification 3 days before a login ends and again in its last day. `qswap config set login.notifyDays N` changes the first; `0` turns both off.
- The chart's legend names every account the same way (`#2 work`, `#1 maya`) and cuts all names alike when the menu is narrow, never below three letters.

### API keys

- `qswap upgrade`: while an API key is active, the new build checks the key line in Claude Code's settings. A line that runs a qswap that is no longer there, or another install, is written again, and the upgrade says so in one line. If it cannot be written, it says why and gives the command that fixes it (#20).
- `qswap run 5` on an API key gives Claude Code a session id and writes it down, so `qswap usage`, the menu bar and the key's budget count that conversation on the key and not on the login underneath (#21).
- After auto-switch leaves an API key at its limit, `qswap list`, `qswap status` and the dashboard, Next best included, say on every other key's row that it is not used until a subscription has room, and why (#14).
- A project directory the usage scan cannot list now counts as unreadable: auto-switch has no spend figure for a key's budget or credit until it can be read, the message names the directory, and `qswap usage --json` adds `missingDirs` (#18).

The qswap package on PyPI is 0.1.2 too and asks for ai-quota-swap 0.1.2 or newer.

## 0.1.1

A patch release: fixes for an install made under the name qswap, two wrong outputs, and packaging.

- `qswap upgrade` works on an install made as `uv tool install qswap`: it runs `uv tool upgrade qswap`. The update notice, the cooldown remedy and the menu bar reinstall hints name the tool qswap there too, and say `'qswap[menubar]'` (#35). An install made as ai-quota-swap prints what it did before.
- On an install made as `pipx install qswap`, `qswap upgrade` runs `pipx runpip qswap install --upgrade ai-quota-swap`, because `pipx upgrade qswap` would only upgrade the qswap package, which holds no code. This follows pipx's source and has not been run against a real pipx install.
- `qswap doctor` no longer prints `ok active API key` beside a warning about the settings' env block. When a variable there comes before the active key line, the key check itself warns and gives the fix. In `--json` that warning is on the `claude.key_helper` check while a key is active (#16).
- `qswap usage`, the menu bar's caption and today's column count every hour of a day the clocks change. A range that ended on such a day was an hour long in spring and an hour short in autumn (#30).
- qswap's own requests send `ai-quota-swap/<version>` as their User-Agent instead of `ai-quota-swap/1.0`.
- rich is a declared dependency (`rich>=14.2.0`). The dashboard imports it directly; it used to arrive only through textual.
- The source distribution is built from a list of what it includes, so a stray file in the tree cannot ship. Its contents are the same as in 0.1.0.
- The PyPI release workflow builds in one job and publishes in a second, the only one that can ask PyPI for a publishing token.
- The qswap package on PyPI is 0.1.1 too and asks for ai-quota-swap 0.1.1 or newer, so a new install under that name has the working `qswap upgrade`.

## 0.1.0

The first release under the name ai-quota-swap, and the first on PyPI. The project started as a fork of [claude-swap](https://github.com/realiti4/claude-swap) 1.1.0b1, and everything that version did still works: switching Claude Code accounts by hand or automatically, parallel sessions with `run`, the dashboard, the macOS menu bar, JSON output, export and import.

The package is `ai-quota-swap` and the command `qswap`. Install it with `uv tool install 'ai-quota-swap[menubar]'` on a Mac, or `uv tool install ai-quota-swap` on Linux and Windows. It keeps its own data directory, Keychain service, LaunchAgent and environment variables (`AI_QUOTA_SWAP_NO_BUNDLE`), so it installs beside claude-swap. Accounts move across with `cswap export` and `qswap import`.

### Command line

- `qswap --help` is a map of the commands grouped by task; every verb has its own `--help`, and `qswap help VERB` prints it. Bare `qswap` off a terminal prints a three-line hint.
- `qswap doctor` checks Claude Code, Codex, the data directory, the saved-login store, the macOS menu bar service and install location, and auto-switch, and says how to fix anything that is not right. `--json`, and `--online` for network checks.
- One wording everywhere: accounts are `#2 work`; an account the tool will not use until its owner logs in again is `needs re-login` (in `list`, `status`, the auto log and `--json` as `needsRelogin`); a failed reading is `usage unavailable (HTTP 503), retrying`; an old one `as of 3h 5m ago`.
- `list` and `status` share one account block, coloured by severity (yellow from the account's switch line, red at the limit, which is also said in words). `status` covers Claude Code and Codex and says whether auto-switch is running.
- `qswap auto` prints one line per check, in words, and lists the other accounts when a switch is being decided (`--verbose`: on every check).
- `switch N` refuses an account that needs re-login unless `--anyway` (which only overrides that refusal; `--force` keeps its meaning), and warns before switching to one whose usage cannot be read or is old. A rotation (`switch` with no account, `--strategy best` or `next-available`, `qswap codex switch`) skips such accounts, one line each, as it skips disabled ones.
- Read-only commands never ask; a question is only asked on a terminal, and without one the command stops with a line naming `--yes` (now on `remove`, `purge`, `add --slot`, `add-token --slot` and `qswap codex remove`). Cancelling `purge` changes nothing, the menu bar included.
- Usage errors exit 64 (not 2, which `auto --once` uses for "nothing to do"); every `--json` failure is the error envelope, and every payload carries `schemaVersion`. `priority --json` is new.
- Messages fit 80 columns and name commands by verb, never by a legacy flag. `qswap budget` and `qswap api org` output are not yet wrapped or worded this way.
- `qswap upgrade` names the build before and after, with the commit of a git install, so a new commit of the same version reads as an upgrade (`ai-quota-swap upgraded: 0.1.0 (ad03d17) -> 0.1.0 (fdeb279)`) and no change as `ai-quota-swap is still at 0.1.0 (fdeb279).`; `qswap --version` adds the commit too (`qswap 0.1.0 (fdeb279)`). A PyPI install has no commit and shows the version alone.

### Dashboard

- Claude Code and Codex accounts in one dashboard, a section each, with each provider's active account in full; the watch page, the switch picker and the disable and remove menus list both, and every action goes to the account's own provider.
- A card says what `qswap list` says, in the same order and words (`needs re-login` with its next step, `usage unavailable (HTTP 503), retrying`, `as of 3h ago`, held resets as a sentence, `extra` for extra-usage spend), coloured by the account's own switch line.
- A cost line under the title (today and the last 7 days, estimated at API prices), and a usage screen (`u`): the `qswap usage` report, regrouped with Tab, 7 or 30 days with `d`.
- The auto view runs one engine per provider, hosted as the menu bar hosts them, each with its own badge (`OFF`, `DRY-RUN`, `LIVE`), line and toggle (Tab between them, or side by side from 140 columns); "Next best" lists only what the engine would consider.
- A first run says how to log in or offers `Add <email>` first; the add menu lists what each provider can add, `qswap codex login` included. No menu offers an action that cannot work.
- Nothing wraps at 80 columns: emails give way before aliases and plans before figures, and a crowded screen keeps every account on one line before it folds any.
- Switching to an account that needs re-login is refused with the command line's message and a "Switch anyway" choice; removing asks what `qswap remove` asks. Errors read as on the command line, never as a traceback. `esc` goes back on every screen, and `q` quits from every screen outside a dialog.
- The dashboard and the command line have qswap's own colours: a violet accent on cool ink backgrounds, in dark and light.

### Codex (experimental)

- `qswap codex add`, `list`, `status`, `switch`, `remove`, `alias`, `disable`, `enable`, `threshold` and `priority` keep several Codex CLI logins and switch between them.
- `qswap codex login` logs another account in under a temporary Codex home, so the login in use is never signed out.
- `qswap list` shows a Codex section with live usage, and `list --json` adds `providers.codex`.
- `qswap codex auto` runs the shared auto-switch engine over Codex accounts and switches only once the active account is out (`codex.threshold`, default 99), because a switch restarts Codex's background server.
- `qswap codex reset` lists and spends Codex reset credits, and auto mode spends them under the same `resets.*` settings as Claude.
- qswap never refreshes a Codex login and never runs `codex logout`. Tested against fakes and with one real account; not yet run with two real Codex accounts.

### Menu bar (macOS)

- Codex accounts get a section of their own once Codex manages one; clicking a row switches that provider, and the add, disable and remove menus cover both, named with their provider.
- One auto-switch toggle per provider (*Auto-switch Claude Code*, *Auto-switch Codex*), each hosting that provider's engine in its own thread with its own settings (`codex.threshold` for Codex). The first row says, in words, which engines run; *Settings → Title follows* puts Claude Code's, Codex's or the closest-to-its-limit account in the title.
- Account rows are short (`#1 personal · 5h 46% · 7d 38% · Fable 52% · 1 Fable reset`, at most 72 characters): a countdown only once a window is at its limit, orange from the switch line, the full `qswap list` block as the tooltip. Rows and notifications use the command line's words: `#2 work`, `needs re-login` (also for an account the engine set aside), `usage unavailable (HTTP 503), retrying`, `as of 3h 5m ago`, `extra`, API-key spend. Notifications are titled `ai-quota-swap` and say each thing once, across both engines.
- A cost row, `Today $17.21 · 7 days $180.55 (estimated)`, from the ledger, which the menu bar scans in the background every 15 minutes.
- The cost row is a small seven-day chart under the same sentence, each day split by account as `qswap usage --by account` counts it, with up to four accounts named below; *Settings → Show usage chart* (`usage_chart`) turns it back into the plain row.
- Adding from a token is one dialog (token, optional email, setup-token or API key); removing asks what `qswap remove` asks; switching to an account that needs re-login asks first with `qswap switch`'s explanation.
- `menubar_settings.json` gains `codex_auto_switch_enabled` and `title_follows`; an older file loads as before, and keys a build does not know are kept.
- The menu is described by one pure function (`menubar.build_menu`) and drawn by a thin rumps layer; `scripts/demo/run.py SCENARIO --menubar` prints it.
- An unused API-key account reads `no usage recorded` (`$0 of $500 this month` with a budget) the same before and after the ledger's first scan; placeholder names show as `#5 api-key-5` wherever an account is named; held resets of several kinds read `resets: 3 Fable, 1 weekly`; `qswap import` over the active login says nothing needs doing; *Settings → Use resets automatically* sets `resets.auto`, `resets.weeklyForModelLimit` and `resets.beforeSwitch`; *Use a reset* spends one by hand through the same sequence as `qswap reset N --grant ID`, reserved under the state lock like the engine's claims. A reset whose outcome is unknown is reported as possibly used, and one the server had already counted as used, never as not used, in the menu bar and by `qswap reset`; an API-key account whose usage ledger cannot be read shows `spend unknown`, never $0, and `qswap usage` rebuilds a ledger file that is not a database.
- The menu bar is tested through `build_menu` and unit tests.

### Usage and cost

- `qswap usage` reports tokens and an estimated cost at API prices from the session files Claude Code and Codex write, by day, account, model, project, provider or session. It runs locally and stores no message content.
- The price table is copied from the vendors' published pages; `pricing.json` overrides it.
- An activation log records which account was active when, so usage is attributed to accounts.
- A report reads only the session files its date range needs.
- A report walks the activation log once, not once for every hour of usage, when the log holds a saved-key line; with a few thousand lines that took a week's report from over half a second to a few tens of milliseconds.
- A line of the activation log whose time is `NaN`, `Infinity` or a number too large for a float (only a hand edit makes one) is skipped like any other unreadable line.

### Usage resets

- `qswap reset` lists every account's usage resets and spends one. `qswap list` and the dashboard say what an account holds ("Holds 1 Fable reset"), and the menu bar shows a notification.
- A dry run that would spend a reset says so and stops there, rather than also reporting a switch.
- The auto-switch engine spends resets under `resets.auto` (`last-resort` by default, or `active`, `on-limit`, `off`), only on a fresh reading, at most 3 a day for each provider, with a request id that makes a retry safe.
- Resets have kinds (Fable or another model, 5-hour, weekly, full), read from the windows they clear. The planner spends the narrowest one that helps, and spends a weekly or full reset on a per-model limit only when `resets.weeklyForModelLimit` allows it. JSON output gains `scope`.
- `resets.beforeSwitch` (off by default): under `resets.auto active` or `on-limit`, auto-switch stays past the switch line while the active account holds a reset of its own that auto mode spends at `resets.threshold`, and spends it there (`reset-ahead`) instead of moving at the line. The rules for spending a reset do not change; a reset auto mode would keep, one whose claim failed or was refused, and one usable only once a limit is reached do not hold the switch, and neither does an active account qswap cannot read again (no reading from the last five minutes, or a failed read since). The cost: with `resets.threshold` 100 the account is at its limit until a check reads it there and spends the reset; a `resets.threshold` at or below the switch line avoids that. Set it with `qswap config set resets.beforeSwitch true`, which says when `resets.auto` or `resets.enabled` makes it do nothing, or with the menu bar's *Use the active account's reset before switching*, greyed in those cases. With it on, setting `resets.auto` to `off` or `last-resort`, or `resets.enabled` to false, says it now does nothing.

### API accounts

- API-key account rows show spend today and this month: exact per key from Anthropic's Admin API once the organization is registered, otherwise an estimate from the local ledger, labelled as one.
- `qswap api org add`, `list` and `remove` register an organization's Admin key. It is stored like a saved login, and qswap sends only GET requests with it.
- `qswap budget` sets a monthly budget per API-key account. The engine warns at 80%, never switches to an account at its budget, and leaves an active one that reaches it.
- `qswap usage --billed` shows an organization's usage and cost as Anthropic reports them.
- `qswap switch 5` to an API-key account moves every running and new Claude Code session onto the key within a few seconds, without logging anyone out (tested on Claude Code 2.1.322 with sessions in print mode; not yet with interactive ones, nor with a claude.ai login underneath on the user settings file). qswap adds one line, `"apiKeyHelper": "<qswap> key-helper 5"`, as the first member of Claude Code's user settings, and takes it out when you leave the key; deleting it by hand is one line. The subscription stays logged in underneath (`#5 ci · active · API key · over #1 personal`; its row says `underneath`), and the switch says how to go back (`Go back with: qswap switch 1`) and that claude.ai connectors and Remote Control are unavailable while a key is in use. Nothing else changes: not the login, not the saved key, not `~/.claude.json`, and the rest of the settings file is kept byte for byte.
- A switch to a key is refused, with the fix, when the line could not work: another `apiKeyHelper` in the file, or `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN` or a cloud provider variable in its `env` block, which Claude Code obeys first (beside a credential, sessions would still send the key, so either could be billed, and the switch to the key already active says they still do); or a file qswap cannot parse or write, where `--log-out-sessions` takes the older saved-key way. `ANTHROPIC_BASE_URL` there gets a warning naming the host the key goes to. Under `--json` the refusal is `KeyHelperUnavailableError` (a kind of `SessionsRunningError`), with `logOutSessions: false` where that flag would not help.
- Rotation and its strategies move among subscriptions only (`--json` reason `api-key-only` when only keys are left). From a key they go back to the account underneath, pick their target before they touch the line, and stay on the key when there is nowhere to go; a failure on the way, Ctrl-C included, puts the line back. `qswap switch 5` to the active key checks its line and repairs it. `qswap run` profiles get a copy of the settings without the line while it is in. Remove, swap, move, add, add-token, export and import keep the key and the login underneath safe: `qswap add` under a key says the key is still active, and a replaced key reaches running sessions within 5 minutes.
- `qswap status`, `qswap list`, the dashboard, the menu bar and `qswap doctor` say when auto-switch entered the active key (`by auto-switch`) and when nothing watches its limit, with the way back. They report a line that names no key, a line that came back after qswap took it out (within 24 hours of that; later it is yours), a key whose line was deleted by hand (fixed by the switch to the account underneath, `qswap switch 5` to use the key again second), settings that cannot be read while a key is recorded, run profiles left with a copy or still sharing the settings, another `apiKeyHelper`, a variable in the settings' `env` block that outranks the line, and another qswap's line (for another data directory, which qswap leaves alone and names; on Linux a line that names none is this qswap's own, and `qswap switch N` to it adds `--data-dir`), each with its command. `qswap switch 5` to the active key refuses, changing nothing, while such a variable is set, and a switch to a key always names the way back, also over a login qswap does not manage. Doctor runs the line's own command with `--check`, and warns about what outranks the line: another helper, the settings' `env` block, the managed and project settings, and the shell's variables (`CLAUDE_CODE_OAUTH_TOKEN` follows a key). While a key auto-switch entered is active, status, list, the dashboard and the menu bar also name each account holding a reset auto mode keeps, with `qswap reset N`. JSON: `enteredBy` on list rows and `status`'s `active`, and `keyNotes` in `list` and `status`, one `{code, account, fix}` per note the text prints.
- `qswap key-helper N` (hidden) prints an API-key account's saved key for Claude Code and nothing else; `--check` prints nothing, and a failure is one line on standard error. `qswap help key-helper` works. `qswap run N` for an API-key account starts Claude Code on the shared profile with the helper in `--settings`, for that session only.
- With `autoswitch.includeApiKeyAccounts` on, auto-switch uses an API key only as a last resort: when the active subscription is at its limit and no other can take over, after any usage reset it would spend, and only a key with a monthly budget or a credit and a spend figure no older than 20 minutes, which it measures itself before the move and every 5 minutes on the key. Running sessions follow the move. It comes back once a subscription has 5 points of room in every window and the cooldown has passed, leaves any key at once at its budget, its credit, or with no fresh figure, never moves from key to key or over a login qswap does not manage (nor, after leaving one key at its limit for a full subscription, to another key until a subscription has room: `key-left`), and when it stops on a key it entered it says that nothing watches the key's limit now. New `no-switch` reasons: `key-no-limit`, `spend-unknown`, `reset-pending`, `limit-latched`, `key-left`, `key-unusable`, `switch-failed`, `stuck-on-key`, `settings-unreadable`.
- Auto-switch never moves to an API key while another subscription has 5 points of room in every window it watches, even one over its own switch line and with any `--strategy` (`taken over its switch line (5h 95%) before an API key`); while another subscription's usage cannot be read, the key waits up to one cooldown, or until the second check when checks are further apart (`usage-unreadable-hold`). A usage reset it spends still comes first; one your `resets.*` settings keep stays banked, and the switch onto a key names it with the reason (its window refilling within `resets.minHoursLeft` first, whatever else applies) and `qswap reset N`, in the log, the notification and JSON (`resetsKept`).
- A key linked to an organization, or one qswap cannot tell is linked because the organization's keys could not be listed, is held to Anthropic's figure only: once that figure is 20 minutes old or missing, this machine's estimate is shown (`this machine only`) but never trusted, and auto-switch reads Anthropic's figure itself before it moves to such a key and every 5 minutes on it. Auto-switch's own ledger scan reaches back to the start of the month, or of a credit recorded before it, and a scan that fails or cannot read every session file counts as no figure (a file deleted while it runs does not count; JSON `scan.vanished`), said as such (`2 session files on this machine could not be read`, with the way out) on the switch, the hold and the rows.
- A budget and a credit are latched apart: recording a credit does not undo a budget reached this month, and setting a budget does not undo a spent credit. Turning `autoswitch.includeApiKeyAccounts` off takes sessions off a key auto-switch entered, also for an engine already running (the menu bar's included), which reads that setting at each check unless a flag set it. A dry run does not count as watching a key, nor hides a real engine running beside it, and a `qswap auto --once` counts for 15 minutes (`last checked 4m ago`). The dry run says that a real run measures the spend first, and checks the key's slot.
- `qswap credit N AMOUNT [--expires DATE]` records a prepaid credit that the account's spend counts down from (`$1,150 of $1,187 credit left`, `credit counted from 14:00 UTC Nov 10`); at zero or after its date auto-switch treats the account as at its budget. JSON: `apiSpend.credit` and a row field `credit`. `budget` and `credit` read amounts strictly (`1,187.03`; a bad one exits 64) and refuse an expiry date already past. A key whose budget or credit has no figure from the last 20 minutes reads `limit not enforced: no spend figure`, and tokens of a model with no price count at the dearest rate (`+`).
- `qswap usage` attributes a saved-key period only to sessions started after it and says the split is approximate, and a session started under the key line keeps its usage on the key, as does one opened just before auto-switch entered the key and stamped with the login underneath. The activation log records how each account was activated (`how`). `import --force` keeps an account's budget and credit.
- The older saved-key way of switching to an API-key account never logs running Claude Code sessions out unasked: `qswap switch` refuses while sessions are running unless `--log-out-sessions`, rotation and auto-switch skip the account then, and the menu bar and dashboard ask first. The switch keeps MCP server sign-ins, an API-key account's saved key is never overwritten when you leave it (one already overwritten is restored from its previous copy before any switch, move, swap or export), session records qswap cannot read count as sessions running, `qswap add` never saves the login item an API-key account leaves behind, and `qswap doctor` reports an `apiKeyHelper` or an exported `ANTHROPIC_API_KEY` that overrides the active account.

### Docs

- The README is rewritten: what qswap is and how to start in one screen, then one short section per capability. Its images and links are absolute URLs, so they also render on PyPI.
- Task-first pages under `docs/`: quickstart, auto-switch, resets, Codex, usage, API accounts, sessions, dashboard, menu bar, settings, JSON output, troubleshooting, and coming from claude-swap, indexed in `docs/README.md`.
- `docs/settings.md` is generated from the settings in the code (`scripts/settings_doc.py`), and a test fails when a setting is missing from it, when it is stale, or when a link or anchor in any Markdown file does not resolve.
- The screenshots and the auto-switch and reset recordings come from the demo harness, most from its `showcase` scenario.
- The README opens on the menu bar, with a picture of its menu in front of the dashboard, and docs/menubar.md walks through the menu; the demo harness draws the menu bar from `build_menu` (`run.py SCENARIO --menubar --html FILE`, dark and light, any submenu open) and the notification the app posts for a switch, and recordings show the menu bar switching, the quick start and the dashboard.
- The README's title, first paragraph and section headings say what people search for (a Claude Code and Codex account switcher, multiple accounts, 5-hour and weekly limits, auto-switch), a FAQ answers eight common questions, and a line says the project is independent of Anthropic and OpenAI; the package's summary, keywords and classifiers match, for PyPI.

### Tooling

- `providers.py` declares the contracts a provider's switcher implements, and every command builds its switcher through one factory. `ProviderError` is the base of every provider error.
- Tests run with a temporary `CODEX_HOME`, a guard on the real Codex login, and a block on outbound connections. Launchd, which a fake home does not isolate, is guarded too: `launchctl` answers "not loaded" to a read, a call that would change a service fails the test, and an audit hook refuses to start `launchctl` at all. A child process a test starts finds a stand-in `launchctl` first on `PATH`, which answers the same way and fails the test on a refusal. The child gets none of the other guards: it has the real Keychain, the network and `/Applications`, doctor's `/bin/launchctl print` reads the real launchd, and a child given a `PATH` of its own finds the real `launchctl` (`CONTRIBUTING.md`).
- CI runs the suite on Linux (Python 3.12 and 3.14), macOS and Windows, and lints with ruff.
- Publishing a GitHub release builds the package and uploads it to PyPI through trusted publishing (`.github/workflows/publish.yml`), refusing a tag that does not match the version or a `CHANGELOG.md` without a section for it. The sdist carries the source, the tests and the Markdown docs. Of the screenshots and recordings it carries only the one a test draws on.
- `scripts/demo/` makes screenshots, recordings and a tour of every dashboard screen from invented accounts, in a sandbox that blocks the Keychain, the network and process spawns.
- The demo harness renders an active API key (`run.py fleet --menubar -- switch 5`; a `last-resort` scenario where auto-switch moves to the key), and `CONTRIBUTING.md` describes the manual end-to-end check of the live switch against a real Claude Code, in a throwaway home with a made-up key.
- Design docs in `docs/design/`, plus `docs/architecture.md`, `CONTRIBUTING.md` and `SECURITY.md`.
- `.vscode/launch.json` is gone: its debug entries ran the tool, `purge` included, against the real home.
