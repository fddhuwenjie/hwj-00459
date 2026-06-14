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
    covered_files: List[str] = field(default_factory=list)

    @property
    def key(self) -> str:
        return f"{self.suite}::{self.name}"

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class FileCoverage:
    filename: str
    lines_total: int = 0
    lines_covered: int = 0
    branches_total: int = 0
    branches_covered: int = 0
    functions_total: int = 0
    functions_covered: int = 0

    @property
    def line_rate(self) -> float:
        return self.lines_covered / self.lines_total * 100 if self.lines_total > 0 else 100.0

    @property
    def branch_rate(self) -> float:
        return self.branches_covered / self.branches_total * 100 if self.branches_total > 0 else 100.0

    @property
    def function_rate(self) -> float:
        return self.functions_covered / self.functions_total * 100 if self.functions_total > 0 else 100.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "filename": self.filename,
            "lines_total": self.lines_total,
            "lines_covered": self.lines_covered,
            "branches_total": self.branches_total,
            "branches_covered": self.branches_covered,
            "functions_total": self.functions_total,
            "functions_covered": self.functions_covered,
            "line_rate": round(self.line_rate, 2),
            "branch_rate": round(self.branch_rate, 2),
            "function_rate": round(self.function_rate, 2),
        }


@dataclass
class CoverageReport:
    files: Dict[str, FileCoverage] = field(default_factory=dict)
    source_file: str = ""

    def add_file(self, fc: FileCoverage):
        self.files[fc.filename] = fc

    @property
    def total_lines(self) -> int:
        return sum(f.lines_total for f in self.files.values())

    @property
    def covered_lines(self) -> int:
        return sum(f.lines_covered for f in self.files.values())

    @property
    def total_branches(self) -> int:
        return sum(f.branches_total for f in self.files.values())

    @property
    def covered_branches(self) -> int:
        return sum(f.branches_covered for f in self.files.values())

    @property
    def total_functions(self) -> int:
        return sum(f.functions_total for f in self.files.values())

    @property
    def covered_functions(self) -> int:
        return sum(f.functions_covered for f in self.files.values())

    @property
    def line_coverage(self) -> float:
        return self.covered_lines / self.total_lines * 100 if self.total_lines > 0 else 100.0

    @property
    def branch_coverage(self) -> float:
        return self.covered_branches / self.total_branches * 100 if self.total_branches > 0 else 100.0

    @property
    def function_coverage(self) -> float:
        return self.covered_functions / self.total_functions * 100 if self.total_functions > 0 else 100.0

    def summary(self) -> Dict[str, Any]:
        return {
            "line_coverage": round(self.line_coverage, 2),
            "branch_coverage": round(self.branch_coverage, 2),
            "function_coverage": round(self.function_coverage, 2),
            "total_lines": self.total_lines,
            "covered_lines": self.covered_lines,
            "total_branches": self.total_branches,
            "covered_branches": self.covered_branches,
            "total_functions": self.total_functions,
            "covered_functions": self.covered_functions,
            "files_count": len(self.files),
        }

    def to_dict(self) -> Dict[str, Any]:
        return {
            "source_file": self.source_file,
            "summary": self.summary(),
            "files": {k: v.to_dict() for k, v in self.files.items()},
        }


@dataclass
class TestReport:
    cases: List[TestCase] = field(default_factory=list)
    timestamp: Optional[str] = None
    source_files: List[str] = field(default_factory=list)
    coverage: Optional[CoverageReport] = None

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


@dataclass
class PerfResult:
    slow_tests: List[TestCase]
    top10_by_suite: Dict[str, List[TestCase]]
    regressions: List[Tuple[str, float, float]]
    histogram: Dict[str, int]
    avg_duration: float
    std_duration: float
    threshold: float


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


# ============================================================================
# Coverage Parsers
# ============================================================================

def _parse_istanbul_json(content: str, source_file: str = "") -> CoverageReport:
    report = CoverageReport(source_file=source_file)
    try:
        data = json.loads(content)
    except json.JSONDecodeError as e:
        raise ValueError(f"Invalid istanbul JSON in {source_file}: {e}")

    for filename, file_data in data.items():
        if not isinstance(file_data, dict):
            continue
        fc = FileCoverage(filename=filename)

        s = file_data.get("s", {})
        statement_map = file_data.get("statementMap", {})
        fc.lines_total = len(statement_map)
        fc.lines_covered = sum(1 for v in s.values() if v > 0)

        b = file_data.get("b", {})
        branch_map = file_data.get("branchMap", {})
        fc.branches_total = len(branch_map)
        fc.branches_covered = sum(1 for v in b.values() if isinstance(v, list) and all(x > 0 for x in v))

        f = file_data.get("f", {})
        fn_map = file_data.get("fnMap", {})
        fc.functions_total = len(fn_map)
        fc.functions_covered = sum(1 for v in f.values() if v > 0)

        report.add_file(fc)

    return report


def _parse_coverage_xml(content: str, source_file: str = "") -> CoverageReport:
    report = CoverageReport(source_file=source_file)
    try:
        root = ET.fromstring(content)
    except ET.ParseError as e:
        raise ValueError(f"Invalid coverage XML in {source_file}: {e}")

    for cls in root.iter("class"):
        filename = cls.get("filename", "")
        if not filename:
            continue
        fc = FileCoverage(filename=filename)

        lines = cls.findall("lines/line")
        fc.lines_total = len(lines)
        fc.lines_covered = sum(1 for l in lines if l.get("hits", "0") != "0")

        branches = [l for l in lines if l.get("branch") == "true"]
        fc.branches_total = len(branches)
        for b in branches:
            cc = b.get("condition-coverage", "")
            match = re.search(r"(\d+)/(\d+)", cc)
            if match:
                covered = int(match.group(1))
                total = int(match.group(2))
                if covered == total:
                    fc.branches_covered += 1

        methods = cls.findall("methods/method")
        fc.functions_total = len(methods)
        fc.functions_covered = sum(1 for m in methods if m.find("lines/line") is not None and m.find("lines/line").get("hits", "0") != "0")

        report.add_file(fc)

    return report


