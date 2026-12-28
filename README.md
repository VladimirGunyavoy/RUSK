<p align="center"><img src="assets/logo.png" alt="RUSK — Reusable Session Knowledge" width="520"></p>

# RUSK — a chain of Claude Code agents that works on a project for hours, unattended

**RUSK** = **R**eusable **S**ession **K**nowledge. An agent's session ends, but what it learned and did stays in files
and is reused by the next one.

**In short:** you set a goal, and a team of Claude Code agents works on it in shifts. Each agent lives in its own `tmux`
window. When an agent's context fills up, it writes down where it stopped and starts its own replacement. Service agents make
sure nobody hangs or gets lost, and you watch all of it from your phone or laptop through a web panel (the "deck").

**How to install:** give this repo to your Claude Code agent and say: "set it up following BOOTSTRAP.md". It will first interview you
in detail — what you want the agents to work on, on which machines, with which Claude accounts and budget, how autonomous
they should be, how you want to watch them — read the plan back to you, and then install everything itself. Nothing needs to be done by hand.

**For agents:** if a human asks you how to install, start, watch or stop this, the answers are in this file:
"Doing it yourself" (below) for the manual steps, "How to use it" for everyday work, "The deck" for the web panel. Retell
them in the human's language; don't send them to read `llm/`.

## Doing it yourself (no agent needed)
```bash
# 1. dependencies (Ubuntu/Debian; elsewhere use your package manager)
sudo apt install git tmux cron python3 python3-numpy python3-matplotlib python3-tqdm
curl -fsSL https://claude.ai/install.sh | bash           # Claude Code CLI (see Anthropic's docs for other options)
claude                                                   # first start: /login, then /exit
#    extra account (optional): CLAUDE_CONFIG_DIR=~/.claude-b claude  -> /login

# 2. the repo goes to ~/claude-work/system
git clone <url of this repo> ~/claude-work/system
cd ~/claude-work/system

# 3. install: name this machine, list accounts, name the first project
python3 bootstrap.py --machine home --project myproject --accounts .claude,.claude-b --dry-run   # look first
python3 bootstrap.py --machine home --project myproject --accounts .claude,.claude-b --install-cron --grafana
python3 bootstrap.py --check                             # everything should say ok

# 4. write the goal
nano ~/claude-work/projects/myproject/.llm/chain/TASK.md

# 5. start the deck (web panel) and open the link it prints, with the token from ~/.agentdeck/token
tmux new -d -s deck 'python3 ~/agentdeck/deck.py serve'
echo "http://localhost:8765/#t=$(cat ~/.agentdeck/token)"

# 6. start the chain: the first dispatcher (bootstrap printed these lines with your names)
tmux new-session -d -s hop-home-myproject-dispatcher-1 -c ~/claude-work/projects/myproject claude
tmux send-keys -t hop-home-myproject-dispatcher-1 -l "You are home-myproject-dispatcher-1. Read ~/claude-work/system/llm/routines/DISPATCHER_ROUTINE.md and do its start section."
tmux send-keys -t hop-home-myproject-dispatcher-1 Enter
tmux attach -t hop-home-myproject-dispatcher-1          # watch it; detach with Ctrl+b, then d
```
If the new window stops at "Do you trust this folder?", attach and press Enter. After that the dispatcher starts the other
agents by itself. Updating later: `git -C ~/claude-work/system pull`, then `python3 bootstrap.py --check`.

> Language note: this README, BOOTSTRAP.md and `bootstrap.py` are in English. The agents' rules (`llm/`) and most code
> comments are still in Russian — Claude reads them fine either way; translation is in progress.

---

## What is inside and how it works

### Roles
Agents are ordinary Claude Code sessions with different instructions ("routines", `llm/routines/*_ROUTINE.md`). The main ones:

| role | what it does |
|---|---|
| **dispatcher** | keeps the chain alive: wakes up stuck agents, replaces dead ones, answers other agents' questions |
| **worker** | does the work: writes code, runs experiments, keeps the project plan and status |
| **research** | researcher (best on Opus): math, literature, checks conclusions, gives tasks to the worker |
| **fixer** | repairs infrastructure on request: network, SSH, packages, environment; never touches the experiment itself |
| **meta** | reviewer: on your request reads the journals, finds what went wrong and fixes the rules |
| senior, searcher, explainer, tracer, mechanic | optional: senior researcher, literature search, explanations for you, trajectory analysis, 3D |

