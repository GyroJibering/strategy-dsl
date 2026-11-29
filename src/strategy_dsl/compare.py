"""Streaming migration checks, independent checkpoints and bounded reproductions.

The full normalized prefix remains available for audit and adapters without
snapshot support. Compact bundles retain each backend's own state and input tail.
"""
from collections import deque
from dataclasses import replace
import hashlib
import html
import json
import math
from pathlib import Path
import tempfile
import time

from .ir import StrategyError
from .runtime import Interpreter, Event
from .data import Dataset
from .io import parse_json
from .repro import capture_checkpoint, write_checkpoint, export_reproduction


def same_value(left, right, dtype, atol, rtol):
    if left is None or right is None:
        return left is None and right is None
    if dtype == "bool":
        return type(left) is bool and type(right) is bool and left == right
    if type(left) not in (float, int) or type(right) not in (float, int):
        return False
    return math.isfinite(left) and math.isfinite(right) and math.isclose(left, right, abs_tol=atol, rel_tol=rtol)


def _find_mismatch(strategy, reference, native, expected, actual, original_output, check_original, atol, rtol):
    if not isinstance(actual, dict) or set(actual) != set(expected):
        raise StrategyError("Native adapter must return exactly the declared output names")
    if len(reference.last_trace) != len(strategy.nodes) or len(native.last_trace) != len(strategy.nodes):
        raise StrategyError("Backend trace length does not match the IR")
    for i, (left, right) in enumerate(zip(reference.last_trace, native.last_trace)):
        node = strategy.nodes[i]
        if not same_value(left, right, node.dtype, atol, rtol):
            return dict(stage="interpreter_vs_native", node=i, op=node.op, source=node.source,
                        reference=left, actual=right, localization="first_divergent_ir_node")
    for name, i in strategy.outputs:
        node = strategy.nodes[i]
        if not same_value(expected[name], actual[name], node.dtype, atol, rtol):
            return dict(stage="interpreter_vs_native", output=name, node=i, op=node.op, source=node.source,
                        reference=expected[name], actual=actual[name], localization="output_mapping")
    if check_original:
        if not isinstance(original_output, dict) or set(original_output) != set(expected):
            raise StrategyError("Original adapter must return exactly the declared output names")
        for name, i in strategy.outputs:
            node = strategy.nodes[i]
            if not same_value(expected[name], original_output[name], node.dtype, atol, rtol):
                return dict(stage="original_vs_interpreter", output=name, node=i, op=node.op,
                            source=node.source, reference=expected[name], actual=original_output[name],
                            localization="output_anchor_only")
    return None