def detect_coverage_format(filepath: str) -> str:
    ext = Path(filepath).suffix.lower()
    if ext == ".json":
        with open(filepath, "r", encoding="utf-8", errors="replace") as f:
            sample = f.read(4096)
            if '"statementMap"' in sample or '"fnMap"' in sample:
                return "istanbul"
        return "istanbul"
    if ext == ".xml":
        with open(filepath, "r", encoding="utf-8", errors="replace") as f:
            sample = f.read(4096)
            if "<coverage" in sample and 'line-rate' in sample:
                return "coverage"
        return "coverage"
    raise ValueError(f"Unknown coverage format for {filepath}")


def parse_coverage_file(filepath: str) -> CoverageReport:
    fmt = detect_coverage_format(filepath)
    with open(filepath, "r", encoding="utf-8", errors="replace") as f:
        content = f.read()

    parsers = {
        "istanbul": _parse_istanbul_json,
        "coverage": _parse_coverage_xml,
    }
    parser = parsers.get(fmt)
    if not parser:
        raise ValueError(f"Unknown coverage format for {filepath}")
    return parser(content, filepath)


def detect_format(filepath: str) -> str:
    ext = Path(filepath).suffix.lower()
    if ext == ".xml":
        with open(filepath, "r", encoding="utf-8", errors="replace") as f:
            sample = f.read(4096)
            if "<coverage" in sample and 'line-rate' in sample:
                return "coverage_xml"
        return "junit"
    if ext == ".json":
        with open(filepath, "r", encoding="utf-8", errors="replace") as f:
            first_char = f.read(1).strip()
            f.seek(0)
            if first_char == "{":
                sample = f.read(4096)
                if '"statementMap"' in sample or '"fnMap"' in sample:
                    return "istanbul"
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


def associate_coverage_with_tests(report: TestReport, coverage: CoverageReport):
    for case in report.cases:
        covered = []
        for filename in coverage.files.keys():
            fname = filename.replace("\\", "/")
            suite_key = case.suite.replace("\\", "/").replace(".", "/")
            if suite_key in fname or fname in suite_key:
                if filename not in covered:
                    covered.append(filename)
                continue
            name_parts = case.name.replace("_", " ").replace("::", " ").split()
            if any(part.lower() in fname.lower() for part in name_parts if len(part) > 3):
                if filename not in covered:
                    covered.append(filename)
                continue
        if len(covered) == 0 and len(coverage.files) < 20:
            covered = list(coverage.files.keys())
        case.covered_files = covered
    report.coverage = coverage


# ============================================================================
# Merge
# ============================================================================

def merge_reports(reports: List[TestReport]) -> TestReport:
    merged = TestReport()
    seen: Dict[str, TestCase] = OrderedDict()
    coverage_reports: List[CoverageReport] = []

    for rep in reports:
        merged.source_files.extend(rep.source_files)
        if rep.timestamp and not merged.timestamp:
            merged.timestamp = rep.timestamp
        if rep.coverage:
            coverage_reports.append(rep.coverage)
        for case in rep.cases:
            if case.key in seen:
                existing = seen[case.key]
                existing.covered_files = list(set(existing.covered_files + case.covered_files))
            else:
                seen[case.key] = case

    merged.cases = list(seen.values())

    if coverage_reports:
        merged_coverage = CoverageReport()
        for cr in coverage_reports:
            for fname, fc in cr.files.items():
                if fname in merged_coverage.files:
                    existing = merged_coverage.files[fname]
                    existing.lines_covered = max(existing.lines_covered, fc.lines_covered)
                    existing.branches_covered = max(existing.branches_covered, fc.branches_covered)
                    existing.functions_covered = max(existing.functions_covered, fc.functions_covered)
                else:
                    merged_coverage.add_file(fc)
            merged_coverage.source_file = cr.source_file
        merged.coverage = merged_coverage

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
# Performance Analysis
# ============================================================================

def _calc_std(values: List[float], mean: float) -> float:
    if len(values) < 2:
        return 0.0
    variance = sum((v - mean) ** 2 for v in values) / (len(values) - 1)
    return variance ** 0.5


def analyze_performance(report: TestReport, baseline_report: Optional[TestReport] = None) -> PerfResult:
    durations = [c.duration for c in report.cases if c.duration > 0]
    if not durations:
        return PerfResult(
            slow_tests=[], top10_by_suite={}, regressions=[],
            histogram={}, avg_duration=0.0, std_duration=0.0, threshold=0.0
        )

    avg = sum(durations) / len(durations)
    std = _calc_std(durations, avg)
    threshold = avg + 3 * std

    slow_tests = [c for c in report.cases if c.duration > threshold]

    top10_by_suite: Dict[str, List[TestCase]] = {}
    by_suite: Dict[str, List[TestCase]] = {}
    for c in report.cases:
        by_suite.setdefault(c.suite, []).append(c)
    for suite, cases in by_suite.items():
        sorted_cases = sorted(cases, key=lambda x: -x.duration)[:10]
        top10_by_suite[suite] = sorted_cases

    regressions: List[Tuple[str, float, float]] = []
    if baseline_report:
        baseline_durations = {c.key: c.duration for c in baseline_report.cases}
        for c in report.cases:
            if c.key in baseline_durations and baseline_durations[c.key] > 0:
                old = baseline_durations[c.key]
                new = c.duration
                if new > old * 1.5 and (new - old) > 0.01:
                    regressions.append((c.key, old, new))
        regressions.sort(key=lambda x: -(x[2] - x[1]))

    histogram: Dict[str, int] = {}
    if durations:
        max_d = max(durations)
        if max_d > 0:
            bucket_count = 10
            bucket_size = max_d / bucket_count if bucket_count > 0 else 0.1
            for d in durations:
                if bucket_size > 0:
                    bucket_idx = min(int(d / bucket_size), bucket_count - 1)
                    start = bucket_idx * bucket_size
                    end = (bucket_idx + 1) * bucket_size
                    bucket = f"{start:.3f}-{end:.3f}s"
                    histogram[bucket] = histogram.get(bucket, 0) + 1

    return PerfResult(
        slow_tests=slow_tests,
        top10_by_suite=top10_by_suite,
        regressions=regressions,
        histogram=histogram,
        avg_duration=avg,
        std_duration=std,
        threshold=threshold
    )


def print_ascii_histogram(histogram: Dict[str, int], title: str = "Duration Distribution"):
    if not histogram:
        return
    max_count = max(histogram.values())
    print(f"\n{Colors.BOLD}{Colors.CYAN}{title}{Colors.RESET}")
    print("-" * 60)
    for bucket in sorted(histogram.keys()):
        count = histogram[bucket]
        bar = "█" * int(count / max_count * 30) if max_count > 0 else ""
        print(f"  {bucket:<20} | {bar} {count}")
    print("-" * 60)


