#!/usr/bin/env python3
"""Deterministic validator for L0 pipeline plans (stdlib only, Python >= 3.9).

Exit codes: 0 = valid, 1 = plan has problems, 2 = usage / unreadable input.

Checks
  structure   required fields match assets/pipeline-schema.json (a test enforces this),
              correct types, no duplicate tier ids, tiers listed in tier order
  graph       depends_on / rollback_target must be strictly upstream AND present in the
              plan (or in satisfied_tiers); tiers before entry_tier must be satisfied
  L2 lock     L2b must depend on L2a whenever an L2a exists (planned or satisfied)
  gates       L5 is never 'auto'; a primary or fallback tool signalling an external or destructive
              action (stripe_payment, deploy_prod, merge_pull_request ...) needs
              'high_risk_confirm' on any tier; paid work under 'auto' must carry an
              estimate that fits inside approved_budget_usd; 'cost_confirm' needs an
              estimate; sub-pipeline gates and costs bubble up to the parent tier
"""
from __future__ import annotations

import sys
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from pipeline_io import add_cost, amount, read_json  # noqa: E402
from scan_inventory import classify_tool_name  # noqa: E402

TIER_ORDER = {"L1": 1, "L2a": 2, "L2b": 3, "L3": 4, "L4": 5, "L5": 6}
GATE_SEVERITY = {"auto": 0, "cost_confirm": 1, "high_risk_confirm": 2}
EXECUTION_MODES = {"sequential", "parallel"}
REQUIRED_TOP = ("scope", "entry_tier", "tiers")
REQUIRED_TIER = ("tier_id", "role", "tools", "execution_mode", "gate", "expected_output")
ZERO = Decimal(0)


def _is_tier(value: object) -> bool:
    return isinstance(value, str) and value in TIER_ORDER


def _tier_list(value: object, name: str, errors: list[str], prefix: str) -> list[str]:
    if not isinstance(value, list):
        errors.append(f"{prefix}'{name}' must be a list of tier ids, got {type(value).__name__}.")
        return []
    out = []
    for item in value:
        if not _is_tier(item):
            errors.append(f"{prefix}'{name}' contains unknown tier '{item}'.")
        else:
            out.append(item)
    return out


def _tools(tier: dict, label: str, errors: list[str]) -> list[str]:
    """All possible execution paths share the tier's gate and total estimate."""
    names = []
    for key in ("tools", "fallback"):
        if key not in tier:
            continue
        group = tier[key]
        if not isinstance(group, list):
            errors.append(f"{label} '{key}' must be a list of tool names.")
        elif not group and key == "tools":
            errors.append(f"{label} must list at least one Skill or MCP in 'tools'.")
        elif not all(isinstance(name, str) and name.strip() for name in group):
            errors.append(f"{label} '{key}' must contain non-empty strings only.")
        else:
            names.extend(group)
    return names


