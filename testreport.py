#!/usr/bin/env python3
"""Multi-format test report parser and aggregator CLI."""

import argparse
import json
import os
import re
import sys
import html
import urllib.request
import urllib.error
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field, asdict
from datetime import datetime
from pathlib import Path
from typing import List, Optional, Dict, Tuple, Any
from collections import OrderedDict


# ============================================================================
# Internal Data Model
# ============================================================================

STATUS_PASS = "pass"
STATUS_FAIL = "fail"
STATUS_SKIP = "skip"
STATUS_ERROR = "error"
VALID_STATUSES = {STATUS_PASS, STATUS_FAIL, STATUS_SKIP, STATUS_ERROR}


@dataclass
class TestCase:
    suite: str
    name: str
    status: str
    duration: float = 0.0
    message: str = ""
    stacktrace: str = ""

    @property
    def key(self) -> str:
        return f"{self.suite}::{self.name}"

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class TestReport:
    cases: List[TestCase] = field(default_factory=list)
    timestamp: Optional[str] = None
    source_files: List[str] = field(default_factory=list)

    def add_case(self, case: TestCase):
        self.cases.append(case)

    def summary(self) -> Dict[str, int]:
        s = {"total": len(self.cases), STATUS_PASS: 0, STATUS_FAIL: 0,
             STATUS_SKIP: 0, STATUS_ERROR: 0}
        for c in self.cases:
            if c.status in s:
                s[c.status] += 1
        return s

    def pass_rate(self) -> float:
        s = self.summary()
        if s["total"] == 0:
            return 0.0
        return s[STATUS_PASS] / s["total"] * 100


# ============================================================================
# Parsers
# ============================================================================

def _parse_junit(xml_content: str, source_file: str = "") -> TestReport:
    report = TestReport()
    try:
        root = ET.fromstring(xml_content)
    except ET.ParseError as e:
        raise ValueError(f"Invalid JUnit XML in {source_file}: {e}")

    ts_elems = []
    if root.tag == "testsuite":
        ts_elems = [root]
    elif root.tag == "testsuites":
        ts_elems = list(root.findall("testsuite"))

    for ts in ts_elems:
        suite_name = ts.get("name", "default")
        for tc in ts.findall("testcase"):
            name = tc.get("name", "unknown")
            classname = tc.get("classname", "")
            if classname:
                suite_name = classname
            time_str = tc.get("time", "0")
            try:
                duration = float(time_str)
            except ValueError:
                duration = 0.0

            status = STATUS_PASS
            message = ""
            stack = ""

            failure = tc.find("failure")
            error = tc.find("error")
            skipped = tc.find("skipped")

            if failure is not None:
                status = STATUS_FAIL
                message = failure.get("message", "") or ""
                stack = (failure.text or "").strip()
            elif error is not None:
                status = STATUS_ERROR
                message = error.get("message", "") or ""
                stack = (error.text or "").strip()
            elif skipped is not None:
                status = STATUS_SKIP
                message = skipped.get("message", "") or ""

            report.add_case(TestCase(
                suite=suite_name, name=name, status=status,
                duration=duration, message=message, stacktrace=stack
            ))

    return report


def _parse_pytest_json(content: str, source_file: str = "") -> TestReport:
    report = TestReport()
    try:
        data = json.loads(content)
    except json.JSONDecodeError as e:
        raise ValueError(f"Invalid pytest JSON in {source_file}: {e}")

    for test in data.get("tests", []):
        nodeid = test.get("nodeid", "")
        parts = nodeid.split("::")
        if len(parts) >= 2:
            suite = parts[0]
            name = "::".join(parts[1:])
        else:
            suite = "default"
            name = nodeid

        outcome = test.get("outcome", "")
        status_map = {"passed": STATUS_PASS, "failed": STATUS_FAIL,
                      "skipped": STATUS_SKIP, "error": STATUS_ERROR}
        status = status_map.get(outcome, STATUS_FAIL)

        duration = test.get("duration", 0.0) or 0.0

        msg = ""
        stack = ""
        call = test.get("call") or {}
        if isinstance(call, dict):
            msg = call.get("crash", {}).get("message", "") if status in (STATUS_FAIL, STATUS_ERROR) else ""
            longrepr = call.get("longrepr")
            if isinstance(longrepr, str):
                stack = longrepr
            elif isinstance(longrepr, list):
                stack = "\n".join(str(x) for x in longrepr)

        report.add_case(TestCase(
            suite=suite, name=name, status=status,
            duration=duration, message=msg or "", stacktrace=stack or ""
        ))

    return report