def print_perf_report(perf: PerfResult, report: TestReport):
    print(f"\n{Colors.BOLD}{Colors.CYAN}⚡ Performance Analysis{Colors.RESET}")
    print("=" * 60)
    print(f"  Avg duration:   {perf.avg_duration:.3f}s")
    print(f"  Std deviation:  {perf.std_duration:.3f}s")
    print(f"  Slow threshold: {perf.threshold:.3f}s (avg + 3σ)")
    print(f"  Slow tests:     {len(perf.slow_tests)}")

    if perf.slow_tests:
        print(f"\n{Colors.RED}🐌 Slow Tests (threshold: {perf.threshold:.3f}s){Colors.RESET}")
        print("-" * 60)
        for t in sorted(perf.slow_tests, key=lambda x: -x.duration)[:10]:
            print(f"  {t.key:<50} {t.duration:.3f}s")

    if perf.regressions:
        print(f"\n{Colors.RED}⚠️  Performance Regressions (>50% slower){Colors.RESET}")
        print("-" * 60)
        for key, old, new in perf.regressions[:10]:
            pct = (new - old) / old * 100 if old > 0 else 0
            print(f"  {key:<40} {old:.3f}s → {new:.3f}s (+{pct:.0f}%)")

    print(f"\n{Colors.BOLD}📊 TOP 10 by Suite{Colors.RESET}")
    print("-" * 60)
    for suite in sorted(perf.top10_by_suite.keys()):
        cases = perf.top10_by_suite[suite]
        if cases:
            print(f"\n  {Colors.BOLD}{suite}{Colors.RESET}")
            for c in cases[:5]:
                print(f"    {c.name:<45} {c.duration:.3f}s")

    print_ascii_histogram(perf.histogram)


# ============================================================================
# Template Engine (Jinja2-style, self-contained)
# ============================================================================

class TemplateEngine:
    def __init__(self):
        pass

    def _get_attr(self, obj: Any, path: str) -> Any:
        parts = path.split(".")
        current = obj
        for part in parts:
            if isinstance(current, dict):
                current = current.get(part)
            elif hasattr(current, part):
                current = getattr(current, part)
            elif part.isdigit() and isinstance(current, list):
                current = current[int(part)]
            else:
                return None
            if current is None:
                return None
        return current

    def _eval_expr(self, expr: str, context: Dict[str, Any]) -> Any:
        expr = expr.strip()
        if expr.startswith("'") and expr.endswith("'"):
            return expr[1:-1]
        if expr.startswith('"') and expr.endswith('"'):
            return expr[1:-1]
        try:
            return int(expr)
        except ValueError:
            pass
        try:
            return float(expr)
        except ValueError:
            pass
        if expr == "True":
            return True
        if expr == "False":
            return False
        if expr == "None":
            return None
        if " and " in expr:
            parts = expr.split(" and ", 1)
            return self._eval_expr(parts[0], context) and self._eval_expr(parts[1], context)
        if " or " in expr:
            parts = expr.split(" or ", 1)
            return self._eval_expr(parts[0], context) or self._eval_expr(parts[1], context)
        if " == " in expr:
            parts = expr.split(" == ", 1)
            return self._eval_expr(parts[0], context) == self._eval_expr(parts[1], context)
        if " != " in expr:
            parts = expr.split(" != ", 1)
            return self._eval_expr(parts[0], context) != self._eval_expr(parts[1], context)
        if " > " in expr:
            parts = expr.split(" > ", 1)
            return self._eval_expr(parts[0], context) > self._eval_expr(parts[1], context)
        if " < " in expr:
            parts = expr.split(" < ", 1)
            return self._eval_expr(parts[0], context) < self._eval_expr(parts[1], context)
        if " >= " in expr:
            parts = expr.split(" >= ", 1)
            return self._eval_expr(parts[0], context) >= self._eval_expr(parts[1], context)
        if " <= " in expr:
            parts = expr.split(" <= ", 1)
            return self._eval_expr(parts[0], context) <= self._eval_expr(parts[1], context)
        if expr.startswith("not "):
            return not self._eval_expr(expr[4:], context)
        return self._get_attr(context, expr)

    def _render_variable(self, var_str: str, context: Dict[str, Any]) -> str:
        var_name = var_str.strip()
        value = self._eval_expr(var_name, context)
        if value is None:
            return ""
        return str(value)

    def _parse_template(self, template: str) -> List[Tuple[str, str]]:
        tokens = []
        i = 0
        while i < len(template):
            if template[i:i+2] == "{{":
                end = template.find("}}", i)
                if end == -1:
                    tokens.append(("text", template[i:]))
                    break
                tokens.append(("text", template[i+2:end]))
                i = end + 2
            elif template[i:i+2] == "{%":
                end = template.find("%}", i)
                if end == -1:
                    tokens.append(("text", template[i:]))
                    break
                tokens.append(("block", template[i+2:end]))
                i = end + 2
            else:
                next_var = template.find("{{", i)
                next_block = template.find("{%", i)
                if next_var == -1 and next_block == -1:
                    tokens.append(("text", template[i:]))
                    break
                next_pos = min(p for p in [next_var, next_block] if p != -1)
                tokens.append(("text", template[i:next_pos]))
                i = next_pos
        return tokens

    def _exec_block(self, tag: str, content: str, context: Dict[str, Any],
                    remaining: List[Tuple[str, str]], pos: int) -> Tuple[str, int]:
        tag = tag.strip()
        if tag.startswith("if "):
            condition = tag[3:].strip()
            result = self._eval_expr(condition, context)
            end_pos = pos
            depth = 1
            if_content = ""
            else_content = ""
            has_else = False
            while end_pos < len(remaining) and depth > 0:
                token_type, token_val = remaining[end_pos]
                if token_type == "block":
                    stripped = token_val.strip()
                    if stripped.startswith("if "):
                        depth += 1
                    elif stripped == "endif":
                        depth -= 1
                        if depth == 0:
                            break
                    elif stripped == "else" and depth == 1:
                        has_else = True
                        end_pos += 1
                        continue
                if depth > 0:
                    if has_else:
                        else_content += token_val if token_type == "text" else ""
                    else:
                        if_content += token_val if token_type == "text" else ""
                end_pos += 1
            if result:
                rendered = self._render_tokens(self._parse_template(if_content), context)
            else:
                rendered = self._render_tokens(self._parse_template(else_content), context)
            return rendered, end_pos + 1
        elif tag.startswith("for "):
            loop_parts = tag[4:].strip().split(" in ", 1)
            if len(loop_parts) != 2:
                return "", pos
            var_name = loop_parts[0].strip()
            iter_name = loop_parts[1].strip()
            iterable = self._eval_expr(iter_name, context)
            if not iterable:
                iterable = []
            end_pos = pos
            depth = 1
            loop_content = ""
            while end_pos < len(remaining) and depth > 0:
                token_type, token_val = remaining[end_pos]
                if token_type == "block":
                    stripped = token_val.strip()
                    if stripped.startswith("for "):
                        depth += 1
                    elif stripped == "endfor":
                        depth -= 1
                        if depth == 0:
                            break
                if depth > 0:
                    loop_content += token_val if token_type == "text" else ""
                end_pos += 1
            result = ""
            loop_tokens = self._parse_template(loop_content)
            for idx, item in enumerate(iterable):
                loop_context = dict(context)
                loop_context[var_name] = item
                loop_context["loop"] = {
                    "index": idx + 1,
                    "index0": idx,
                    "first": idx == 0,
                    "last": idx == len(iterable) - 1,
                    "length": len(iterable),
                }
                result += self._render_tokens(loop_tokens, loop_context)
            return result, end_pos + 1
        return "", pos

    def _render_tokens(self, tokens: List[Tuple[str, str]], context: Dict[str, Any]) -> str:
        result = ""
        i = 0
        while i < len(tokens):
            token_type, token_val = tokens[i]
            if token_type == "text":
                result += token_val
            elif token_type == "block":
                tag = token_val.strip()
                if tag.startswith("if ") or tag.startswith("for "):
                    rendered, new_pos = self._exec_block(tag, "", context, tokens, i + 1)
                    result += rendered
                    i = new_pos
                    continue
                elif tag in ("endif", "endfor", "else"):
                    i += 1
                    continue
            i += 1
        return result

    def render(self, template: str, context: Dict[str, Any]) -> str:
        result = ""
        i = 0
        while i < len(template):
            if template[i:i+2] == "{{":
                end = template.find("}}", i)
                if end == -1:
                    result += template[i:]
                    break
                var_str = template[i+2:end]
                result += self._render_variable(var_str, context)
                i = end + 2
            elif template[i:i+2] == "{%":
                end = template.find("%}", i)
                if end == -1:
                    result += template[i:]
                    break
                tag = template[i+2:end].strip()
                remaining = template[end+2:]
                if tag.startswith("if ") or tag.startswith("for "):
                    tokens = self._parse_template(remaining)
                    rendered, new_pos_in_tokens = self._exec_block(tag, "", context, tokens, 0)
                    result += rendered
                    new_pos = end + 2
                    token_idx = 0
                    for ti, (tt, tv) in enumerate(tokens):
                        if ti >= new_pos_in_tokens:
                            break
                        if tt == "text":
                            new_pos += len(tv)
                        elif tt == "block":
                            new_pos += len(tv) + 4
                    i = new_pos
                    continue
                elif tag in ("endif", "endfor", "else"):
                    i = end + 2
                    continue
                else:
                    i = end + 2
            else:
                next_var = template.find("{{", i)
                next_block = template.find("{%", i)
                if next_var == -1 and next_block == -1:
                    result += template[i:]
                    break
                next_pos = min(p for p in [next_var, next_block] if p != -1)
                result += template[i:next_pos]
                i = next_pos
        return result