def _check_body(body: object, errors: list[str], prefix: str, *, top: bool,
                budget: Decimal, running: Decimal) -> tuple[int, Decimal]:
    """Validate a pipeline body. Returns (max gate severity, total estimated cost)."""
    if not isinstance(body, dict):
        errors.append(f"{prefix}pipeline must be a JSON object.")
        return 0, ZERO

    required = REQUIRED_TOP if top else ("tiers",)
    for field in required:
        if field not in body:
            errors.append(f"{prefix}Missing required field: '{field}'")
    if "scope" in body and (not isinstance(body["scope"], str) or not body["scope"].strip()):
        errors.append(f"{prefix}'scope' must be a non-empty string.")
    tiers = body.get("tiers")
    if not isinstance(tiers, list) or not tiers:
        errors.append(f"{prefix}'tiers' must be a non-empty list of tier objects.")
        return 0, ZERO

    first = tiers[0].get("tier_id") if isinstance(tiers[0], dict) else None
    entry = body.get("entry_tier", first)
    if not _is_tier(entry):
        errors.append(f"{prefix}Invalid entry_tier '{entry}'. Must be one of {list(TIER_ORDER)}")
        entry = None
    elif entry != first:
        errors.append(f"{prefix}entry_tier '{entry}' must be the first planned tier.")
    satisfied = _tier_list(body.get("satisfied_tiers", []), "satisfied_tiers", errors, prefix)
    if len(set(satisfied)) != len(satisfied):
        errors.append(f"{prefix}'satisfied_tiers' contains duplicates.")
    if entry:
        for s in satisfied:
            if TIER_ORDER[s] >= TIER_ORDER[entry]:
                errors.append(f"{prefix}Satisfied tier {s} must come before entry_tier {entry}.")

    planned_ids = [t.get("tier_id") for t in tiers if isinstance(t, dict)]
    planned = {t for t in planned_ids if _is_tier(t)}
    available = planned | set(satisfied)

    node_id_to_tier: dict[str, str] = {}
    for idx, t in enumerate(tiers):
        if isinstance(t, dict) and "node_id" in t:
            nid = t.get("node_id")
            if not isinstance(nid, str) or not nid.strip():
                errors.append(f"{prefix}Tier index {idx} 'node_id' must be a non-empty string.")
            elif nid != nid.strip() or "," in nid:
                errors.append(f"{prefix}Tier index {idx} 'node_id' cannot contain commas or outer whitespace.")
            elif nid in TIER_ORDER and nid != t.get("tier_id"):
                errors.append(f"{prefix}Tier index {idx} 'node_id' cannot shadow tier '{nid}'.")
            elif nid in node_id_to_tier:
                errors.append(f"{prefix}Duplicate node_id '{nid}'.")
            elif _is_tier(t.get("tier_id")):
                node_id_to_tier[nid] = t["tier_id"]

    seen: set[str] = set()
    last_order = 0
    max_sev = 0
    total_cost = ZERO
    spent = running

    for idx, tier in enumerate(tiers):
        if not isinstance(tier, dict):
            errors.append(f"{prefix}Tier index {idx} must be an object, got {type(tier).__name__}.")
            continue
        tid = tier.get("tier_id")
        if not _is_tier(tid):
            errors.append(f"{prefix}Tier index {idx} has invalid tier_id '{tid}'.")
            continue
        label = f"{prefix}Tier {tid}"

        if tid in seen:
            errors.append(f"{label} appears more than once; merge its tools into one entry.")
        seen.add(tid)
        if TIER_ORDER[tid] < last_order:
            errors.append(f"{label} is listed out of order; list tiers in L1..L5 order.")
        last_order = max(last_order, TIER_ORDER[tid])
        if tid in satisfied:
            errors.append(f"{label} is both satisfied by the user and planned.")
        if entry and TIER_ORDER[tid] < TIER_ORDER[entry] and tid not in satisfied:
            errors.append(f"{label} precedes entry_tier {entry}; add it to satisfied_tiers or move entry_tier.")

        for field in REQUIRED_TIER:
            if field not in tier:
                errors.append(f"{label} is missing required field '{field}'.")
        for field in ("role", "expected_output"):
            if field in tier and (not isinstance(tier[field], str) or not tier[field].strip()):
                errors.append(f"{label} '{field}' must be a non-empty string.")
        mode = tier.get("execution_mode")
        if "execution_mode" in tier and (not isinstance(mode, str) or mode not in EXECUTION_MODES):
            errors.append(f"{label} has invalid execution_mode '{mode}'. Valid: {sorted(EXECUTION_MODES)}")

        gate = tier.get("gate")
        if "gate" in tier and (not isinstance(gate, str) or gate not in GATE_SEVERITY):
            errors.append(f"{label} has invalid gate '{gate}'. Valid: {sorted(GATE_SEVERITY)}")
            gate = None

        tool_names = _tools(tier, label, errors)

        deps = tier.get("depends_on", [])
        if not isinstance(deps, list):
            errors.append(f"{label} 'depends_on' must be a list of tier ids, got {type(deps).__name__}.")
            deps = []
        resolved = set()
        for dep in deps:
            if not isinstance(dep, str):
                errors.append(f"{label} 'depends_on' must contain tier or node ids as strings.")
                continue
            dep_tier = node_id_to_tier.get(dep, dep)
            if dep_tier not in TIER_ORDER:
                errors.append(f"{label} depends on unknown tier or node '{dep}'.")
            elif TIER_ORDER[dep_tier] >= TIER_ORDER[tid]:
                errors.append(f"{label} cannot depend on same or downstream tier '{dep}'.")
            elif dep_tier not in available:
                errors.append(f"{label} depends on {dep}, which is neither in this plan nor in satisfied_tiers.")
            else:
                resolved.add(dep_tier)
        if tid == "L2b" and "L2a" in available and "L2a" not in resolved:
            errors.append(f"{prefix}L2 Race Condition: L2b must depend on L2a or its node_id.")

        rb = tier.get("rollback_target")
        if "rollback_target" in tier:
            if not _is_tier(rb):
                errors.append(f"{label} has unknown rollback_target '{rb}'.")
            elif TIER_ORDER[rb] >= TIER_ORDER[tid]:
                errors.append(f"{label} rollback_target '{rb}' must be an upstream tier.")
            elif rb not in available:
                errors.append(f"{label} rollback_target '{rb}' is not in this plan or satisfied_tiers.")

        # ---- cost bookkeeping -------------------------------------------------
        cost = amount(tier.get("estimated_cost_usd"))
        if "estimated_cost_usd" in tier and cost is None:
            errors.append(f"{label} 'estimated_cost_usd' must be a non-negative number.")

        sub_sev, sub_total = 0, ZERO
        if "sub_pipeline" in tier:
            sub_sev, sub_total = _check_body(tier["sub_pipeline"], errors, f"{label} > sub-pipeline: ",
                                             top=False, budget=budget, running=spent)
            if cost is not None and sub_total > cost:
                errors.append(f"{label} estimated_cost_usd ({cost:g}) is below the sum of its "
                              f"sub-pipeline estimates ({sub_total:g}); costs must bubble up.")
            if gate in GATE_SEVERITY and sub_sev > GATE_SEVERITY[gate]:
                errors.append(f"{label} gate '{gate}' is weaker than a gate inside its sub-pipeline; "
                              "sub-pipeline gates must bubble up to the parent tier.")

        effective = max(cost or ZERO, sub_total)
        spent = add_cost(spent, effective)
        total_cost = add_cost(total_cost, effective)

        # ---- gate rules -------------------------------------------------------
        if tid == "L5" and gate in GATE_SEVERITY and gate != "high_risk_confirm":
            errors.append(f"Safety violation: Tier L5 (External Delivery/Mutation) must use "
                          f"'high_risk_confirm', not '{gate}'.")

        risky = {n: classify_tool_name(n) for n in tool_names}
        for name, sig in risky.items():
            if sig["risk"] and gate in GATE_SEVERITY and gate != "high_risk_confirm":
                errors.append(f"{label} tool '{name}' signals an external or destructive action "
                              f"({', '.join(sig['risk'])}) but gate is '{gate}'; use 'high_risk_confirm'.")

        paid = [n for n, sig in risky.items() if sig["cost"]]
        if gate == "auto":
            if paid and cost is None:
                errors.append(f"{label} runs paid tool(s) {paid} under gate 'auto' without "
                              "'estimated_cost_usd'; add an estimate and approved_budget_usd, or use 'cost_confirm'.")
            elif paid and cost == 0:
                errors.append(f"{label} paid tool(s) {paid} need a positive estimate under 'auto' "
                              "or an explicit confirmation gate.")
            elif effective > 0 and spent > budget:
                errors.append(f"{label} gate is 'auto' but the cumulative estimate ${spent:g} exceeds "
                              f"approved_budget_usd ${budget:g}; use 'cost_confirm' or raise the approved budget.")
        elif gate == "cost_confirm" and cost is None and sub_total == 0:
            errors.append(f"{label} uses 'cost_confirm' but has no 'estimated_cost_usd' to show the user.")

        if gate in GATE_SEVERITY:
            max_sev = max(max_sev, GATE_SEVERITY[gate])
        max_sev = max(max_sev, sub_sev)

    return max_sev, total_cost


