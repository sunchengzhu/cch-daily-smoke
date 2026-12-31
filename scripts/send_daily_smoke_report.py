#!/usr/bin/env python3
"""Build the full CCH CI summary and a compact Discord notification.

The report consumes explicit environment variables and structured scenario JSON.
It intentionally does not scrape pytest or other human-readable command output.
"""

from __future__ import annotations

import argparse
import html
import json
import math
import os
import re
import urllib.error
import urllib.request
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


SUCCESS_COLOR = 0x2ECC71
FAILURE_COLOR = 0xE74C3C
ENVIRONMENT_COLOR = 0xE67E22
EMBED_TOTAL_LIMIT = 6000
FIELD_VALUE_LIMIT = 1024
FIBER_REPO_API = "https://api.github.com/repos/nervosnetwork/fiber"
FIBER_RELEASE_API = f"{FIBER_REPO_API}/releases/latest"
FIBER_RELEASE_BASE = "https://github.com/nervosnetwork/fiber/releases/tag/"
FIBER_PULL_BASE = "https://github.com/nervosnetwork/fiber/pull/"
# Published releases verified against their tag refs, for use during API outages.
VERIFIED_FIBER_RELEASE_COMMITS = {
    "v0.11.0-rc2": "b6f722f5a5459f56bc253547a713de69e4443b02",
    "v0.11.0-rc3": "6867d81a1ef3d0bbcf7ba6c0439ca65bd9d14bd4",
}
FIBER_VERSION = re.compile(
    r"(?:fnn Fiber )?v?(?P<version>[0-9]+\.[0-9]+\.[0-9]+(?:-[A-Za-z0-9.-]+)?)"
    r" \((?P<commit>[0-9a-fA-F]{7,40})(?: [^()]*)?\)"
)

# Mirrors tests/smoke_failure_class.py. The report runs as a plain script where
# the tests directory is not importable, so the value is repeated here; a unit
# test keeps the two definitions in sync.
ENVIRONMENT_UNAVAILABLE = "environment-unavailable"
FAILURE_CLASS_ENV = "CCH_REPORT_FAILURE_CLASS"

SCENARIOS = (
    ("local", "Local CCH"),
    ("direct", "FiberSwap · direct LND"),
    ("relay", "FiberSwap · via relay LND"),
)

OUTCOME_PRESENTATION = {
    "success": ("✅", "Passed"),
    "failure": ("❌", "Failed"),
    "cancelled": ("🛑", "Cancelled"),
    "skipped": ("⏭️", "Skipped"),
}


def _text(value: Any, default: str = "—") -> str:
    if value is None:
        return default
    rendered = str(value).strip()
    return rendered or default


def _one_line(value: Any, default: str = "—") -> str:
    return " ".join(_text(value, default).replace("`", "'").split())


def _length(value: str) -> int:
    return len(value.encode("utf-16-le", errors="replace")) // 2


def _truncate(value: str, limit: int) -> str:
    if _length(value) <= limit:
        return value
    if limit <= 1:
        return "…" if limit == 1 else ""
    result = []
    used = 0
    for char in value:
        size = _length(char)
        if used + size > limit - 1:
            break
        result.append(char)
        used += size
    return "".join(result).rstrip() + "…"


def _outcome(value: Any) -> tuple[str, str, str]:
    normalized = _text(value, "unknown").lower()
    emoji, label = OUTCOME_PRESENTATION.get(normalized, ("❔", "Unknown"))
    return normalized, emoji, label


def _duration(value: Any) -> str:
    try:
        seconds = float(value)
    except (TypeError, ValueError, OverflowError):
        return "duration unavailable"
    if not math.isfinite(seconds) or seconds < 0:
        return "duration unavailable"

    rounded = round(seconds)
    hours, remainder = divmod(rounded, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}h {minutes}m {secs}s"
    if minutes:
        return f"{minutes}m {secs}s"
    if seconds < 10 and not seconds.is_integer():
        return f"{seconds:.1f}s"
    return f"{rounded}s"


