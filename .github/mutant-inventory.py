"""The mutation sweep's final run (#466), for mutant-inventory.yml. Never merges.

Judges every file as the merge gates judge a changed one:

- TypeScript: the pinned agnipariksha, one source file at a time.
- Python: kavach's own gate (scripts/kavach_mutation/gate.py), over line
  ranges that together cover every module, as if each line had changed. The
  list of equivalents applies as it does there.

  python mutant-inventory.py ts-plan | ts-run <bucket> | py-plan
                             | py-run <module> <first> <last> | report
"""

from __future__ import annotations

import collections
import glob
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TMP = Path(os.environ["RUNNER_TEMP"])
# The first inventory's main (#238): a file added since is not the sweep's.
SWEPT_AT = "da5523b"
TS_LINES = 1500
TS_FILE_SECONDS = 150 * 60
# 300 mutants over 244 lines of boundary.py took 81 minutes (run 47072637026).
PY_MUTANTS, PY_LINES = 250, 250


def write_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=1), encoding="utf-8")


def output(name: str, value) -> None:
    line = f"{name}={json.dumps(value)}\n"
    target = os.environ.get("GITHUB_OUTPUT")
    if target:
        with open(target, "a", encoding="utf-8") as out:
            out.write(line)
    print(line)


def summary(text: str) -> None:
    target = os.environ.get("GITHUB_STEP_SUMMARY")
    if target:
        with open(target, "a", encoding="utf-8") as out:
            out.write(text + "\n")
    print(text, flush=True)


def git_paths(*args: str) -> list[str]:
    done = subprocess.run(["git", *args, "-z"], cwd=ROOT, check=True, capture_output=True, text=True)
    return [path for path in done.stdout.split("\0") if path]


# ---------------------------------------------------------------- TypeScript


def ts_plan() -> None:
    config = json.loads((ROOT / "agnipariksha.json").read_text(encoding="utf-8"))
    tracked = git_paths("ls-files")
    have = set(tracked)
    # The first inventory had no lane for the root's scripts.
    swept = set(git_paths("ls-tree", "-r", "--name-only", SWEPT_AT))

    def matches(patterns: list[str], path: str) -> bool:
        return any(re.search(pattern, path) for pattern in patterns)

    files, no_owner = [], []
    for lane in config["lanes"]:
        for path in tracked:
            if not matches(lane["include"], path) or matches(config["ignore"] + lane.get("exclude", []), path):
                continue
            if not path.endswith(tuple(lane.get("extensions", [""]))):
                continue
            stem = re.sub(r"\.[^./]+$", "", path)
            lines = len((ROOT / path).read_text(encoding="utf-8").splitlines())
            entry = {"lane": lane["name"], "file": path, "lines": lines, "swept": path in swept and lane["name"] != "scripts"}
            owned = any(stem + suffix in have for suffix in (".test.ts", ".test.tsx", ".test.mjs"))
            (files if owned else no_owner).append(entry)
    buckets: list[dict] = []
    for entry in sorted(files, key=lambda f: -f["lines"]):
        room = next((b for b in buckets if b["lines"] + entry["lines"] <= TS_LINES), None)
        if room is None:
            room = {"lines": 0, "files": []}
            buckets.append(room)
        room["files"].append(entry)
        room["lines"] += entry["lines"]
    write_json(TMP / "plan" / "ts.json", {"buckets": buckets, "no_owner": no_owner})
    output("matrix", {"include": [{"bucket": i} for i in range(len(buckets))]})
    summary(f"- TypeScript: {len(files)} files in {len(buckets)} buckets; {len(no_owner)} with no owning suite")


