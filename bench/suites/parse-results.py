#!/usr/bin/env python3
"""Normalize borrowed-suite output without hiding aggregates or incomplete runs."""
import argparse
import json
import os
import re
import tempfile
from pathlib import Path


_SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._@:+-]+$")


def _allowed_roots():
    roots = [
        os.getcwd(),
        tempfile.gettempdir(),
        "/tmp",
        "/var/tmp",
        "/run",
        "/var/run",
        "/data",
    ]
    home = os.path.expanduser("~")
    if home and os.path.isabs(home):
        roots.append(home)
    return tuple(dict.fromkeys(os.path.abspath(root) for root in roots if root and root != os.sep))


def _safe_path(base_dir, user_path):
    if not user_path or "\x00" in user_path:
        raise ValueError("invalid path")
    abs_base = os.path.abspath(base_dir)
    rel = os.path.relpath(user_path, abs_base) if os.path.isabs(user_path) else user_path
    parts = [part for part in rel.split(os.sep) if part and part != "."]
    if not parts or any(part == ".." or not _SAFE_SEGMENT_RE.fullmatch(part) for part in parts):
        raise ValueError(f"invalid path: {user_path}")
    candidate = os.path.join(abs_base, *parts)
    if not os.path.abspath(candidate).startswith(abs_base + os.sep):
        raise ValueError(f"path escapes base directory: {user_path}")
    real_base = os.path.realpath(abs_base)
    resolved = os.path.realpath(candidate)
    if not resolved.startswith(real_base + os.sep):
        raise ValueError(f"resolved path escapes base directory: {user_path}")
    return resolved


def _resolve_path(user_path):
    if not user_path or "\x00" in user_path:
        raise ValueError("invalid path")
    if not os.path.isabs(user_path):
        return _safe_path(os.getcwd(), user_path)
    abs_input = os.path.abspath(user_path)
    for root in _allowed_roots():
        if abs_input.startswith(root + os.sep):
            return _safe_path(root, user_path)
    raise ValueError(f"path outside allowed directories: {user_path}")


def fault(message, step="harness"):
    return {"step": step, "status": "error", "record_type": "leaf", "stderr_tail": message}


def parse_go(output, skip_pattern):
    tests, logs, packages = {}, {}, {}
    no_test_packages = set()
    faults = []
    pattern = re.compile(skip_pattern) if skip_pattern else None
    for line in output.splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except ValueError:
            faults.append(fault("malformed go test JSON event", f"harness-json-{len(faults)}"))
            continue
        package, name, action = event.get("Package", ""), event.get("Test"), event.get("Action")
        if not name:
            if action == "output" and "[no test files]" in event.get("Output", ""):
                no_test_packages.add(package)
            if action in ("pass", "fail", "skip"):
                packages[package] = action
            continue
        key = (package, name)
        if action == "run":
            tests.setdefault(key, "error")
        elif action in ("pass", "fail", "skip"):
            tests[key] = action
        elif action == "output":
            logs.setdefault(key, []).append(event.get("Output", ""))
    rows = []
    for (package, name), status in sorted(tests.items()):
        aggregate = any(p == package and child.startswith(name + "/") for p, child in tests)
        tail = "".join(line for line in "".join(logs.get((package, name), [])).splitlines(keepends=True)
                       if "framework.go:147" not in line)[-800:]
        rows.append({"package": package, "step": name, "status": status,
                     "record_type": "aggregate" if aggregate else "leaf",
                     "scope_skip_match": bool(pattern and pattern.search(name)),
                     "stderr_tail": tail if status in ("fail", "error") else ""})
    for package, status in sorted(packages.items()):
        has_tests = any(p == package for p, _ in tests)
        explicit_helper = package in no_test_packages
        rows.append({"package": package, "step": "package-summary",
                     "status": status if has_tests or explicit_helper else "error",
                     "record_type": "aggregate" if has_tests or explicit_helper else "leaf",
                     "stderr_tail": "" if has_tests or explicit_helper else "package completed without test records"})
    rows.extend(faults)
    return rows or [fault("go test collected no records")]


def parse_cri(report):
    rows = []
    for suite in report if isinstance(report, list) else [report]:
        for index, spec in enumerate(suite.get("SpecReports", [])):
            state = spec.get("State")
            status = {"passed": "pass", "failed": "fail", "panicked": "fail", "timedout": "fail",
                      "skipped": "skip", "pending": "skip"}.get(state, "error")
            name = " / ".join(filter(None, (spec.get("ContainerHierarchyTexts") or []) + [spec.get("LeafNodeText")]))
            node_type = spec.get("LeafNodeType", "")
            hook = node_type in ("BeforeSuite", "AfterSuite", "SynchronizedBeforeSuite", "SynchronizedAfterSuite") or not name
            failures = spec.get("Failures") or ([spec["Failure"]] if spec.get("Failure") else [])
            rows.append({"step": name or f"hook-{node_type or 'unnamed'}-{index}", "status": status,
                         "record_type": "aggregate" if hook else "leaf",
                         "stderr_tail": " | ".join(f.get("Message", "") for f in failures)[-800:]})
    return rows or [fault("CRI JSON report contained no specs")]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kind", choices=("go", "critest"))
    for arg in ("input", "output", "suite", "engine", "run", "head", "suite-head"):
        parser.add_argument("--" + arg, required=True)
    parser.add_argument("--skip-pattern")
    args = parser.parse_args()
    try:
        input_path = _resolve_path(args.input)
        # _resolve_path allowlists path segments and checks lexical and symlink containment.
        text = Path(input_path).read_text(encoding="utf-8")
        rows = parse_go(text, args.skip_pattern) if args.kind == "go" else parse_cri(json.loads(text))
    except (OSError, ValueError, TypeError, AttributeError) as error:
        rows = [fault(f"cannot parse {args.kind} results: {error}")]
    provenance = {"source": args.suite, "suite": args.suite, "engine": args.engine,
                  "run": args.run, "head": args.head, "suite_head": args.suite_head}
    output_path = _resolve_path(args.output)
    # _resolve_path allowlists path segments and checks lexical and symlink containment.
    with open(output_path, "a", encoding="utf-8") as output:
        for row in rows:
            row.update(provenance)
            row.update(exit=1 if row["status"] in ("fail", "error") else 0, ms=0)
            output.write(json.dumps(row, separators=(",", ":")) + "\n")
    return 2 if any(row["status"] == "error" for row in rows) else 0


if __name__ == "__main__":
    raise SystemExit(main())
