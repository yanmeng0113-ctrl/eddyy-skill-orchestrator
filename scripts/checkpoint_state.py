#!/usr/bin/env python3
"""Persistent checkpoint for L0 pipelines (stdlib only, Python >= 3.9).

Keeps locked anchors (seeds, reference URIs, schema paths), completed tiers, retry
counters and gate confirmations across circuit-breaker pauses and context compaction.

Safety properties
  * A corrupt or unreadable state file is NEVER silently reset: the command fails
    (exit 4) and a copy of the original is kept next to it.
  * CLI writers lock the read/modify/replace transaction. Each replacement is atomic.
  * `init` refuses to overwrite a pipeline that is still in progress unless --force.
  * Tier names are validated; a locked anchor is not overwritten without --force.
  * `rollback` counts retries per tier and stops at the limit (exit 3) so a faulty node
    cannot loop forever: escalate to the user instead.

State file: --file, else $L0_STATE_FILE, else ./.l0-state.json. Use one file per
project/pipeline (e.g. --file .l0-state.trailer.json) when several run side by side.

Exit codes: 0 ok, 1 error, 2 usage, 3 retry/budget stop, 4 state file corrupt.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import tempfile
from contextlib import nullcontext
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from graphlib import CycleError, TopologicalSorter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from checkpoint_lock import checkpoint_lock  # noqa: E402
from pipeline_io import add_cost, amount, read_json  # noqa: E402

DEFAULT_STATE_FILE = ".l0-state.json"
SCHEMA_VERSION = 3
TIER_RE = re.compile(r"^L(?:1|2a|2b|3|4|5)(?:\.\d+[ab]?)*$")  # nested ids like L3.2a allowed
BASE_ORDER = {"L1": 1, "L2a": 2, "L2b": 3, "L3": 4, "L4": 5, "L5": 6}
STATUSES = ("in_progress", "awaiting_confirmation", "completed", "rolled_back", "escalated")
NODE_STATUSES = ("pending", "in_progress", "completed", "failed", "needs_rerun")
ACTIVE = ("in_progress", "awaiting_confirmation", "rolled_back", "escalated")

EXIT_ERROR, EXIT_RETRY, EXIT_CORRUPT = 1, 3, 4


class StateError(Exception):
    def __init__(self, message: str, code: int = EXIT_ERROR):
        super().__init__(message)
        self.code = code


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")


def _base(tier: str) -> int:
    return BASE_ORDER[tier.split(".")[0]]


def _tier_sort_key(tier: str) -> tuple[int, int, tuple[tuple[int, int], ...], str]:
    """Sort stage ids by their declared top-level order and numeric nested parts."""
    base, *nested = tier.split(".")
    base_order = BASE_ORDER.get(base, 99)
    parts: list[tuple[int, int]] = []
    for part in nested:
        match = re.fullmatch(r"(\d+)([ab]?)", part)
        if not match:
            return (base_order, 1, (), tier)
        suffix_order = {"": 0, "a": 1, "b": 2}[match.group(2)]
        parts.append((int(match.group(1)), suffix_order))
    return (base_order, 0, tuple(parts), tier)


def _is_tier_id(value: object) -> bool:
    return isinstance(value, str) and TIER_RE.fullmatch(value) is not None


def _check_graph(nodes: dict) -> None:
    graph = {nid: node.get("depends_on", []) for nid, node in nodes.items()}
    for nid, deps in graph.items():
        missing = set(deps).difference(nodes)
        if missing:
            raise ValueError(f"node '{nid}' has unknown dependencies: {sorted(missing)}")
    try:
        TopologicalSorter(graph).prepare()
    except CycleError as exc:
        raise ValueError(f"dependency cycle: {exc.args[1]}") from None


def _require_ready(nodes: dict, node_id: str) -> None:
    if node_id not in nodes:
        raise StateError(f"node '{node_id}' not found in state; register it with node-add first")
    pending = [dep for dep in nodes[node_id].get("depends_on", []) if nodes[dep]["status"] != "completed"]
    if pending:
        raise StateError(f"node '{node_id}' still needs: {', '.join(pending)}")


def _downstream_nodes(nodes: dict, seeds: set[str]) -> set[str]:
    children: dict[str, list[str]] = {}
    for nid, node in nodes.items():
        for dep in node.get("depends_on", []):
            children.setdefault(dep, []).append(nid)
    downstream = set(seeds)
    todo = list(seeds)
    while todo:
        for child in children.get(todo.pop(), ()):
            if child not in downstream:
                downstream.add(child)
                todo.append(child)
    return downstream


def _held_nodes(nodes: dict) -> set[str]:
    return {nid for nid, node in nodes.items() if node.get("pending_request")}


def _require_reconciled(nodes: dict, affected: set[str]) -> None:
    held = _held_nodes(nodes).intersection(affected)
    if held:
        raise StateError(f"reconcile the original request first: {', '.join(sorted(held))}")


def _invalidation_set(state: dict, seeds: set[str]) -> set[str]:
    nodes = state["nodes"]
    affected = _downstream_nodes(nodes, seeds)
    _require_reconciled(nodes, affected)
    # A registered but never-started descendant (e.g. publish) stays pending.
    return {nid for nid in affected if nid in seeds or nodes[nid]["status"] != "pending"}


def _invalidate(state: dict, affected: set[str]) -> None:
    for nid in affected:
        node = state["nodes"][nid]
        node["status"] = "needs_rerun"
        node["artifacts"] = []
        state["completed_tiers"].pop(node.get("tier_id"), None)


def _charge_retry(path: Path, state: dict, target: str) -> int:
    used = state["retries"].get(target, 0)
    if used >= state["max_retries"]:
        # An independent in-flight request must remain reconcilable.
        _require_reconciled(state["nodes"], set(state["nodes"]))
        state["status"] = "escalated"
        save_state(path, state)
        raise StateError(f"retry limit reached for {target} ({used}/{state['max_retries']}). "
                         "Stop and escalate to the user with what failed and what was tried.", EXIT_RETRY)
    state["retries"][target] = used + 1
    return used + 1


def _record_tier_completion(state: dict, tier: str, artifacts: list[str]) -> None:
    state["completed_tiers"][tier] = {
        "output": artifacts[-1] if artifacts else "",
        "timestamp": _now(),
    }


def _begin_recovery(state: dict, kind: str, target: str, invalidated: set[str]) -> None:
    """Retain unfinished parallel repairs and the original return point."""
    previous = state.get("recovery")
    if not isinstance(previous, dict):
        previous = {}
    nodes = state["nodes"]
    pending = {nid for nid in invalidated if nodes[nid].get("status") == "needs_rerun"}
    pending.update(
        nid for nid in previous.get("nodes", [])
        if nid in nodes and nodes[nid].get("status") != "completed"
    )
    state["recovery"] = {
        "kind": kind, "target": target, "nodes": sorted(pending),
        "resume_tier": previous.get("resume_tier", state["current_tier"]),
        "resume_gate": previous.get("resume_gate", state["status"] == "awaiting_confirmation"),
    }


def _refresh_recovery_position(state: dict, status_after: str = "in_progress") -> None:
    recovery = state.get("recovery")
    if not isinstance(recovery, dict):
        return
    nodes = state["nodes"]
    affected = [
        node_id for node_id in recovery.get("nodes", [])
        if node_id in nodes and nodes[node_id].get("status") != "completed"
    ]
    ready = [
        node_id for node_id in affected
        if all(nodes.get(dep, {}).get("status") == "completed" for dep in nodes[node_id].get("depends_on", []))
    ]
    if not affected:
        state["current_tier"] = recovery.get("resume_tier", state["current_tier"])
        state.pop("current_node", None)
        state["status"] = "awaiting_confirmation" if recovery.get("resume_gate") else status_after
        state.pop("recovery", None)
        return
    # Never suggest rerunning a blocked child. Its pending inputs may be
    # outside this recovery set, e.g. after changing a pending node's inputs.
    if not ready:
        state.pop("current_node", None)
    else:
        next_node = min(ready, key=lambda nid: (
            _tier_sort_key(nodes[nid].get("tier_id", "")), nid
        ))
        tier_id = nodes[next_node].get("tier_id")
        if tier_id:
            state["current_tier"] = tier_id
            state.pop("current_node", None)
        else:
            state["current_node"] = next_node
    state["status"] = "in_progress" if status_after == "completed" else status_after


def _validated_money(value: object, label: str) -> Decimal:
    try:
        number = amount(Decimal(value) if isinstance(value, str) else value)
    except InvalidOperation:
        number = None
    if number is None:
        raise StateError(f"{label} must be a finite, non-negative number within checkpoint precision")
    return number


def _state_budget_value(state: dict, current_key: str, legacy_key: str, label: str) -> Decimal:
    if current_key in state:
        value = state[current_key]
    else:
        legacy = state.get("budget")
        if not isinstance(legacy, dict) or legacy_key not in legacy:
            raise StateError(f"{label} is missing from state; supply it explicitly")
        value = legacy[legacy_key]
    return _validated_money(value, label)


def _check_tier(tier: str) -> str:
    if not _is_tier_id(tier):
        raise StateError(f"invalid tier '{tier}': expected L1, L2a, L2b, L3, L4, L5 "
                         "(nested ids such as L3.2a are allowed)")
    return tier


def _backup(path: Path, label: str) -> Path:
    """Copy `path` next to itself; reuse an existing identical backup instead of piling up copies."""
    data = path.read_bytes()
    for existing in sorted(path.parent.glob(f"{path.name}.{label}-*")):
        try:
            if existing.read_bytes() == data:
                return existing
        except OSError:
            continue
    target = path.with_name(f"{path.name}.{label}-{_stamp()}")
    shutil.copy2(path, target)
    return target


def _validate_state(state: dict) -> None:
    """Reject malformed control fields before using or rewriting a checkpoint."""
    if not isinstance(state, dict):
        raise ValueError("expected an object")
    version = state.get("schema_version", 1)
    if type(version) is not int or not 1 <= version <= SCHEMA_VERSION:
        raise ValueError("unsupported schema_version")
    for key in ("locked_anchors", "completed_tiers", "nodes", "retries", "budget"):
        if not isinstance(state.get(key, {}), dict):
            raise ValueError(f"invalid {key}")
    if state.get("status", "in_progress") not in STATUSES or not isinstance(state.get("confirmations", []), list):
        raise ValueError("invalid status or confirmations")
    for tier in [state.get("entry_tier", "L1"), state.get("current_tier", "L1"), *state.get("completed_tiers", {})]:
        if not _is_tier_id(tier):
            raise ValueError("invalid checkpoint tier")
        _tier_sort_key(tier)
    limit = state.get("max_retries", 2)
    if type(limit) is not int or not 0 <= limit <= 5 or any(
        type(n) is not int or n < 0 for n in state.get("retries", {}).values()
    ):
        raise ValueError("invalid retry counters")
    nodes = state.get("nodes", {})
    for nid, node in nodes.items():
        if not nid.strip() or not isinstance(node, dict) or node.get("status") not in NODE_STATUSES:
            raise ValueError("invalid node or node status")
        if "tier_id" in node and (not _is_tier_id(node["tier_id"]) or node["tier_id"] != nid):
            raise ValueError("invalid tier node")
        if "pending_request" in node and (
            not isinstance(node["pending_request"], str) or not node["pending_request"].strip()
            or node["status"] != "in_progress"
        ):
            raise ValueError("invalid pending request")
        if not isinstance(node.get("reconciled", []), list):
            raise ValueError("invalid reconciliation history")
        for key in ("depends_on", "artifacts", "fallback"):
            items = node.get(key, [])
            if not isinstance(items, list) or not all(isinstance(item, str) for item in items):
                raise ValueError(f"invalid node {key}")
    if "current_node" in state and (not isinstance(state["current_node"], str) or state["current_node"] not in nodes):
        raise ValueError("invalid current_node")
    for info in state.get("completed_tiers", {}).values():
        if not isinstance(info, dict) or not isinstance(info.get("output", ""), str):
            raise ValueError("invalid completed tier")
    if "recovery" in state:
        rec = state["recovery"]
        if (not isinstance(rec, dict) or not _is_tier_id(rec.get("resume_tier"))
                or not isinstance(rec.get("nodes"), list)
                or any(not isinstance(n, str) or n not in nodes for n in rec["nodes"])
                or not isinstance(rec.get("resume_gate", False), bool)):
            raise ValueError("invalid recovery checkpoint")


def _read_and_migrate(path: Path) -> dict:
    state = read_json(path)
    _validate_state(state)

    state.setdefault("schema_version", 1)
    state.setdefault("scope", "")
    state.setdefault("entry_tier", "L1")
    state.setdefault("current_tier", state["entry_tier"])
    state.setdefault("status", "in_progress")
    state.setdefault("locked_anchors", {})
    state.setdefault("completed_tiers", {})
    state.setdefault("retries", {})
    state.setdefault("max_retries", 2)
    state.setdefault("confirmations", [])
    state.setdefault("nodes", {})

    # Migrate explicit completed-stage references. A stale reference paired with
    # a non-completed node is removed, never used to revive that node.
    if state["completed_tiers"]:
        sorted_tiers = sorted(
            state["completed_tiers"].keys(),
            key=_tier_sort_key,
        )
        prev_t = None
        for t in sorted_tiers:
            t_info = state["completed_tiers"][t]
            output = t_info.get("output") if isinstance(t_info, dict) else None
            artifacts = [output] if output else []
            depends_on = [prev_t] if prev_t else []
            if t not in state["nodes"]:
                state["nodes"][t] = {
                    "tier_id": t,
                    "status": "completed",
                    "artifacts": artifacts,
                    "depends_on": depends_on,
                    "tool": "",
                    "fallback": [],
                }
            else:
                node = state["nodes"][t]
                node.setdefault("tier_id", t)
                if node.get("status") == "completed" and not node.get("artifacts") and artifacts:
                    node["artifacts"] = artifacts
                elif node.get("status") != "completed":
                    state["completed_tiers"].pop(t, None)
            if t in state["completed_tiers"]:
                prev_t = t

    # Keep stage references aligned with explicit tier metadata and node status.
    for node in state["nodes"].values():
        tier_id = node.get("tier_id")
        if not _is_tier_id(tier_id):
            continue
        if node.get("status") == "completed":
            artifacts = node.get("artifacts", [])
            state["completed_tiers"].setdefault(
                tier_id,
                {"output": artifacts[-1] if artifacts else "", "timestamp": _now()},
            )
        else:
            state["completed_tiers"].pop(tier_id, None)

    _check_graph(state["nodes"])
    _prevent_false_completion(state)
    return state


def _prevent_false_completion(state: dict) -> None:
    if state["status"] == "completed" and any(n["status"] != "completed" for n in state["nodes"].values()):
        state["status"] = "in_progress"


def load_state(path: Path) -> dict:
    if not path.exists():
        raise StateError(f"state file not found: {path} (run `init` first)")
    try:
        return _read_and_migrate(path)
    except (OSError, ValueError, RecursionError) as exc:
        try:
            kept = _backup(path, "corrupt")
            where = f"A copy was kept at {kept}."
        except OSError:
            where = "The original file was left untouched."
        raise StateError(
            f"state file {path} is unreadable ({exc}). {where} Nothing was changed. "
            "Repair or remove the file, or run `init --force` to start over.",
            EXIT_CORRUPT,
        )


def _progress_state(path: Path, *, repair: bool = False) -> dict:
    """Stop ordinary progress at a gate. Upstream repairs must restore the gate."""
    state = load_state(path)
    if state["status"] == "escalated":
        raise StateError("retry limit reached. Stop and escalate to the user.", EXIT_RETRY)
    if state["status"] == "awaiting_confirmation" and not repair:
        raise StateError(f"waiting for confirmation before {state['current_tier']}")
    return state


def _check_repair_gate(state: dict, target: str) -> None:
    recovery = state.get("recovery", {})
    if state["status"] == "awaiting_confirmation":
        gate = state["current_tier"]
    elif recovery.get("resume_gate"):
        gate = recovery["resume_tier"]
    else:
        return
    if (_is_tier_id(target) and _tier_sort_key(target) >= _tier_sort_key(gate)
            or state["nodes"].get(target, {}).get("status") == "pending"):
        raise StateError(f"only upstream repairs are allowed before confirmation at {gate}")


def save_state(path: Path, state: dict) -> None:
    _prevent_false_completion(state)
    state["schema_version"] = SCHEMA_VERSION
    state["updated_at"] = _now()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(state, fh, indent=2, ensure_ascii=False, allow_nan=False)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ------------------------------------------------------------------ commands
def cmd_init(path: Path, args: argparse.Namespace) -> None:
    _check_tier(args.entry)
    if path.exists():
        try:
            existing = load_state(path)
            active = existing.get("status") in ACTIVE
        except StateError:
            active = True  # corrupt file: treat as precious
        if active and not args.force:
            raise StateError(f"{path} holds a pipeline that is still in progress. Use a different "
                             "--file, finish it, or pass --force (the old file is backed up).")
        if args.force:
            _backup(path, "bak")
    state = {
        "scope": args.scope, "entry_tier": args.entry, "current_tier": args.entry,
        "status": "in_progress", "locked_anchors": {}, "completed_tiers": {},
        "retries": {}, "max_retries": args.max_retries, "confirmations": [],
        "nodes": {},
    }
    save_state(path, state)
    print(f"[L0-State] Initialized pipeline '{args.scope}' at {args.entry} -> {path}")


def cmd_lock(path: Path, args: argparse.Namespace) -> None:
    state = load_state(path)
    anchors = state["locked_anchors"]
    if args.key in anchors and anchors[args.key] != args.value and not args.force:
        raise StateError(f"anchor '{args.key}' is already locked to '{anchors[args.key]}'. "
                         "Pass --force only if you deliberately re-generate it.")
    anchors[args.key] = args.value
    save_state(path, state)
    print(f"[L0-State] Locked anchor '{args.key}' = '{args.value}'")


def cmd_complete(path: Path, args: argparse.Namespace) -> None:
    state = _progress_state(path)
    tier = _check_tier(args.tier)
    if args.next_tier:
        _check_tier(args.next_tier)
    recovery = state.get("recovery", {})
    _check_repair_gate(state, tier)
    closing = args.status in ("completed", "awaiting_confirmation") or _base(tier) == BASE_ORDER["L5"]
    _require_reconciled(state["nodes"], set(state["nodes"]) if closing else {tier})
    if tier in state["nodes"]:
        _require_ready(state["nodes"], tier)
    state["completed_tiers"][tier] = {"output": args.output, "timestamp": _now()}
    if args.next_tier:
        state["current_tier"] = args.next_tier
    state["status"] = args.status
    sorted_tiers = sorted(
        (t for t in state["completed_tiers"] if _is_tier_id(t)),
        key=_tier_sort_key,
    )
    idx = sorted_tiers.index(tier)
    prev_tier = sorted_tiers[idx - 1] if idx > 0 else None
    if tier not in state["nodes"]:
        state["nodes"][tier] = {
            "tier_id": tier,
            "status": "completed",
            "artifacts": [args.output] if args.output else [],
            "depends_on": [prev_tier] if prev_tier else [],
            "tool": "",
            "fallback": [],
        }
    else:
        node = state["nodes"][tier]
        node["tier_id"] = tier
        node["status"] = "completed"
        node.setdefault("artifacts", [])
        if args.output and args.output not in node["artifacts"]:
            node["artifacts"].append(args.output)
        node.setdefault("depends_on", [])
        if prev_tier and prev_tier not in node["depends_on"]:
            node["depends_on"].append(prev_tier)
    try:
        _check_graph(state["nodes"])
    except ValueError as exc:
        raise StateError(str(exc)) from None
    _record_tier_completion(state, tier, state["nodes"][tier].get("artifacts", []))
    if recovery:
        if args.status == "awaiting_confirmation":
            if args.next_tier and args.next_tier != recovery["resume_tier"] and recovery.get("resume_gate"):
                raise StateError("finish the pending repair before changing the confirmation target")
            recovery["resume_tier"] = args.next_tier or recovery["resume_tier"]
            recovery["resume_gate"] = True
        _refresh_recovery_position(state, status_after="completed" if args.status == "completed" else "in_progress")
    save_state(path, state)
    print(f"[L0-State] Tier {tier} marked complete. Current tier: {state['current_tier']} ({state['status']})")


def cmd_confirm(path: Path, args: argparse.Namespace) -> None:
    state = load_state(path)
    tier = _check_tier(args.tier)
    if state["status"] != "awaiting_confirmation":
        raise StateError(f"nothing to confirm: status is '{state['status']}', not 'awaiting_confirmation'.")
    if tier != state["current_tier"]:
        raise StateError(f"the pipeline is waiting at {state['current_tier']}, not {tier}.")
    state["confirmations"].append({"tier": tier, "note": args.note or "", "timestamp": _now()})
    state["status"] = "in_progress"
    save_state(path, state)
    print(f"[L0-State] Gate before {tier} confirmed by the user. Status: in_progress")


def cmd_rollback(path: Path, args: argparse.Namespace) -> None:
    state = _progress_state(path, repair=True)
    target = _check_tier(args.to)
    _check_repair_gate(state, target)
    target_key = _tier_sort_key(target)
    stage_tiers = {
        tier for tier in state["completed_tiers"]
        if _is_tier_id(tier) and _tier_sort_key(tier) >= target_key
    }
    stage_tiers.update(
        node.get("tier_id") for node in state["nodes"].values()
        if _is_tier_id(node.get("tier_id")) and _tier_sort_key(node["tier_id"]) >= target_key
    )
    seeds = {
        node_id for node_id, node in state["nodes"].items()
        if node.get("tier_id") in stage_tiers
    }
    affected = _invalidation_set(state, seeds)
    attempt = _charge_retry(path, state, target)
    _invalidate(state, affected)
    _begin_recovery(state, "stage", target, affected)
    state["current_tier"] = target
    state.pop("current_node", None)
    state["status"] = "rolled_back"
    state["last_rollback"] = {
        "to": target, "reason": args.reason or "", "timestamp": _now(),
        "invalidated_nodes": sorted(affected), "invalidated_tiers": sorted(stage_tiers, key=_tier_sort_key),
    }
    save_state(path, state)
    msg = f"[L0-State] Rolled back to {target} (retry {attempt}/{state['max_retries']})."
    if _base(target) <= BASE_ORDER["L2a"] and state["locked_anchors"]:
        msg += " Anchors may be stale; re-lock regenerated ones with `lock --force`."
    print(msg)


def cmd_show(path: Path, args: argparse.Namespace) -> None:
    state = load_state(path)
    if not args.brief:
        print(json.dumps(state, indent=2, ensure_ascii=False))
        return
    done = ", ".join(sorted(state["completed_tiers"], key=_tier_sort_key)) or "none"
    position = state.get("current_node") or state["current_tier"]
    anchors = ", ".join(f"{k}={v}" for k, v in state["locked_anchors"].items()) or "none"
    print(f"Scope: {state['scope']}")
    print(f"Position: {position} ({state['status']})")
    print(f"Completed: {done}")
    print(f"Locked anchors: {anchors}")
    print(f"Retries: {state['retries'] or 'none'} (limit {state['max_retries']} per node or tier)")
    if state.get("nodes"):
        nodes_summary = ", ".join(f"{k}:{v.get('status')}" for k, v in state["nodes"].items())
        print(f"Nodes: {nodes_summary}")
    if state["status"] == "awaiting_confirmation":
        print(f"NEXT: ask the user for go/no-go before {state['current_tier']}, then run `confirm`.")
    elif state["status"] == "escalated":
        print("NEXT: retry limit hit. Report to the user; do not continue automatically.")
    elif _held_nodes(state["nodes"]):
        held = ", ".join(sorted(_held_nodes(state["nodes"])))
        print(f"NEXT: reconcile original request(s) for {held} before retry or fallback.")
    elif state["nodes"].get(position, {}).get("status") == "failed":
        print(f"NEXT: inspect failed node {position}. Use rerun only after checking retries, cost and authority.")
    elif state.get("current_node"):
        print(f"NEXT: re-run node {state['current_node']}.")
    elif state["status"] == "completed":
        print("NEXT: nothing, the pipeline is complete.")
    else:
        print(f"NEXT: continue at {state['current_tier']}.")


def cmd_node_add(path: Path, args: argparse.Namespace) -> None:
    state = load_state(path)
    node_id = args.id.strip()
    if not node_id:
        raise StateError("node id cannot be empty")
    if "," in node_id:
        raise StateError("node id cannot contain a comma")
    _require_reconciled(state["nodes"], {node_id})
    node = state["nodes"].setdefault(node_id, {
        "status": "pending", "artifacts": [], "depends_on": [], "tool": "", "fallback": [],
    })
    if args.depends_on is not None:
        deps = list(dict.fromkeys(d.strip() for d in args.depends_on.split(",") if d.strip()))
        if node["status"] != "pending" and deps != node.get("depends_on", []):
            raise StateError("only pending nodes can change dependencies")
        node["depends_on"] = deps
    if args.tool is not None:
        node["tool"] = args.tool.strip()
    if args.fallback is not None:
        node["fallback"] = [f.strip() for f in args.fallback.split(",") if f.strip()]
    try:
        _check_graph(state["nodes"])
    except ValueError as exc:
        raise StateError(str(exc)) from None
    save_state(path, state)
    print(f"[L0-State] Node '{node_id}' registered (status: {node['status']}).")


def cmd_node_hold(path: Path, args: argparse.Namespace) -> None:
    state = _progress_state(path)
    nid = args.id.strip()
    _check_repair_gate(state, nid)
    _require_ready(state["nodes"], nid)
    _require_reconciled(state["nodes"], {nid})
    node = state["nodes"][nid]
    if node["status"] not in ("pending", "needs_rerun", "in_progress") or not args.reference.strip():
        raise StateError("hold requires an open node and a non-secret request reference")
    node["status"] = "in_progress"
    node["pending_request"] = args.reference.strip()
    save_state(path, state)
    print(f"[L0-State] Reconcile '{nid}' before retry, fallback or completion.")


def _resolve_request(node: dict, evidence: str, outcome: str) -> None:
    if "pending_request" not in node:
        return
    if not evidence.strip():
        raise StateError("reconcile the original request first and supply --evidence REF")
    node.setdefault("reconciled", []).append({
        "reference": node.pop("pending_request"), "outcome": outcome,
        "evidence": evidence.strip(), "timestamp": _now(),
    })


def cmd_node_complete(path: Path, args: argparse.Namespace) -> None:
    state = _progress_state(path)
    node_id = args.id.strip()
    _check_repair_gate(state, node_id)
    _require_ready(state["nodes"], node_id)
    node = state["nodes"][node_id]
    _resolve_request(node, args.evidence, "completed")
    node["status"] = "completed"
    node.setdefault("artifacts", [])
    for art in args.artifact:
        for p in art.split(","):
            p = p.strip()
            if p and p not in node["artifacts"]:
                node["artifacts"].append(p)
    tier_id = node.get("tier_id")
    if _is_tier_id(tier_id):
        _record_tier_completion(state, tier_id, node["artifacts"])
    if state.get("recovery") and node_id in state["recovery"].get("nodes", []):
        _refresh_recovery_position(state)
    save_state(path, state)
    print(f"[L0-State] Node '{node_id}' completed. Artifacts: {node['artifacts']}")


def cmd_node_fail(path: Path, args: argparse.Namespace) -> None:
    state = _progress_state(path, repair=True)
    node_id = args.id.strip()
    _check_repair_gate(state, node_id)
    _require_ready(state["nodes"], node_id)
    _resolve_request(state["nodes"][node_id], args.evidence, "failed")
    affected = _invalidation_set(state, {node_id})
    _invalidate(state, affected)
    _begin_recovery(state, "node", node_id, affected)
    state["nodes"][node_id]["status"] = "failed"
    _refresh_recovery_position(state)
    save_state(path, state)
    print(f"[L0-State] Node '{node_id}' marked failed.")


def cmd_rerun(path: Path, args: argparse.Namespace) -> None:
    state = _progress_state(path, repair=True)
    node_id = args.id.strip()
    _check_repair_gate(state, node_id)
    _require_ready(state["nodes"], node_id)

    downstream = _invalidation_set(state, {node_id})
    attempt = _charge_retry(path, state, node_id)
    _invalidate(state, downstream)
    _begin_recovery(state, "node", node_id, downstream)
    node_tier = state["nodes"][node_id].get("tier_id")
    state.pop("current_node", None)
    if _is_tier_id(node_tier):
        state["current_tier"] = node_tier
    else:
        state["current_node"] = node_id
    state["status"] = "rolled_back"
    affected_tiers = sorted(
        {state["nodes"][nid].get("tier_id") for nid in downstream if _is_tier_id(state["nodes"][nid].get("tier_id"))},
        key=_tier_sort_key,
    )
    state["last_rerun"] = {
        "id": node_id,
        "reason": args.reason or "",
        "timestamp": _now(),
        "downstream": sorted(downstream),
        "invalidated_tiers": affected_tiers,
    }
    save_state(path, state)
    print(
        f"[L0-State] Marked node '{node_id}' and downstream nodes ({', '.join(sorted(downstream))}) as needs_rerun "
        f"(retry {attempt}/{state['max_retries']})."
    )


def cmd_next_tool(path: Path, args: argparse.Namespace) -> None:
    state = _progress_state(path)
    node_id = args.id.strip()
    _check_repair_gate(state, node_id)
    _require_ready(state["nodes"], node_id)
    _require_reconciled(state["nodes"], {node_id})
    node = state["nodes"][node_id]
    unavail: set[str] = set()
    for item in args.unavailable:
        for t in item.split(","):
            if t.strip():
                unavail.add(t.strip())
    candidates: list[str] = []
    if node.get("tool"):
        candidates.append(node["tool"])
    for fb in node.get("fallback", []):
        if fb not in candidates:
            candidates.append(fb)
    for cand in candidates:
        if cand not in unavail:
            print(cand)
            return
    raise StateError(
        f"no available tool for node '{node_id}' (candidates: {candidates}, unavailable: {sorted(unavail)})",
        EXIT_ERROR,
    )


def cmd_budget(path: Path, args: argparse.Namespace) -> None:
    state = None
    try:
        path.lstat()
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise StateError(f"state file {path} is inaccessible ({exc})", EXIT_CORRUPT) from None
    else:
        state = load_state(path)

    if args.approved is not None:
        approved = _validated_money(args.approved, "approved budget")
    elif state is not None:
        approved = _state_budget_value(state, "approved_budget_usd", "approved", "approved budget")
    else:
        raise StateError("approved budget is unknown; supply --approved or configure it in state")

    if args.spent is not None:
        spent = _validated_money(args.spent, "historical spend")
    elif state is not None:
        spent = _state_budget_value(state, "spent_usd", "spent", "historical spend")
    else:
        raise StateError("historical spend is unknown; supply --spent or record it in state")

    next_cost = _validated_money(args.next_cost if args.next_cost is not None else 0.0, "next cost")
    total = add_cost(spent, next_cost)

    if total > approved:
        raise StateError(
            f"stop and confirm: spent (${spent:.2f}) + next cost (${next_cost:.2f}) = ${total:.2f} "
            f"exceeds approved budget (${approved:.2f})",
            EXIT_RETRY,
        )

    if state is not None:
        state["approved_budget_usd"] = float(approved)
        state["spent_usd"] = float(spent)
        state.setdefault("budget", {}).update(approved=float(approved), spent=float(spent))
        save_state(path, state)

    print(f"[L0-State] Budget ok: spent ${spent:.2f} + next ${next_cost:.2f} = ${total:.2f} <= approved ${approved:.2f}")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="L0 pipeline checkpoint manager")
    p.add_argument("--file", default=os.environ.get("L0_STATE_FILE", DEFAULT_STATE_FILE),
                   help="state file (default: $L0_STATE_FILE or ./.l0-state.json)")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("init", help="start a new pipeline state")
    s.add_argument("--scope", required=True)
    s.add_argument("--entry", default="L1")
    s.add_argument("--max-retries", type=int, default=2, choices=range(0, 6), metavar="0-5")
    s.add_argument("--force", action="store_true", help="replace an in-progress state (old one is backed up)")

    s = sub.add_parser("lock", help="lock an L1/L2a anchor (seed, reference URI, schema path)")
    s.add_argument("--key", required=True)
    s.add_argument("--value", required=True)
    s.add_argument("--force", action="store_true", help="overwrite an existing, different value")

    s = sub.add_parser("complete-tier", help="record completion of a tier")
    s.add_argument("--tier", required=True)
    s.add_argument("--output", required=True, help="summary or path of the tier output")
    s.add_argument("--next-tier", default="")
    s.add_argument("--status", default="in_progress", choices=STATUSES)

    s = sub.add_parser("confirm", help="record that the user approved the gate before a tier")
    s.add_argument("--tier", required=True)
    s.add_argument("--note", default="", help="what was approved, e.g. 'USD 18 for Kling render'")

    s = sub.add_parser("rollback", help="re-run from an upstream tier (counts retries, enforces the limit)")
    s.add_argument("--to", required=True)
    s.add_argument("--reason", default="")

    s = sub.add_parser("show", help="print the state (or a resume summary with --brief)")
    s.add_argument("--brief", action="store_true")

    s = sub.add_parser("node-add", help="add a DAG node to the state")
    s.add_argument("--id", required=True, help="unique node identifier")
    s.add_argument("--depends-on", help="comma-separated dependency node ids")
    s.add_argument("--tool", help="primary tool for this node")
    s.add_argument("--fallback", help="comma-separated fallback tools")

    s = sub.add_parser("node-hold", help="preserve an in-flight or uncertain request until reconciled")
    s.add_argument("--id", required=True, help="registered node identifier")
    s.add_argument("--reference", required=True, help="non-secret request or receipt reference")

    s = sub.add_parser("node-complete", help="mark a node completed and record its artifacts")
    s.add_argument("--evidence", default="", help="non-secret status reference for a held request")
    s.add_argument("--id", required=True, help="node identifier")
    s.add_argument("--artifact", action="append", default=[], help="artifact path produced by node (repeatable)")

    s = sub.add_parser("node-fail", help="mark a confirmed failure and invalidate dependent outputs")
    s.add_argument("--evidence", default="", help="non-secret status reference for a held request")
    s.add_argument("--id", required=True, help="node identifier")

    s = sub.add_parser("rerun", help="re-run node and all transitive downstream nodes")
    s.add_argument("--id", required=True, help="node identifier")
    s.add_argument("--reason", default="", help="reason for rerun")

    s = sub.add_parser("next-tool", help="print the first available tool from primary + fallbacks")
    s.add_argument("--id", required=True, help="node identifier")
    s.add_argument("--unavailable", action="append", default=[], help="comma-separated unavailable tools (repeatable)")

    s = sub.add_parser("budget", help="budget check against approved spend")
    s.add_argument("--approved", default=None, help="approved budget in USD")
    s.add_argument("--spent", default=None, help="already spent in USD")
    s.add_argument("--next-cost", default=0.0, help="next estimated cost in USD")

    return p


HANDLERS = {
    "init": cmd_init,
    "lock": cmd_lock,
    "complete-tier": cmd_complete,
    "confirm": cmd_confirm,
    "rollback": cmd_rollback,
    "show": cmd_show,
    "node-add": cmd_node_add,
    "node-hold": cmd_node_hold,
    "node-complete": cmd_node_complete,
    "node-fail": cmd_node_fail,
    "rerun": cmd_rerun,
    "next-tool": cmd_next_tool,
    "budget": cmd_budget,
}


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        path = Path(args.file)
        readonly = args.cmd in ("show", "next-tool")
        with nullcontext() if readonly else checkpoint_lock(path):
            HANDLERS[args.cmd](path, args)
    except (OSError, ValueError) as exc:
        print(f"[L0-State] ERROR: {exc}", file=sys.stderr)
        return EXIT_ERROR
    except StateError as exc:
        print(f"[L0-State] ERROR: {exc}", file=sys.stderr)
        return exc.code
    return 0


if __name__ == "__main__":
    sys.exit(main())