def _compact_value(value: Any) -> str:
    if isinstance(value, Mapping):
        if not value:
            return "—"
        return " · ".join(
            f"{_one_line(key)}: {_one_line(item)}"
            for key, item in value.items()
        )
    if isinstance(value, list):
        if not value:
            return "—"
        return " · ".join(_one_line(item) for item in value)
    return _one_line(value)


def _schedule_summary(report: Mapping[str, Any]) -> str | None:
    day = str(report.get("scheduled_date", ""))
    epoch = str(report.get("started_at", ""))
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", day):
        return None
    if not re.fullmatch(r"[0-9]{1,12}", epoch):
        return None
    try:
        scheduled = datetime.fromisoformat(f"{day}T10:00:00+08:00")
        started = datetime.fromtimestamp(int(epoch), timezone(timedelta(hours=8)))
    except (ValueError, OverflowError, OSError):
        return None
    trigger = {
        "schedule": "GitHub fallback",
        "workflow_dispatch": "workflow_dispatch/API",
    }.get(_text(report.get("trigger"), ""), "unknown trigger")
    delay = _duration(max(0, (started - scheduled).total_seconds()))
    return (
        f"Scheduled {day} 10:00 CST · Actual start {started:%H:%M:%S} CST"
        f" · Delay {delay} · {trigger}"
    )


def _missing_summary(outcome_value: Any, parse_error: str | None) -> str:
    normalized, _emoji, _label = _outcome(outcome_value)
    if parse_error:
        return "Structured summary unavailable (invalid report JSON)."
    if normalized == "skipped":
        return "Not run because an earlier step did not complete."
    if normalized in {"failure", "cancelled"}:
        return "No structured summary was produced; open the run log for details."
    return "Structured summary unavailable."


def _parse_scenario(raw: Any) -> tuple[Mapping[str, Any] | None, str | None]:
    if raw is None or not str(raw).strip():
        return None, None
    try:
        parsed = json.loads(str(raw))
    except (TypeError, json.JSONDecodeError) as exc:
        return None, str(exc)
    if not isinstance(parsed, Mapping):
        return None, "scenario JSON must be an object"
    return parsed, None


def _diagnostic(value: Any) -> dict[str, Any]:
    """Accept only the diagnostic schema; never infer a cause from bad input."""
    text_fields = ("scope", "phase", "summary", "next_action", "fiberswap_assessment")
    if (
        isinstance(value, Mapping)
        and all(isinstance(value.get(key), str) and value[key].strip() for key in text_fields)
        and isinstance(value.get("evidence"), list)
        and all(isinstance(item, str) and item.strip() for item in value["evidence"])
    ):
        return {
            **{key: value[key].strip() for key in text_fields},
            "evidence": value["evidence"] or ["No diagnostic evidence captured."],
        }
    return {
        "scope": "unknown",
        "phase": "unknown",
        "summary": "Failure cause unknown; diagnostic missing or invalid.",
        "evidence": ["No valid structured failure diagnostic was produced."],
        "next_action": "Inspect the failed step's log and capture its diagnostic before retrying.",
        "fiberswap_assessment": "Unknown: the available diagnostic cannot determine FiberSwap's involvement.",
    }


