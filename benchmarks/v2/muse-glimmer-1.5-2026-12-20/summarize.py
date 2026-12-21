"""Summarize bench-coding.py runs in this folder (reads *.bench.json + *.meta.json)."""
import json, statistics, sys
from pathlib import Path

d = Path(__file__).parent
rows = []
for b in sorted(d.glob("*.bench.json")):
    name = b.name[: -len(".bench.json")]
    r = json.loads(b.read_text(encoding="utf-8"))
    meta_path = d / f"{name}.meta.json"
    m = json.loads(meta_path.read_text(encoding="utf-8-sig")) if meta_path.exists() else {}
    tl = r.get("timings_log", [])[1:]  # first call is the 8-token ping
    tps = [t["timings"]["predicted_per_second"] for t in tl if t.get("timings") and t["timings"].get("predicted_per_second") is not None]
    ptps = [t["timings"]["prompt_per_second"] for t in tl if t.get("timings") and t["timings"].get("prompt_per_second") is not None]
    comp = [(t.get("usage") or {}).get("completion_tokens", 0) for t in tl]
    dn = sum((t.get("timings") or {}).get("draft_n", 0) or 0 for t in tl)
    da = sum((t.get("timings") or {}).get("draft_n_accepted", 0) or 0 for t in tl)
    trunc = [t for t in tl if t.get("finish_reason") == "length"]
    errs = [x["id"] for k in ("humaneval", "workflow_code", "workflow_debug", "tools") for x in r[k]
            if x.get("error") and (k != "humaneval" or x["error"].startswith("http"))]
    he_fail = [x["id"] for x in r["humaneval"] if not x.get("pass_")]
    tool_fail = [f'{x["id"]}: {"; ".join(x.get("reasons") or [x.get("error", "")])}' for x in r["tools"] if not x.get("pass_")]
    tool_native = sum(1 for x in r["tools"] if x.get("note") == "native")
    s = r["summary"]
    rows.append(dict(
        name=name,
        reasoning_effort=r.get("reasoning_effort"),
        temperature=r.get("temperature"),
        he=f'{s["humaneval_passed"]}/{s["humaneval_total"]}',
        tools=f'{s["tools_passed"]}/{s["tools_total"]}',
        tool_native=f"{tool_native}/{len(r['tools'])}",
        he_fail=he_fail,
        tool_fail=tool_fail,
        errors=errs,
        wall_s=m.get("bench_seconds"),
        load_s=m.get("load_seconds"),
        vram_peak=m.get("vram_peak"),
        median_prompt_tps=round(statistics.median(ptps), 1) if ptps else None,
        median_tps=round(statistics.median(tps), 1) if tps else None,
        avg_out_tok=round(statistics.mean(comp)) if comp else None,
        max_out_tok=max(comp) if comp else None,
        total_out_tok=sum(comp),
        truncated=len(trunc),
        tasks=len(tl),
        draft_accept=f"{da}/{dn} ({da / dn:.0%})" if dn else "n/a",
        avg_reasoning_chars=round(statistics.mean([t.get("reasoning_chars", 0) for t in tl])) if tl else None,
    ))
json.dump(rows, sys.stdout, indent=2)