def compare(strategy, events, native, directory, original=None, atol=1e-12, rtol=1e-12, checkpoint_interval=1000):
    """Consume an ordered stream once. `native` and `original` must be fresh engines.

    An original adapter implements step(normalized_event) -> exact output mapping.
    Original code is user-trusted local Python, not sandboxed. Both inputs and
    factor outputs may be confidential; reports and replay stay in directory.
    """
    for tolerance in (atol, rtol):
        if type(tolerance) not in (int, float) or not math.isfinite(tolerance) or tolerance < 0:
            raise StrategyError("Tolerances must be finite nonnegative numbers")
    if type(checkpoint_interval) is not int or checkpoint_interval < 0:
        raise StrategyError("checkpoint_interval must be a nonnegative integer; 0 disables checkpoints")
    if native.strategy.fingerprint != strategy.fingerprint or native.gate.last_seq != -1:
        raise StrategyError("Comparison requires a fresh native engine for this strategy")
    parent = Path(directory)
    parent.mkdir(parents=True, exist_ok=True)
    target = Path(tempfile.mkdtemp(prefix="check-", dir=parent)).resolve()
    reference = Interpreter(strategy)
    digest = hashlib.sha256()
    recent = deque(maxlen=30)
    report = dict(version=1, strategy=strategy.fingerprint, strategy_name=strategy.name,
                  status="running", consumed_events=0, matched_events=0,
                  native_compared_events=0, original_compared_events=0,
                  original_python="provided_unchecked" if original is not None else "not_provided",
                  atol=atol, rtol=rtol, mismatch=None, error=None,
                  diagnostic_mode="all_nodes", replay_kind="complete_prefix_from_initial_state",
                  checkpoint_interval=checkpoint_interval, checkpoint_count=0, checkpoint_seconds=0.0,
                  diagnostic_replay_events=0, diagnostic_replay_seconds=0.0, reproduction=None)
    report["input_identity"] = events.identity if isinstance(events, Dataset) else None
    checkpoint = None
    def save_checkpoint(replay):
        started = time.perf_counter()
        state = capture_checkpoint(strategy, reference, native, original, report["consumed_events"],
                                   replay.tell(), digest.hexdigest())
        replay.flush()
        write_checkpoint(target / "checkpoint.json", state)
        report["checkpoint_count"] += 1
        report["checkpoint_seconds"] += time.perf_counter() - started
        return state
    with (target / "replay.jsonl").open("wb") as replay:
        try:
            if checkpoint_interval:
                checkpoint = save_checkpoint(replay)
            for raw in events:
                # Validate before dispatch; every adapter receives the same normalized values.
                normalized = reference.gate.prepare(raw)
                event = replace(raw, values=normalized)
                line = (json.dumps(event.to_dict(), sort_keys=True, allow_nan=False) + "\n").encode()
                replay.write(line)
                digest.update(line)
                expected = reference.step(event)
                actual = native.step(event)
                original_output = original.step(event) if original is not None else None
                report["consumed_events"] += 1
                recent.append(dict(event=event.to_dict(), reference=expected, native=actual,
                                   original=original_output))
                mismatch = _find_mismatch(strategy, reference, native, expected, actual, original_output,
                                          original is not None, atol, rtol)
                report["native_compared_events"] += 1
                if original is not None and (mismatch is None or mismatch["stage"] == "original_vs_interpreter"):
                    report["original_python"] = "checked"
                    report["original_compared_events"] += 1
                if mismatch is not None:
                    replay.flush()
                    started = time.perf_counter()
                    rewind = Interpreter(strategy)
                    if checkpoint is not None:
                        rewind.restore(checkpoint["reference"])
                    with (target / "replay.jsonl").open("rb") as source:
                        source.seek(checkpoint["byte_offset"] if checkpoint else 0)
                        for line in source:
                            earlier = Event(**parse_json(line))
                            if earlier.arrival_seq == event.arrival_seq:
                                break
                            rewind.step(earlier)
                            report["diagnostic_replay_events"] += 1
                    report["diagnostic_replay_seconds"] = time.perf_counter() - started
                    mismatch.update(event=event.to_dict(), state_before=rewind.snapshot())
                    report["mismatch"] = mismatch
                    report["status"] = "mismatch"
                    report["reproduction"] = export_reproduction(target, strategy, checkpoint, mismatch,
                                                                  report["consumed_events"], native, original, atol, rtol)
                    break
                report["matched_events"] += 1
                if checkpoint_interval and report["consumed_events"] % checkpoint_interval == 0:
                    checkpoint = save_checkpoint(replay)
            else:
                report["status"] = "passed" if report["consumed_events"] else "empty"
        except Exception as exc:
            report["status"] = "error"
            report["error"] = dict(type=type(exc).__name__, message=str(exc))
    report["data_prefix_sha256"] = digest.hexdigest()
    report["recent"] = list(recent)
    report["directory"] = str(target)
    (target / "strategy.json").write_text(json.dumps(strategy.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    # Raw adapters may return NaN or non-JSON objects. Diagnostics remain writable.
    clean = _json_safe(report)
    (target / "report.json").write_text(json.dumps(clean, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    (target / "report.html").write_text(render_report(clean), encoding="utf-8")
    return clean


def _json_safe(value):
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    if type(value) is float and not math.isfinite(value):
        return repr(value)
    if value is None or type(value) in (str, int, float, bool):
        return value
    return repr(value)


def render_report(report):
    def dump(value):
        return html.escape(json.dumps(value, ensure_ascii=False, indent=2))
    rows = []
    for item in report["recent"]:
        event = item["event"]
        rows.append("<tr><td>%s</td><td>%s</td><td><pre>%s</pre></td><td><pre>%s</pre></td>"
                    "<td><pre>%s</pre></td><td><pre>%s</pre></td></tr>" % (
                        event["arrival_seq"], html.escape(event["symbol"]), dump(event["values"]),
                        dump(item["reference"]), dump(item["native"]), dump(item["original"])))
    metadata = {k: v for k, v in report.items() if k not in ("recent", "mismatch")}
    reproduction_link = (' · <a href="reproduction/manifest.json">带状态复现包清单</a>'
                         if report.get("reproduction") else "")
    return '''<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Strategy DSL 一致性报告</title>
<style>body{font:15px system-ui,sans-serif;margin:32px;color:#192833;background:#f7f9fb}
h1{font-size:26px}section{background:white;border:1px solid #dbe2e9;padding:20px;margin:20px 0;border-radius:8px}
table{border-collapse:collapse;width:100%%}th,td{text-align:left;border-bottom:1px solid #dbe2e9;padding:10px;vertical-align:top}
pre{white-space:pre-wrap;overflow-wrap:anywhere;font-size:12px}input{padding:10px;width:280px;max-width:90%%}
.scroll{overflow:auto}a{color:#075eb5}</style>
<h1>%s · %s</h1><p>本地验证报告。通过仅代表本次已消费输入的一致性，不代表策略有效或可直接实盘。</p>
<p><a href="report.json">结构化报告</a> · <a href="replay.jsonl">完整预热回放前缀</a> · <a href="strategy.json">Strategy IR</a>%s</p>
<section><h2>首个差异 / 失败信息</h2><pre>%s</pre>
<p>original_vs_interpreter 只能定位到输出对应的 IR 节点。复现包包含独立后端状态和检查点后的事件；原适配器不支持恢复时保留完整预热前缀。导出不等于验证复现成功，也不声称数学上的最小片段。</p></section>
<section><h2>最近最多 30 个已执行事件</h2><label>筛选标的或内容 <input id="filter" placeholder="例如 AAA"></label>
<div class="scroll"><table><thead><tr><th>到达序号</th><th>标的</th><th>输入</th><th>解释器</th><th>C++</th><th>原 Python</th></tr></thead>
<tbody>%s</tbody></table></div></section>
<section><h2>运行清单</h2><pre>%s</pre></section>
<script>document.getElementById('filter').addEventListener('input',function(){
const q=this.value.toLowerCase();document.querySelectorAll('tbody tr').forEach(function(row){
row.hidden=!row.textContent.toLowerCase().includes(q);});});</script></html>''' % (
        html.escape(report["strategy_name"]), html.escape(report["status"]), reproduction_link,
        dump(report["mismatch"] or report["error"] or "未发现差异"), "".join(rows), dump(metadata))