def _parse_mocha_json(content: str, source_file: str = "") -> TestReport:
    report = TestReport()
    try:
        data = json.loads(content)
    except json.JSONDecodeError as e:
        raise ValueError(f"Invalid Mocha JSON in {source_file}: {e}")

    stats = data.get("stats", {})
    if isinstance(stats, dict) and "start" in stats:
        report.timestamp = str(stats["start"])

    def _walk(suites, prefix=""):
        for s in suites:
            title = s.get("title", "")
            current_prefix = f"{prefix} > {title}" if prefix else title
            for t in s.get("tests", []):
                name = t.get("title", "unknown")
                state = t.get("state", "")
                status_map = {"passed": STATUS_PASS, "failed": STATUS_FAIL, "pending": STATUS_SKIP}
                status = status_map.get(state, STATUS_SKIP)
                duration_ms = t.get("duration", 0) or 0
                duration = duration_ms / 1000.0
                msg = ""
                stack = ""
                err = t.get("err") or {}
                if isinstance(err, dict):
                    msg = err.get("message", "") or ""
                    stack = err.get("stack", "") or ""
                report.add_case(TestCase(
                    suite=current_prefix or "default", name=name, status=status,
                    duration=duration, message=msg, stacktrace=stack
                ))
            _walk(s.get("suites", []), current_prefix)

    _walk(data.get("suites", []))
    return report


def _parse_go_test(content: str, source_file: str = "") -> TestReport:
    report = TestReport()
    package_results: Dict[str, Dict[str, Any]] = {}

    for line in content.strip().split("\n"):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue

        action = obj.get("Action", "")
        package = obj.get("Package", "default")
        test_name = obj.get("Test")
        elapsed = obj.get("Elapsed", 0.0) or 0.0
        output = obj.get("Output", "") or ""

        if package not in package_results:
            package_results[package] = {"tests": {}, "output": []}

        if test_name:
            if test_name not in package_results[package]["tests"]:
                package_results[package]["tests"][test_name] = {
                    "status": STATUS_PASS, "duration": 0.0, "output": []
                }
            t = package_results[package]["tests"][test_name]
            if action == "pass":
                t["status"] = STATUS_PASS
                t["duration"] = elapsed
            elif action == "fail":
                t["status"] = STATUS_FAIL
                t["duration"] = elapsed
            elif action == "skip":
                t["status"] = STATUS_SKIP
                t["duration"] = elapsed
            elif action == "output":
                t["output"].append(output)
        else:
            if action == "output":
                package_results[package]["output"].append(output)

    for package, data in package_results.items():
        for test_name, info in data["tests"].items():
            out_text = "".join(info["output"]).strip()
            msg = ""
            stack = ""
            if info["status"] in (STATUS_FAIL, STATUS_ERROR):
                lines = out_text.split("\n")
                msg = lines[0] if lines else ""
                stack = out_text
            report.add_case(TestCase(
                suite=package, name=test_name, status=info["status"],
                duration=info["duration"], message=msg, stacktrace=stack
            ))

    return report


def detect_format(filepath: str) -> str:
    ext = Path(filepath).suffix.lower()
    if ext == ".xml":
        return "junit"
    if ext == ".json":
        with open(filepath, "r", encoding="utf-8", errors="replace") as f:
            first_char = f.read(1).strip()
            f.seek(0)
            if first_char == "{":
                sample = f.read(4096)
                if '"tests"' in sample and '"nodeid"' in sample:
                    return "pytest"
                if '"suites"' in sample and '"stats"' in sample:
                    return "mocha"
                return "pytest"
            elif first_char == "[":
                return "pytest"
            else:
                return "go"
    if ext == ".txt" or ext == ".log":
        return "go"
    return "junit"


def parse_file(filepath: str) -> TestReport:
    fmt = detect_format(filepath)
    with open(filepath, "r", encoding="utf-8", errors="replace") as f:
        content = f.read()

    parsers = {
        "junit": _parse_junit,
        "pytest": _parse_pytest_json,
        "mocha": _parse_mocha_json,
        "go": _parse_go_test,
    }
    parser = parsers.get(fmt)
    if not parser:
        raise ValueError(f"Unknown format for {filepath}")
    report = parser(content, filepath)
    report.source_files.append(filepath)
    return report


# ============================================================================
# Merge
# ============================================================================

def merge_reports(reports: List[TestReport]) -> TestReport:
    merged = TestReport()
    seen: Dict[str, TestCase] = OrderedDict()

    for rep in reports:
        merged.source_files.extend(rep.source_files)
        if rep.timestamp and not merged.timestamp:
            merged.timestamp = rep.timestamp
        for case in rep.cases:
            seen[case.key] = case

    merged.cases = list(seen.values())
    if not merged.timestamp:
        merged.timestamp = datetime.now().isoformat()
    return merged


# ============================================================================
# History / Trend Analysis
# ============================================================================

@dataclass
class HistoryResult:
    runs: List[Tuple[str, TestReport]]
    pass_rates: List[float]
    new_failures: List[str]
    fixed: List[str]
    persistent_failures: List[str]
    flaky: List[str]