def build_template_context(report: TestReport, history: Optional[HistoryResult] = None,
                           compare: Optional[CompareResult] = None,
                           perf: Optional[PerfResult] = None) -> Dict[str, Any]:
    summary = {
        "total": len(report.cases),
        "pass": sum(1 for c in report.cases if c.status == STATUS_PASS),
        "fail": sum(1 for c in report.cases if c.status == STATUS_FAIL),
        "skip": sum(1 for c in report.cases if c.status == STATUS_SKIP),
        "error": sum(1 for c in report.cases if c.status == STATUS_ERROR),
        "pass_rate": round(report.pass_rate(), 2),
        "timestamp": report.timestamp,
    }

    if report.coverage:
        summary["coverage"] = report.coverage.summary()

    suites: Dict[str, List[Dict[str, Any]]] = {}
    for c in report.cases:
        suites.setdefault(c.suite, []).append({
            "name": c.name,
            "status": c.status,
            "duration": c.duration,
            "message": c.message,
            "stacktrace": c.stacktrace,
            "key": c.key,
            "covered_files": c.covered_files,
        })

    failures = [
        {
            "suite": c.suite,
            "name": c.name,
            "status": c.status,
            "duration": c.duration,
            "message": c.message,
            "stacktrace": c.stacktrace,
            "key": c.key,
        }
        for c in report.cases if c.status in (STATUS_FAIL, STATUS_ERROR)
    ]

    trends = {}
    if history:
        trends = {
            "pass_rates": history.pass_rates,
            "new_failures": history.new_failures,
            "fixed": history.fixed,
            "persistent_failures": history.persistent_failures,
            "flaky": history.flaky,
        }

    if perf:
        summary["performance"] = {
            "avg_duration": perf.avg_duration,
            "std_duration": perf.std_duration,
            "threshold": perf.threshold,
            "slow_count": len(perf.slow_tests),
            "regression_count": len(perf.regressions),
            "slow_tests": [{"key": t.key, "suite": t.suite, "name": t.name, "duration": t.duration} for t in perf.slow_tests],
            "regressions": [{"key": k, "old": o, "new": n, "pct": (n-o)/o*100 if o>0 else 0} for k, o, n in perf.regressions],
            "histogram": perf.histogram,
        }

    return {
        "summary": summary,
        "suites": suites,
        "failures": failures,
        "trends": trends,
        "cases": [
            {
                "suite": c.suite,
                "name": c.name,
                "status": c.status,
                "duration": c.duration,
                "message": c.message,
                "stacktrace": c.stacktrace,
                "key": c.key,
                "covered_files": c.covered_files,
            }
            for c in report.cases
        ],
    }


def render_template(template_path: str, report: TestReport,
                    history: Optional[HistoryResult] = None,
                    compare: Optional[CompareResult] = None,
                    perf: Optional[PerfResult] = None) -> str:
    with open(template_path, "r", encoding="utf-8") as f:
        template = f.read()
    context = build_template_context(report, history, compare, perf)
    engine = TemplateEngine()
    return engine.render(template, context)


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