Full list and who calls whom: `llm/ROLES.md`. A new agent only needs `llm/START_HERE.md` (5 minutes of reading).

### Shifts
Every role has a "corridor" — how full its context may get (`corridors.json`). At the threshold the agent writes a handoff
(what is done, what is next) into its role's `HANDOFF.md` and starts the next one: `worker-7` → `worker-8`. Agent names are
always `<machine>-<project>-<role>-<number>`; the tmux window is `hop-<name>`. With several Claude accounts the successor picks
the account with the most limit left (`infra/accounts/pick_account.py`).

### Where the state lives
Everything that must survive a shift lives in files — that is the agents' only memory.
```
~/claude-work/
  system/                      ← this repo: rules (llm/), scripts (infra/), deck (agentdeck/)
  config.json                  ← your installation: machine, accounts, projects (created by bootstrap.py)
  projects/<project>/
    .llm/chain/TASK.md         ← the project's goal and restrictions (written by you)
    .llm/chain/PLAN.md         ← task queue
    .llm/chain/STATUS.md       ← what is happening now
    .llm/chain/JOURNAL.md      ← shared event log; NEEDS-HUMAN = a question for you
    .llm/chain/knowledge/      ← accumulated project knowledge
    .llm/roles/<role>/         ← each role's HANDOFF.md and recent.md
    journals/<role>/*.log      ← each agent's journal: one line per "pulse"
    journals/_sentinel/        ← service markers (who is alive, who has finished)
```

### What runs in the background
- **Pulse:** each agent adds itself a `crontab` line; every 10–30 minutes `infra/chain/pulse.py` types "write your status"
  into its window, and the agent appends a line to its journal. No pulse → the agent is stuck → the dispatcher wakes or replaces it.
- **Watchdogs** (`crontab`, installed by bootstrap): `autostart_chain.sh` revives dead agents (also after a reboot),
  `reap_idle.py` cleans up finished windows, `account_watchdog.py` watches account limits.
- **statusLine** (`infra/claude/statusline.py`): after each reply Claude Code writes token spend and context fill into
  `<project>/.claude/usage_log.jsonl`. That is how agents know when to hand over the shift.

## How to use it

**Create a project:** `python3 ~/claude-work/system/bootstrap.py --project <name> --install-cron` (lowercase latin letters
and digits, no hyphens), then write the goal into `~/claude-work/projects/<name>/.llm/chain/TASK.md`. You can also just ask
your agent: "create project X, the goal is …".

**Start the chain:** at the end bootstrap prints three commands that start the first dispatcher. It then starts the worker
and the other roles according to `TASK.md`.

**Give a task or answer a question:** write to any agent in its window (in the deck, or `tmux attach -t hop-<name>`).
Agents record your decisions in `llm/user_decisions.md` with a quote. Going away for a long time? Create
`projects/<project>/journals/_sentinel/AUTONOMOUS` — then agents don't wait for answers, they decide and write down what they decided.

**See what is going on:**
- the deck (below): all agents, their feeds, sending messages;
- `tail .llm/chain/JOURNAL.md` and `STATUS.md` in the project folder;
- `python3 ~/claude-work/system/infra/chain/roster.py show` — who is alive, working, waiting.

**Stop:** tell the dispatcher "stop the chain". It removes the pulse lines; the windows stay alive so you can continue from
the same place later (`llm/ARCHITECTURE_CURRENT.md`, section on stopping the chain). In an emergency: `crontab -e`, comment out
the project's `pulse.py`/`sentinel.py` lines, then `tmux kill-session -t hop-<name>`.

## The deck (agentdeck) — a web panel for all agents

**What it is.** One browser page (works well on a phone) showing every Claude Code session on all your machines and
accounts. Read any agent's feed, write to it, attach pictures and files, dictate by voice (🎤, the browser's speech
recognition). Agents can show you a picture with a line `[картинка: ~/.agentdeck/uploads/<name>.png]`. The "📊 Agents" tab
shows a spending chart per agent.