def analyze_history(reports: List[Tuple[str, TestReport]]) -> HistoryResult:
    runs = sorted(reports, key=lambda x: x[0])
    pass_rates = [r[1].pass_rate() for r in runs]

    if len(runs) < 2:
        return HistoryResult(
            runs=runs, pass_rates=pass_rates,
            new_failures=[], fixed=[], persistent_failures=[], flaky=[]
        )

    prev_cases = {c.key: c.status for c in runs[-2][1].cases}
    curr_cases = {c.key: c.status for c in runs[-1][1].cases}

    all_keys = set()
    status_history: Dict[str, List[str]] = {}
    for _, rep in runs:
        for c in rep.cases:
            all_keys.add(c.key)
            status_history.setdefault(c.key, []).append(c.status)

    new_failures = []
    fixed = []
    persistent_failures = []
    flaky = []

    for key in sorted(all_keys):
        hist = status_history.get(key, [])
        prev_s = prev_cases.get(key)
        curr_s = curr_cases.get(key)

        if prev_s in (STATUS_PASS, None) and curr_s == STATUS_FAIL:
            new_failures.append(key)
        elif prev_s == STATUS_FAIL and curr_s == STATUS_PASS:
            fixed.append(key)

        recent = hist[-3:] if len(hist) >= 3 else hist
        if all(s == STATUS_FAIL for s in recent) and len(recent) >= 2:
            persistent_failures.append(key)

        statuses = set(hist)
        if STATUS_PASS in statuses and (STATUS_FAIL in statuses or STATUS_ERROR in statuses):
            flaky.append(key)

    return HistoryResult(
        runs=runs, pass_rates=pass_rates,
        new_failures=new_failures, fixed=fixed,
        persistent_failures=persistent_failures, flaky=flaky
    )


def load_reports_from_dir(directory: str) -> List[Tuple[str, TestReport]]:
    results = []
    p = Path(directory)
    for f in sorted(p.iterdir()):
        if f.is_file() and f.suffix.lower() in (".xml", ".json", ".txt", ".log"):
            try:
                ts = datetime.fromtimestamp(f.stat().st_mtime).isoformat()
                rep = parse_file(str(f))
                results.append((ts, rep))
            except Exception:
                continue
    return sorted(results, key=lambda x: x[0])


# ============================================================================
# Compare
# ============================================================================

@dataclass
class CompareResult:
    report1: TestReport
    report2: TestReport
    new_passes: List[str]
    new_failures: List[str]
    fixed: List[str]
    regressions: List[str]
    summary: Dict[str, int]

    def commit_message(self) -> str:
        parts = []
        if self.new_failures:
            parts.append(f"❌ {len(self.new_failures)} new failures")
        if self.fixed:
            parts.append(f"✅ {len(self.fixed)} fixed")
        if self.regressions:
            parts.append(f"⚠️ {len(self.regressions)} regressions")
        if self.new_passes:
            parts.append(f"✨ {len(self.new_passes)} new passes")
        if not parts:
            parts.append("No changes")
        rate1 = self.report1.pass_rate()
        rate2 = self.report2.pass_rate()
        delta = rate2 - rate1
        sign = "+" if delta >= 0 else ""
        return f"Test Report: {', '.join(parts)} (pass rate: {rate1:.1f}% → {rate2:.1f}% {sign}{delta:.1f}%)"


def compare_reports(r1: TestReport, r2: TestReport) -> CompareResult:
    s1 = {c.key: c.status for c in r1.cases}
    s2 = {c.key: c.status for c in r2.cases}
    all_keys = set(s1.keys()) | set(s2.keys())

    new_passes = []
    new_failures = []
    fixed = []
    regressions = []

    for k in sorted(all_keys):
        st1 = s1.get(k)
        st2 = s2.get(k)
        if st1 is None and st2 == STATUS_PASS:
            new_passes.append(k)
        elif st1 is None and st2 == STATUS_FAIL:
            new_failures.append(k)
        elif st1 == STATUS_FAIL and st2 == STATUS_PASS:
            fixed.append(k)
        elif st1 == STATUS_PASS and st2 == STATUS_FAIL:
            regressions.append(k)

    summary = {
        "new_passes": len(new_passes), "new_failures": len(new_failures),
        "fixed": len(fixed), "regressions": len(regressions)
    }

    return CompareResult(
        report1=r1, report2=r2,
        new_passes=new_passes, new_failures=new_failures,
        fixed=fixed, regressions=regressions, summary=summary
    )


# ============================================================================
# Output
# ============================================================================

class Colors:
    GREEN = "\033[92m"
    RED = "\033[91m"
    YELLOW = "\033[93m"
    BLUE = "\033[94m"
    MAGENTA = "\033[95m"
    CYAN = "\033[96m"
    BOLD = "\033[1m"
    RESET = "\033[0m"