def ts_run(bucket: int) -> None:
    out = TMP / "out"
    out.mkdir(parents=True, exist_ok=True)
    plan = json.loads((TMP / "plan" / "ts.json").read_text(encoding="utf-8"))
    for entry in plan["buckets"][bucket]["files"]:
        name = entry["file"].replace("/", "__")
        report = ROOT / "reports" / "agnipariksha" / (re.sub(r"[^A-Za-z0-9]+", "-", entry["lane"]) + ".json")
        report.unlink(missing_ok=True)
        command = [str(ROOT / "node_modules/.bin/agnipariksha"), "--lane", entry["lane"], "--files", entry["file"], "--no-reuse"]
        start = time.monotonic()
        with open(out / f"{name}.log", "w", encoding="utf-8") as log:
            proc = subprocess.Popen(command, cwd=ROOT, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
            try:
                code: int | str = proc.wait(timeout=TS_FILE_SECONDS)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
                code = "timeout"
        statuses: dict[str, int] = collections.Counter()
        blocking = []
        if report.exists():
            for judged in json.loads(report.read_text(encoding="utf-8"))["files"].values():
                for m in judged["mutants"]:
                    statuses[m["status"]] += 1
                    if m["status"] in ("Survived", "NoCoverage"):
                        replacement = (m.get("replacement") or "")[:80]
                        blocking.append(f'L{m["location"]["start"]["line"]} {m["mutatorName"]} `{replacement}` {m["status"]}')
        row = {**entry, "exit": code, "seconds": round(time.monotonic() - start), "statuses": statuses, "blocking": blocking, "report": report.exists()}
        row["tail"] = (out / f"{name}.log").read_text(encoding="utf-8", errors="replace")[-1500:]
        write_json(out / f"ts-{name}.json", row)
        summary(f"- `{entry['file']}`: exit {code}, {row['seconds']} s, {dict(statuses)}")


# -------------------------------------------------------------------- Python


def load_gate():
    sys.path.insert(0, str(ROOT / "scripts" / "kavach_mutation"))
    import gate

    return gate


def py_plan() -> None:
    gate = load_gate()
    shards, totals = [], {}
    for path in sorted((ROOT / gate.SOURCES).glob("*.py")):
        mutants = gate.enumerate_mutants(TMP / "enumerate", path.stem)
        totals[path.stem] = len(mutants)
        if not mutants:
            continue
        at = collections.Counter(m.start[0] for m in mutants)
        last = len(path.read_text(encoding="utf-8").splitlines())
        first, held = 1, 0
        for line in range(1, last + 1):
            if held and (held + at[line] > PY_MUTANTS or line - first >= PY_LINES):
                shards.append({"module": path.stem, "first": first, "last": line - 1})
                first, held = line, 0
            held += at[line]
        shards.append({"module": path.stem, "first": first, "last": last})
    write_json(TMP / "plan" / "py.json", {"shards": shards, "totals": totals})
    summary(f"- Python: {sum(totals.values())} mutants in {len(shards)} shards: {totals}")
    if len(shards) > 250:
        raise SystemExit("more shards than a matrix holds (256)")
    output("matrix", {"include": shards})


def py_run(module: str, first: int, last: int) -> None:
    gate = load_gate()
    out = TMP / "out"
    out.mkdir(parents=True, exist_ok=True)
    path = f"{gate.SOURCES}/{module}.py"
    gate.changed = lambda base: ({path: set(range(first, last + 1))}, set())

    def as_row(m) -> dict:
        row = {"module": m.module, "line": m.start[0], "col": m.start[1], "operator": m.operator, "occurrence": m.occurrence}
        row |= {"outcome": m.outcome, "expected": m.expected, "tests": len(m.tests), "seconds": m.seconds}
        if m.outcome != "killed":
            row |= {"text": m.line_text, "detail": m.detail[-600:]}
        return row

    # A shard that runs out of time keeps the mutants it finished.
    real, lock = gate.mutate_and_run, threading.Lock()

    def logged(copies, work, mutant, timeout) -> None:
        real(copies, work, mutant, timeout)
        with lock, open(out / "partial.jsonl", "a", encoding="utf-8") as log:
            log.write(json.dumps(as_row(mutant)) + "\n")

    gate.mutate_and_run = logged
    try:
        verdict = gate.run("HEAD", TMP / "gate", os.cpu_count() or 1)
    except gate.GateError as error:
        verdict = gate.Verdict(faults=[str(error)])
    result = {
        "module": module,
        "first": first,
        "last": last,
        "faults": verdict.faults,
        "uncovered": verdict.uncovered,
        "problems": [r for r in verdict.refusals if r not in gate.judge(verdict.mutants)],
        "timings": verdict.timings,
        "skipped": [[m.operator, m.occurrence] for m in verdict.skipped],
        "mutants": [as_row(m) for m in verdict.mutants],
    }
    write_json(out / f"py-{module}-{first}.json", result)
    counts = collections.Counter(m.outcome for m in verdict.mutants)
    summary(f"- {module}.py {first}–{last}: {dict(counts)}, {len(verdict.faults)} fault(s), {json.dumps(verdict.timings)}")
    for item in verdict.faults:
        print(item)
    if verdict.faults:
        raise SystemExit(1)


# -------------------------------------------------------------------- report


def report() -> None:
    def load(pattern: str) -> list[dict]:
        return [json.loads(Path(p).read_text(encoding="utf-8")) for p in sorted(glob.glob(str(TMP / "a" / "**" / pattern), recursive=True))]

    (ts,), (py,) = load("ts.json"), load("py.json")
    faults, survivors, later, odd, other, table = [], [], [], [], [], []

    rows = load("ts-*.json")
    planned = {f["file"] for b in ts["buckets"] for f in b["files"]}
    for missing in sorted(planned - {r["file"] for r in rows}):
        faults.append(f"`{missing}`: no result")
    statuses: dict[str, int] = collections.Counter()
    for row in rows:
        statuses.update(row["statuses"])
        if row["exit"] == 1:
            found = "; ".join(row["blocking"]) or "a mutant that survived its retry, named in its log"
            (survivors if row["swept"] else later).append(f"`{row['file']}`: {found}")
        elif row["exit"] != 0:
            faults.append(f"`{row['file']}`: not judged (exit {row['exit']}): `{row['tail'][-300:].strip()!r}`")
        elif not row["report"]:
            faults.append(f"`{row['file']}`: exit 0, but agnipariksha wrote no report")
        elif not row["statuses"]:
            other.append(f"`{row['file']}`: Stryker makes no mutant in it")
    table.append(f"| TypeScript, {len(rows)} files | {sum(statuses.values())} | {dict(statuses)} |")
    for entry in ts["no_owner"]:
        other.append(f"`{entry['file']}`: no owning suite, so the gate judges none of it")

    results = load("py-*.json")
    by_shard = {(r["module"], r["first"]): r for r in results}
    for module, total in py["totals"].items():
        judged, skipped = {}, set()
        for shard in (s for s in py["shards"] if s["module"] == module):
            result = by_shard.get((module, shard["first"]))
            where = f"`{module}.py` {shard['first']}–{shard['last']}"
            if result is None:
                faults.append(f"{where}: no result")
                continue
            faults += [f"{where}: {fault[:600]}" for fault in result["faults"]]
            other += [f"{where}: {problem}" for problem in result["problems"]]
            other += [f"{line}: no test runs this line" for line in result["uncovered"]]
            skipped |= {tuple(key) for key in result["skipped"]}
            judged |= {(m["operator"], m["occurrence"]): m for m in result["mutants"]}
        if total != len(judged.keys() | skipped):
            faults.append(f"`{module}.py`: {len(judged.keys() | skipped)} of {total} mutants have a result")
        for m in judged.values():
            if m["outcome"] != m["expected"]:
                listed = "" if m["expected"] == "killed" else f", listed as {m['expected']}"
                found = f"`{module}.py:{m['line']}` {m['operator']}: {m['outcome'] or 'not run'}{listed}, on `{m.get('text', '')[:120]}`"
                unjudged = m["outcome"] in ("", "error")
                (survivors if m["outcome"] in ("survived", "uncovered") else faults if unjudged else odd).append(found)
        outcomes = collections.Counter(m["outcome"] for m in judged.values())
        if total:
            table.append(f"| `{module}.py` | {total} | {dict(outcomes)}, {len(skipped)} skipped in annotations |")

    other = list(dict.fromkeys(other))
    clean = not (faults or survivors or odd)
    md = ["## The mutation sweep's final run (#466)", ""]
    if clean:
        md.append("**No unlisted mutant survives in a swept file.**")
    else:
        md.append(
            f"**{len(survivors)} TypeScript file(s) or Python mutant(s) with an unlisted survivor; "
            f"{len(odd)} Python mutant(s) with another unlisted outcome; {len(faults)} part(s) not judged.**"
        )
    md += ["", "| What | Mutants | Outcomes |", "|---|---|---|", *table]
    sections = (
        ("Survivors in swept files", survivors),
        ("Not judged", faults),
        ("Survivors in files added since the sweep was listed", later),
        ("Python mutants that timed out, hit a cap or no longer match the list", odd),
        ("Also seen", other),
    )
    for title, items in sections:
        if items:
            md += ["", f"### {title} ({len(items)})", "", *(f"- {item}" for item in items)]
    text = "\n".join(md) + "\n"
    write_json(TMP / "report" / "result.json", {"survivors": survivors, "faults": faults, "odd": odd, "later": later, "other": other})
    (TMP / "report" / "report.md").write_text(text, encoding="utf-8")
    # A comment holds 65,536 characters.
    short = text if len(text) < 60_000 else text[:60_000] + "\n\nCut short: the run's `inventory` artifact has the rest.\n"
    (TMP / "report" / "comment.md").write_text(short, encoding="utf-8")
    summary(short)
    output("clean", clean)


if __name__ == "__main__":
    command, *rest = sys.argv[1:]
    if command == "ts-plan":
        ts_plan()
    elif command == "ts-run":
        ts_run(int(rest[0]))
    elif command == "py-plan":
        py_plan()
    elif command == "py-run":
        py_run(rest[0], int(rest[1]), int(rest[2]))
    elif command == "report":
        report()
    else:
        raise SystemExit(__doc__)
