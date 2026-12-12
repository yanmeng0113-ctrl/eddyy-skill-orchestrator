# Contributing to `eddyy-skill-orchestrator` (贡献指南)

## Teach the scanner a new tool or domain (新增工具识别规则)

All vocabulary lives in `scripts/scan_inventory.py`. Patterns match **normalised** text: it is lower-cased and `_ - . / :` become spaces, so write `generate video`, not `generate_video`.

1. Pick the list:
   - `_TIER_TERMS`: tier vocabulary for `L0-Ambient`, `L1`, `L2a`, `L2b`, `L3`, `L4`.
   - `_DESTRUCTIVE_*`: irreversible whatever the wording (never downgraded by "read-only").
   - `_WRITE_*`: explicit writes, even if another clause mentions a read-only check.
   - `_EXTERNAL_*`: ambiguous external terms where a clear read-only declaration can matter.
   - `_COST_STRONG_*`: paid services; safe to apply to tool names. `_COST_HINT_*`: only meaningful in prose (credit, balance).
   - `_ZH_NEUTRAL`: Chinese words that look risky but are ordinary nouns (发布会, 线上线下 ...).
2. Prefer verb-object phrases (`publish to`, `drop table`, `发布到`) over bare words that also appear in harmless contexts.
3. Add a regression test in `tests/test_classifier.py`: one case that must be flagged and, where relevant, one near-miss that must not be.
4. Run the tests on the oldest supported Python (3.9) and a current one.

## Other changes

- `scripts/validate_pipeline.py` constants (`REQUIRED_TOP`, `REQUIRED_TIER`, gate and mode enums) must match `assets/pipeline-schema.json`. `tests/test_validator.py` fails if they drift.
- Keep `SKILL.md` short (the tests cap it at 150 lines and the description at 1024 characters). Put detail in `references/`, and state each rule in one place only.
- New behaviour belongs in `evals/evals.json` too. Add a near-miss negative whenever you widen what the skill triggers on.
- Scripts stay standard-library only and compatible with Python 3.9 (`from __future__ import annotations`, no `match`, no runtime `X | Y`).

```bash
python3 -m unittest discover -s tests -p "test_*.py" -v
```

## Releasing this repo (发布到 GitHub)

1. Check the exact candidate commit. Run the unit tests, `bash -n install.sh` and `git diff --check`. Check Linux and Windows CI and exercise any changed scenarios in `evals/evals.json`.
2. Test the installed copy in an empty directory. Package `SKILL.md`, `agents/`, `assets/`, `references/`, all Python modules in `scripts/` and the license. Exclude local state, inventory files and bytecode.
3. For an approved release, move the unreleased changes under the new version in `CHANGELOG.md` and update the README. Tag the tested release commit, attach the package and verify its contents separately.

### Windows notes for contributors

- The tests locate **Git Bash** explicitly (`C:\Program Files\Git\bin\bash.exe`); `shutil.which("bash")` finds the WSL shim, which fails without a distro.
- `install.sh` performs **no deletions**: an upgrade stages the new version, renames the previous one to `<dest>.old-<timestamp>` and moves the staged copy into place. Keep it that way — hosts that put `rm` behind an approval prompt turn a reinstall into a hang. A regression test asserts `install.sh` contains no `rm`.
