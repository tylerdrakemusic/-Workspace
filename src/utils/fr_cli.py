"""
fr_cli.py — Feature Request ledger CLI for ⊕Workspace.

Wraps feature_requests / fr_events / fr_artifacts tables in fr_ledgers.db (SQLCipher).
Mirrors the perf_cli / proof_cli conventions that agents already know.

Usage:
    python fr_cli.py open   <FR-ID> <title> --type <type> --risk <risk> --projects "<p>"
    python fr_cli.py record-event <FR-ID> <agent> <event-type> "<summary>" [--details "..."] [--next "..."]
    python fr_cli.py set-acceptance-criteria <FR-ID> "<JSON object>"
    python fr_cli.py update-state <FR-ID> <new-state> [--branch "..."] [--prs "..."]
    python fr_cli.py record-artifact <FR-ID> <artifact-type> "<label>" [--path "..."]
    python fr_cli.py close  <FR-ID> --final-state <state>
    python fr_cli.py list   [--active] [--state <state>]
    python fr_cli.py get    <FR-ID>
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parent))
from init_fr_db import get_connection, init_db
from migrate_fr_criteria_versions import criteria_content_hash
from fr_cost_lifecycle import capture_baseline, finalize_cost, reconcile_cost
from copilot_cost import DEFAULT_SNAPSHOT_PATH, refresh_pricing
from parent_join_gates import (
    PARENT_JOIN_EVALUATOR_IDENTITY,
    ChildJoinSnapshot,
    ParentRepositorySnapshot,
    evaluate_parent_join,
)
from workspace_discovery import PROJECT_ROOTS, PROJECT_SIGILS

ACTIVE_STATES = {
    "OPEN", "TRIAGED", "BRANCHED", "IN_PROGRESS",
    "REVIEW_REQUESTED", "AUTO_REVIEWED", "TYLER_APPROVED",
    "CHANGES_REQUESTED", "SOAKING",
}

# Matches an event summary tagging a passing architecture review, e.g.
# "ARCHITECTURE_REVIEW:PASS — ..." or "ARCHITECTURE_REVIEW: PASS_WITH_UPDATES ..."
_ARCH_REVIEW_PASS_RE = re.compile(
    r"ARCHITECTURE_REVIEW\s*[:\-]?\s*(PASS_WITH_UPDATES|PASS)\b", re.IGNORECASE
)
_AMENDMENT_APPROVAL_RE = re.compile(
    r"^SCOPE_AMENDMENT_APPROVED:\s*version=(\d+)\s+hash=([0-9a-f]{64})\s*\|\s*(.+)$"
)
_AMENDABLE_STATES = {
    "OPEN", "TRIAGED", "BRANCHED", "IN_PROGRESS", "FUNCTIONAL_QA",
    "ARCHITECTURE_REVIEW", "REVIEW_REQUESTED", "AUTO_REVIEWED",
    "BRANCH_CHECKED_OUT", "CHANGES_REQUESTED", "TYLER_APPROVED",
}
_PARENT_JOIN_REQUIRED_RE = re.compile(r"PARENT_JOIN\s*[:\-]?\s*REQUIRED\b", re.IGNORECASE)
_PARENT_JOIN_PASS_RE = re.compile(
    r"PARENT_JOIN\s*[:\-]?\s*(PASS|COMPLETE)\b", re.IGNORECASE
)
_REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
_WORKSPACE_ROOT = next(
    (parent for parent in _REPOSITORY_ROOT.parents if parent.name == "⊕Workspace"),
    _REPOSITORY_ROOT,
)


def _resolve_parent_head(parent_branch: str) -> str:
    """Resolve the checked-out head when it is on the ledger's parent branch."""
    if not parent_branch:
        raise ValueError("parent branch is required")
    command = ["git", "-C", str(_REPOSITORY_ROOT)]
    branch_result = subprocess.run(
        [*command, "branch", "--show-current"],
        capture_output=True,
        text=True,
        check=False,
    )
    if branch_result.returncode != 0:
        raise RuntimeError("unable to resolve checked-out parent branch")
    current_branch = branch_result.stdout.strip()
    if current_branch != parent_branch:
        raise ValueError("checked-out branch does not match the FR parent branch")
    head_result = subprocess.run(
        [*command, "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    current_head = head_result.stdout.strip()
    if head_result.returncode != 0 or not re.fullmatch(r"[0-9a-fA-F]{40}", current_head):
        raise RuntimeError("unable to resolve checked-out parent head")
    return current_head


def _resolve_repository_parent_head(parent_branch: str, project: str) -> str:
    """Resolve a project's parent head from its registered Git worktrees."""
    project_root = PROJECT_ROOTS.get(project)
    if project_root is None:
        project_identifier = project.casefold()
        for canonical_name, root in PROJECT_ROOTS.items():
            sigil = PROJECT_SIGILS.get(canonical_name, "")
            project_slug = canonical_name[len(sigil):].casefold().replace("-", "_")
            if project_identifier == project_slug:
                project_root = root
                break
    if project_root is None:
        raise ValueError("unknown parent repository project")
    result = subprocess.run(
        ["git", "-C", str(project_root), "worktree", "list", "--porcelain"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError("unable to list repository worktrees")

    for record in result.stdout.split("\n\n"):
        fields = {
            key: value
            for line in record.splitlines()
            if " " in line
            for key, value in (line.split(" ", 1),)
        }
        worktree_path = fields.get("worktree")
        if "prunable" in fields or not worktree_path:
            continue
        candidate_path = Path(worktree_path)
        if not candidate_path.is_absolute():
            candidate_path = project_root / candidate_path
        if not candidate_path.is_dir():
            continue

        branch_ref = fields.get("branch", "")
        head = fields.get("HEAD", "")
        if (
            branch_ref == f"refs/heads/{parent_branch}"
            and re.fullmatch(r"[0-9a-fA-F]{40}", head)
        ):
            return head
    raise ValueError("checked-out repository branch does not match the FR parent branch")


_parent_head_resolver: Callable[[str], str | None] | None = _resolve_parent_head
_repository_parent_head_resolver: Callable[[str, str], str | None] | None = (
    _resolve_repository_parent_head
)


def _conn():
    init_db()
    return get_connection()


def _has_valid_gwt_acceptance_criteria(criteria: object) -> bool:
    """Return whether every listed scenario has non-empty G/W/T strings."""
    if not isinstance(criteria, dict):
        return False
    scenarios = criteria.get("acceptance_criteria")
    return isinstance(scenarios, list) and bool(scenarios) and all(
        isinstance(scenario, dict)
        and all(
            isinstance(scenario.get(field), str) and scenario[field].strip()
            for field in ("given", "when", "then")
        )
        for scenario in scenarios
    )

def _scope_approval_classification(conn, fr_id: str) -> str | None:
    """Return the latest intake scope-approval classification, if valid."""
    row = conn.execute(
        "SELECT summary FROM fr_events WHERE fr_id=? AND agent=? AND event_type=? "
        "ORDER BY ts DESC, id DESC LIMIT 1",
        (fr_id, "⊕workspace-intake", "decision"),
    ).fetchone()
    if not row:
        return None
    summary = row["summary"] if hasattr(row, "keys") else row[0]
    if not isinstance(summary, str) or not summary.startswith("SCOPE_APPROVED:"):
        return None
    classification, separator, rationale = summary.partition(":")[2].strip().partition("|")
    if not separator or not rationale.strip():
        return None
    classification = classification.strip().casefold()
    return classification if classification in {"behavior-changing", "exempt"} else None

def _has_architecture_review_pass(conn, fr_id: str) -> bool:
    """Return True if the FR's event log contains an ARCHITECTURE_REVIEW:PASS
    (or PASS_WITH_UPDATES) event, per the feature-request-flow state machine.
    """
    rows = conn.execute(
        "SELECT summary FROM fr_events WHERE fr_id=?", (fr_id,)
    ).fetchall()
    for row in rows:
        summary = row["summary"] if hasattr(row, "keys") else row[0]
        if summary and _ARCH_REVIEW_PASS_RE.search(summary):
            return _has_current_criteria_evidence(
                conn, fr_id, "architecture-review-evidence", _ARCH_REVIEW_PASS_RE
            )
    return False


_CRITERIA_EVIDENCE = {
    "implementation-evidence": re.compile(r"^IMPLEMENTATION:PASS\b", re.IGNORECASE),
    "functional-qa-evidence": re.compile(
        r"^FUNCTIONAL_QA:(?:PASS_WITH_LIMITATIONS|PASS)\b", re.IGNORECASE
    ),
    "architecture-review-evidence": _ARCH_REVIEW_PASS_RE,
    "automated-review-evidence": re.compile(r"^AUTO_REVIEW:PASS\b", re.IGNORECASE),
}
_LIMITED_QA_LABEL_RE = re.compile(
    r"^FUNCTIONAL_QA:PASS_WITH_LIMITATIONS\b", re.IGNORECASE
)


def _validate_limited_qa_artifact(
    fr_id: str,
    criteria_version: int,
    criteria_hash: str,
    branch: str | None,
    acceptance_criteria_json: str | None,
    artifact_path: str | None,
) -> bool:
    if not artifact_path or not branch or not re.fullmatch(r"FR-[A-Za-z0-9-]+", fr_id):
        return False
    candidate = Path(artifact_path)
    if not candidate.is_absolute():
        return False
    try:
        evidence_path = candidate.resolve(strict=True)
    except (OSError, RuntimeError):
        return False
    if not evidence_path.is_file() or evidence_path.suffix.lower() != ".json":
        return False

    contained_in_fr_worktree = False
    for project_root in PROJECT_ROOTS.values():
        worktree_root = Path(project_root) / ".worktrees" / fr_id
        try:
            resolved_root = worktree_root.resolve(strict=True)
            relative_path = evidence_path.relative_to(resolved_root)
        except (OSError, RuntimeError, ValueError):
            continue
        if "proof" in {part.lower() for part in relative_path.parts[:-1]}:
            contained_in_fr_worktree = True
            break
    if not contained_in_fr_worktree:
        return False

    try:
        evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
        accepted = json.loads(acceptance_criteria_json or "null")
    except (OSError, UnicodeError, json.JSONDecodeError):
        return False
    if not isinstance(evidence, dict) or not isinstance(accepted, dict):
        return False
    if (
        type(evidence.get("schema_version")) is not int
        or evidence.get("schema_version") != 1
        or evidence.get("artifact_type") != "functional_qa_evidence"
        or evidence.get("fr_id") != fr_id
        or evidence.get("criteria_version") != criteria_version
        or evidence.get("criteria_hash") != criteria_hash
        or evidence.get("branch") != branch
        or evidence.get("decision") != "PASS_WITH_LIMITATIONS"
    ):
        return False

    gate_checks = evidence.get("gate_checks")
    if (
        not isinstance(gate_checks, dict)
        or gate_checks.get("deterministic_checks_passed") is not True
        or gate_checks.get("security_checks_passed") is not True
        or gate_checks.get("other_failures") != []
    ):
        return False

    approved_scenarios = accepted.get("acceptance_criteria")
    results = evidence.get("acceptance_criteria")
    if not isinstance(approved_scenarios, list) or not approved_scenarios:
        return False
    if not isinstance(results, list) or len(results) != len(approved_scenarios):
        return False

    expected_ids = {f"AC{index}" for index in range(1, len(approved_scenarios) + 1)}
    expected_classes: dict[str, str] = {}
    for index, scenario in enumerate(approved_scenarios, start=1):
        if not isinstance(scenario, dict):
            return False
        verification_class = scenario.get("verification_class")
        if not isinstance(verification_class, str) or verification_class not in {
            "deterministic", "agent_skill_behavior", "conditional"
        }:
            return False
        expected_classes[f"AC{index}"] = verification_class

    seen_ids: set[str] = set()
    unverified_reasons: dict[str, str] = {}
    for result in results:
        if not isinstance(result, dict):
            return False
        criterion_id = result.get("id")
        classification = result.get("classification")
        outcome = result.get("result")
        if (
            not isinstance(criterion_id, str)
            or criterion_id in seen_ids
            or not isinstance(classification, str)
            or not isinstance(outcome, str)
            or classification not in {"deterministic", "agent_skill_behavior", "conditional"}
            or classification != expected_classes.get(criterion_id)
        ):
            return False
        seen_ids.add(criterion_id)
        if outcome == "PASS":
            if not isinstance(result.get("evidence"), list) or not result["evidence"]:
                return False
        elif outcome == "NOT_VERIFIED_HOST_LIMITATION":
            if classification != "agent_skill_behavior":
                return False
            if not isinstance(result.get("limitation"), str) or not result["limitation"].strip():
                return False
            unverified_reasons[criterion_id] = result["limitation"]
        elif outcome == "NOT_APPLICABLE":
            if classification != "conditional":
                return False
            if not isinstance(result.get("rationale"), str) or not result["rationale"].strip():
                return False
        else:
            return False

        if classification == "deterministic" and outcome != "PASS":
            return False
        if classification == "agent_skill_behavior" and outcome not in {
            "PASS", "NOT_VERIFIED_HOST_LIMITATION"
        }:
            return False
        if classification == "conditional" and outcome not in {"PASS", "NOT_APPLICABLE"}:
            return False

    if seen_ids != expected_ids or not unverified_reasons:
        return False
    unverified = evidence.get("unverified")
    if not isinstance(unverified, list) or len(unverified) != len(unverified_reasons):
        return False
    unverified_records: dict[str, str] = {}
    for item in unverified:
        if not isinstance(item, dict):
            return False
        criterion_id = item.get("criterion_id")
        reason = item.get("reason")
        if (
            not isinstance(criterion_id, str)
            or criterion_id in unverified_records
            or not isinstance(reason, str)
            or not reason.strip()
        ):
            return False
        unverified_records[criterion_id] = reason
    return unverified_records == unverified_reasons


def _has_current_criteria_evidence(
    conn, fr_id: str, artifact_type: str, label_pattern: re.Pattern[str]
) -> bool:
    columns = {
        row[1] for row in conn.execute("PRAGMA table_info(feature_requests)")
    }
    if artifact_type == "functional-qa-evidence":
        artifact_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(fr_artifacts)")
        }
        if not {"criteria_version", "criteria_hash"}.issubset(columns) or not {
            "criteria_version", "criteria_hash", "path_or_url"
        }.issubset(artifact_columns):
            latest = conn.execute(
                "SELECT label FROM fr_artifacts WHERE fr_id=? AND artifact_type=? "
                "ORDER BY id DESC LIMIT 1",
                (fr_id, artifact_type),
            ).fetchone()
            if latest and _LIMITED_QA_LABEL_RE.search(latest["label"] or ""):
                return False
        else:
            fr = conn.execute(
                "SELECT criteria_version, criteria_hash, branch, acceptance_criteria "
                "FROM feature_requests WHERE id=?",
                (fr_id,),
            ).fetchone()
            latest = conn.execute(
                "SELECT label, path_or_url, criteria_version, criteria_hash "
                "FROM fr_artifacts WHERE fr_id=? AND artifact_type=? "
                "ORDER BY id DESC LIMIT 1",
                (fr_id, artifact_type),
            ).fetchone()
            if latest and _LIMITED_QA_LABEL_RE.search(latest["label"] or ""):
                if (
                    not fr
                    or not fr["criteria_version"]
                    or not fr["criteria_hash"]
                    or latest["criteria_version"] != fr["criteria_version"]
                    or latest["criteria_hash"] != fr["criteria_hash"]
                ):
                    return False
                return _validate_limited_qa_artifact(
                    fr_id,
                    int(fr["criteria_version"]),
                    str(fr["criteria_hash"]),
                    fr["branch"],
                    fr["acceptance_criteria"],
                    latest["path_or_url"],
                )
    if not {"criteria_version", "criteria_hash"}.issubset(columns):
        return True
    fr = conn.execute(
        "SELECT criteria_version, criteria_hash FROM feature_requests WHERE id=?",
        (fr_id,),
    ).fetchone()
    if not fr or not fr["criteria_version"] or fr["criteria_version"] <= 1:
        return True
    artifact_columns = {
        row[1] for row in conn.execute("PRAGMA table_info(fr_artifacts)")
    }
    if not {"criteria_version", "criteria_hash"}.issubset(artifact_columns):
        return False
    rows = conn.execute(
        "SELECT label FROM fr_artifacts WHERE fr_id=? AND artifact_type=? "
        "AND criteria_version=? AND criteria_hash=? ORDER BY id",
        (fr_id, artifact_type, fr["criteria_version"], fr["criteria_hash"]),
    ).fetchall()
    if artifact_type == "functional-qa-evidence" and rows:
        return bool(label_pattern.search(rows[-1]["label"] or ""))
    return any(label_pattern.search(row["label"] or "") for row in rows)


def _has_all_current_criteria_evidence(conn, fr_id: str, artifact_types: tuple[str, ...]) -> bool:
    return all(
        _has_current_criteria_evidence(conn, fr_id, artifact_type, _CRITERIA_EVIDENCE[artifact_type])
        for artifact_type in artifact_types
    )


def _parent_join_gate(conn, fr_id: str) -> bool:
    """Require a passing parent join only for FRs that declare child TODOs."""
    rows = conn.execute(
        "SELECT ts, summary FROM fr_events WHERE fr_id=? ORDER BY ts", (fr_id,)
    ).fetchall()
    summaries = [row["summary"] if hasattr(row, "keys") else row[1] for row in rows]
    if not any(summary and _PARENT_JOIN_REQUIRED_RE.search(summary) for summary in summaries):
        return True
    required_event_ts = max(
        row["ts"] if hasattr(row, "keys") else row[0]
        for row in rows
        if (row["summary"] if hasattr(row, "keys") else row[1])
        and _PARENT_JOIN_REQUIRED_RE.search(row["summary"] if hasattr(row, "keys") else row[1])
    )
    fr = conn.execute(
        "SELECT branch, acceptance_criteria, projects FROM feature_requests WHERE id=?",
        (fr_id,),
    ).fetchone()
    parent_branch = fr["branch"] if fr and hasattr(fr, "keys") else (fr[0] if fr else None)
    acceptance_criteria = fr["acceptance_criteria"] if fr and hasattr(fr, "keys") else (fr[1] if fr else None)
    projects = fr["projects"] if fr and hasattr(fr, "keys") else (fr[2] if fr else None)
    declared_non_workspace_projects = {
        project.strip()
        for project in (projects or "").split(",")
        if project.strip() and project.strip() != "⊕Workspace"
    }
    multi_repo_contract_declared = False
    try:
        contract = json.loads(acceptance_criteria or "{}")
        parent_join = contract["parent_join"]
        required_todos = parent_join["required_todos"]
        multi_repo_contract_declared = (
            "parent_repositories" in parent_join or "repositories" in parent_join
        )
        repository_contract = parent_join.get(
            "parent_repositories", parent_join.get("repositories", [])
        )
        if not isinstance(repository_contract, list):
            raise ValueError
        parent_repositories = tuple(
            ParentRepositorySnapshot(
                repository=repository["repository"],
                project=repository["project"],
                parent_branch=repository["parent_branch"],
                parent_head="",
            )
            for repository in repository_contract
        )
        canonical_children = tuple(
            ChildJoinSnapshot(**child) for child in parent_join["children"]
        )
        if not isinstance(required_todos, list) or not required_todos:
            raise ValueError
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        required_todos = ()
        parent_repositories = ()
        canonical_children = ()
    if _parent_head_resolver is None or not parent_branch:
        current_parent_head = None
    else:
        try:
            current_parent_head = _parent_head_resolver(parent_branch)
        except (OSError, RuntimeError, ValueError):
            current_parent_head = None
    if not current_parent_head:
        current_parent_head = None
    resolved_repositories: tuple[ParentRepositorySnapshot, ...] = ()
    repository_scope_blocked = bool(
        declared_non_workspace_projects and not parent_repositories
    )
    if declared_non_workspace_projects and parent_repositories:
        snapshot_projects = {
            repository.project
            for repository in parent_repositories
            if repository.project != "⊕Workspace"
        }
        repository_scope_blocked = (
            snapshot_projects != declared_non_workspace_projects
        )
    repository_resolution_blocked = (
        repository_scope_blocked or multi_repo_contract_declared
    )
    if parent_repositories:
        if _repository_parent_head_resolver is None:
            resolved_repositories = ()
        else:
            try:
                resolved_repositories = tuple(
                    ParentRepositorySnapshot(
                        repository=repository.repository,
                        project=repository.project,
                        parent_branch=repository.parent_branch,
                        parent_head=_repository_parent_head_resolver(
                            repository.parent_branch, repository.project
                        ) or "",
                    )
                    for repository in parent_repositories
                )
                repository_resolution_blocked = repository_scope_blocked or (
                    len(resolved_repositories) != len(parent_repositories)
                    or any(not repository.parent_head for repository in resolved_repositories)
                )
            except (OSError, RuntimeError, ValueError):
                resolved_repositories = ()
                repository_resolution_blocked = True
    if (
        len(parent_repositories) == 1
        and parent_repositories[0].project != "⊕Workspace"
        and not repository_resolution_blocked
        and len(resolved_repositories) == 1
    ):
        current_parent_head = resolved_repositories[0].parent_head
    evidence_rows = conn.execute(
        "SELECT ts, label FROM fr_artifacts "
        "WHERE fr_id=? AND artifact_type='parent-join-evidence' ORDER BY ts DESC",
        (fr_id,),
    ).fetchall()
    evaluator_identity_blocked = False
    for row in evidence_rows:
        timestamp = row["ts"] if hasattr(row, "keys") else row[0]
        label = row["label"] if hasattr(row, "keys") else row[1]
        try:
            evidence = json.loads(label)
            if not isinstance(evidence, dict):
                continue
            if (
                evidence.get("kind") != "parent_join_evidence"
                or evidence.get("fr_id") != fr_id
                or not parent_branch
                or evidence.get("parent_branch") != parent_branch
                or evidence.get("parent_head") != current_parent_head
                or evidence.get("evaluated_at") != timestamp
                or timestamp < required_event_ts
            ):
                continue
            if evidence.get("evaluator") != PARENT_JOIN_EVALUATOR_IDENTITY:
                evaluator_identity_blocked = True
                continue
            evaluated_at = datetime.fromisoformat(str(evidence["evaluated_at"]).replace("Z", "+00:00"))
            if evaluated_at.tzinfo is None:
                continue
            if not required_todos or not canonical_children:
                continue
            if evidence.get("required_todos") != list(required_todos):
                continue
            evidence_children = tuple(
                ChildJoinSnapshot(**child) for child in evidence.get("children", ())
            )
            if evidence_children != canonical_children:
                continue
            if repository_resolution_blocked:
                continue
            if resolved_repositories:
                evidence_repositories = tuple(
                    ParentRepositorySnapshot(**repository)
                    for repository in evidence.get("parent_repositories", ())
                )
                if evidence_repositories != resolved_repositories:
                    continue
            result = evaluate_parent_join(
                fr_id=fr_id,
                parent_branch=parent_branch,
                parent_head=current_parent_head,
                required_todos=required_todos,
                children=canonical_children,
                parent_repositories=resolved_repositories,
            )
            if (
                result.complete
                and any(
                    summary and _PARENT_JOIN_PASS_RE.search(summary)
                    for summary in summaries
                    if summary
                )
            ):
                return True
        except (AttributeError, KeyError, TypeError, ValueError, json.JSONDecodeError):
            continue
    blocker = (
        "repository-specific parent head resolution failed; "
        if repository_resolution_blocked
        else ""
    ) + (
        "evaluator identity is missing or mismatched; "
        if evaluator_identity_blocked
        else ""
    )
    print(
        f"[fr_cli] BLOCKED: cannot advance {fr_id} — {blocker}parent join is incomplete. "
        "Complete and validate every required child TODO, persist fresh evaluator-backed "
        "evidence with required artifacts and current branch/head integration, then record "
        "PARENT_JOIN:PASS.",
        file=sys.stderr,
    )
    return False


def _has_mergeable_cost_outcome(conn, fr_id: str) -> bool:
    row = conn.execute(
        "SELECT cost_status, cost_source, cost_reconciliation_status "
        "FROM feature_requests WHERE id=?",
        (fr_id,),
    ).fetchone()
    status = (row["cost_status"] or "").lower() if row else ""
    source = row["cost_source"] if row else None
    reason = row["cost_reconciliation_status"] if row else None
    if status == "estimated" and source:
        return True
    if status == "unavailable" and source and reason:
        return True
    print(
        f"[fr_cli] BLOCKED: cannot transition {fr_id} to MERGED — "
        "cost_status must be estimated or unavailable with a cost source and "
        "unavailable reason. Reconcile or finalize cost before merging.",
        file=sys.stderr,
    )
    return False


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ─────────────────────────────────────────────────────────────────────────────

def cmd_open(args: argparse.Namespace) -> None:
    fr_id: str = args.fr_id
    title: str = args.title
    now = _now()
    opened = getattr(args, "opened", None) or now[:10]
    conn = _conn()
    existing = conn.execute("SELECT id FROM feature_requests WHERE id=?", (fr_id,)).fetchone()
    if existing:
        print(f"[fr_cli] FR already exists: {fr_id}", file=sys.stderr)
        conn.close()
        sys.exit(1)
    conn.execute(
        """INSERT INTO feature_requests
           (id, title, type, risk, projects, state, branch, prs, owner,
            opened_at, updated_at, cycle_timer_run_id)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            fr_id, title,
            getattr(args, "type", "feature") or "feature",
            getattr(args, "risk", None),
            getattr(args, "projects", None),
            "OPEN",
            getattr(args, "branch", None),
            None,
            getattr(args, "owner", None),
            opened, now,
            getattr(args, "cycle_timer", None),
        ),
    )
    conn.commit()
    conn.close()
    print(fr_id)


def cmd_record_event(args: argparse.Namespace) -> None:
    conn = _conn()
    fr = conn.execute("SELECT id FROM feature_requests WHERE id=?", (args.fr_id,)).fetchone()
    if not fr:
        print(f"[fr_cli] FR not found: {args.fr_id}", file=sys.stderr)
        conn.close()
        sys.exit(1)
    now = _now()
    conn.execute(
        "INSERT INTO fr_events (fr_id, ts, agent, event_type, summary, details, next_action) VALUES (?,?,?,?,?,?,?)",
        (args.fr_id, now, args.agent, args.event_type, args.summary,
         getattr(args, "details", None), getattr(args, "next", None)),
    )
    conn.execute("UPDATE feature_requests SET updated_at=? WHERE id=?", (now, args.fr_id))
    conn.commit()
    conn.close()
    print(f"[fr_cli] event recorded → {args.fr_id}")


def cmd_set_acceptance_criteria(args: argparse.Namespace) -> None:
    try:
        criteria = json.loads(args.criteria_json)
    except json.JSONDecodeError as exc:
        print(f"[fr_cli] invalid acceptance criteria JSON: {exc}", file=sys.stderr)
        sys.exit(2)
    if not isinstance(criteria, dict):
        print("[fr_cli] acceptance criteria JSON must be an object", file=sys.stderr)
        sys.exit(2)

    source = getattr(args, "source", "repair")
    if source not in {"intake", "repair"}:
        print("[fr_cli] acceptance criteria source must be intake or repair", file=sys.stderr)
        sys.exit(2)
    if source == "intake" and not _has_valid_gwt_acceptance_criteria(criteria):
        print(
            "[fr_cli] intake acceptance criteria must contain non-empty Given/When/Then scenarios",
            file=sys.stderr,
        )
        sys.exit(2)

    conn = _conn()
    feature_columns = {
        row[1] for row in conn.execute("PRAGMA table_info(feature_requests)")
    }
    criteria_identity_columns = {"criteria_version", "criteria_hash"}.issubset(
        feature_columns
    )
    identity_select = ", criteria_version, criteria_hash" if criteria_identity_columns else ""
    fr = conn.execute(
        "SELECT id, state, acceptance_criteria" + identity_select
        + " FROM feature_requests WHERE id=?",
        (args.fr_id,),
    ).fetchone()
    if not fr:
        print(f"[fr_cli] FR not found: {args.fr_id}", file=sys.stderr)
        conn.close()
        sys.exit(1)
    if source == "intake" and fr["state"] != "TRIAGED":
        print("[fr_cli] intake acceptance criteria can only be set after scope triage", file=sys.stderr)
        conn.close()
        sys.exit(2)
    if source == "intake" and fr["acceptance_criteria"] is not None:
        print("[fr_cli] intake acceptance criteria already exist; use repair source to replace them", file=sys.stderr)
        conn.close()
        sys.exit(2)
    if source == "intake":
        current_version = fr["criteria_version"] if "criteria_version" in fr.keys() else 0
        history_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='fr_criteria_history'"
        ).fetchone()
        has_history = history_table is not None and conn.execute(
            "SELECT 1 FROM fr_criteria_history WHERE fr_id=? LIMIT 1",
            (args.fr_id,),
        ).fetchone() is not None
        if current_version not in (None, 0) or has_history:
            print(
                "[fr_cli] intake acceptance criteria cannot be re-entered after a criteria version or history exists",
                file=sys.stderr,
            )
            conn.close()
            sys.exit(2)
    if source == "repair" and fr["acceptance_criteria"] is None:
        print("[fr_cli] repair source can only replace existing acceptance criteria", file=sys.stderr)
        conn.close()
        sys.exit(2)
    if source == "repair":
        try:
            current_criteria = json.loads(fr["acceptance_criteria"] or "null")
        except json.JSONDecodeError:
            current_criteria = None
        if (
            not isinstance(current_criteria, dict)
            or criteria_content_hash(current_criteria) != criteria_content_hash(criteria)
        ):
            print(
                "[fr_cli] repair source is correction-only; semantic criteria changes "
                "must use amend-acceptance-criteria",
                file=sys.stderr,
            )
            conn.close()
            sys.exit(2)
    if source == "intake" and _scope_approval_classification(conn, args.fr_id) != "behavior-changing":
        print(
            "[fr_cli] intake acceptance criteria require a SCOPE_APPROVED: behavior-changing decision",
            file=sys.stderr,
        )
        conn.close()
        sys.exit(2)
    now = _now()
    serialized_criteria = json.dumps(criteria, ensure_ascii=False)
    if "criteria_version" in fr.keys() and "criteria_hash" in fr.keys():
        current_version = fr["criteria_version"] or 0
        version = 1 if current_version < 1 else current_version
        conn.execute(
            "UPDATE feature_requests SET acceptance_criteria=?, criteria_version=?, criteria_hash=?, "
            "updated_at=? WHERE id=?",
            (
                serialized_criteria,
                version,
                criteria_content_hash(criteria),
                now,
                args.fr_id,
            ),
        )
    else:
        conn.execute(
            "UPDATE feature_requests SET acceptance_criteria=?, updated_at=? WHERE id=?",
            (serialized_criteria, now, args.fr_id),
        )
    conn.execute(
        "INSERT INTO fr_events (fr_id, ts, agent, event_type, summary) VALUES (?,?,?,?,?)",
        (
            args.fr_id,
            now,
            "⊕workspace-intake" if source == "intake" else "⊕workspace-ci",
            "note" if source == "intake" else "metadata-repair",
            (
                "Initial acceptance criteria recorded after scope approval; BRANCHED remains a separate state transition"
                if source == "intake"
                else "Acceptance criteria repaired through canonical fr_cli.py command"
            ),
        ),
    )
    conn.commit()
    conn.close()
    print(f"[fr_cli] acceptance criteria updated → {args.fr_id}")


def _reject_criteria_amendment(
    conn, message: str, exit_code: int = 2
) -> None:
    conn.rollback()
    conn.close()
    print(f"[fr_cli] {message}", file=sys.stderr)
    sys.exit(exit_code)


def cmd_amend_acceptance_criteria(args: argparse.Namespace) -> None:
    try:
        proposed = json.loads(args.criteria_json)
    except json.JSONDecodeError as exc:
        print(f"[fr_cli] invalid acceptance criteria JSON: {exc}", file=sys.stderr)
        sys.exit(2)
    if (
        not isinstance(proposed, dict)
        or set(proposed) != {"acceptance_criteria"}
        or not _has_valid_gwt_acceptance_criteria(proposed)
    ):
        print(
            "[fr_cli] amendment must contain only non-empty Given/When/Then acceptance criteria",
            file=sys.stderr,
        )
        sys.exit(2)

    rationale = args.rationale.strip()
    expected_hash = args.expected_hash.lower()
    if args.expected_version < 1 or not re.fullmatch(r"[0-9a-f]{64}", expected_hash):
        print("[fr_cli] expected criteria version/hash is malformed", file=sys.stderr)
        sys.exit(2)
    if not rationale:
        print("[fr_cli] amendment rationale must not be empty", file=sys.stderr)
        sys.exit(2)

    conn = _conn()
    conn.execute("BEGIN IMMEDIATE")
    fr = conn.execute(
        "SELECT id, state, acceptance_criteria, criteria_version, criteria_hash "
        "FROM feature_requests WHERE id=?",
        (args.fr_id,),
    ).fetchone()
    if not fr:
        _reject_criteria_amendment(conn, f"FR not found: {args.fr_id}", 1)
    state = str(fr["state"]).upper()
    if state not in _AMENDABLE_STATES:
        _reject_criteria_amendment(
            conn, f"criteria amendments are not allowed from FR state {state}"
        )
    try:
        current_criteria = json.loads(fr["acceptance_criteria"] or "null")
    except json.JSONDecodeError:
        current_criteria = None
    if not _has_valid_gwt_acceptance_criteria(current_criteria):
        _reject_criteria_amendment(
            conn, "current acceptance criteria must contain non-empty Given/When/Then scenarios"
        )

    current_version = fr["criteria_version"]
    current_hash = criteria_content_hash(current_criteria)
    if (
        current_version != args.expected_version
        or fr["criteria_hash"] != current_hash
        or current_hash != expected_hash
    ):
        _reject_criteria_amendment(
            conn, "expected criteria version/hash does not match the current criteria"
        )

    approval = conn.execute(
        "SELECT id, agent, summary FROM fr_events WHERE fr_id=? AND event_type='decision' "
        "ORDER BY ts DESC, id DESC LIMIT 1",
        (args.fr_id,),
    ).fetchone()
    approval_match = _AMENDMENT_APPROVAL_RE.fullmatch(approval["summary"] or "") if approval else None
    if (
        approval is None
        or not approval_match
        or approval["agent"] != "⊕workspace-intake"
        or int(approval_match.group(1)) != args.expected_version
        or approval_match.group(2) != expected_hash
        or approval_match.group(3).strip() != rationale
    ):
        _reject_criteria_amendment(
            conn,
            "latest decision must be a matching SCOPE_AMENDMENT_APPROVED with version, hash, and rationale",
        )

    updated_criteria = dict(current_criteria)
    updated_criteria["acceptance_criteria"] = proposed["acceptance_criteria"]
    updated_content = json.dumps(updated_criteria, ensure_ascii=False)
    updated_hash = criteria_content_hash(updated_criteria)
    updated_version = current_version + 1
    now = _now()
    conn.execute(
        "INSERT INTO fr_criteria_history "
        "(fr_id, version, content, content_hash, created_at, approver, event_id, rationale) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            args.fr_id,
            current_version,
            fr["acceptance_criteria"],
            current_hash,
            now,
            approval["agent"],
            approval["id"],
            rationale,
        ),
    )
    cursor = conn.execute(
        "UPDATE feature_requests SET acceptance_criteria=?, criteria_version=?, criteria_hash=?, "
        "state='TRIAGED', updated_at=? WHERE id=? AND criteria_version=? AND criteria_hash=?",
        (
            updated_content,
            updated_version,
            updated_hash,
            now,
            args.fr_id,
            current_version,
            current_hash,
        ),
    )
    if cursor.rowcount != 1:
        _reject_criteria_amendment(
            conn, "criteria changed during amendment; retry with the current version/hash"
        )
    conn.execute(
        "INSERT INTO fr_events (fr_id, ts, agent, event_type, summary) VALUES (?, ?, ?, ?, ?)",
        (
            args.fr_id,
            now,
            "⊕workspace-intake",
            "decision",
            f"SCOPE_AMENDMENT_APPLIED: version={current_version} -> {updated_version}; "
            f"approval_event_id={approval['id']} | {rationale}",
        ),
    )
    if state != "TRIAGED":
        conn.execute(
            "INSERT INTO fr_events (fr_id, ts, agent, event_type, summary) VALUES (?, ?, ?, ?, ?)",
            (
                args.fr_id,
                now,
                "⊕workspace-intake",
                "state-transition",
                f"{state} -> TRIAGED after criteria amendment to version {updated_version}",
            ),
        )
    conn.commit()
    conn.close()
    print(f"[fr_cli] acceptance criteria amended → {args.fr_id} (version {updated_version})")


def cmd_set_parent_branch(args: argparse.Namespace) -> None:
    branch = args.branch.strip()
    if not branch:
        print("[fr_cli] parent branch must not be empty", file=sys.stderr)
        sys.exit(2)
    try:
        parent_head = _resolve_parent_head(branch)
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"[fr_cli] parent branch is not the checked-out branch: {exc}", file=sys.stderr)
        sys.exit(2)

    conn = _conn()
    fr = conn.execute(
        "SELECT state, branch FROM feature_requests WHERE id=?", (args.fr_id,)
    ).fetchone()
    if not fr:
        conn.close()
        print(f"[fr_cli] FR not found: {args.fr_id}", file=sys.stderr)
        sys.exit(1)
    if fr["state"].upper() != "SIGNED_OFF":
        conn.close()
        print("[fr_cli] parent branch backfill requires SIGNED_OFF state", file=sys.stderr)
        sys.exit(1)
    if fr["branch"] not in (None, "", branch):
        conn.close()
        print("[fr_cli] refusing to replace a different parent branch", file=sys.stderr)
        sys.exit(1)
    if fr["branch"] == branch:
        conn.close()
        print(f"[fr_cli] parent branch already set → {args.fr_id}")
        return

    now = _now()
    conn.execute(
        "UPDATE feature_requests SET branch=?, updated_at=? WHERE id=?",
        (branch, now, args.fr_id),
    )
    conn.execute(
        "INSERT INTO fr_events (fr_id, ts, agent, event_type, summary) VALUES (?,?,?,?,?)",
        (
            args.fr_id,
            now,
            "⊕workspace-ci",
            "metadata-repair",
            f"Parent branch metadata set to {branch} at {parent_head}; FR state unchanged",
        ),
    )
    conn.commit()
    conn.close()
    print(f"[fr_cli] parent branch set without state transition → {args.fr_id}")


def cmd_update_state(args: argparse.Namespace) -> None:
    conn = _conn()
    fr = conn.execute(
        "SELECT id, state FROM feature_requests WHERE id=?",
        (args.fr_id,),
    ).fetchone()
    if not fr:
        print(f"[fr_cli] FR not found: {args.fr_id}", file=sys.stderr)
        conn.close()
        sys.exit(1)
    if args.new_state.upper() == "MERGED" and fr["state"] != "TYLER_APPROVED":
        print(
            f"[fr_cli] BLOCKED: cannot transition {args.fr_id} to MERGED — "
            "the linked PR set requires final TYLER_APPROVED state first.",
            file=sys.stderr,
        )
        conn.close()
        sys.exit(1)
    if args.new_state.upper() == "BRANCHED":
        approval_classification = _scope_approval_classification(conn, args.fr_id)
        if fr["state"] != "TRIAGED" or approval_classification is None:
            print(
                "[fr_cli] BRANCHED requires a TRIAGED FR with a recorded SCOPE_APPROVED decision",
                file=sys.stderr,
            )
            conn.close()
            sys.exit(2)
        if approval_classification == "behavior-changing":
            criteria_row = conn.execute(
                "SELECT acceptance_criteria FROM feature_requests WHERE id=?",
                (args.fr_id,),
            ).fetchone()
            try:
                criteria = json.loads(criteria_row["acceptance_criteria"] or "null")
            except json.JSONDecodeError:
                criteria = None
            if not _has_valid_gwt_acceptance_criteria(criteria):
                print(
                    "[fr_cli] behavior-changing FRs require valid Given/When/Then scenarios before BRANCHED",
                    file=sys.stderr,
                )
                conn.close()
                sys.exit(2)
    gated_states = {
        "TYLER_APPROVED", "MERGED", "SOAKING", "SIGNED_OFF",
    }
    if args.new_state.upper() in gated_states and not _parent_join_gate(conn, args.fr_id):
        conn.close()
        sys.exit(1)
    if args.new_state.upper() == "MERGED" and not _has_architecture_review_pass(conn, args.fr_id):
        print(
            f"[fr_cli] BLOCKED: cannot transition {args.fr_id} to MERGED — "
            "no ARCHITECTURE_REVIEW:PASS (or PASS_WITH_UPDATES) event found in event log. "
            "Run the architecture review and record the passing event before merging.",
            file=sys.stderr,
        )
        conn.close()
        sys.exit(1)
    required_criteria_evidence = {
        "FUNCTIONAL_QA": ("implementation-evidence", "functional-qa-evidence"),
        "REVIEW_REQUESTED": ("architecture-review-evidence",),
        "AUTO_REVIEWED": ("automated-review-evidence",),
        "TYLER_APPROVED": (
            "implementation-evidence",
            "functional-qa-evidence",
            "architecture-review-evidence",
            "automated-review-evidence",
        ),
    }.get(args.new_state.upper(), ())
    if required_criteria_evidence and not _has_all_current_criteria_evidence(
        conn, args.fr_id, required_criteria_evidence
    ):
        conn.close()
        print(
            f"[fr_cli] BLOCKED: {args.new_state.upper()} requires evidence bound to the current criteria version/hash",
            file=sys.stderr,
        )
        sys.exit(1)
    now = _now()
    if args.new_state.upper() == "MERGED" and getattr(args, "cost_model", None) and getattr(args, "cost_usage_json", None):
        usage = _parse_usage(args.cost_usage_json)
        if getattr(args, "cost_async", False):
            github_json = getattr(args, "cost_github_usage_json", None)
            github_usage = (lambda: _parse_usage(github_json)) if github_json else (lambda: {})
            source, reconciled_usage = asyncio.run(
                reconcile_cost(
                    github_usage,
                    operator_confirmation=getattr(args, "cost_operator_confirmed", False),
                )
            )
            if source == "github":
                usage = reconciled_usage
            elif source == "operator":
                source = "operator"
            else:
                print(f"[FR cost] {args.fr_id}: reconciliation unavailable; cost not finalized.")
                usage = None
            if usage is not None:
                finalize_cost(conn, args.fr_id, args.cost_model, usage, source=source, reporter=print)
        else:
            finalize_cost(
                conn, args.fr_id, args.cost_model, usage,
                source=getattr(args, "cost_source", None) or "telemetry", reporter=print,
            )
    if args.new_state.upper() == "MERGED" and not _has_mergeable_cost_outcome(conn, args.fr_id):
        conn.close()
        sys.exit(1)
    updates: list[tuple] = [("state", args.new_state), ("updated_at", now)]
    if getattr(args, "branch", None):
        updates.append(("branch", args.branch))
    if getattr(args, "prs", None):
        updates.append(("prs", args.prs))
    if getattr(args, "merged_at", None):
        updates.append(("merged_at", args.merged_at))
    if getattr(args, "signed_off_at", None):
        updates.append(("signed_off_at", args.signed_off_at))
    if getattr(args, "owner", None):
        updates.append(("owner", args.owner))
    if getattr(args, "cycle_timer", None):
        updates.append(("cycle_timer_run_id", args.cycle_timer))

    set_clause = ", ".join(f"{col}=?" for col, _ in updates)
    values = [v for _, v in updates] + [args.fr_id]
    conn.execute(f"UPDATE feature_requests SET {set_clause} WHERE id=?", values)  # nosec B608 — col names are internal, not user input
    conn.commit()
    conn.close()
    print(f"[fr_cli] state updated → {args.fr_id} = {args.new_state}")


def cmd_record_artifact(args: argparse.Namespace) -> None:
    conn = _conn()
    fr = conn.execute("SELECT id FROM feature_requests WHERE id=?", (args.fr_id,)).fetchone()
    if not fr:
        print(f"[fr_cli] FR not found: {args.fr_id}", file=sys.stderr)
        conn.close()
        sys.exit(1)
    criteria_version = getattr(args, "criteria_version", None)
    criteria_hash = getattr(args, "criteria_hash", None)
    if (criteria_version is None) != (criteria_hash is None):
        conn.close()
        print("[fr_cli] criteria evidence requires both version and hash", file=sys.stderr)
        sys.exit(2)
    now = _now()
    if criteria_version is not None:
        current = conn.execute(
            "SELECT criteria_version, criteria_hash FROM feature_requests WHERE id=?",
            (args.fr_id,),
        ).fetchone()
        if (
            not current
            or current["criteria_version"] != criteria_version
            or current["criteria_hash"] != criteria_hash.lower()
        ):
            conn.close()
            print("[fr_cli] artifact criteria version/hash does not match the current FR criteria", file=sys.stderr)
            sys.exit(2)
        conn.execute(
            "INSERT INTO fr_artifacts "
            "(fr_id, ts, artifact_type, label, path_or_url, criteria_version, criteria_hash) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                args.fr_id,
                now,
                args.artifact_type,
                args.label,
                getattr(args, "path", None),
                criteria_version,
                criteria_hash.lower(),
            ),
        )
    else:
        conn.execute(
            "INSERT INTO fr_artifacts (fr_id, ts, artifact_type, label, path_or_url) VALUES (?,?,?,?,?)",
            (args.fr_id, now, args.artifact_type, args.label, getattr(args, "path", None)),
        )
    conn.execute("UPDATE feature_requests SET updated_at=? WHERE id=?", (now, args.fr_id))
    conn.commit()
    conn.close()
    print(f"[fr_cli] artifact recorded → {args.fr_id}")


def _parse_usage(value: str) -> dict:
    usage = json.loads(value)
    if not isinstance(usage, dict):
        raise ValueError("usage JSON must be an object")
    return usage


def cmd_cost_baseline(args: argparse.Namespace) -> None:
    conn = _conn()
    capture_baseline(conn, args.fr_id, args.model, _parse_usage(args.usage_json))
    conn.close()
    print(f"[fr_cli] cost baseline recorded → {args.fr_id}")


def cmd_cost_finalize(args: argparse.Namespace) -> None:
    conn = _conn()
    result = finalize_cost(
        conn, args.fr_id, args.model, _parse_usage(args.usage_json),
        source=args.source, reporter=print,
    )
    conn.close()
    print(f"[fr_cli] cost persisted → {args.fr_id} ({result.status})")


def cmd_cost_reconcile_unavailable(args: argparse.Namespace) -> None:
    """Record a historical cost outcome when no usage payload is available."""
    source = (args.source or "").strip()
    reason = (args.reason or "").strip()
    if not source or not reason:
        print(
            "[fr_cli] cost reconciliation requires a non-empty source and reason",
            file=sys.stderr,
        )
        sys.exit(2)

    conn = _conn()
    fr = conn.execute("SELECT id FROM feature_requests WHERE id=?", (args.fr_id,)).fetchone()
    if not fr:
        print(f"[fr_cli] FR not found: {args.fr_id}", file=sys.stderr)
        conn.close()
        sys.exit(1)
    now = _now()
    conn.execute(
        "UPDATE feature_requests SET ai_credits_estimated=NULL, usd_cost_estimated=NULL, "
        "cost_status='unavailable', cost_source=?, cost_reconciliation_status=?, "
        "cost_finalized_at=?, updated_at=? WHERE id=?",
        (source, reason, now, now, args.fr_id),
    )
    conn.execute(
        "INSERT INTO fr_events (fr_id, ts, agent, event_type, summary, details) "
        "VALUES (?,?,?,?,?,?)",
        (
            args.fr_id,
            now,
            "⊕workspace-ci",
            "cost-reconciliation",
            "Historical cost outcome recorded as unavailable",
            f"source={source}; reason={reason}",
        ),
    )
    conn.commit()
    conn.close()
    print(f"[fr_cli] unavailable cost outcome recorded → {args.fr_id}")


def cmd_cost_refresh(args: argparse.Namespace) -> None:
    """Refresh the persisted GitHub Copilot pricing snapshot explicitly."""
    path = Path(getattr(args, "snapshot_path", None) or DEFAULT_SNAPSHOT_PATH)
    snapshot = refresh_pricing(path=path)
    print(
        f"[fr_cli] Copilot pricing refreshed → {path} "
        f"({len(snapshot['models'])} models, {snapshot['retrieved_at']})"
    )


def cmd_close(args: argparse.Namespace) -> None:
    conn = _conn()
    fr = conn.execute("SELECT id FROM feature_requests WHERE id=?", (args.fr_id,)).fetchone()
    if not fr:
        print(f"[fr_cli] FR not found: {args.fr_id}", file=sys.stderr)
        conn.close()
        sys.exit(1)
    now = _now()
    conn.execute(
        "UPDATE feature_requests SET state=?, final_state=?, closed_at=?, updated_at=? WHERE id=?",
        (args.final_state, args.final_state, now, now, args.fr_id),
    )
    conn.commit()
    conn.close()
    print(f"[fr_cli] FR closed → {args.fr_id} = {args.final_state}")


def cmd_list(args: argparse.Namespace) -> None:
    conn = _conn()
    where_parts: list[str] = []
    params: list[str] = []
    if getattr(args, "active", False):
        placeholders = ",".join("?" * len(ACTIVE_STATES))
        where_parts.append(f"state IN ({placeholders})")
        params.extend(ACTIVE_STATES)
    if getattr(args, "state", None):
        where_parts.append("UPPER(state)=UPPER(?)")
        params.append(args.state)
    where = ("WHERE " + " AND ".join(where_parts)) if where_parts else ""
    rows = conn.execute(
        f"SELECT id, title, state, opened_at FROM feature_requests {where} ORDER BY opened_at DESC LIMIT 50",  # nosec B608
        params,
    ).fetchall()
    conn.close()
    if not rows:
        print("(no FRs found)")
        return
    for r in rows:
        print(f"{r['id']:50s}  {r['state']:20s}  {r['opened_at'][:10]}  {r['title'][:60]}")


def cmd_get(args: argparse.Namespace) -> None:
    conn = _conn()
    fr = conn.execute("SELECT * FROM feature_requests WHERE id=?", (args.fr_id,)).fetchone()
    if not fr:
        print(f"[fr_cli] FR not found: {args.fr_id}", file=sys.stderr)
        conn.close()
        sys.exit(1)
    print(f"ID:          {fr['id']}")
    print(f"Title:       {fr['title']}")
    print(f"Type:        {fr['type']}")
    print(f"Risk:        {fr['risk']}")
    print(f"Projects:    {fr['projects']}")
    print(f"State:       {fr['state']}")
    print(f"Branch:      {fr['branch']}")
    print(f"PRs:         {fr['prs']}")
    print(f"Owner:       {fr['owner']}")
    print(f"Opened:      {fr['opened_at']}")
    print(f"Updated:     {fr['updated_at']}")
    print(f"Merged:      {fr['merged_at']}")
    print(f"Signed off:  {fr['signed_off_at']}")
    print(f"Closed:      {fr['closed_at']}")
    print(f"Cycle timer: {fr['cycle_timer_run_id']}")
    print(f"AI credits: {fr['ai_credits_estimated']}")
    print(f"USD cost:   {fr['usd_cost_estimated']}")
    print(f"Cost status: {fr['cost_status']}")
    print(f"Cost source: {fr['cost_source']}")
    print(f"Cost reason: {fr['cost_reconciliation_status']}")
    print(f"Cost finalized: {fr['cost_finalized_at']}")
    acceptance_criteria = fr["acceptance_criteria"] if "acceptance_criteria" in fr.keys() else None
    print(f"Acceptance criteria: {acceptance_criteria}")
    events = conn.execute(
        "SELECT ts, agent, event_type, summary FROM fr_events WHERE fr_id=? ORDER BY ts",
        (args.fr_id,),
    ).fetchall()
    has_artifacts = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='fr_artifacts'"
    ).fetchone()
    artifacts = (
        conn.execute(
            "SELECT ts, artifact_type, label, path_or_url FROM fr_artifacts WHERE fr_id=? ORDER BY ts",
            (args.fr_id,),
        ).fetchall()
        if has_artifacts
        else []
    )
    conn.close()
    if events:
        print(f"\nEvents ({len(events)}):")
        for e in events:
            print(f"  {e['ts']}  [{e['agent']}]  {e['event_type']:20s}  {e['summary']}")
    if artifacts:
        print(f"\nArtifacts ({len(artifacts)}):")
        for artifact in artifacts:
            print(
                f"  {artifact['ts']}  [{artifact['artifact_type']}]  "
                f"{artifact['label']}  {artifact['path_or_url'] or ''}"
            )


def cmd_criteria_history(args: argparse.Namespace) -> None:
    conn = _conn()
    fr = conn.execute(
        "SELECT acceptance_criteria, criteria_version, criteria_hash "
        "FROM feature_requests WHERE id=?",
        (args.fr_id,),
    ).fetchone()
    if not fr:
        print(f"[fr_cli] FR not found: {args.fr_id}", file=sys.stderr)
        conn.close()
        sys.exit(1)
    history = conn.execute(
        "SELECT version, content, content_hash, created_at, approver, event_id, rationale "
        "FROM fr_criteria_history WHERE fr_id=? ORDER BY version",
        (args.fr_id,),
    ).fetchall()
    print(f"Current criteria version: {fr['criteria_version']}")
    print(f"Current criteria hash: {fr['criteria_hash']}")
    print(f"Current criteria: {fr['acceptance_criteria']}")
    print(f"Criteria history ({len(history)}):")
    for snapshot in history:
        print(
            f"  version={snapshot['version']} hash={snapshot['content_hash']} "
            f"created_at={snapshot['created_at']} approver={snapshot['approver']} "
            f"event_id={snapshot['event_id']} rationale={snapshot['rationale']}"
        )
        print(f"    content={snapshot['content']}")
    conn.close()


# ─────────────────────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(
        description="FR ledger CLI — open, record, update, list FRs in fr_ledgers.db",
        epilog=(
            "Agent contract: canonical FR ledger interface. Read with get/list; "
            "record-event and record-artifact append evidence. Only intake/CI "
            "create or transition FRs; never write the ledger database directly."
        ),
    )
    sub = parser.add_subparsers(dest="cmd")

    # open
    p_open = sub.add_parser("open", help="Create a new FR record")
    p_open.add_argument("fr_id")
    p_open.add_argument("title")
    p_open.add_argument("--type", default="feature")
    p_open.add_argument("--risk", default=None)
    p_open.add_argument("--projects", default=None)
    p_open.add_argument("--owner", default=None)
    p_open.add_argument("--branch", default=None)
    p_open.add_argument("--opened", default=None, help="Override opened_at (ISO date)")
    p_open.add_argument("--cycle-timer", dest="cycle_timer", default=None)

    # record-event
    p_ev = sub.add_parser("record-event", help="Append an event to an FR's log")
    p_ev.add_argument("fr_id")
    p_ev.add_argument("agent")
    p_ev.add_argument("event_type")
    p_ev.add_argument("summary")
    p_ev.add_argument("--details", default=None)
    p_ev.add_argument("--next", default=None)

    # set-acceptance-criteria
    p_ac = sub.add_parser(
        "set-acceptance-criteria", help="Set an existing FR's acceptance criteria JSON"
    )
    p_ac.add_argument("fr_id")
    p_ac.add_argument("criteria_json")
    p_ac.add_argument(
        "--source",
        choices=("intake", "repair"),
        default="repair",
        help="intake requires a TRIAGED FR with a SCOPE_APPROVED: behavior-changing decision",
    )

    p_amend = sub.add_parser(
        "amend-acceptance-criteria",
        help="Amend GWT criteria after a recorded approval and matching version/hash",
    )
    p_amend.add_argument("fr_id")
    p_amend.add_argument("criteria_json")
    p_amend.add_argument("--expected-version", required=True, type=int)
    p_amend.add_argument("--expected-hash", required=True)
    p_amend.add_argument("--rationale", required=True)

    # set-parent-branch
    p_branch = sub.add_parser(
        "set-parent-branch", help="Backfill parent branch metadata without a state transition"
    )
    p_branch.add_argument("fr_id")
    p_branch.add_argument("branch")

    # update-state
    p_st = sub.add_parser("update-state", help="Transition an FR to a new state")
    p_st.add_argument("fr_id")
    p_st.add_argument("new_state")
    p_st.add_argument("--branch", default=None)
    p_st.add_argument("--prs", default=None)
    p_st.add_argument("--merged-at", dest="merged_at", default=None)
    p_st.add_argument("--signed-off-at", dest="signed_off_at", default=None)
    p_st.add_argument("--owner", default=None)
    p_st.add_argument("--cycle-timer", dest="cycle_timer", default=None)
    p_st.add_argument("--cost-model", dest="cost_model", default=None)
    p_st.add_argument("--cost-usage-json", dest="cost_usage_json", default=None)
    p_st.add_argument("--cost-source", dest="cost_source", default=None)
    p_st.add_argument("--cost-async", dest="cost_async", action="store_true")
    p_st.add_argument("--cost-github-usage-json", dest="cost_github_usage_json", default=None)
    p_st.add_argument("--cost-operator-confirmed", dest="cost_operator_confirmed", action="store_true")

    # record-artifact
    p_art = sub.add_parser("record-artifact", help="Record a proof/artifact link for an FR")
    p_art.add_argument("fr_id")
    p_art.add_argument("artifact_type")
    p_art.add_argument("label")
    p_art.add_argument("--path", default=None)
    p_art.add_argument("--criteria-version", dest="criteria_version", type=int, default=None)
    p_art.add_argument("--criteria-hash", dest="criteria_hash", default=None)

    # cost lifecycle
    p_base = sub.add_parser("cost-baseline", help="Capture the current-session AI usage baseline")
    p_base.add_argument("fr_id")
    p_base.add_argument("--model", required=True)
    p_base.add_argument("--usage-json", required=True)

    p_final = sub.add_parser("cost-finalize", help="Persist final current-session AI cost")
    p_final.add_argument("fr_id")
    p_final.add_argument("--model", required=True)
    p_final.add_argument("--usage-json", required=True)
    p_final.add_argument("--source", default="telemetry")

    p_unavailable = sub.add_parser(
        "cost-reconcile-unavailable",
        help="Record an unavailable historical cost outcome",
    )
    p_unavailable.add_argument("fr_id")
    p_unavailable.add_argument("--source", required=True)
    p_unavailable.add_argument("--reason", required=True)

    p_refresh = sub.add_parser("cost-refresh", help="Refresh the persisted Copilot pricing snapshot")
    p_refresh.add_argument("--path", dest="snapshot_path", default=None)

    # close
    p_cl = sub.add_parser("close", help="Close/archive an FR")
    p_cl.add_argument("fr_id")
    p_cl.add_argument("--final-state", dest="final_state", default="ARCHIVED")

    # list
    p_ls = sub.add_parser("list", help="List FRs")
    p_ls.add_argument("--active", action="store_true", help="Only active FRs")
    p_ls.add_argument("--state", default=None, help="Filter by state")

    # get
    p_get = sub.add_parser("get", help="Show full FR detail including events")
    p_get.add_argument("fr_id")

    p_history = sub.add_parser(
        "criteria-history", help="Show current criteria identity and immutable prior versions"
    )
    p_history.add_argument("fr_id")

    args = parser.parse_args()
    if not args.cmd:
        parser.print_help()
        sys.exit(0)

    dispatch = {
        "open": cmd_open,
        "record-event": cmd_record_event,
        "set-acceptance-criteria": cmd_set_acceptance_criteria,
        "amend-acceptance-criteria": cmd_amend_acceptance_criteria,
        "set-parent-branch": cmd_set_parent_branch,
        "update-state": cmd_update_state,
        "record-artifact": cmd_record_artifact,
        "cost-baseline": cmd_cost_baseline,
        "cost-finalize": cmd_cost_finalize,
        "cost-reconcile-unavailable": cmd_cost_reconcile_unavailable,
        "cost-refresh": cmd_cost_refresh,
        "close": cmd_close,
        "list": cmd_list,
        "get": cmd_get,
        "criteria-history": cmd_criteria_history,
    }
    dispatch[args.cmd](args)


if __name__ == "__main__":
    main()