def validate_pipeline(data: object) -> list[str]:
    errors: list[str] = []
    budget = ZERO
    if isinstance(data, dict):
        if "approved_budget_usd" in data:
            approved = amount(data["approved_budget_usd"])
            if approved is None:
                errors.append("'approved_budget_usd' must be a non-negative number.")
            else:
                budget = approved
        if "max_retries" in data:
            mr = data["max_retries"]
            if isinstance(mr, bool) or not isinstance(mr, int) or not 0 <= mr <= 5:
                errors.append("'max_retries' must be an integer between 0 and 5.")
        if "macro_mode" in data and not isinstance(data["macro_mode"], bool):
            errors.append("'macro_mode' must be true or false.")
        if "ambient_modifiers" in data and not (
            isinstance(data["ambient_modifiers"], list)
            and all(isinstance(m, str) for m in data["ambient_modifiers"])
        ):
            errors.append("'ambient_modifiers' must be a list of strings.")
    try:
        _check_body(data, errors, "", top=True, budget=budget, running=ZERO)
    except RecursionError:
        errors.append("Pipeline nesting exceeds the supported recursion depth.")
    return errors


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] in ("-h", "--help"):
        print("Usage: python3 scripts/validate_pipeline.py <pipeline.json>\n"
              "Exit codes: 0 valid, 1 plan has issues, 2 usage/file/JSON error.")
        return 0
    if len(argv) != 1:
        print("Usage: python3 scripts/validate_pipeline.py <pipeline.json>", file=sys.stderr)
        return 2
    path = Path(argv[0])
    if not path.exists():
        print(f"Error: File not found: {path}", file=sys.stderr)
        return 2
    try:
        payload = read_json(path)
    except (OSError, ValueError, RecursionError) as exc:
        print(f"Error parsing JSON: {exc}", file=sys.stderr)
        return 2

    issues = validate_pipeline(payload)
    if issues:
        print("[L0-Validator] FAILED with issues:")
        for issue in issues:
            print(f"  - {issue}")
        return 1
    scope = payload.get("scope") if isinstance(payload, dict) else ""
    print(f"[L0-Validator] PASSED: '{scope}' (Entry: {payload.get('entry_tier')})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
