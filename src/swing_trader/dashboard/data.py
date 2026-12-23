"""Read-only dashboard database access and candidate-gate presentation helpers."""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3
from typing import Any, Mapping, Sequence


PROJECT_ROOT = Path(__file__).resolve().parents[3]


def resolve_database_path(value: str | Path, *, project_root: Path = PROJECT_ROOT,
                          cwd: Path | None = None) -> Path:
    """Resolve explicit dashboard paths consistently from project or launch directory."""
    requested = Path(value).expanduser()
    if requested.is_absolute():
        return requested.resolve()
    launch_dir = cwd or Path.cwd()
    launch_candidate = (launch_dir / requested).resolve()
    project_candidate = (project_root / requested).resolve()
    if launch_candidate.exists():
        return launch_candidate
    if project_candidate.exists():
        return project_candidate
    # Keep a stable project-relative target so the warning names the intended file.
    return project_candidate


def read_rows(path: str | Path, query: str, params: Sequence[Any] = (), *,
              table: str, optional: bool = False) -> tuple[list[dict[str, Any]], str | None]:
    """Execute a SELECT against an existing database using SQLite read-only mode."""
    if not table.isidentifier():
        raise ValueError("table must be a simple SQL identifier")
    file = Path(path).expanduser().resolve()
    if not file.exists():
        return [], None
    try:
        with sqlite3.connect(file.as_uri() + "?mode=ro", uri=True) as connection:
            connection.row_factory = sqlite3.Row
            exists = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone()
            if exists is None:
                if optional:
                    return [], None
                return [], f"required table is missing: {table}"
            return [dict(row) for row in connection.execute(query, tuple(params)).fetchall()], None
    except sqlite3.Error as exc:
        return [], str(exc)


def latest_candidate_scan(database_path: str | Path) -> tuple[dict[str, Any] | None, str | None]:
    """Prefer the latest completed daily run's immutable scan, then latest scan."""
    runs, error = read_rows(database_path,
        "SELECT payload FROM daily_research_runs WHERE status='COMPLETE' "
        "ORDER BY session_date DESC, updated_at DESC LIMIT 1",
        table="daily_research_runs", optional=True)
    if error:
        return None, error
    scan_id = None
    if runs:
        try:
            scan_id = json.loads(runs[0].get("payload") or "{}").get("scan_id")
        except (TypeError, json.JSONDecodeError):
            scan_id = None
    if scan_id:
        rows, error = read_rows(database_path,
            "SELECT scan_id, scanned_at, as_of, status, result_payload "
            "FROM analysis_scan_results WHERE scan_id=? LIMIT 1", (scan_id,),
            table="analysis_scan_results", optional=True)
        if error:
            return None, error
        if rows:
            return rows[0], None
    rows, error = read_rows(database_path,
        "SELECT scan_id, scanned_at, as_of, status, result_payload "
        "FROM analysis_scan_results ORDER BY scanned_at DESC LIMIT 1",
        table="analysis_scan_results", optional=True)
    return (rows[0] if rows else None), error


def candidate_gate_rows(candidate: Mapping[str, Any]) -> list[dict[str, str]]:
    """Flatten persisted gate evidence without turning measurements into gate claims."""
    rows: list[dict[str, str]] = []

    def add(group: str, gate: Any, status: Any, value: Any = None,
            threshold: Any = None, explanation: Any = "") -> None:
        rows.append({"Group": group, "Gate": str(gate), "Result": str(status or "INDETERMINATE"),
            "Value": "" if value is None else str(value),
            "Requirement": "" if threshold is None else str(threshold),
            "Explanation": str(explanation or "")})

    add("Qualification", "candidate", candidate.get("status"),
        explanation=candidate.get("explanation"))
    universe = candidate.get("universe") or {}
    for check in universe.get("checks", []):
        add("Universe", check.get("name"), check.get("status"), check.get("value"),
            check.get("threshold"), check.get("explanation"))
    for criterion in candidate.get("fundamental_criteria", []):
        add("Fundamentals", criterion.get("name"), criterion.get("status"),
            criterion.get("value"), criterion.get("threshold"), criterion.get("explanation"))
    trend = candidate.get("trend_template") or {}
    for condition in trend.get("conditions", []):
        add("Trend template", condition.get("name"), condition.get("status"),
            condition.get("value"), condition.get("threshold"), condition.get("explanation"))
    relative = candidate.get("relative_strength") or {}
    add("Relative strength", "qualification", relative.get("status"),
        relative.get("percentile"), explanation=relative.get("explanation"))
    vcp = candidate.get("vcp") or {}
    add("VCP", "qualification", vcp.get("status"), vcp.get("confidence"),
        explanation=vcp.get("explanation"))
    score = candidate.get("technical_score") or {}
    add("Technical score", "complete_score", "PASS" if score.get("complete") else "INDETERMINATE",
        score.get("score"), "complete score >=75", score.get("explanation"))
    freshness = candidate.get("freshness") or {}
    add("Data quality", "freshness", freshness.get("status"),
        explanation="; ".join(str(item) for item in freshness.get("issues", [])))
    for name in candidate.get("failed_requirements", []):
        add("Qualification summary", name, "FAIL")
    for name in candidate.get("indeterminate_requirements", []):
        add("Qualification summary", name, "INDETERMINATE")
    return rows
