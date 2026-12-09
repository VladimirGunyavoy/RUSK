#!/usr/bin/env node
// Claude Code statusLine script.
// Prints a normal status line to stdout, and additionally dumps the full
// JSON payload (incl. rate_limits) to a file so it can be inspected later
// by reading the file, since this data is not otherwise visible to the model.

const fs = require('fs');
const path = require('path');
const os = require('os');

// Short label for the active CLAUDE_CONFIG_DIR — 'default' for ~/.claude,
// else the config dir's basename with a leading '.claude-' stripped (so
// '.claude-acct1' -> 'acct1'). Session 52: lets you tell which Anthropic
// account a terminal window is on at a glance, not just in the log.
function accountLabel() {
  const configDir = process.env.CLAUDE_CONFIG_DIR || path.join(os.homedir(), '.claude');
  const base = path.basename(configDir);
  if (base === '.claude') return 'default';
  if (base.startsWith('.claude-')) return base.slice('.claude-'.length);
  return base;
}

let raw = '';
process.stdin.on('data', (chunk) => { raw += chunk; });
process.stdin.on('end', () => {
  let data;
  try {
    data = JSON.parse(raw);
  } catch (e) {
    process.stdout.write('statusline: bad json');
    process.exit(0);
  }
  const account = accountLabel();

  // Per-account, not a fixed ~/.claude path — two accounts alternate on the
  // same machine (CLAUDE_CONFIG_DIR switching) and a shared path would have
  // whichever account's window ticked last silently clobber the other's
  // last-known status (session 56: same class of bug as the usage_log
  // session mixing this fixes below).
  const configDirForStatus = process.env.CLAUDE_CONFIG_DIR || path.join(os.homedir(), '.claude');
  const outPath = path.join(configDirForStatus, 'last_status.json');
  try {
    fs.writeFileSync(outPath, JSON.stringify(data, null, 2));
  } catch (e) {
    // non-fatal, still render a status line
  }

  // Append a compact record to a per-project history log, with size-based
  // rotation, so usage over time can be plotted later.
  const projectDir = (data.workspace && data.workspace.project_dir) || data.cwd;
  if (projectDir) {
    try {
      const logDir = path.join(projectDir, '.claude');
      fs.mkdirSync(logDir, { recursive: true });
      const logPath = path.join(logDir, 'usage_log.jsonl');

      const rl = data.rate_limits || {};
      const usage = (data.context_window && data.context_window.current_usage) || {};
      const configDir = process.env.CLAUDE_CONFIG_DIR || path.join(os.homedir(), '.claude');
      const record = {
        ts: new Date().toISOString(),
        session_id: data.session_id,
        account: path.basename(configDir),
        model: data.model && data.model.display_name,
        cost_usd: data.cost && data.cost.total_cost_usd,
        ctx_pct: data.context_window && data.context_window.used_percentage,
        five_hour_pct: rl.five_hour && rl.five_hour.used_percentage,
        five_hour_resets_at: rl.five_hour && rl.five_hour.resets_at,
        seven_day_pct: rl.seven_day && rl.seven_day.used_percentage,
        seven_day_resets_at: rl.seven_day && rl.seven_day.resets_at,
        input_tokens: usage.input_tokens,
        cache_read_tokens: usage.cache_read_input_tokens,
        cache_creation_tokens: usage.cache_creation_input_tokens,
        output_tokens: usage.output_tokens,
        cache_ttl: data.prompt_cache && data.prompt_cache.ttl,
      };
      fs.appendFileSync(logPath, JSON.stringify(record) + '\n');

      const MAX_BYTES = 5 * 1024 * 1024;
      const KEEP_LINES = 10000;
      const stat = fs.statSync(logPath);
      if (stat.size > MAX_BYTES) {
        const lines = fs.readFileSync(logPath, 'utf8').split('\n').filter(Boolean);
        const kept = lines.slice(-KEEP_LINES);
        fs.writeFileSync(logPath, kept.join('\n') + '\n');
      }
    } catch (e) {
      // non-fatal, still render a status line
    }
  }

  const model = (data.model && data.model.display_name) || 'unknown';
  const dir = (data.workspace && data.workspace.current_dir) || data.cwd || '';
  const cost = data.cost && typeof data.cost.total_cost_usd === 'number'
    ? `$${data.cost.total_cost_usd.toFixed(2)}`
    : '';
  const ctx = data.context_window && typeof data.context_window.used_percentage === 'number'
    ? `ctx ${data.context_window.used_percentage.toFixed(0)}%`
    : '';
  let rl5h = '';
  if (data.rate_limits && data.rate_limits.five_hour && typeof data.rate_limits.five_hour.used_percentage === 'number') {
    rl5h = `5h ${data.rate_limits.five_hour.used_percentage.toFixed(0)}%`;
    const resetsAt = data.rate_limits.five_hour.resets_at;
    if (typeof resetsAt === 'number') {
      const remainingSec = resetsAt - Math.floor(Date.now() / 1000);
      if (remainingSec > 0) {
        const h = Math.floor(remainingSec / 3600);
        const m = Math.floor((remainingSec % 3600) / 60);
        rl5h += ` (сброс ${h}ч${m}м)`;
      }
    }
  }

  let rl7d = '';
  if (data.rate_limits && data.rate_limits.seven_day && typeof data.rate_limits.seven_day.used_percentage === 'number') {
    rl7d = `7d ${data.rate_limits.seven_day.used_percentage.toFixed(0)}%`;
    const resetsAt = data.rate_limits.seven_day.resets_at;
    if (typeof resetsAt === 'number') {
      const remainingSec = resetsAt - Math.floor(Date.now() / 1000);
      if (remainingSec > 0) {
        const d = Math.floor(remainingSec / 86400);
        const h = Math.floor((remainingSec % 86400) / 3600);
        rl7d += ` (сброс ${d}д${h}ч)`;
      }
    }
  }

  const parts = [model, account, path.basename(dir), cost, ctx, rl5h, rl7d].filter(Boolean);
  process.stdout.write(parts.join(' | '));
});
