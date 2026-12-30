# Copyright (c) 2026 TaskTask LLC
# SPDX-License-Identifier: MIT
"""Markdown and HTML reports for an eval run, and the diff between two runs."""
from __future__ import annotations

import html
import json
from dataclasses import asdict
from pathlib import Path
from typing import Any

from .runner import CaseResult


def save_run(out: Path, run_id: str, meta: dict[str, Any], summary: dict[str, Any], results: list[CaseResult],
             compare: list[tuple[str, dict[str, Any]]] | None = None) -> Path:
    d = out / run_id
    d.mkdir(parents=True, exist_ok=True)
    data = {"run": run_id, "meta": meta, "summary": summary, "results": [asdict(r) for r in results]}
    (d / "results.json").write_text(json.dumps(data, indent=1))
    # the run without its per-case results, so a list of runs (the agent page, #2) needn't read every case
    (d / "summary.json").write_text(json.dumps({k: data[k] for k in ("run", "meta", "summary")}, indent=1))
    md = markdown(run_id, meta, summary, results)
    for label, other in compare or []:
        md += f"\n## Compared with the {label}\n\n```\n{diff(other, data)}\n```\n"
    (d / "report.md").write_text(md)
    (d / "report.html").write_text(to_html(run_id, meta, summary, results))
    return d


def load_run(path: Path) -> dict[str, Any]:
    p = path / "results.json" if path.is_dir() else path
    return json.loads(p.read_text())


def previous_run(out: Path, brain: str) -> dict[str, Any] | None:
    """The latest saved run of this brain under `out` (run ids start with a timestamp)."""
    if not out.exists():
        return None
    for d in sorted((p for p in out.iterdir() if (p / "results.json").exists()), reverse=True):
        try:
            data = load_run(d)
        except (OSError, ValueError):
            continue
        if data.get("meta", {}).get("brain") == brain:
            return data
    return None


def markdown(run_id: str, meta: dict[str, Any], s: dict[str, Any], results: list[CaseResult]) -> str:
    rate = f" ({100 * s['pass_rate']:.0f}%)" if s.get("pass_rate") is not None else ""
    lines = [f"# Eval run {run_id}", "",
             f"Brain **{meta.get('brain')}** ({meta.get('models', '')}), prompt {meta.get('prompt_hash')}, "
             f"entities {meta.get('entities_hash')}, LLM mode {meta.get('llm_mode')}, search {meta.get('search')}, "
             f"judge {meta.get('judge_model', '-')}.", "",
             f"**{s['passed']}/{s['ran']} passed{rate}**, {s['skipped']} skipped. "
             f"Cost ${s['cost_usd']}, {s['tokens']} tokens.", ""]
    if s["must_pass_failed"]:
        lines += [f"**Must-pass failures: {', '.join(s['must_pass_failed'])}**", ""]
    if s.get("over_budget"):
        lines += [f"Over the latency budget (soft): {', '.join(s['over_budget'])}", ""]
    if s.get("wer_mean") is not None:
        lines += [f"Mean word error rate of spoken steps: {s['wer_mean']:.3f}", ""]
    for title, key in (("File", "by_file"), ("Tag", "by_tag"), ("Voice", "by_voice")):
        if s.get(key):
            lines += [f"| {title} | Passed |", "|---|---|"] + [f"| {k} | {v} |" for k, v in s[key].items()] + [""]
    if s["latency"]:
        lines += ["| Latency (ms) | p50 | p90 | n |", "|---|---|---|---|"]
        lines += [f"| {k} | {v['p50']} | {v['p90']} | {v['n']} |" for k, v in s["latency"].items()] + [""]
    fails = sorted((r for r in results if not r.passed and not r.skipped), key=lambda r: not r.must_pass)
    if fails:
        lines += ["## Failures (must-pass first)", ""]
        for r in fails:
            lines.append(f"- **{r.id}** ({r.file}){' — must pass' if r.must_pass else ''}")
            for st in r.steps:
                lines.append(f"  - said {st['input']!r} → reply {st['reply']!r}; tools "
                             f"{[(t['name'], t.get('args')) for t in st['tools']]}")
            for f in r.fails:
                lines.append(f"  - ✗ {f}")
        lines.append("")
    slow = [r for r in results if getattr(r, "soft_fails", None)]
    if slow:
        lines += ["## Over the latency budget", ""] + [f"- {r.id}: {'; '.join(r.soft_fails)}" for r in slow] + [""]
    skipped = [r for r in results if r.skipped]
    if skipped:
        lines += ["## Skipped", ""] + [f"- {r.id}: {r.skipped}" for r in skipped] + [""]
    lines += ["## All cases", "", "| Case | Result | Failed checks | Reply |", "|---|---|---|---|"]
    for r in results:
        mark = "skip" if r.skipped else ("pass" if r.passed else "**FAIL**")
        reply = " / ".join(st["reply"] for st in r.steps).replace("|", "\\|").replace("\n", " ")
        why = "; ".join(r.fails).replace("|", "\\|").replace("\n", " ") if not r.skipped else r.skipped
        lines.append(f"| {r.id} | {mark} | {why[:160]} | {reply[:120]} |")
    return "\n".join(lines) + "\n"