def _color_status(status: str) -> str:
    c = {STATUS_PASS: Colors.GREEN, STATUS_FAIL: Colors.RED,
         STATUS_SKIP: Colors.YELLOW, STATUS_ERROR: Colors.MAGENTA}
    return f"{c.get(status, '')}{status}{Colors.RESET}"


def _pad(s: str, width: int) -> str:
    clean = re.sub(r"\033\[[0-9;]*m", "", s)
    diff = width - len(clean)
    return s + " " * max(diff, 0)


def print_terminal_table(report: TestReport, title: str = "Test Report"):
    cols = {"Suite": 30, "Name": 40, "Status": 8, "Time(s)": 10, "Message": 50}
    header = " | ".join(_pad(k, v) for k, v in cols.items())
    sep = "-+-".join("-" * v for v in cols.values())

    print(f"\n{Colors.BOLD}{Colors.CYAN}{title}{Colors.RESET}")
    print("=" * len(sep))

    s = report.summary()
    print(f"Total: {s['total']}  {_color_status('pass')}: {s[STATUS_PASS]}  "
          f"{_color_status('fail')}: {s[STATUS_FAIL]}  "
          f"{_color_status('skip')}: {s[STATUS_SKIP]}  "
          f"{_color_status('error')}: {s[STATUS_ERROR]}  "
          f"Pass Rate: {Colors.BOLD}{report.pass_rate():.1f}%{Colors.RESET}")
    print(sep)
    print(header)
    print(sep)

    for c in sorted(report.cases, key=lambda x: (x.status != STATUS_FAIL, x.suite, x.name)):
        row = [
            _pad(c.suite[:cols['Suite']], cols['Suite']),
            _pad(c.name[:cols['Name']], cols['Name']),
            _pad(_color_status(c.status), cols['Status']),
            _pad(f"{c.duration:.3f}", cols['Time(s)']),
            _pad((c.message or c.stacktrace)[:cols['Message']].replace("\n", " "), cols['Message']),
        ]
        print(" | ".join(row))
    print(sep + "\n")


def to_json(report: TestReport, indent: int = 2) -> str:
    data = {
        "timestamp": report.timestamp,
        "source_files": report.source_files,
        "summary": report.summary(),
        "pass_rate": round(report.pass_rate(), 2),
        "cases": [c.to_dict() for c in report.cases],
    }
    return json.dumps(data, indent=indent, ensure_ascii=False)


def to_markdown(report: TestReport, title: str = "Test Report") -> str:
    s = report.summary()
    lines = [f"# {title}", ""]
    lines.append("## Summary")
    lines.append("")
    lines.append("| Metric | Count |")
    lines.append("|--------|-------|")
    lines.append(f"| Total | {s['total']} |")
    lines.append(f"| ✅ Pass | {s[STATUS_PASS]} |")
    lines.append(f"| ❌ Fail | {s[STATUS_FAIL]} |")
    lines.append(f"| ⚠️ Skip | {s[STATUS_SKIP]} |")
    lines.append(f"| 💥 Error | {s[STATUS_ERROR]} |")
    lines.append(f"| **Pass Rate** | **{report.pass_rate():.1f}%** |")
    lines.append("")
    lines.append("## Test Cases")
    lines.append("")
    lines.append("| Suite | Name | Status | Duration(s) | Message |")
    lines.append("|-------|------|--------|-------------|---------|")

    icon_map = {STATUS_PASS: "✅", STATUS_FAIL: "❌", STATUS_SKIP: "⚠️", STATUS_ERROR: "💥"}
    for c in sorted(report.cases, key=lambda x: (x.status != STATUS_FAIL, x.suite, x.name)):
        msg = (c.message or "").replace("|", "\\|").replace("\n", " ")
        lines.append(f"| {c.suite} | {c.name} | {icon_map.get(c.status, '')} {c.status} | {c.duration:.3f} | {msg[:100]} |")

    fails = [c for c in report.cases if c.status in (STATUS_FAIL, STATUS_ERROR)]
    if fails:
        lines.append("")
        lines.append("## Failures")
        lines.append("")
        for c in fails:
            lines.append(f"### ❌ {c.suite} :: {c.name}")
            lines.append("")
            if c.message:
                lines.append(f"**Message**: {c.message}")
                lines.append("")
            if c.stacktrace:
                lines.append("```")
                lines.append(c.stacktrace)
                lines.append("```")
            lines.append("")

    return "\n".join(lines)


