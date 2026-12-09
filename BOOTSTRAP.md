# BOOTSTRAP — instructions for a Claude Code agent: install RUSK on this machine

You are a Claude Code agent. A human gave you this repo and asked you to set it up. Follow the steps in order and don't
improvise the layout — the other scripts expect files exactly in these places. Talk to the human in their language, briefly,
without jargon.

## 0. Interview the human first — in detail, before touching anything
Don't install anything until you understand what the human wants to do with the chain. Ask in a few short rounds (3–5
questions per message, plain language, offer sensible defaults they can just accept), then write the answers down and
read them back for confirmation. Cover:

**What for**
1. What do they want agents to work on? One project or several? For each: the goal in a sentence or two, what "done" looks
   like, and what is off-limits (files, data, money, accounts, production systems).
2. What kind of work is it — code, experiments/training, research and writing, infrastructure? Does it need a GPU, a lot of
   CPU or RAM, a display (plots, GUI)?
3. Where does the project live now: an existing git repo (URL, which branch agents may push to), a folder, nothing yet?
   Where are the data and how big are they?

**Where it runs**
4. Which machines: just this one, or also others (GPU box, laptop, a server)? For each: how to reach it (ssh alias / host,
   user), whether it can reach this machine back, and who else uses it (so agents don't take all of it).
5. Name of this machine — short, lowercase latin letters and digits, no hyphens (`hub`, `home`, `gpu1`); it becomes part of
   agent names.
6. May you use sudo / install system packages here? Any disk or memory limits?

**Accounts and budget**
7. Which Claude accounts and plans (how many, which is the main one, which models they want: Opus for research, Sonnet for
   routine work). The main one is `~/.claude`; each extra one lives in its own folder, e.g. `~/.claude-b`, and logs in with
   `CLAUDE_CONFIG_DIR=~/.claude-b claude` → `/login`. The human logs in personally: suggest `! CLAUDE_CONFIG_DIR=~/.claude-b claude`.
8. How much of the limits may the chain spend — everything, or keep a reserve for the human's own work? Any hours when
   the chain must stay quiet?

**How they want to work with it**
9. How autonomous: should agents ask before decisions, or decide themselves and write down what they decided (the
   `AUTONOMOUS` marker)? What always needs their approval (pushing, deleting, spending money, writing to people)?
10. How they will watch it: from a phone, laptop, this machine? (→ the deck and ssh port forwarding, section 6.)
11. What language agents should talk to them in; how often and how detailed reports should be.
12. May you install the chain's service lines into crontab (watchdogs — you will show the list)? Without them the chain does
    not come back after a reboot and does not clean up after itself.

Then: summarise all answers in one short message ("Here is what I understood: …"), fix what they correct, and only then go
on. Write the confirmed answers into the project's `TASK.md` (goal, restrictions, definition of done; section 4) and the
human's general preferences into `~/claude-work/system/llm/user_decisions.md` (date + their words). Anything about other
machines goes to `~/claude-work/system/infra/machines/<machine>/README.md` (template: `infra/machines/_template/README.md`).
If they are unsure about something, take the default, say so, and note it as open in `TASK.md`.

## 1. Dependencies
`python3 --version` (≥ 3.8), `git`, `tmux`, `crontab`, `claude` (Claude Code CLI). Install what is missing
(`sudo apt install tmux cron git python3`; Claude Code — per Anthropic's official instructions); sudo is the human's call.
Optional: `python3-numpy python3-matplotlib python3-tqdm` (charts, some tests). `node` is not needed.

## 2. Layout
The repo must end up in `~/claude-work/system`. Best: clone it right there:
`git clone <url of this repo> ~/claude-work/system`. If it already lies elsewhere, `bootstrap.py` copies the files (it leaves `.git` alone).

## 3. Dry run, then the real run
```bash
cd ~/claude-work/system      # or wherever the repo is
python3 bootstrap.py --machine <name> [--project <project>] --accounts .claude[,.claude-b,...] --dry-run
```
Show the human what will be done. Then run the same without `--dry-run`, **with `--grafana`** (always — the dashboards are part
of the setup: tokens, account limits, machines' CPU/GPU/RAM) and with `--install-cron` if crontab was approved.
Re-running is safe: existing configs are not overwritten; account `settings.json` files are merged, with a backup
`settings.json.rusk-bak-*`. A project can be added later: `python3 bootstrap.py --project <name> --install-cron`.

What you get:
- `~/claude-work/config.json` — the installation (machine, accounts, projects); derived from it: `infra/machines/machines.json`,
  `accounts/accounts.json`, `agentdeck/machines.json`, `accounts/claude_settings.json`;
- in every account's `settings.json`: the statusLine (`~/.claude/statusline.py`), tmux permissions, an environment description for auto mode;
- `~/agentdeck` — a link to the deck;
- `~/claude-work/projects/<project>/.llm/chain/` — TASK, STATUS, PLAN, JOURNAL, corridors.json and empty folders.
- `~/grafana` — Grafana 11.2 (downloaded from grafana.com, no root needed) with our dashboards; it is served inside the deck
  (📈 tab) and at `http://localhost:8765/grafana/`; `hub_services.sh` keeps it and its data feeders running.

## 4. The project's goal
Write what the human said into `~/claude-work/projects/<project>/.llm/chain/TASK.md`: goal, restrictions, definition of done.
Show them the text.

## 5. Check
```bash
python3 ~/claude-work/system/bootstrap.py --check
```
Expected: ".py compile: ok", all tests ok (a test may be skipped if an optional module is missing), `machine.py` prints the
machine name, `roster.py show` runs without errors. `--check` also verifies that every account's `settings.json` has the statusLine (without it `usage_log.jsonl` is not written
and agents can't see their context fill or limits). Claude Code may refuse to let you edit your own account's settings — then
give the human the exact command `--check` prints (it backs up the old file and links the shared
`accounts/claude_settings.json`), and suggest running it with `!` in front. If something fails, fix it (usually a missing package or a hostname
mismatch in `infra/machines/machines.json`) and re-run. After `settings.json` changes, restart Claude Code so the statusLine
is picked up: a line with the model and ctx % should appear at the bottom.

## 6. The deck
`python3 ~/agentdeck/deck.py serve` in its own tmux window (`tmux new -d -s deck 'python3 ~/agentdeck/deck.py serve'`),
or wait for the cron autostart. Give the human the link `http://localhost:8765/#t=<contents of ~/.agentdeck/token>` and explain
port forwarding from a phone (`ssh -L 8765:127.0.0.1:8765 …`; README, "The deck"). Never put the token into project files or
chats — only to the human directly.

## 7. Starting the chain (only when the human says "start")
`bootstrap.py` prints three tmux commands at the end that start the first dispatcher. Run them and check that the agent has
started (`tmux capture-pane -p -t hop-<machine>-<project>-dispatcher-1`). If the session stops at "Do you trust this
folder?", confirm it (`tmux send-keys -t <session> Enter`).

## 8. Report to the human
Briefly: what was installed, where the project's goal is, how to open the deck, how to stop the chain (README, "How to use
it"), where the `settings.json` backups are. From here on the agents' rules are in `llm/START_HERE.md` and `llm/routines/`.