def _coverage_color(pct: float) -> str:
    if pct >= 80:
        return "#22c55e"
    elif pct >= 50:
        return "#eab308"
    else:
        return "#ef4444"


def _coverage_html(report: TestReport) -> str:
    if not report.coverage:
        return ""
    cov = report.coverage
    files_by_line = sorted(cov.files.values(), key=lambda x: x.line_rate)
    bottom10 = files_by_line[:10]

    stats_html = f"""
    <div class="cards">
        <div class="stat-card"><div class="label">📄 Files</div><div class="num total">{len(cov.files)}</div></div>
        <div class="stat-card"><div class="label">📝 Line Coverage</div><div class="num" style="color:{_coverage_color(cov.line_coverage)};">{cov.line_coverage:.1f}%</div></div>
        <div class="stat-card"><div class="label">🌿 Branch Coverage</div><div class="num" style="color:{_coverage_color(cov.branch_coverage)};">{cov.branch_coverage:.1f}%</div></div>
        <div class="stat-card"><div class="label">ƒ Function Coverage</div><div class="num" style="color:{_coverage_color(cov.function_coverage)};">{cov.function_coverage:.1f}%</div></div>
    </div>
    """

    uncovered_rows = ""
    for fc in bottom10:
        color = _coverage_color(fc.line_rate)
        uncovered_rows += f"""
        <tr>
            <td style="font-family:monospace;">{html.escape(fc.filename)}</td>
            <td style="color:{color};font-weight:bold;">{fc.line_rate:.1f}%</td>
            <td>{fc.lines_covered}/{fc.lines_total}</td>
            <td style="color:{_coverage_color(fc.branch_rate)};">{fc.branch_rate:.1f}%</td>
            <td style="color:{_coverage_color(fc.function_rate)};">{fc.function_rate:.1f}%</td>
        </tr>
        """

    uncovered_html = f"""
    <div class="card">
        <h2 style="margin-top:0;">📊 Least Covered Files (TOP 10)</h2>
        <div style="overflow-x:auto;">
        <table>
            <thead>
                <tr><th>File</th><th>Line %</th><th>Lines</th><th>Branch %</th><th>Function %</th></tr>
            </thead>
            <tbody>
                {uncovered_rows}
            </tbody>
        </table>
        </div>
    </div>
    """

    return f"""
    <div class="card">
        <h2 style="margin-top:0;">🎯 Coverage Summary</h2>
        {stats_html}
    </div>
    {uncovered_html}
    """


def _heatmap_html(report: TestReport) -> str:
    if not report.cases:
        return ""
    durations = [c.duration for c in report.cases if c.duration > 0]
    if not durations:
        return ""
    max_dur = max(durations)
    if max_dur == 0:
        max_dur = 1

    suites = sorted(set(c.suite for c in report.cases))
    cases_by_suite = {}
    for c in report.cases:
        cases_by_suite.setdefault(c.suite, []).append(c)

    heatmap_rows = ""
    for suite in suites:
        cases = sorted(cases_by_suite[suite], key=lambda x: -x.duration)[:20]
        cells = ""
        for c in cases:
            intensity = min(c.duration / max_dur, 1.0)
            r = int(239 + (34 - 239) * intensity)
            g = int(68 + (197 - 68) * intensity)
            b = int(68 + (94 - 68) * intensity)
            cells += f'<div title="{html.escape(c.name)}: {c.duration:.3f}s" style="display:inline-block;width:24px;height:24px;margin:1px;background:rgb({r},{g},{b});border-radius:3px;cursor:pointer;"></div>'
        heatmap_rows += f"""
        <tr>
            <td style="font-size:11px;white-space:nowrap;max-width:200px;overflow:hidden;text-overflow:ellipsis;">{html.escape(suite)}</td>
            <td>{cells}</td>
        </tr>
        """

    return f"""
    <div class="card">
        <h2 style="margin-top:0;">🔥 Duration Heatmap</h2>
        <p style="color:#a1a1aa;font-size:12px;margin:0 0 10px 0;">Green = Fast, Red = Slow. Max duration: {max_dur:.3f}s</p>
        <div style="overflow-x:auto;">
        <table style="font-size:11px;">
            <thead>
                <tr><th>Suite</th><th>Test Cases (by duration)</th></tr>
            </thead>
            <tbody>
                {heatmap_rows}
            </tbody>
        </table>
        </div>
    </div>
    """