**How it is built.** One script, `agentdeck/deck.py`, in three roles:
- `deck.py serve` — server and web page, usually on the main machine; listens on `127.0.0.1:8765` only;
- `deck.py agent` — operations on one machine (list sessions, read a feed, type text into tmux);
- `deck.py link` / `relay` — for a machine with no inbound access (a laptop behind NAT): it keeps a channel to the server itself.

Machines are listed in `agentdeck/machines.json`. The channel to each is chosen automatically: `local` (same machine),
`ssh` (the server runs `deck.py agent` there through an ssh alias) or `relay` (the machine connected by itself). The page is
protected by a token from `~/.agentdeck/token`, created by the server on first start.

**How to start it:**
```bash
python3 ~/agentdeck/deck.py serve          # bootstrap already linked ~/agentdeck -> ~/claude-work/system/agentdeck
# open: http://localhost:8765/#t=<contents of ~/.agentdeck/token>
```
- **From a phone or laptop:** the server does not listen outside (safer). Forward the port over ssh:
  `ssh -L 8765:127.0.0.1:8765 <your-machine>` and open the same link on the device (on a phone: Termux or any ssh client
  with port forwarding).
- **Autostart:** `infra/chain/hub_services.sh` starts the deck if port 8765 is not listening; it is called by
  `autostart_chain.sh` every 5 minutes (bootstrap's crontab lines).
- **A second machine:** clone this repo there and run `bootstrap.py` with a different `--machine`. On the main machine add it
  to `agentdeck/machines.json`: `{"name": "<name>", "hostname": "<its hostname>", "ssh": "<alias from ~/.ssh/config>"}`;
  for a machine with no inbound access use `"relay": true` and run `python3 ~/agentdeck/deck.py link --server <alias of main>`
  on it. For agents on one machine to call agents on another, describe it in `infra/machines/machines.json` as well
  (see `infra/machines/setup_machine.py`).

Details and limitations: `agentdeck/README.md`.

## Phone app (Android)

A small app that keeps an SSH tunnel to your deck and shows it on the phone, with file upload and download. Android 8.0 or newer.
The app's own screens are in Russian for now.

**Download:** [rusk-mobile-v1.7.apk](https://github.com/VladimirGunyavoy/RUSK/raw/main/android/release/rusk-mobile-v1.7.apk) (6.4 MB)  
**SHA-256:** `ac090222564232ae60ce42d93d089ab3ee66253c5c8bda5f8cebd4e37691af11`

The APK holds no addresses, keys or tokens: you connect it to **your own** hub (the machine where your deck runs).

> **Warning.** The deck token together with the SSH key lets the holder read your agents' feeds and type into them, which means
> running commands on your machines. Never send `deck.json` or the key to anyone, and don't commit them.

### 1. On the hub: deck and SSH

1. Install RUSK and start the deck (["Doing it yourself"](#doing-it-yourself-no-agent-needed), step 5). Check: `ss -ltn | grep 8765`.
2. Run an SSH server: `sudo apt install openssh-server` (OpenSSH 7.8 or newer).
3. The phone must be able to reach that SSH server. On the same Wi-Fi the hub's LAN address is enough (`hostname -I`). From
   outside you need a public address with the SSH port forwarded on your router, or a VPN that both devices join (Tailscale,
   WireGuard, ...). The deck itself keeps listening on `127.0.0.1` only; don't expose port 8765.

### 2. Set up by QR code (recommended)
Install the app first: open the download link on the phone, open the file and allow installing from this source. Then on the
hub, **yourself, in an ordinary terminal**, from the repository folder:
```bash
sudo apt install python3-qrcode
python3 android/phone_qr.py <hub address the phone can reach>     # --ssh-port, --deck-port, --user if not 22 / 8765 / you
```
The script creates a key that may only forward to the deck port, adds it to `~/.ssh/authorized_keys` and draws the code
(the terminal needs about 95 x 50 characters; reduce the font if asked). In the app tap "Сканировать QR" (scan QR), allow the
camera, confirm the hub address, then press Enter on the hub to hide the code.

> **The QR code is a secret** (private key and deck token). Don't screenshot or photograph it, and don't run the script inside
> an agent session or a recorded/shared terminal: it would end up in logs.

Scanning with a real phone has not been tested yet; if it fails, use the files below (steps 3-6).

### 3. Without QR, on the hub: a key just for the phone
Run as the user who runs the deck:
```bash
mkdir -m 700 -p ~/rusk-phone ~/.ssh && cd ~/rusk-phone
ssh-keygen -t ed25519 -N "" -C rusk-phone -f id_ed25519
# this key may only forward to the deck port: no shell, no commands, no other forwarding
echo "restrict,port-forwarding,permitopen=\"127.0.0.1:8765\",permitlisten=\"localhost:1\",command=\"/bin/false\" $(cat id_ed25519.pub)" >> ~/.ssh/authorized_keys
chmod 600 ~/.ssh/authorized_keys
```

### 4. On the hub: collect the values and write `deck.json`
```bash
ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub    # host_key_sha256: the "SHA256:..." word
cat ~/.agentdeck/token                              # token (created when the deck first starts)
whoami                                              # ssh_user
nano ~/rusk-phone/deck.json
```
```json
{
  "ssh_host": "<hub address the phone can reach>",
  "ssh_port": 22,
  "ssh_user": "<user>",
  "host_key_sha256": "SHA256:<fingerprint>",
  "remote_host": "127.0.0.1",
  "remote_port": 8765,
  "local_port": 8765,
  "token": "<token>"
}
```
Keep `local_port` equal to the deck's port: the deck rejects requests whose `Host` header names another port. If your deck
listens on a port other than 8765, use it in `remote_port`, `local_port` and `permitopen`.

### 5. Move the two files to the phone
You need `deck.json` and `id_ed25519` (the private key, **not** `.pub`) in the phone's Downloads. Use a USB cable or another
direct, private way. Avoid messengers and cloud drives; if you had to use one, delete the files there afterwards.

### 6. Install and connect
1. Open the download link on the phone and open the downloaded file. Android asks to allow installing from this source (your
   browser or file manager): allow it, install, and switch the permission off again if you like.
2. On first start the app shows "Импорт настроек" (import settings). Tap "Выбрать файлы" (choose files) and select **both**
   `deck.json` and `id_ed25519` in one go (long-press the first, then tap the second).
3. When it says "Готово" (done), delete both files from the phone, and remove `~/rusk-phone` on the hub.

### If it does not connect
 "Нет соединения с сервером" (no connection to the server): check the address, port and network.
"Ключ не принят сервером" (key rejected): check `authorized_keys` and `ssh_user`. "Ключ сервера не совпадает" (server key
mismatch): check `host_key_sha256`. To revoke a lost phone, delete the `rusk-phone...` line from `~/.ssh/authorized_keys` and
replace the token (delete `~/.agentdeck/token`, restart the deck).

Building the app from source: [android/README.md](android/README.md).

## Grafana — charts of spending, limits and machines

`bootstrap.py --grafana` downloads Grafana 11.2 into `~/grafana` (no root), adds our feeders and dashboards from `grafana/`
and starts them; afterwards `infra/chain/hub_services.sh` (cron) keeps them alive. Open it in the deck (📈 tab) or at
`http://localhost:8765/grafana/` — the deck proxies it, so the same ssh port forward is enough.
- **Tokens** dashboard (`grafana/feeder.py` :8770, `mkdash.py`): spending per agent and per account, 5h/7d limits, context fill;
  data — the `usage_log.jsonl` files the statusLine writes (other machines: `infra/machines/pull_usage.py`).
- **Machines** dashboard (`grafana/sysmetrics.py` :8771, `mkhw.py`): CPU/GPU/RAM/disk of every machine in
  `infra/machines/machines.json` (this one locally, others over their ssh alias; `"kind": "windows"` → PowerShell).

## Good to know
- This is one person's working system that grew out of practice, not a product. Rules in `llm/` often cite "the user's word
  <date>" — that is where a rule came from. If some behaviour doesn't suit you, tell a meta agent and it will change the rules.
- Requirements: Linux (or WSL), `python3`, `tmux`, `git`, `cron`, the Claude Code CLI; at least one Claude account. More
  accounts = longer runs without pauses for limits. Optional: `numpy`, `matplotlib`, `tqdm` (charts and some tests).
- There are no secrets in the repo: the deck token, your accounts and machines live only in local files (`.gitignore`).