def to_html(report: TestReport, title: str = "Test Report") -> str:
    s = report.summary()
    icon_map = {STATUS_PASS: "✅", STATUS_FAIL: "❌", STATUS_SKIP: "⚠️", STATUS_ERROR: "💥"}
    status_color = {STATUS_PASS: "#22c55e", STATUS_FAIL: "#ef4444", STATUS_SKIP: "#eab308", STATUS_ERROR: "#a855f7"}

    cases_rows = ""
    for c in sorted(report.cases, key=lambda x: (x.status != STATUS_FAIL, x.suite, x.name)):
        color = status_color.get(c.status, "#888")
        msg = html.escape((c.message or "").replace("\n", " ")[:120])
        stack_id = f"stack-{abs(hash(c.key))}"
        stack_html = ""
        if c.stacktrace or c.message:
            stack_content = html.escape(c.stacktrace or c.message)
            stack_html = f"""
            <tr class="stack-row" id="{stack_id}-row" style="display:none;">
                <td colspan="5" style="background:#1e1e2e;padding:12px;">
                    <pre style="margin:0;color:#f8f8f2;white-space:pre-wrap;word-break:break-all;">{stack_content}</pre>
                </td>
            </tr>
            """
        expand_btn = ""
        if c.stacktrace or c.message:
            expand_btn = f' <button onclick="toggleStack(\'{stack_id}\')" style="font-size:11px;padding:2px 6px;">📋</button>'
        cases_rows += f"""
        <tr>
            <td>{html.escape(c.suite)}</td>
            <td>{html.escape(c.name)}{expand_btn}</td>
            <td><span style="color:{color};font-weight:bold;">{icon_map.get(c.status,'')} {c.status}</span></td>
            <td>{c.duration:.3f}</td>
            <td style="color:#aaa;">{msg}</td>
        </tr>
        {stack_html}
        """

    fails_html = ""
    fails = [c for c in report.cases if c.status in (STATUS_FAIL, STATUS_ERROR)]
    if fails:
        items = ""
        for c in fails:
            detail = html.escape(c.stacktrace or c.message or "No details")
            items += f"""
            <details style="margin:6px 0;padding:10px;background:#1e1e2e;border-radius:6px;">
                <summary style="cursor:pointer;color:#ef4444;font-weight:bold;">❌ {html.escape(c.suite)} :: {html.escape(c.name)}</summary>
                <pre style="margin:10px 0 0;padding:10px;background:#0f0f1a;border-radius:4px;color:#f8f8f2;white-space:pre-wrap;word-break:break-all;">{detail}</pre>
            </details>
            """
        fails_html = f"""
        <div class="card">
            <h2 style="margin-top:0;color:#ef4444;">💥 Failures ({len(fails)})</h2>
            {items}
        </div>
        """

    total = s["total"] or 1
    pass_pct = s[STATUS_PASS] / total * 100
    fail_pct = s[STATUS_FAIL] / total * 100
    skip_pct = s[STATUS_SKIP] / total * 100
    err_pct = s[STATUS_ERROR] / total * 100

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1.0">
<title>{html.escape(title)}</title>
<style>
    * {{ box-sizing: border-box; }}
    body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; margin: 0; padding: 20px; background: #0f0f1a; color: #e4e4e7; }}
    .container {{ max-width: 1200px; margin: 0 auto; }}
    h1 {{ color: #fff; border-bottom: 2px solid #3b82f6; padding-bottom: 10px; }}
    .cards {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(160px, 1fr)); gap: 12px; margin: 20px 0; }}
    .card {{ background: #1e1e2e; border-radius: 10px; padding: 16px; margin: 16px 0; box-shadow: 0 2px 8px rgba(0,0,0,0.3); }}
    .stat-card {{ background: #1e1e2e; border-radius: 10px; padding: 16px; text-align: center; box-shadow: 0 2px 8px rgba(0,0,0,0.3); }}
    .stat-card .num {{ font-size: 32px; font-weight: bold; margin: 6px 0; }}
    .stat-card .label {{ color: #a1a1aa; font-size: 13px; }}
    .pass {{ color: #22c55e; }} .fail {{ color: #ef4444; }} .skip {{ color: #eab308; }} .error {{ color: #a855f7; }} .total {{ color: #3b82f6; }} .rate {{ color: #06b6d4; }}
    .chart-wrap {{ display: flex; justify-content: center; align-items: center; gap: 40px; flex-wrap: wrap; }}
    .pie-legend {{ display: flex; flex-direction: column; gap: 8px; }}
    .legend-item {{ display: flex; align-items: center; gap: 8px; }}
    .legend-dot {{ width: 14px; height: 14px; border-radius: 3px; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
    th, td {{ text-align: left; padding: 8px 10px; border-bottom: 1px solid #2a2a3a; }}
    th {{ background: #2a2a3a; color: #fff; position: sticky; top: 0; }}
    tr:hover {{ background: #252536; }}
    .stack-row td {{ padding: 0; }}
    button {{ background: #3b82f6; color: white; border: none; border-radius: 4px; cursor: pointer; }}
    button:hover {{ background: #2563eb; }}
    summary:focus {{ outline: none; }}
</style>
</head>
<body>
<div class="container">
    <h1>📊 {html.escape(title)}</h1>
    <p style="color:#a1a1aa;">Generated: {html.escape(report.timestamp or datetime.now().isoformat())}</p>

    <div class="cards">
        <div class="stat-card"><div class="label">Total</div><div class="num total">{s['total']}</div></div>
        <div class="stat-card"><div class="label">✅ Pass</div><div class="num pass">{s[STATUS_PASS]}</div></div>
        <div class="stat-card"><div class="label">❌ Fail</div><div class="num fail">{s[STATUS_FAIL]}</div></div>
        <div class="stat-card"><div class="label">⚠️ Skip</div><div class="num skip">{s[STATUS_SKIP]}</div></div>
        <div class="stat-card"><div class="label">💥 Error</div><div class="num error">{s[STATUS_ERROR]}</div></div>
        <div class="stat-card"><div class="label">Pass Rate</div><div class="num rate">{report.pass_rate():.1f}%</div></div>
    </div>

    <div class="card">
        <h2 style="margin-top:0;">🥧 Distribution</h2>
        <div class="chart-wrap">
            <svg width="200" height="200" viewBox="0 0 42 42">
                <circle cx="21" cy="21" r="15.915" fill="transparent" stroke="#22c55e" stroke-width="8" stroke-dasharray="{pass_pct} 100" stroke-dashoffset="0" />
                <circle cx="21" cy="21" r="15.915" fill="transparent" stroke="#ef4444" stroke-width="8" stroke-dasharray="{fail_pct} 100" stroke-dashoffset="-{pass_pct}" />
                <circle cx="21" cy="21" r="15.915" fill="transparent" stroke="#eab308" stroke-width="8" stroke-dasharray="{skip_pct} 100" stroke-dashoffset="-{pass_pct + fail_pct}" />
                <circle cx="21" cy="21" r="15.915" fill="transparent" stroke="#a855f7" stroke-width="8" stroke-dasharray="{err_pct} 100" stroke-dashoffset="-{pass_pct + fail_pct + skip_pct}" />
                <text x="21" y="20" text-anchor="middle" font-size="6" fill="#fff" font-weight="bold">{report.pass_rate():.1f}%</text>
                <text x="21" y="26" text-anchor="middle" font-size="3" fill="#a1a1aa">Pass Rate</text>
            </svg>
            <div class="pie-legend">
                <div class="legend-item"><div class="legend-dot" style="background:#22c55e;"></div> Pass ({s[STATUS_PASS]}) — {pass_pct:.1f}%</div>
                <div class="legend-item"><div class="legend-dot" style="background:#ef4444;"></div> Fail ({s[STATUS_FAIL]}) — {fail_pct:.1f}%</div>
                <div class="legend-item"><div class="legend-dot" style="background:#eab308;"></div> Skip ({s[STATUS_SKIP]}) — {skip_pct:.1f}%</div>
                <div class="legend-item"><div class="legend-dot" style="background:#a855f7;"></div> Error ({s[STATUS_ERROR]}) — {err_pct:.1f}%</div>
            </div>
        </div>
    </div>

    {fails_html}

    <div class="card">
        <h2 style="margin-top:0;">📋 All Test Cases ({s['total']})</h2>
        <div style="overflow-x:auto;">
        <table>
            <thead>
                <tr><th>Suite</th><th>Name</th><th>Status</th><th>Duration(s)</th><th>Message</th></tr>
            </thead>
            <tbody>
                {cases_rows}
            </tbody>
        </table>
        </div>
    </div>
</div>
<script>
function toggleStack(id) {{
    const row = document.getElementById(id + '-row');
    if (row) row.style.display = row.style.display === 'none' ? '' : 'none';
}}
</script>
</body>
</html>"""


# ============================================================================
# Alerting
# ============================================================================

@dataclass
class AlertConfig:
    min_pass_rate: Optional[float] = None
    max_new_failures: Optional[int] = None
    critical_cases: List[str] = field(default_factory=list)
    webhook_url: Optional[str] = None


def check_alerts(report: TestReport, history: Optional[HistoryResult], config: AlertConfig) -> List[str]:
    alerts = []
    rate = report.pass_rate()

    if config.min_pass_rate is not None and rate < config.min_pass_rate:
        alerts.append(f"[ALERT] Pass rate {rate:.1f}% is below threshold {config.min_pass_rate}%")

    if history and config.max_new_failures is not None:
        nf = len(history.new_failures)
        if nf > config.max_new_failures:
            alerts.append(f"[ALERT] {nf} new failures exceed threshold {config.max_new_failures}")

    for case in report.cases:
        if case.key in config.critical_cases and case.status != STATUS_PASS:
            alerts.append(f"[ALERT] Critical test FAILED: {case.key} (status: {case.status})")

    return alerts


def send_webhook(url: str, payload: Dict[str, Any]):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url, data=data,
        headers={"Content-Type": "application/json", "User-Agent": "testreport-cli"}
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, resp.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, urllib.error.HTTPError) as e:
        return 0, str(e)


# ============================================================================
# Output Writer
# ============================================================================

def write_output(report: TestReport, output_path: Optional[str], fmt: str,
                 history: Optional[HistoryResult] = None,
                 compare: Optional[CompareResult] = None):
    fmt = fmt.lower()

    if output_path:
        ext = Path(output_path).suffix.lower()
        if ext in (".html", ".htm"):
            fmt = "html"
        elif ext == ".md" or ext == ".markdown":
            fmt = "markdown"
        elif ext == ".json":
            fmt = "json"

    if fmt == "terminal" or fmt == "console":
        print_terminal_table(report)
        if history:
            print("\n📈 Trend Analysis")
            print("-" * 50)
            print(f"Pass rate trend: {' → '.join(f'{r:.1f}%' for r in history.pass_rates)}")
            if history.new_failures:
                print(f"\n❌ New failures ({len(history.new_failures)}):")
                for k in history.new_failures:
                    print(f"   - {k}")
            if history.fixed:
                print(f"\n✅ Fixed ({len(history.fixed)}):")
                for k in history.fixed:
                    print(f"   - {k}")
            if history.persistent_failures:
                print(f"\n💀 Persistent failures ({len(history.persistent_failures)}):")
                for k in history.persistent_failures:
                    print(f"   - {k}")
            if history.flaky:
                print(f"\n🎲 Flaky tests ({len(history.flaky)}):")
                for k in history.flaky:
                    print(f"   - {k}")
        if compare:
            print("\n🔍 Compare Result")
            print("-" * 50)
            print(compare.commit_message())
            if compare.regressions:
                print(f"\n⚠️ Regressions ({len(compare.regressions)}):")
                for k in compare.regressions:
                    print(f"   - {k}")
            if compare.fixed:
                print(f"\n✅ Fixed ({len(compare.fixed)}):")
                for k in compare.fixed:
                    print(f"   - {k}")
        return

    content = ""
    if fmt == "json":
        data = {"report": json.loads(to_json(report))}
        if history:
            data["history"] = {
                "pass_rates": history.pass_rates,
                "new_failures": history.new_failures,
                "fixed": history.fixed,
                "persistent_failures": history.persistent_failures,
                "flaky": history.flaky,
            }
        if compare:
            data["compare"] = {
                "new_passes": compare.new_passes,
                "new_failures": compare.new_failures,
                "fixed": compare.fixed,
                "regressions": compare.regressions,
                "summary": compare.summary,
                "commit_message": compare.commit_message(),
            }
        content = json.dumps(data, indent=2, ensure_ascii=False)
    elif fmt == "markdown" or fmt == "md":
        md_lines = [to_markdown(report)]
        if history:
            md_lines.append("")
            md_lines.append("## Trend Analysis")
            md_lines.append("")
            md_lines.append(f"Pass rate trend: {' → '.join(f'{r:.1f}%' for r in history.pass_rates)}")
            md_lines.append("")
            if history.new_failures:
                md_lines.append(f"### ❌ New Failures ({len(history.new_failures)})")
                md_lines.append("")
                for k in history.new_failures:
                    md_lines.append(f"- {k}")
                md_lines.append("")
            if history.fixed:
                md_lines.append(f"### ✅ Fixed ({len(history.fixed)})")
                md_lines.append("")
                for k in history.fixed:
                    md_lines.append(f"- {k}")
                md_lines.append("")
            if history.flaky:
                md_lines.append(f"### 🎲 Flaky Tests ({len(history.flaky)})")
                md_lines.append("")
                for k in history.flaky:
                    md_lines.append(f"- {k}")
                md_lines.append("")
        if compare:
            md_lines.append("")
            md_lines.append("## Compare Result")
            md_lines.append("")
            md_lines.append(f"> {compare.commit_message()}")
            md_lines.append("")
            if compare.regressions:
                md_lines.append(f"### ⚠️ Regressions ({len(compare.regressions)})")
                md_lines.append("")
                for k in compare.regressions:
                    md_lines.append(f"- **{k}**")
                md_lines.append("")
            if compare.fixed:
                md_lines.append(f"### ✅ Fixed ({len(compare.fixed)})")
                md_lines.append("")
                for k in compare.fixed:
                    md_lines.append(f"- {k}")
                md_lines.append("")
        content = "\n".join(md_lines)
    elif fmt == "html":
        content = to_html(report)
    else:
        content = to_json(report)

    if output_path:
        with open(output_path, "w", encoding="utf-8") as f:
            f.write(content)
        print(f"✅ Output written to {output_path}", file=sys.stderr)
    else:
        print(content)


# ============================================================================
# CLI
# ============================================================================

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="testreport",
        description="Multi-format test report parser, merger and analyzer"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # merge
    p_merge = sub.add_parser("merge", help="Merge multiple report files")
    p_merge.add_argument("reports", nargs="+", help="Report files to merge")
    p_merge.add_argument("-o", "--output", help="Output file path (format by extension)")
    p_merge.add_argument("-f", "--format", default="terminal",
                         choices=["terminal", "html", "markdown", "json"],
                         help="Output format")
    p_merge.add_argument("--min-pass-rate", type=float, help="Alert if pass rate < X%%")
    p_merge.add_argument("--max-new-failures", type=int, help="Alert if new failures > N")
    p_merge.add_argument("--critical", action="append", default=[], help="Critical test key (suite::name), repeatable")
    p_merge.add_argument("--webhook", help="Webhook URL to POST alerts and summary")

    # history
    p_hist = sub.add_parser("history", help="Analyze execution history from directory")
    p_hist.add_argument("directory", help="Directory containing report files")
    p_hist.add_argument("-o", "--output", help="Output file path")
    p_hist.add_argument("-f", "--format", default="terminal",
                        choices=["terminal", "html", "markdown", "json"])
    p_hist.add_argument("--min-pass-rate", type=float, help="Alert if pass rate < X%%")
    p_hist.add_argument("--max-new-failures", type=int, help="Alert if new failures > N")
    p_hist.add_argument("--critical", action="append", default=[])
    p_hist.add_argument("--webhook", help="Webhook URL")

    # compare
    p_cmp = sub.add_parser("compare", help="Compare two report runs")
    p_cmp.add_argument("report1", help="First (baseline) report file")
    p_cmp.add_argument("report2", help="Second (current) report file")
    p_cmp.add_argument("-o", "--output", help="Output file path")
    p_cmp.add_argument("-f", "--format", default="terminal",
                        choices=["terminal", "html", "markdown", "json"])
    p_cmp.add_argument("--min-pass-rate", type=float, help="Alert if pass rate < X%%")
    p_cmp.add_argument("--max-new-failures", type=int, help="Alert if new failures > N")
    p_cmp.add_argument("--critical", action="append", default=[])
    p_cmp.add_argument("--webhook", help="Webhook URL")

    return parser


def _alert_config_from_args(args) -> AlertConfig:
    return AlertConfig(
        min_pass_rate=getattr(args, "min_pass_rate", None),
        max_new_failures=getattr(args, "max_new_failures", None),
        critical_cases=getattr(args, "critical", []) or [],
        webhook_url=getattr(args, "webhook", None),
    )


def _handle_alerts(alerts: List[str], config: AlertConfig,
                   report: TestReport,
                   history: Optional[HistoryResult] = None,
                   compare: Optional[CompareResult] = None) -> int:
    exit_code = 0
    for a in alerts:
        print(f"{Colors.RED}{a}{Colors.RESET}", file=sys.stderr)
    if alerts:
        exit_code = 1

    if config.webhook_url:
        payload = {
            "alerts": alerts,
            "summary": report.summary(),
            "pass_rate": report.pass_rate(),
            "timestamp": report.timestamp,
            "source_files": report.source_files,
        }
        if history:
            payload["history"] = {
                "pass_rates": history.pass_rates,
                "new_failures": history.new_failures,
                "fixed": history.fixed,
                "flaky": history.flaky,
            }
        if compare:
            payload["compare"] = {
                "regressions": compare.regressions,
                "fixed": compare.fixed,
                "commit_message": compare.commit_message(),
            }
        status, body = send_webhook(config.webhook_url, payload)
        print(f"Webhook POST → {config.webhook_url}: status={status}", file=sys.stderr)

    return exit_code


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    alert_cfg = _alert_config_from_args(args)

    history_result = None
    compare_result = None
    final_report: Optional[TestReport] = None

    try:
        if args.command == "merge":
            reports = [parse_file(p) for p in args.reports]
            final_report = merge_reports(reports)

        elif args.command == "history":
            runs = load_reports_from_dir(args.directory)
            if not runs:
                print(f"Error: No report files found in {args.directory}", file=sys.stderr)
                return 1
            final_report = runs[-1][1]
            history_result = analyze_history(runs)

        elif args.command == "compare":
            r1 = parse_file(args.report1)
            r2 = parse_file(args.report2)
            final_report = r2
            compare_result = compare_reports(r1, r2)

    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1

    if final_report is None:
        return 1

    alerts = check_alerts(final_report, history_result, alert_cfg)
    exit_code = _handle_alerts(alerts, alert_cfg, final_report, history_result, compare_result)

    write_output(final_report, args.output, args.format, history_result, compare_result)

    return exit_code


if __name__ == "__main__":
    sys.exit(main())