def to_html(report: TestReport, title: str = "Test Report", perf: Optional[PerfResult] = None) -> str:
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
        slow_badge = ""
        if perf and c in perf.slow_tests:
            slow_badge = ' <span style="background:#ef4444;color:white;padding:1px 4px;border-radius:3px;font-size:10px;">SLOW</span>'
        cases_rows += f"""
        <tr>
            <td>{html.escape(c.suite)}</td>
            <td>{html.escape(c.name)}{expand_btn}{slow_badge}</td>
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

    coverage_html = _coverage_html(report)
    heatmap_html = _heatmap_html(report)

    perf_html = ""
    if perf:
        slow_html = ""
        if perf.slow_tests:
            slow_rows = ""
            for t in sorted(perf.slow_tests, key=lambda x: -x.duration)[:10]:
                slow_rows += f"<tr><td>{html.escape(t.suite)}</td><td>{html.escape(t.name)}</td><td style='color:#ef4444;font-weight:bold;'>{t.duration:.3f}s</td></tr>"
            slow_html = f"""
            <div class="card">
                <h2 style="margin-top:0;">🐌 Slow Tests ({len(perf.slow_tests)})</h2>
                <p style="color:#a1a1aa;font-size:12px;margin:0 0 10px 0;">Threshold: avg + 3σ = {perf.threshold:.3f}s (avg: {perf.avg_duration:.3f}s, σ: {perf.std_duration:.3f}s)</p>
                <table>
                    <thead><tr><th>Suite</th><th>Name</th><th>Duration</th></tr></thead>
                    <tbody>{slow_rows}</tbody>
                </table>
            </div>
            """

        reg_html = ""
        if perf.regressions:
            reg_rows = ""
            for key, old, new in perf.regressions[:10]:
                pct = (new - old) / old * 100 if old > 0 else 0
                reg_rows += f"<tr><td>{html.escape(key)}</td><td>{old:.3f}s</td><td>{new:.3f}s</td><td style='color:#ef4444;'>+{pct:.0f}%</td></tr>"
            reg_html = f"""
            <div class="card">
                <h2 style="margin-top:0;">⚠️ Performance Regressions ({len(perf.regressions)})</h2>
                <table>
                    <thead><tr><th>Test</th><th>Baseline</th><th>Current</th><th>Change</th></tr></thead>
                    <tbody>{reg_rows}</tbody>
                </table>
            </div>
            """

        hist_html = ""
        if perf.histogram:
            max_count = max(perf.histogram.values()) if perf.histogram else 1
            bars = ""
            for bucket in sorted(perf.histogram.keys()):
                count = perf.histogram[bucket]
                width = count / max_count * 100 if max_count > 0 else 0
                bars += f"""
                <tr>
                    <td style="width:120px;font-family:monospace;">{bucket}</td>
                    <td style="width:40px;text-align:right;">{count}</td>
                    <td><div style="background:#3b82f6;height:16px;border-radius:2px;width:{width}%;"></div></td>
                </tr>
                """
            hist_html = f"""
            <div class="card">
                <h2 style="margin-top:0;">📊 Duration Distribution</h2>
                <table style="width:100%;">
                    <tbody>{bars}</tbody>
                </table>
            </div>
            """

        perf_html = slow_html + reg_html + hist_html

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

    {coverage_html}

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

    {heatmap_html}

    {perf_html}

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
    min_coverage_rate: Optional[float] = None
    min_line_coverage: Optional[float] = None
    min_branch_coverage: Optional[float] = None
    min_function_coverage: Optional[float] = None


def check_alerts(report: TestReport, history: Optional[HistoryResult], config: AlertConfig,
                 perf: Optional[PerfResult] = None) -> List[str]:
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

    if report.coverage:
        cov = report.coverage
        if config.min_coverage_rate is not None and cov.line_coverage < config.min_coverage_rate:
            alerts.append(f"[ALERT] Line coverage {cov.line_coverage:.1f}% is below threshold {config.min_coverage_rate}%")
        if config.min_line_coverage is not None and cov.line_coverage < config.min_line_coverage:
            alerts.append(f"[ALERT] Line coverage {cov.line_coverage:.1f}% is below threshold {config.min_line_coverage}%")
        if config.min_branch_coverage is not None and cov.branch_coverage < config.min_branch_coverage:
            alerts.append(f"[ALERT] Branch coverage {cov.branch_coverage:.1f}% is below threshold {config.min_branch_coverage}%")
        if config.min_function_coverage is not None and cov.function_coverage < config.min_function_coverage:
            alerts.append(f"[ALERT] Function coverage {cov.function_coverage:.1f}% is below threshold {config.min_function_coverage}%")

    if perf and perf.slow_tests:
        slow_count = len(perf.slow_tests)
        alerts.append(f"[WARNING] {slow_count} slow test(s) detected (threshold: {perf.threshold:.3f}s)")
        for t in perf.slow_tests[:5]:
            alerts.append(f"  - SLOW: {t.key} ({t.duration:.3f}s)")

    if perf and perf.regressions:
        reg_count = len(perf.regressions)
        alerts.append(f"[WARNING] {reg_count} performance regression(s) detected (>50% slower)")
        for key, old, new in perf.regressions[:5]:
            pct = (new - old) / old * 100 if old > 0 else 0
            alerts.append(f"  - REGRESSION: {key} ({old:.3f}s → {new:.3f}s, +{pct:.0f}%)")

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
                 compare: Optional[CompareResult] = None,
                 perf: Optional[PerfResult] = None,
                 template_path: Optional[str] = None):
    fmt = fmt.lower()

    if output_path:
        ext = Path(output_path).suffix.lower()
        if ext in (".html", ".htm"):
            fmt = "html"
        elif ext == ".md" or ext == ".markdown":
            fmt = "markdown"
        elif ext == ".json":
            fmt = "json"

    if template_path and (fmt == "html" or (output_path and Path(output_path).suffix.lower() in (".html", ".htm"))):
        content = render_template(template_path, report, history, compare, perf)
        if output_path:
            with open(output_path, "w", encoding="utf-8") as f:
                f.write(content)
            print(f"✅ Output written to {output_path} (using template)", file=sys.stderr)
        else:
            print(content)
        return

    if fmt == "terminal" or fmt == "console":
        print_terminal_table(report)
        if perf:
            print_perf_report(perf, report)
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
        if report.coverage:
            cov = report.coverage
            print(f"\n🎯 Coverage Summary")
            print("-" * 50)
            print(f"  Line Coverage:     {cov.line_coverage:.1f}% ({cov.covered_lines}/{cov.total_lines})")
            print(f"  Branch Coverage:   {cov.branch_coverage:.1f}% ({cov.covered_branches}/{cov.total_branches})")
            print(f"  Function Coverage: {cov.function_coverage:.1f}% ({cov.covered_functions}/{cov.total_functions})")
            print(f"  Files:             {len(cov.files)}")
            bottom10 = sorted(cov.files.values(), key=lambda x: x.line_rate)[:10]
            if bottom10:
                print(f"\n📊 Least Covered Files (TOP 10):")
                for fc in bottom10:
                    print(f"  {fc.filename:<50} {fc.line_rate:>6.1f}%")
        return

    content = ""
    if fmt == "json":
        data = {"report": json.loads(to_json(report))}
        if report.coverage:
            data["coverage"] = report.coverage.to_dict()
        if perf:
            data["performance"] = {
                "avg_duration": perf.avg_duration,
                "std_duration": perf.std_duration,
                "threshold": perf.threshold,
                "slow_tests": [{"key": t.key, "suite": t.suite, "name": t.name, "duration": t.duration} for t in perf.slow_tests],
                "regressions": [{"key": k, "old": o, "new": n} for k, o, n in perf.regressions],
                "histogram": perf.histogram,
                "top10_by_suite": {k: [{"name": v.name, "duration": v.duration} for v in vs] for k, vs in perf.top10_by_suite.items()},
            }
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
        if report.coverage:
            cov = report.coverage
            md_lines.append("")
            md_lines.append("## Coverage Summary")
            md_lines.append("")
            md_lines.append(f"- **Line Coverage**: {cov.line_coverage:.1f}% ({cov.covered_lines}/{cov.total_lines})")
            md_lines.append(f"- **Branch Coverage**: {cov.branch_coverage:.1f}% ({cov.covered_branches}/{cov.total_branches})")
            md_lines.append(f"- **Function Coverage**: {cov.function_coverage:.1f}% ({cov.covered_functions}/{cov.total_functions})")
            md_lines.append("")
            bottom10 = sorted(cov.files.values(), key=lambda x: x.line_rate)[:10]
            if bottom10:
                md_lines.append("### Least Covered Files (TOP 10)")
                md_lines.append("")
                md_lines.append("| File | Line % | Lines |")
                md_lines.append("|------|--------|-------|")
                for fc in bottom10:
                    md_lines.append(f"| {fc.filename} | {fc.line_rate:.1f}% | {fc.lines_covered}/{fc.lines_total} |")
                md_lines.append("")
        if perf:
            md_lines.append("")
            md_lines.append("## Performance Analysis")
            md_lines.append("")
            md_lines.append(f"- **Avg Duration**: {perf.avg_duration:.3f}s")
            md_lines.append(f"- **Std Deviation**: {perf.std_duration:.3f}s")
            md_lines.append(f"- **Slow Threshold**: {perf.threshold:.3f}s")
            md_lines.append(f"- **Slow Tests**: {len(perf.slow_tests)}")
            md_lines.append(f"- **Regressions**: {len(perf.regressions)}")
            md_lines.append("")
            if perf.slow_tests:
                md_lines.append("### Slow Tests")
                md_lines.append("")
                for t in sorted(perf.slow_tests, key=lambda x: -x.duration)[:10]:
                    md_lines.append(f"- {t.key}: {t.duration:.3f}s")
                md_lines.append("")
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
        content = to_html(report, perf=perf)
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

    def _add_common_args(p):
        p.add_argument("-o", "--output", help="Output file path (format by extension)")
        p.add_argument("-f", "--format", default="terminal",
                       choices=["terminal", "html", "markdown", "json"],
                       help="Output format")
        p.add_argument("--min-pass-rate", type=float, help="Alert if pass rate < X%%")
        p.add_argument("--max-new-failures", type=int, help="Alert if new failures > N")
        p.add_argument("--critical", action="append", default=[], help="Critical test key (suite::name), repeatable")
        p.add_argument("--webhook", help="Webhook URL to POST alerts and summary")
        p.add_argument("--min-coverage", type=float, help="Alert if line coverage < X%%")
        p.add_argument("--min-line-coverage", type=float, help="Alert if line coverage < X%%")
        p.add_argument("--min-branch-coverage", type=float, help="Alert if branch coverage < X%%")
        p.add_argument("--min-function-coverage", type=float, help="Alert if function coverage < X%%")
        p.add_argument("--template", help="Custom HTML template file path")
        return p

    # merge
    p_merge = sub.add_parser("merge", help="Merge multiple report files")
    p_merge.add_argument("reports", nargs="+", help="Report files to merge")
    p_merge.add_argument("--coverage", nargs="+", default=[], help="Coverage report files to merge")
    _add_common_args(p_merge)

    # history
    p_hist = sub.add_parser("history", help="Analyze execution history from directory")
    p_hist.add_argument("directory", help="Directory containing report files")
    _add_common_args(p_hist)

    # compare
    p_cmp = sub.add_parser("compare", help="Compare two report runs")
    p_cmp.add_argument("report1", help="First (baseline) report file")
    p_cmp.add_argument("report2", help="Second (current) report file")
    _add_common_args(p_cmp)

    # coverage
    p_cov = sub.add_parser("coverage", help="Parse and analyze coverage reports")
    p_cov.add_argument("coverage", nargs="+", help="Coverage report files (istanbul JSON or coverage.py XML)")
    p_cov.add_argument("--test-reports", nargs="+", default=[], help="Test report files to associate with coverage")
    _add_common_args(p_cov)

    # perf
    p_perf = sub.add_parser("perf", help="Analyze test execution performance")
    p_perf.add_argument("reports", nargs="+", help="Test report files")
    p_perf.add_argument("--baseline", help="Baseline report for regression detection")
    _add_common_args(p_perf)

    # template
    p_tpl = sub.add_parser("template", help="Manage custom report templates")
    p_tpl.add_argument("action", choices=["init", "show", "preview"], help="Template action")
    p_tpl.add_argument("--template", default=".testreport.template.html", help="Template file path")
    p_tpl.add_argument("--sample", help="Sample report file to use for preview")

    return parser


def _alert_config_from_args(args) -> AlertConfig:
    min_coverage = getattr(args, "min_coverage", None)
    min_line = getattr(args, "min_line_coverage", None)
    if min_coverage is not None and min_line is None:
        min_line = min_coverage
        min_coverage = None
    return AlertConfig(
        min_pass_rate=getattr(args, "min_pass_rate", None),
        max_new_failures=getattr(args, "max_new_failures", None),
        critical_cases=getattr(args, "critical", []) or [],
        webhook_url=getattr(args, "webhook", None),
        min_coverage_rate=min_coverage,
        min_line_coverage=min_line,
        min_branch_coverage=getattr(args, "min_branch_coverage", None),
        min_function_coverage=getattr(args, "min_function_coverage", None),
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


DEFAULT_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<title>Test Report - {{ summary.pass_rate }}%</title>
<style>
    body { font-family: Arial, sans-serif; margin: 20px; background: #f5f5f5; }
    h1 { color: #333; border-bottom: 2px solid #3b82f6; padding-bottom: 10px; }
    .summary { display: flex; gap: 20px; flex-wrap: wrap; }
    .stat { background: white; padding: 15px; border-radius: 8px; box-shadow: 0 2px 4px rgba(0,0,0,0.1); min-width: 120px; text-align: center; }
    .stat .num { font-size: 24px; font-weight: bold; }
    .pass { color: #22c55e; } .fail { color: #ef4444; } .skip { color: #eab308; }
    table { width: 100%; border-collapse: collapse; background: white; margin-top: 20px; }
    th, td { padding: 10px; text-align: left; border-bottom: 1px solid #ddd; }
    th { background: #3b82f6; color: white; }
    tr:hover { background: #f9fafb; }
</style>
</head>
<body>
<h1>📊 Test Report</h1>
<p>Generated: {{ summary.timestamp }}</p>
<div class="summary">
    <div class="stat"><div class="num">{{ summary.total }}</div><div>Total</div></div>
    <div class="stat"><div class="num pass">{{ summary.pass }}</div><div>Pass</div></div>
    <div class="stat"><div class="num fail">{{ summary.fail }}</div><div>Fail</div></div>
    <div class="stat"><div class="num skip">{{ summary.skip }}</div><div>Skip</div></div>
    <div class="stat"><div class="num">{{ summary.pass_rate }}%</div><div>Pass Rate</div></div>
    {% if summary.coverage %}
    <div class="stat"><div class="num">{{ summary.coverage.line_coverage }}%</div><div>Coverage</div></div>
    {% endif %}
</div>
{% if failures %}
<h2>❌ Failures ({{ failures|length }})</h2>
<table>
    <tr><th>Suite</th><th>Name</th><th>Message</th></tr>
    {% for f in failures %}
    <tr><td>{{ f.suite }}</td><td>{{ f.name }}</td><td>{{ f.message }}</td></tr>
    {% endfor %}
</table>
{% endif %}
<h2>📋 All Tests</h2>
<table>
    <tr><th>Suite</th><th>Name</th><th>Status</th><th>Duration</th></tr>
    {% for c in cases %}
    <tr>
        <td>{{ c.suite }}</td>
        <td>{{ c.name }}</td>
        <td class="{{ c.status }}">{{ c.status }}</td>
        <td>{{ c.duration }}s</td>
    </tr>
    {% endfor %}
</table>
</body>
</html>
"""


