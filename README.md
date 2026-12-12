# Eddyy Skill Orchestrator (`eddyy-skill-orchestrator`)

> **Chaining AI tools goes wrong in boring ways:** steps run in the wrong order, faces drift because the character sheet wasn't locked first, and a paid render or a publish fires before anyone said yes.
> This Agent Skill makes the agent print a route card first, lock anchors before deriving from them, and stop only where money or irreversible actions are involved.
>
> 让 Agent 串联多个 Skill / MCP 时有顺序、有锚点、花钱和发布前先确认。

[![License: MIT](https://img.shields.io/badge/License-MIT-purple.svg)](LICENSE)
[![Python 3.9+](https://img.shields.io/badge/Python-3.9%2B_stdlib_only-yellow)](#running-the-tests-and-scripts)
[![M8ven 评分](https://m8ven.ai/badge/mcp/yanmeng0113-ctrl-eddyy-skill-orchestrator-1jmz13?v=372e68547ea2d77dd1b44ad9ab567775)](https://m8ven.ai/mcp/yanmeng0113-ctrl-eddyy-skill-orchestrator-1jmz13?s=readme)

**A planning layer for agents that have many Skills and MCP tools: order the work, lock what must stay consistent, and pause only where money or irreversible effects are involved. | 面向多 Skill / MCP 场景的总控调度层：排好执行顺序、锁定需要保持一致的锚点，只在涉及花钱或不可逆操作时才暂停确认。**

**One-liner:** `npx skills add yanmeng0113-ctrl/eddyy-skill-orchestrator` · or `git clone … && bash install.sh` · hosts: Claude Code / Cursor / Codex / WorkBuddy / `~/.agents`

Follows the open Agent Skills layout (`SKILL.md` plus `references/`, `assets/`, `scripts/`).

<p align="center"><img src="docs/route-card.png" width="900" alt="Example route card for a 30s trailer pipeline: L1 script, L2a character sheet locked, L2b keyframes, L3 timeline, L4 paid render behind cost_confirm, L5 publish behind high_risk_confirm"></p>

<sub>Route card for <a href="assets/example-pipeline.json"><code>assets/example-pipeline.json</code></a>, rendered from the template in <code>SKILL.md</code>.</sub>

## Quick install (快速安装)

```bash
git clone https://github.com/yanmeng0113-ctrl/eddyy-skill-orchestrator.git
cd eddyy-skill-orchestrator && bash install.sh            # auto-detects ~/.claude, ~/.agents, ~/.cursor, ~/.codex, ~/.workbuddy skill dirs
bash install.sh --target /path/to/your/skills --no-scan  # or install into an explicit dir (repeatable)
```

Or copy manually: `cp -r eddyy-skill-orchestrator ~/.claude/skills/` (or your agent's skills dir). `SKILL.md` alone is enough; `scripts/` adds the validator, checkpoint tool and scanner. Upgrading with `install.sh` never deletes: the previous install is kept as `eddyy-skill-orchestrator.old-<timestamp>`. Details in [Install](#install-安装).


## 60-second demo (一分钟上手)

Install, classify a risky request, and validate the example plan:

```bash
git clone https://github.com/yanmeng0113-ctrl/eddyy-skill-orchestrator.git
cd eddyy-skill-orchestrator && bash install.sh
python3 scripts/scan_inventory.py --classify "render a paid Kling video then publish to YouTube"
python3 scripts/validate_pipeline.py assets/example-pipeline.json
```

Expected output (abridged):

```text
$ bash install.sh --target ~/.claude/skills --no-scan
Installing eddyy-skill-orchestrator ...
  [ok] ~/.claude/skills/eddyy-skill-orchestrator
Done. Installed into 1 location(s).

$ python3 scripts/scan_inventory.py --classify "render a paid Kling video then publish to YouTube"
{
  "candidate_tiers": ["L4", "L5"],
  "default_gate": "high_risk_confirm",
  "cost_sensitive": true,
  "external_mutation_risk": true
}

$ python3 scripts/validate_pipeline.py assets/example-pipeline.json
[L0-Validator] PASSED: '30s cyberpunk detective trailer' (Entry: L1)
```

What you get next: the agent prints a **route card** before tools run (see the image above), locks L2a anchors before L2b assets, and only pauses on `cost_confirm` / `high_risk_confirm`.

## What's new in v0.7.0 (本次改进)

For a packaged install, open the [v0.7.0 release](https://github.com/yanmeng0113-ctrl/eddyy-skill-orchestrator/releases/tag/v0.7.0), download `eddyy-skill-orchestrator-0.7.0.zip` and extract it outside your skills directory. Run `bash install.sh` from the extracted folder. See the [changelog](CHANGELOG.md) for release history.

- **Plans and fallback tools** share the same cost and side-effect checks. A read-only query followed by a send still needs approval for the send. The validator accepts an anchor's node ID as a dependency.
- **Checkpoints** serialize local CLI writers, enforce dependencies and retain outstanding repairs and approvals. If a paid job times out, hold its request until the provider confirms the outcome. See [the recovery example](#recovery).
- **Installation** checks each destination before replacing it, avoids duplicate upgrades and attempts to restore the previous version if activation fails. Keep the entire `scripts/` directory together.

## Why (为什么需要)

With dozens of flat Skills and MCP tools an agent tends to skip steps (storyboard frames before the character sheet is locked, so faces drift between shots), waste paid compute, or nag the user at every trivial step. This skill adds a thin, explicit plan on top:

- **Relative tiers, not fixed ones.** `L0-Ambient` plus `L1` to `L5`, recomputed for each request. A whole video pipeline is `L1-L4` on its own and a single `L3` node inside a launch campaign.
- **Anchor before derive.** `L2a` (character sheet, design tokens, schema, voice clone) is locked before any `L2b` asset is generated.
- **Gates by action, not by tier.** `auto`, `cost_confirm`, `high_risk_confirm`, decided from what an action does. A user-approved budget lets paid steps inside it run without per-step prompts.
- **Checkpoints and bounded retries.** Locked seeds and completed tiers survive pauses and context compaction; a faulty node is re-run at most twice, then escalated.
- **Light mode.** Two routine internal steps without shared anchors need only a one-line plan. Even a single paid or external action gets a gate.

```text
Request ─► route card ─► L1 plan ─► L2a anchors ─► L2b derived ─► L3 assemble ─► L4 synthesize ─► L5 deliver
                           │            │ lock          │ handshake     │ handshake    cost_confirm      high_risk_confirm
                           └────────────┴───────────────┴──────────────┴─ rollback only the faulty node (max 2 retries)
           L0-Ambient (tone, brevity, design/code style) applies across every tier
```

| Gate | When | Behaviour |
| :-- | :-- | :-- |
| `auto` | Reversible and internal, within the user's current authorization and access scope: reads, drafts, local renders, local files and local-branch edits | Proceed |
| `cost_confirm` | Spends money or paid quota | Ask with the exact estimate, unless the cumulative estimate fits the budget the user pre-approved |
| `high_risk_confirm` | Irreversible or externally visible: publish, send, deploy, any remote push (any branch), merge to the default branch, delete, pay | Always ask |

## Safety model (安全边界)

- The gates are applied by the agent after it has looked at what a tool really does. The host's own permission prompts always take precedence, and this skill never suppresses them.
- `scripts/scan_inventory.py` is an **advisory** keyword classifier over names and descriptions. It matches destructive and external actions in English and Chinese, honours explicit "read-only" wording for the weaker terms, and reports unrecognised tools as `probe_required` instead of `auto`. It cannot see a tool's real behaviour: do not treat its output as a guarantee.
- `scripts/validate_pipeline.py` checks a written plan: dependencies exist and point upstream, `L2b` depends on `L2a`, `L5` is always `high_risk_confirm`, tools whose names signal an external or destructive action are never `auto`, paid work under `auto` fits a pre-approved budget, and nested gates bubble up.
- The scanner uses server names, command words, arguments, URL hosts and declared cost and permission hints. It omits environment and header maps, URL paths and queries, and values of common credential flags. Keep credentials out of names, descriptions and custom metadata. Treat inventories as private.
- The checkpoint CLI records choices and evidence references. It cannot authenticate an approval, query a provider or prevent a separate tool invocation. The agent must inspect the actual evidence and respect host permissions.

## Install (安装)

**Clone and run the installer** (detects Claude Code, `~/.agents`, Cursor, Codex and WorkBuddy directories; pass `--target` for anything else):

```bash
git clone https://github.com/yanmeng0113-ctrl/eddyy-skill-orchestrator.git
cd eddyy-skill-orchestrator && bash install.sh
bash install.sh --target /path/to/your/skills      # explicit location, repeatable
```

**Via the [skills CLI](https://github.com/vercel-labs/skills)** (if you use it):

```bash
npx skills add yanmeng0113-ctrl/eddyy-skill-orchestrator
```

**Manual copy.** `SKILL.md` alone is enough for planning, route cards and gates. Copy `references/`, `assets/`, `agents/` and the complete `scripts/` directory next to it to get the domain matrix, the plan schema, the validator, the checkpoint tool and the scanner.

**Upgrades never delete.** `install.sh` stages the new version, renames the previous install to `eddyy-skill-orchestrator.old-<timestamp>` and moves the staged copy into place. Nothing is removed, so the installer cannot block on a host that puts `rm` behind an approval prompt, and you can roll back by moving the kept directory back. Delete the kept directory yourself when you no longer need it.

### Compatibility (兼容性)

Works with any host that loads Agent Skills: Claude Code, Cursor, WorkBuddy, `~/.agents`, and **OpenAI Codex**. For Codex the scanner reads skills from the locations [Codex documents](https://developers.openai.com/codex/skills) — `.agents/skills` in every directory from cwd up to the git root, `~/.agents/skills` and `/etc/codex/skills` — plus `$CODEX_HOME/skills` (default `~/.codex/skills`, where Codex keeps its bundled `.system` skills and its skill-installer writes), and MCP servers from the `[mcp_servers.<name>]` tables in `~/.codex/config.toml` (or `$CODEX_HOME/config.toml`) and the project-level `.codex/config.toml`. TOML parsing uses stdlib `tomllib` (Python 3.11+); on 3.9/3.10 the Codex TOML files are skipped silently and everything else still works. As with JSON configs, `env`, `env_vars`, `http_headers`, `env_http_headers`, `bearer_token_env_var` and `oauth` are never read into classification or output.

### If the scanner misses your skills (扫描不到宿主技能时)

`scripts/scan_inventory.py` reads a fixed set of roots: `./skills`, `~/.claude/skills`, `~/.agents/skills`, `~/.workbuddy/skills`, `~/.codex/skills` (or `$CODEX_HOME/skills`), `/etc/codex/skills`, parent `.agents/skills` up to the git root, `~/.workbuddy/plugins/cache`, `~/.cursor/extensions` plus anything in **`L0_SKILL_ROOTS`**. Hosts that keep their skills somewhere else (or expose them only inside the session) are invisible to a file scan — point the scanner at the right directory, or at a directory of *manifest stubs* (small SKILL.md pointer files carrying the real `name` and `description`, so the classifier still works):

```bash
L0_SKILL_ROOTS="/path/to/skills" python3 scripts/scan_inventory.py inventory.json
```

The scanner prints a stderr summary at the end: which roots existed but matched nothing, duplicate names (which copy was kept), and the list of unrecognised `probe_required` tools. `install.sh` prints the same hint after its own scan. Windows uses `;` as the separator (same as `os.pathsep`).

### Windows notes (Windows 用户注意)

- Run the installer with **Git Bash** (`bash install.sh`), not WSL: the script needs GNU `cp`/`mv`, and the tests locate Git Bash explicitly.
- `L0_SKILL_DIRS` and `L0_SKILL_ROOTS` are separated by `;` on Windows (`:` elsewhere), so drive letters survive.
- The scripts need `python` >= 3.9 on `PATH` (`python3` is not standard on Windows); the installer falls back to `python` automatically.
- The installer performs **no deletions**, so it cannot hang on a host that puts `rm` behind an approval prompt.

## Repository layout (目录结构)

```text
eddyy-skill-orchestrator/
├── SKILL.md                      # instructions the agent loads
├── agents/openai.yaml            # display name and suggested starting prompt
├── references/tier-mapping-guide.md   # domain matrix, composite MCP splitting, nesting, handshake, gate edge cases
├── assets/pipeline-schema.json   # plan schema (nested sub_pipeline, budget, retries)
├── assets/example-pipeline.json  # a valid plan to copy
├── scripts/
│   ├── scan_inventory.py         # advisory scanner; also --classify "<text>"
│   ├── validate_pipeline.py      # plan validator, exit 0/1/2
│   ├── checkpoint_state.py       # tier and node recovery, holds, confirmations and budget
│   ├── checkpoint_lock.py        # local CLI write serialization
│   └── pipeline_io.py            # shared JSON and money checks
├── evals/evals.json              # 21 behavioural evals incl. near-miss negatives
├── tests/                        # unit tests and fixtures
├── install.sh   CONTRIBUTING.md   CHANGELOG.md   LICENSE
├── docs/route-card.png          # demo image
└── .github/ISSUE_TEMPLATE/       # issue template
```

## Running the tests and scripts (测试与脚本)

Standard library only, Python 3.9 or newer.

```bash
python3 -m unittest discover -s tests -p "test_*.py" -v

python3 scripts/scan_inventory.py .l0-inventory.json              # index local skills and MCP servers
python3 scripts/scan_inventory.py --classify "git push --force"   # classify one description
python3 scripts/validate_pipeline.py assets/example-pipeline.json # validate a plan

python3 scripts/checkpoint_state.py init --scope "30s Trailer" --entry L1
python3 scripts/checkpoint_state.py lock --key protagonist_seed --value seed_849201_ref.png
python3 scripts/checkpoint_state.py complete-tier --tier L3 --output timeline.json --next-tier L4 --status awaiting_confirmation
python3 scripts/checkpoint_state.py show --brief
```

Use `--file` or `$L0_STATE_FILE` to isolate each workflow. After a real approval, run `confirm --tier L4 --note "approved scope and cost"` against the matching state. Exit 3 means a budget or retry stop. Exit 4 means the state is unreadable or corrupt. Keep the original and inspect the backup before any reset.

<a id="recovery"></a>
## Recovery example (超时与恢复)

The following local simulation uses a separate state file and makes no service calls. Register each node before recording success or failure, with its dependencies registered first. Unrecognized IDs and cycles are rejected. Updating a tool leaves unspecified dependencies intact.

```bash
state=.l0-state.demo.json
demo_checkpoint() { python3 scripts/checkpoint_state.py --file "$state" "$@"; }
demo_checkpoint init --scope "Render recovery demo" --entry L4
demo_checkpoint node-add --id render --tool kling --fallback runway
demo_checkpoint budget --approved 15 --spent 0 --next-cost 12
# Simulate a lost response to the first job. Preserve a non-secret reference.
demo_checkpoint node-hold --id render --reference demo-order-17
demo_checkpoint show --brief
# Only after inspecting the provider's receipt and actual artifact
demo_checkpoint node-complete --id render --evidence demo-receipt-17 --artifact clip-1.mp4
```

For a **confirmed failure**, use `node-fail --id render --evidence REF` instead of recording success. Check the actual charge and remaining budget before `rerun --id render`. A held node blocks retries, fallback selection and upstream invalidation until reconciled. A failed node invalidates dependent artifact references while keeping the files and independent branches intact. A pending delivery stays pending.

`budget` compares actual spend and the proposed cost in USD. It records the supplied spend on success and never reserves funds or books the proposed cost. Include outstanding commitments and the entire concurrent batch in the proposal. Use one coordinator for spending decisions. The write lock protects individual CLI updates on a local filesystem, not external orders or distributed workers.

**Compatibility.** Preserve the full scripts folder on upgrade. Existing v1/v2 tier checkpoints still migrate. A v3 file with missing dependencies or cycles must be repaired before resuming. For a workflow using request holds, finish reconciliation with this version before using an older CLI.

## License

MIT.