def to_html(run_id: str, meta: dict[str, Any], s: dict[str, Any], results: list[CaseResult]) -> str:
    e = html.escape
    rows = []
    for r in results:
        cls = "skip" if r.skipped else ("pass" if r.passed else "fail")
        detail = "<br>".join(
            f"<b>{e(str(st['input']))}</b> → {e(st['reply'])}<br><code>{e(json.dumps([(t['name'], t.get('args')) for t in st['tools']]))}</code>"
            for st in r.steps)
        rows.append(f"<tr class={cls}><td>{e(r.id)}</td><td>{cls}</td><td>{detail}</td>"
                    f"<td>{'<br>'.join(e(f) for f in r.fails) or e(r.skipped)}</td></tr>")
    lat = "".join(f"<tr><td>{e(k)}</td><td>{v['p50']}</td><td>{v['p90']}</td><td>{v['n']}</td></tr>"
                  for k, v in s["latency"].items())
    return f"""<!doctype html><html><head><meta charset=utf-8><meta name=viewport content="width=device-width">
<title>Eval {e(run_id)}</title><style>body{{font:14px system-ui;margin:16px;background:#111;color:#ddd}}
table{{border-collapse:collapse;width:100%}} td,th{{border-bottom:1px solid #333;padding:4px;vertical-align:top;text-align:left}}
.fail td:nth-child(2){{color:#f77;font-weight:bold}} .pass td:nth-child(2){{color:#7d7}} .skip{{opacity:.6}} code{{font-size:12px}}</style></head>
<body><h1>Eval {e(run_id)}</h1><p>Brain <b>{e(str(meta.get('brain')))}</b> · {s['passed']}/{s['ran']} passed · {s['skipped']} skipped ·
${s['cost_usd']}</p><table><tr><th>Stage</th><th>p50 ms</th><th>p90 ms</th><th>n</th></tr>{lat}</table><br>
<table><tr><th>Case</th><th>Result</th><th>Exchange</th><th>Why</th></tr>{''.join(rows)}</table></body></html>"""


def diff(a: dict[str, Any], b: dict[str, Any]) -> str:
    ra = {r["id"]: r for r in a["results"]}
    rb = {r["id"]: r for r in b["results"]}
    newly_fail = [i for i in rb if i in ra and ra[i]["passed"] and not rb[i]["passed"] and not rb[i]["skipped"]]
    newly_pass = [i for i in rb if i in ra and not ra[i]["passed"] and rb[i]["passed"]]
    out = [f"{a['run']} -> {b['run']}",
           f"passed {a['summary']['passed']}/{a['summary']['ran']} -> {b['summary']['passed']}/{b['summary']['ran']}",
           f"cost ${a['summary']['cost_usd']} -> ${b['summary']['cost_usd']}"]
    for k in sorted(set(a["summary"]["latency"]) | set(b["summary"]["latency"])):
        la, lb = a["summary"]["latency"].get(k, {}), b["summary"]["latency"].get(k, {})
        out.append(f"{k}: p50 {la.get('p50')} -> {lb.get('p50')}, p90 {la.get('p90')} -> {lb.get('p90')}")
    out.append("newly failing: " + (", ".join(newly_fail) or "none"))
    for i in newly_fail:
        out += [f"  {i}: {f}" for f in rb[i]["fails"]]
    out.append("newly passing: " + (", ".join(newly_pass) or "none"))
    return "\n".join(out)
