"""Sweep driver: runs kavach's mutation gate on a slice's line range, as if
every line in it had changed.

  python sweep.py <module> <first> <last> --work DIR [--workers N] [--reuse-record]
                  [--expect FILE] [--recheck LEFT.json --tests tests.a,tests.b]

Writes DIR/report.md and DIR/left.json (every mutant not killed, with its
mutated line), and prints a summary. With --expect (a JSON list of
{"text", "operator", "nth"}), exits 1 when a mutant is not killed and not
expected, or an expected one is killed. With --recheck, runs only the
mutants of LEFT.json against the named test modules, with no recording.
"""

import argparse
import difflib
import json
import os
import shutil
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

HERE = Path(__file__).resolve()
ROOT = next(p for p in HERE.parents if (p / "scripts" / "kavach_mutation" / "gate.py").exists())
sys.path.insert(0, str(ROOT / "scripts" / "kavach_mutation"))
import gate  # noqa: E402


def mutated_diff(source: Path, scratch: Path, module: str, m) -> list[str]:
    import cosmic_ray.plugins
    from cosmic_ray.mutating import use_mutation

    target = scratch / f"{module}.py"
    shutil.copy(source, target)
    op = cosmic_ray.plugins.get_operator("core/" + m.operator)(**m.args)
    with use_mutation(target, op, m.occurrence) as (_, mutated):
        after = target.read_text().splitlines()
    before = source.read_text().splitlines()
    return [
        line
        for line in difflib.unified_diff(before, after, lineterm="", n=0)
        if line.startswith(("+", "-")) and not line.startswith(("+++", "---"))
    ]


def nth_of(mutants, m) -> int:
    """m's nth among its operator's mutants on its line, by column, as the list counts."""
    same = sorted(
        (x for x in mutants if x.operator == m.operator and x.start[0] == m.start[0]),
        key=lambda x: (x.start[1], x.occurrence),
    )
    return 1 + [id(x) for x in same].index(id(m))


def recheck(a, work: Path) -> int:
    left = json.loads(Path(a.recheck).read_text())
    every = gate.enumerate_mutants(work, a.module)
    by_key = {(m.operator, m.occurrence): m for m in every}
    names = a.tests.split(",")
    copies = gate.Copies(work, a.workers)
    todo = []
    for item in left:
        m = by_key.get((item["operator"], item["occurrence"]))
        if m is None or m.line_text != item["text"]:
            # the source moved: find it by text, operator and nth
            cands = [x for x in every if x.operator == item["operator"] and x.line_text == item["text"]]
            m = cands[0] if len(cands) == 1 else None
        if m is None:
            print(f"GONE  L{item['line']} {item['operator']} | {item['text'][:120]}")
            continue
        m.tests = names
        todo.append(m)
    with ThreadPoolExecutor(max_workers=a.workers) as pool:
        futures = {pool.submit(gate.mutate_and_run, copies, work, m, a.timeout): m for m in todo}
        for f in as_completed(futures):
            f.result()
    still = []
    for m in sorted(todo, key=lambda m: (m.start, m.operator, m.occurrence)):
        mark = "KILL " if m.outcome == "killed" else m.outcome.upper()[:5].ljust(5)
        print(f"{mark} L{m.start[0]}:{m.start[1]} {m.operator} #{m.occurrence} | {m.line_text[:120]}")
        if m.outcome != "killed":
            still.append(m)
    print(f"{len(todo) - len(still)} of {len(todo)} killed")
    return 0


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("module")
    p.add_argument("first", type=int)
    p.add_argument("last", type=int)
    p.add_argument("--work", required=True, type=Path)
    p.add_argument("--workers", type=int, default=8)
    p.add_argument("--reuse-record", action="store_true")
    p.add_argument("--pattern", default="test_*.py")
    p.add_argument("--expect", type=Path)
    p.add_argument("--recheck")
    p.add_argument("--tests")
    p.add_argument("--timeout", type=float, default=900.0)
    a = p.parse_args()
    work = a.work if a.work.is_absolute() else ROOT / a.work
    work.mkdir(parents=True, exist_ok=True)
    if a.recheck:
        return recheck(a, work)

    path = f"{gate.SOURCES}/{a.module}.py"
    gate.changed = lambda base: ({path: set(range(a.first, a.last + 1))}, set())
    saved = work / "recorded.json"
    real_record = gate.record

    def record(work_, python, modules, pattern="test_*.py"):
        if a.reuse_record and saved.exists():
            gate.say("reusing the saved recording")
            return json.loads(saved.read_text())
        result = real_record(work_, python, modules, pattern)
        saved.write_text(json.dumps(result))
        return result

    gate.record = record
    verdict = gate.run("HEAD", work, a.workers, a.pattern)
    report = gate.report(verdict)
    (work / "report.md").write_text(report, encoding="utf-8")

    scratch = work / "show"
    scratch.mkdir(exist_ok=True)
    source = ROOT / path
    left = []
    for m in verdict.mutants:
        if m.outcome == "killed":
            continue
        left.append(
            {
                "line": m.start[0],
                "col": m.start[1],
                "operator": m.operator,
                "occurrence": m.occurrence,
                "nth": nth_of(verdict.mutants, m),
                "outcome": m.outcome,
                "tests": len(m.tests),
                "text": m.line_text,
                "diff": mutated_diff(source, scratch, a.module, m),
            }
        )
    (work / "left.json").write_text(json.dumps(left, indent=1), encoding="utf-8")
    counts = {}
    for m in verdict.mutants:
        counts[m.outcome] = counts.get(m.outcome, 0) + 1
    print(json.dumps({"counts": counts, "skipped": len(verdict.skipped), "faults": verdict.faults[:3],
                      "uncovered": verdict.uncovered[:20], "timings": verdict.timings}, indent=1))
    for item in left:
        print(f"L{item['line']}:{item['col']} {item['operator']} #{item['occurrence']} (nth {item['nth']}) "
              f"{item['outcome']} | {' / '.join(item['diff'])[:240]}")

    code = 1 if verdict.faults or verdict.uncovered else 0
    unexpected = left
    if a.expect:
        expected = json.loads(a.expect.read_text())
        keys = {(e["text"], e["operator"], int(e["nth"])) for e in expected}
        got = {(i["text"], i["operator"], i["nth"]) for i in left}
        unexpected = [i for i in left if (i["text"], i["operator"], i["nth"]) not in keys]
        for k in sorted(keys - got):
            print(f"EXPECTED BUT KILLED: {k}")
            code = 1
    if unexpected:
        code = 1
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as out:
            out.write(f"## {a.module}.py lines {a.first}–{a.last}\n\n")
            out.write(f"- Not killed: {len(left)}; unexpected: {len(unexpected)}\n\n")
            out.write(report)
    return code


if __name__ == "__main__":
    sys.exit(main())