def collect_report(environ: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Collect typed report data from the documented environment variables."""

    env = os.environ if environ is None else environ

    def stage_outcome(key: str) -> str:
        fallback = (
            "skipped" if env.get("CCH_REPORT_SMOKE_JOB_RESULT") == "skipped"
            else "unknown"
        )
        return env.get(key) or fallback

    scenarios: dict[str, dict[str, Any]] = {}
    for key, _label in SCENARIOS:
        prefix = f"CCH_REPORT_{key.upper()}"
        data, error = _parse_scenario(env.get(f"{prefix}_JSON"))
        diagnostic, _diagnostic_error = _parse_scenario(env.get(f"{prefix}_DIAGNOSTIC"))
        scenarios[key] = {
            "outcome": stage_outcome(f"{prefix}_OUTCOME"),
            "data": data,
            "parse_error": error,
            "diagnostic": _diagnostic(diagnostic),
        }

    fnn_check, _check_error = _parse_scenario(env.get("CCH_REPORT_FNN_CHECK"))
    return {
        "job_result": env.get("CCH_REPORT_JOB_RESULT", "unknown"),
        "failure_class": env.get(FAILURE_CLASS_ENV, "").strip(),
        "branch": env.get("CCH_REPORT_BRANCH", "unknown"),
        "fiber_pr_number": env.get("CCH_REPORT_FIBER_PR_NUMBER", ""),
        "fiber_pr_commit": env.get("CCH_REPORT_FIBER_PR_COMMIT", ""),
        "fnn_version": env.get("CCH_REPORT_FNN_VERSION", "unknown"),
        "fnn_package": env.get("CCH_REPORT_FNN_PACKAGE", "unknown"),
        "fnn_check": fnn_check or {},
        "fnn_release_tag": env.get("CCH_REPORT_FNN_RELEASE_TAG", ""),
        "fnn_release_commit": env.get("CCH_REPORT_FNN_RELEASE_COMMIT", ""),
        "fnn_pr_number": env.get("CCH_REPORT_FNN_PR_NUMBER", ""),
        "fnn_latest_tag": env.get("CCH_REPORT_FNN_LATEST_TAG", ""),
        "total_seconds": env.get("CCH_REPORT_TOTAL_SECONDS"),
        "scheduled_date": env.get("CCH_REPORT_SCHEDULED_DATE"),
        "started_at": env.get("CCH_REPORT_STARTED_AT"),
        "trigger": env.get("CCH_REPORT_TRIGGER"),
        "preflight": {
            **({"Schedule gate": env["CCH_REPORT_GATE_OUTCOME"]}
               if "CCH_REPORT_GATE_OUTCOME" in env else {}),
            "Checkout": stage_outcome("CCH_REPORT_CHECKOUT_OUTCOME"),
            "Python": stage_outcome("CCH_REPORT_PYTHON_OUTCOME"),
            "Dependencies": stage_outcome("CCH_REPORT_DEPENDENCIES_OUTCOME"),
            "Unit tests": stage_outcome("CCH_REPORT_UNIT_OUTCOME"),
            "FNN auth": stage_outcome("CCH_REPORT_AUTH_OUTCOME"),
            "FNN nodes": stage_outcome("CCH_REPORT_FNN_OUTCOME"),
            "LND liquidity": stage_outcome("CCH_REPORT_LIQUIDITY_OUTCOME"),
            "Cleanup": stage_outcome("CCH_REPORT_CLEANUP_OUTCOME"),
        },
        "scenarios": scenarios,
        "run_url": env.get("CCH_REPORT_RUN_URL", ""),
        "run_number": env.get("CCH_REPORT_RUN_NUMBER", "unknown"),
        "run_attempt": env.get("CCH_REPORT_RUN_ATTEMPT", "unknown"),
        "sha": env.get("CCH_REPORT_SHA", "unknown"),
    }


def _fnn_version_mismatch(report: Mapping[str, Any]) -> bool:
    return (
        _outcome(report.get("preflight", {}).get("FNN nodes"))[0] == "failure"
        and report.get("fnn_check", {}).get("status") == "version-mismatch"
    )


def _fiber_version_summary(report: Mapping[str, Any]) -> str:
    """Format the observed version with confirmed release or PR metadata."""
    version = report.get("fnn_version")
    observed = FIBER_VERSION.fullmatch(_text(version))
    if not observed:
        return f"`{_truncate(_md(version), 100)}`"

    installed, commit = observed.group("version", "commit")
    tag = f"v{installed}"
    if report.get("fnn_release_tag") != tag or not _matches_release_commit(
        commit, report.get("fnn_release_commit")
    ):
        text = f"`{tag} ({commit[:7]})`"
        number = report.get("fnn_pr_number")
        check = report.get("fnn_check", {})
        if (
            not number
            and check.get("status") == "verified"
            and report.get("fiber_pr_commit") == check.get("expected_commit") == commit
        ):
            number = report.get("fiber_pr_number")
        if isinstance(number, str) and re.fullmatch(r"[1-9][0-9]*", number):
            text += f" · [PR #{number}]({FIBER_PULL_BASE}{number})"
        return text

    text = f"[{installed} release]({FIBER_RELEASE_BASE}{tag})"
    latest = str(report.get("fnn_latest_tag", ""))
    if re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", latest):
        latest_numbers = tuple(map(int, latest[1:].split(".")))
        installed_numbers = tuple(map(int, installed.split("-", 1)[0].split(".")))
        if latest_numbers > installed_numbers or (latest_numbers == installed_numbers and "-" in installed):
            text += f" · latest [{latest[1:]} release]({FIBER_RELEASE_BASE}{latest})"
    return text


def _fnn_version_lines(report: Mapping[str, Any]) -> list[str]:
    """Expand version details only when the preflight reports a mismatch."""
    if not _fnn_version_mismatch(report):
        return []
    check = report.get("fnn_check", {})
    lines = [
        f"Expected: {_one_line(check.get('expected_tag'))} "
        f"({_one_line(check.get('expected_commit'))})"
    ]
    problems = check.get("problems")
    if isinstance(problems, list) and problems:
        lines.extend(
            f"{_one_line(problem.get('component'))}: {_one_line(problem.get('actual'))}"
            for problem in problems if isinstance(problem, Mapping)
        )
    else:
        nodes = check.get("nodes")
        running = check.get("running")
        for node in ("node1", "node2"):
            installed = nodes.get(node) if isinstance(nodes, Mapping) else None
            lines.append(f"{node}: {_one_line(installed)}")
            if isinstance(running, Mapping) and node in running:
                lines.append(f"{node} RPC: {_one_line(running[node])}")
        lines.append(f"CLI: {_one_line(check.get('cli_version'))}")
    if all(
        _outcome(report.get("scenarios", {}).get(key, {}).get("outcome"))[0] == "skipped"
        for key, _label in SCENARIOS
    ):
        lines.append("No payment scenarios ran.")
    return lines


def _fiber_api_json(url: str) -> Any:
    request = urllib.request.Request(
        url,
        headers={"Accept": "application/vnd.github+json", "User-Agent": "cch-daily-smoke/1.0"},
    )
    try:
        with urllib.request.urlopen(request, timeout=8) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as exc:
        # An authoritative 404 must not trigger the release fallback.
        return {} if exc.code == 404 else None
    except (OSError, ValueError):
        return None


def _matches_release_commit(observed_commit: str, release_commit: Any) -> bool:
    return (
        isinstance(release_commit, str)
        and re.fullmatch(r"[0-9a-fA-F]{40}", release_commit) is not None
        and release_commit.lower().startswith(observed_commit.lower())
    )


def _latest_fiber_release_tag() -> str:
    release = _fiber_api_json(FIBER_RELEASE_API)
    if isinstance(release, Mapping) and not (release.get("prerelease") or release.get("draft")):
        tag = release.get("tag_name")
        if isinstance(tag, str) and re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", tag):
            return tag
    return ""


def check_latest_fiber_release() -> str:
    """Read the latest stable release independently of version verification."""
    tag = _latest_fiber_release_tag()
    with Path(os.environ["GITHUB_ENV"]).open("a", encoding="utf-8") as output:
        output.write(f"CCH_REPORT_FNN_LATEST_TAG={tag}\n")
    print(f"Latest stable Fiber release: {tag or 'unavailable (informational only)'}")
    return tag


def _resolve_release_commit(tag: str, observed_commit: str) -> str:
    recorded_commit = VERIFIED_FIBER_RELEASE_COMMITS.get(tag, "")
    fallback = recorded_commit if _matches_release_commit(observed_commit, recorded_commit) else ""
    release = _fiber_api_json(f"{FIBER_REPO_API}/releases/tags/{tag}")
    if release is None:
        if not fallback:
            return ""
    elif (
        not isinstance(release, Mapping)
        or release.get("tag_name") != tag
        or release.get("draft") is not False
    ):
        return ""

    # Release target_commitish may be a branch; resolve the tag itself.
    tagged_commit = _fiber_api_json(f"{FIBER_REPO_API}/commits/refs/tags/{tag}")
    if tagged_commit is None:
        return fallback
    sha = tagged_commit.get("sha") if isinstance(tagged_commit, Mapping) else None
    if not isinstance(sha, str) or not _matches_release_commit(observed_commit, sha):
        return ""
    if release is None and sha.lower() != fallback:
        return ""
    return sha


def resolve_fiber_version() -> None:
    """Look up provenance for the observed commit once for both reports."""
    tag = release_commit = pr_number = ""
    observed = FIBER_VERSION.fullmatch(_text(os.environ.get("CCH_REPORT_FNN_VERSION")))
    if observed:
        version, commit = observed.group("version", "commit")
        observed_tag = f"v{version}"
        release_commit = _resolve_release_commit(observed_tag, commit)
        if release_commit:
            tag = observed_tag
        else:
            pulls = _fiber_api_json(f"{FIBER_REPO_API}/commits/{commit}/pulls?per_page=2")
            if isinstance(pulls, list) and len(pulls) == 1 and isinstance(pulls[0], Mapping):
                number = pulls[0].get("number")
                if type(number) is int and number > 0:
                    pr_number = str(number)

    with Path(os.environ["GITHUB_ENV"]).open("a", encoding="utf-8") as output:
        output.write(
            f"CCH_REPORT_FNN_RELEASE_TAG={tag}\n"
            f"CCH_REPORT_FNN_RELEASE_COMMIT={release_commit}\n"
            f"CCH_REPORT_FNN_PR_NUMBER={pr_number}\n"
        )
    check_latest_fiber_release()


def _started_at(report: Mapping[str, Any]) -> datetime | None:
    epoch = str(report.get("started_at", ""))
    if not re.fullmatch(r"[0-9]{1,12}", epoch):
        return None
    try:
        return datetime.fromtimestamp(int(epoch), timezone(timedelta(hours=8)))
    except (ValueError, OverflowError, OSError):
        return None


def _run_overview(report: Mapping[str, Any]) -> str:
    scheduled = bool(report.get("scheduled_date")) or report.get("trigger") == "schedule"
    trigger = "Scheduled run" if scheduled else "Manual run"
    started = _started_at(report)
    timing = f"Started {started:%Y-%m-%d %H:%M:%S} CST" if started else "Start time unavailable"
    lines = [f"{trigger} · {timing}"]
    lines.append(f"Fiber {_fiber_version_summary(report)}")
    attempt = _one_line(report.get("run_attempt"), "unknown")
    if attempt not in {"1", "unknown"}:
        lines.append(f"Retry {attempt}")
    return "\n".join(lines)


def _scenario_lines(report: Mapping[str, Any]) -> list[str]:
    lines = []
    scenarios = report.get("scenarios", {})
    for key, label in SCENARIOS:
        scenario = scenarios.get(key, {})
        _normalized, emoji, status = _outcome(scenario.get("outcome"))
        line = f"{emoji} {label} · {status}"
        if scenario.get("data"):
            line += f" · {_duration(scenario['data'].get('duration_seconds'))}"
        elif scenario.get("parse_error") or _normalized == "success":
            line += " · summary unavailable"
        lines.append(line)
    return lines


def _passed_count(report: Mapping[str, Any]) -> int:
    scenarios = report.get("scenarios", {})
    return sum(
        _outcome(scenarios.get(key, {}).get("outcome"))[0] == "success"
        for key, _label in SCENARIOS
    )


def _md(value: Any) -> str:
    # Keep arbitrary package names and scenario values inside their Markdown cell.
    value = html.escape(_one_line(value), quote=False)
    for char in "\\|*_[]":
        value = value.replace(char, "\\" + char)
    return value


def _is_environment_unavailable(report: Mapping[str, Any]) -> bool:
    """Scope the relay classification to that failure, preserving other failures."""
    scenarios = report.get("scenarios", {})
    return (
        _outcome(report.get("job_result"))[0] == "failure"
        and str(report.get("failure_class", "")) == ENVIRONMENT_UNAVAILABLE
        and _outcome(scenarios.get("relay", {}).get("outcome"))[0] == "failure"
        and all(
            _outcome(value)[0] not in {"failure", "cancelled"}
            for value in report.get("preflight", {}).values()
        )
        and all(
            _outcome(scenarios.get(key, {}).get("outcome"))[0] not in {"failure", "cancelled"}
            for key in ("local", "direct")
        )
    )


def _environment_note(_report: Mapping[str, Any]) -> str:
    return (
        "🔌 **Environment unavailable** — relay infrastructure checks failed. "
        "The relay flow remains unverified; see the failure diagnosis for the "
        "affected component and next action."
    )


def _direct_crosscheck(report: Mapping[str, Any]) -> str:
    outcome = _outcome(report.get("scenarios", {}).get("direct", {}).get("outcome"))[0]
    if outcome == "success":
        return "FiberSwap direct passed; relay path not verified"
    if outcome == "failure":
        return "FiberSwap direct failed; see direct diagnostic"
    return "FiberSwap direct did not pass; no direct-path crosscheck is available"


def _failed_scenarios(report: Mapping[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    return [
        (key, _diagnostic(scenario.get("diagnostic")))
        for key, _label in SCENARIOS
        if _outcome((scenario := report.get("scenarios", {}).get(key, {})).get("outcome"))[0]
        in {"failure", "cancelled"}
    ]


def _compact_diagnosis(report: Mapping[str, Any]) -> str:
    failed = _failed_scenarios(report)
    if not failed:
        return ""
    crosscheck = _direct_crosscheck(report)
    # Reserve room for every component, especially the action, before truncating
    # any individual value. One long evidence item must not hide what to do next.
    budget = (FIELD_VALUE_LIMIT - _length(crosscheck) - 2 * len(failed)) // len(failed)
    sections = []
    for key, diagnostic in failed:
        location_budget = (int((budget - 4) * 0.18) - _length(f"{key.title()}: ") - 3) // 2
        location = " / ".join(
            _truncate(_one_line(diagnostic[field]), location_budget)
            for field in ("scope", "phase")
        )
        values = (
            (f"{key.title()}: ", location, 0.18),
            ("", diagnostic["summary"], 0.16),
            ("Evidence: ", " · ".join(diagnostic["evidence"]), 0.22),
            ("FiberSwap: ", diagnostic["fiberswap_assessment"], 0.22),
            ("Next: ", diagnostic["next_action"], 0.22),
        )
        sections.append("\n".join(
            prefix + _truncate(_one_line(value), int((budget - 4) * share) - _length(prefix))
            for prefix, value, share in values
        ))
    return "\n\n".join([*sections, crosscheck])


def _github_diagnosis(scenario: Mapping[str, Any], report: Mapping[str, Any]) -> list[str]:
    diagnostic = _diagnostic(scenario.get("diagnostic"))
    return [
        "", "**Failure diagnosis**", "",
        f"- **Scope / stage:** {_md(diagnostic['scope'])} / {_md(diagnostic['phase'])}",
        f"- **Summary:** {_md(diagnostic['summary'])}",
        f"- **FiberSwap assessment:** {_md(diagnostic['fiberswap_assessment'])}",
        f"- **Next action:** {_md(diagnostic['next_action'])}",
        f"- **Same-run crosscheck:** {_md(_direct_crosscheck(report))}",
        "", "**Evidence**", "",
        *(f"- {_md(evidence)}" for evidence in diagnostic["evidence"]),
    ]


def build_github_summary(report: Mapping[str, Any]) -> str:
    """Render the full CI report independently of Discord and its size limits."""
    _result, emoji, label = _outcome(report.get("job_result"))
    environment_fault = _is_environment_unavailable(report)
    if environment_fault:
        headline = (
            f"🔌 **Environment unavailable** · "
            f"{_passed_count(report)}/{len(SCENARIOS)} smoke scenarios passed."
        )
    else:
        headline = (
            f"{emoji} **{label}** · "
            f"{_passed_count(report)}/{len(SCENARIOS)} smoke scenarios passed."
        )
    lines = [
        f"# CCH Daily Smoke · {'Fiber version mismatch' if _fnn_version_mismatch(report) else 'Testnet'}",
        "",
        f"{headline} · ⏱ {_duration(report.get('total_seconds'))}",
        "",
    ]
    version_lines = _fnn_version_lines(report)
    if version_lines:
        lines.extend(["## Version check", "", *(f"- {_md(line)}" for line in version_lines), ""])
    if environment_fault:
        lines.extend([_environment_note(report), ""])
    lines.extend([
        "## Run overview",
        "",
        "| Item | Value |",
        "| --- | --- |",
    ])
    started = _started_at(report)
    metadata = {
        "Run": f"#{_text(report.get('run_number'))} · attempt {_text(report.get('run_attempt'))}",
        "Branch": report.get("branch"),
        "Commit": report.get("sha"),
        "Fiber": _fiber_version_summary(report),
        "Trigger": report.get("trigger"),
        "Started": f"{started:%Y-%m-%d %H:%M:%S} CST" if started else "unavailable",
    }
    lines.extend(f"| {key} | {value if key == 'Fiber' else _md(value)} |" for key, value in metadata.items())
    schedule = _schedule_summary(report)
    if schedule:
        lines.extend(["", _md(schedule)])
    run_url = _text(report.get("run_url"), "")
    if run_url:
        lines.extend(["", f"[Full run and logs]({run_url})"])
    lines.extend([
        "", "## Checks", "", "| Stage | Result |", "| --- | --- |",
    ])
    for stage, value in report.get("preflight", {}).items():
        _normalized, icon, status = _outcome(value)
        lines.append(f"| {_md(stage)} | {icon} {status} |")
    lines.extend([
        "", "## Scenario results", "",
        "Per-payment hashes, verified assertions and before/after balances appear in the smoke job's summary. "
        "If a scenario stops early, completed flows remain there; open the failed step's log for the error.",
    ])
    for key, scenario_label in SCENARIOS:
        scenario = report.get("scenarios", {}).get(key, {})
        _normalized, icon, status = _outcome(scenario.get("outcome"))
        lines.extend(["", f"### {icon} {scenario_label}", "", f"**{status}**"])
        if _normalized in {"failure", "cancelled"}:
            lines.extend(_github_diagnosis(scenario, report))
        data = scenario.get("data")
        if not data:
            lines.extend(["", _missing_summary(
                scenario.get("outcome"), scenario.get("parse_error")
            )])
            continue
        lines.extend([
            "",
            f"**Duration:** {_duration(data.get('duration_seconds'))}",
            "",
            f"**Topology:** {_md(data.get('topology'))}",
            "",
            "| Direction | Paid | Received |",
            "| --- | --- | --- |",
        ])
        flows = data.get("flows", [])
        if isinstance(flows, list):
            for flow in flows:
                if isinstance(flow, Mapping):
                    lines.append(
                        f"| {_md(flow.get('direction'))} | {_md(flow.get('paid'))} | {_md(flow.get('received'))} |"
                    )
        for field, heading in (("fees", "Fees"), ("net", "Net balance changes")):
            lines.extend(["", f"**{heading}**", ""])
            values = data.get(field)
            if isinstance(values, Mapping):
                lines.extend(f"- **{_md(name)}:** {_md(value)}" for name, value in values.items())
            else:
                lines.append(_md(_compact_value(values)))
    return "\n".join(lines) + "\n"


def build_discord_payload(report: Mapping[str, Any]) -> dict[str, Any]:
    """Render a short notification linking to the detailed CI report."""
    result, emoji, _label = _outcome(report.get("job_result"))
    passed = result == "success"
    environment_fault = _is_environment_unavailable(report)
    preflight = report.get("preflight", {})
    problems = [
        f"{_outcome(value)[1]} {stage}"
        for stage, value in preflight.items()
        if _outcome(value)[0] != "success"
    ]
    if problems:
        checks = " · ".join(problems)
    elif environment_fault:
        checks = "✅ Checks passed · relay infrastructure unavailable"
    else:
        checks = "✅ All checks passed" if preflight else "No check results."
    if environment_fault and not passed:
        checks = f"{_environment_note(report)}\n{checks}"
    fields = [
        {"name": "Run overview", "value": _truncate(_run_overview(report), FIELD_VALUE_LIMIT), "inline": False},
    ]
    if problems or environment_fault or not preflight:
        fields.append({"name": "Checks", "value": _truncate(checks, FIELD_VALUE_LIMIT), "inline": False})
    fields.append({"name": "Scenarios", "value": _truncate("\n".join(_scenario_lines(report)), FIELD_VALUE_LIMIT), "inline": False})
    version_lines = _fnn_version_lines(report)
    if version_lines:
        fields.insert(0, {"name": "Version check", "value": _truncate("\n".join(version_lines), FIELD_VALUE_LIMIT), "inline": False})
    diagnosis = _compact_diagnosis(report)
    if diagnosis:
        fields.append({"name": "Failure diagnosis", "value": diagnosis, "inline": False})
    if passed:
        description = f"{_passed_count(report)}/{len(SCENARIOS)} smoke scenarios passed."
        color = SUCCESS_COLOR
    elif environment_fault:
        description = (
            f"🔌 Environment unavailable · "
            f"{_passed_count(report)}/{len(SCENARIOS)} smoke scenarios passed; "
            "relay path not verified."
        )
        color = ENVIRONMENT_COLOR
    else:
        description = (
            f"{_passed_count(report)}/{len(SCENARIOS)} smoke scenarios passed; "
            "workflow did not pass."
        )
        color = FAILURE_COLOR
    description += f" · ⏱ {_duration(report.get('total_seconds'))}"
    title_emoji = "🔌" if (environment_fault and not passed) else emoji
    embed = {
        "title": _truncate(f"{title_emoji} CCH Daily Smoke · {'Fiber version mismatch' if _fnn_version_mismatch(report) else 'Testnet'} · #{_one_line(report.get('run_number'), 'unknown')}", 256),
        "description": description,
        "color": color,
        "fields": fields,
        "footer": {"text": "Click the title for the full report and logs"},
    }
    run_url = _text(report.get("run_url"), "")
    if run_url:
        embed["url"] = run_url
    # Five bounded fields + title/description/footer stay below 6,000 UTF-16 units.
    return {"allowed_mentions": {"parse": []}, "embeds": [embed]}


def payload_from_env(environ: Mapping[str, str] | None = None) -> dict[str, Any]:
    return build_discord_payload(collect_report(environ))


def send_discord_webhook(
    webhook_url: str,
    payload: Mapping[str, Any],
    timeout: int = 20,
) -> None:
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )
    request = urllib.request.Request(
        webhook_url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "cch-daily-smoke/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            response.read()
    except urllib.error.HTTPError as exc:
        response_body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(
            f"Discord webhook returned HTTP {exc.code}: {response_body}"
        ) from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Discord webhook request failed: {exc.reason}") from exc


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--summary-only", action="store_true", help="Write the full GitHub Actions summary without sending Discord")
    modes.add_argument("--dry-run", action="store_true", help="Print the Discord payload without sending it")
    modes.add_argument("--check-latest-release", action="store_true", help="Write latest stable Fiber release metadata to GITHUB_ENV without upgrading")
    modes.add_argument("--resolve-fiber-version", action="store_true", help="Write Fiber release and PR metadata to GITHUB_ENV")
    args = parser.parse_args(argv)
    if args.resolve_fiber_version:
        resolve_fiber_version()
        return
    if args.check_latest_release:
        check_latest_fiber_release()
        return
    report = collect_report()
    if args.summary_only:
        summary_path = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
        if not summary_path:
            raise SystemExit("GITHUB_STEP_SUMMARY is required")
        with Path(summary_path).open("a", encoding="utf-8") as summary:
            summary.write(build_github_summary(report))
        print("GitHub Actions daily-smoke summary written")
        return
    if args.dry_run:
        print(json.dumps(build_discord_payload(report), ensure_ascii=False, indent=2))
        return
    webhook_url = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    if not webhook_url:
        raise SystemExit("DISCORD_WEBHOOK_URL is required")
    send_discord_webhook(webhook_url, build_discord_payload(report))
    print("Discord daily-smoke report sent")


if __name__ == "__main__":
    main()