def _handle_template_command(args) -> int:
    template_path = args.template
    if args.action == "init":
        if os.path.exists(template_path):
            print(f"Error: Template already exists at {template_path}", file=sys.stderr)
            return 1
        with open(template_path, "w", encoding="utf-8") as f:
            f.write(DEFAULT_TEMPLATE)
        print(f"✅ Template initialized at {template_path}")
        print(f"   Edit this file to customize your report appearance.")
        print(f"   Available variables: {{ summary }}, {{ suites }}, {{ failures }}, {{ trends }}, {{ cases }}")
        return 0
    elif args.action == "show":
        if not os.path.exists(template_path):
            print(f"Error: Template not found at {template_path}", file=sys.stderr)
            return 1
        with open(template_path, "r", encoding="utf-8") as f:
            content = f.read()
        print(content)
        return 0
    elif args.action == "preview":
        if not os.path.exists(template_path):
            print(f"Error: Template not found at {template_path}", file=sys.stderr)
            return 1
        sample_report = TestReport()
        if args.sample:
            sample_report = parse_file(args.sample)
        else:
            sample_report = TestReport(
                cases=[
                    TestCase(suite="Example", name="test_pass", status=STATUS_PASS, duration=0.1),
                    TestCase(suite="Example", name="test_fail", status=STATUS_FAIL, duration=0.2, message="Assertion failed"),
                    TestCase(suite="Example", name="test_skip", status=STATUS_SKIP, duration=0.0),
                ],
                timestamp=datetime.now().isoformat()
            )
        html = render_template(template_path, sample_report)
        output_path = "template_preview.html"
        with open(output_path, "w", encoding="utf-8") as f:
            f.write(html)
        print(f"✅ Preview generated at {output_path}")
        return 0
    return 1


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "template":
        return _handle_template_command(args)

    alert_cfg = _alert_config_from_args(args)
    template_path = getattr(args, "template", None)

    history_result = None
    compare_result = None
    perf_result = None
    final_report: Optional[TestReport] = None

    try:
        if args.command == "merge":
            reports = [parse_file(p) for p in args.reports]
            final_report = merge_reports(reports)
            if getattr(args, "coverage", []):
                cov_reports = [parse_coverage_file(p) for p in args.coverage]
                if cov_reports:
                    merged_cov = CoverageReport()
                    for cr in cov_reports:
                        for fname, fc in cr.files.items():
                            if fname in merged_cov.files:
                                existing = merged_cov.files[fname]
                                existing.lines_covered = max(existing.lines_covered, fc.lines_covered)
                                existing.branches_covered = max(existing.branches_covered, fc.branches_covered)
                                existing.functions_covered = max(existing.functions_covered, fc.functions_covered)
                            else:
                                merged_cov.add_file(fc)
                    associate_coverage_with_tests(final_report, merged_cov)
            perf_result = analyze_performance(final_report)

        elif args.command == "coverage":
            cov_reports = [parse_coverage_file(p) for p in args.coverage]
            merged_cov = CoverageReport()
            for cr in cov_reports:
                for fname, fc in cr.files.items():
                    if fname in merged_cov.files:
                        existing = merged_cov.files[fname]
                        existing.lines_covered = max(existing.lines_covered, fc.lines_covered)
                        existing.branches_covered = max(existing.branches_covered, fc.branches_covered)
                        existing.functions_covered = max(existing.functions_covered, fc.functions_covered)
                    else:
                        merged_cov.add_file(fc)
                merged_cov.source_file = cr.source_file
            if getattr(args, "test_reports", []):
                test_reports = [parse_file(p) for p in args.test_reports]
                final_report = merge_reports(test_reports)
                associate_coverage_with_tests(final_report, merged_cov)
            else:
                final_report = TestReport(coverage=merged_cov, timestamp=datetime.now().isoformat())
            if final_report.cases:
                perf_result = analyze_performance(final_report)

        elif args.command == "perf":
            reports = [parse_file(p) for p in args.reports]
            final_report = merge_reports(reports)
            baseline = None
            if getattr(args, "baseline", None):
                baseline = parse_file(args.baseline)
            perf_result = analyze_performance(final_report, baseline)

        elif args.command == "history":
            runs = load_reports_from_dir(args.directory)
            if not runs:
                print(f"Error: No report files found in {args.directory}", file=sys.stderr)
                return 1
            final_report = runs[-1][1]
            history_result = analyze_history(runs)
            perf_result = analyze_performance(final_report)

        elif args.command == "compare":
            r1 = parse_file(args.report1)
            r2 = parse_file(args.report2)
            final_report = r2
            compare_result = compare_reports(r1, r2)
            perf_result = analyze_performance(final_report, r1)

    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        import traceback
        traceback.print_exc()
        return 1

    if final_report is None:
        return 1

    alerts = check_alerts(final_report, history_result, alert_cfg, perf_result)
    exit_code = _handle_alerts(alerts, alert_cfg, final_report, history_result, compare_result)

    write_output(final_report, args.output, args.format, history_result, compare_result, perf_result, template_path)

    return exit_code


if __name__ == "__main__":
    sys.exit(main())
