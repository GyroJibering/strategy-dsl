"""Local durable experiment queue. Independent trials run in separate processes.

SQLite is the authoritative lifecycle record. Output files alone never prove
success. Retries preserve the frozen spec and allocate a new attempt directory.
"""
from contextlib import contextmanager
import hashlib
import html
import itertools
import json
import multiprocessing
import os
from pathlib import Path
import platform
import re
import shutil
import socket
import signal
import sqlite3
import subprocess
import time
import tempfile
import traceback
import uuid

from .data import Dataset, sha256_file
from .ir import Strategy, StrategyError
from .native import Native, build
from .runtime import Interpreter
from .io import load_json


TERMINAL = {"succeeded", "failed", "cancelled"}


def _json(value):
    try:
        return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False)
    except (ValueError, TypeError) as exc:
        raise StrategyError("Experiment metadata must be finite JSON data") from exc


def runtime_fingerprint():
    directory = Path(__file__).parent
    sources = {p.name: p.read_bytes() for p in [*directory.glob("*.py"), *directory.glob("*.hpp")]}
    return _sources_fingerprint(sources)


def _sources_fingerprint(sources):
    digest = hashlib.sha256()
    for name in sorted(sources):
        digest.update(name.encode() + b"\0" + sources[name] + b"\0")
    return digest.hexdigest()


def _id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{32}", value):
        raise StrategyError("Attempt ID must be 32 lowercase hexadecimal characters")
    return value


def _compiler_identity(path=None):
    path = path or shutil.which("clang++") or shutil.which("g++")
    if not path:
        raise StrategyError("C++17 compiler not found for native experiment")
    try:
        result = subprocess.run([str(path), "--version"], capture_output=True, text=True, check=True, timeout=15)
    except (OSError, subprocess.SubprocessError) as exc:
        raise StrategyError("Cannot identify native compiler: %s" % exc) from exc
    return dict(path=str(Path(path).absolute()), version=result.stdout)


class Cancelled(Exception):
    pass


class ExperimentStore:
    def __init__(self, directory):
        self.directory = Path(directory).resolve()
        self.directory.mkdir(parents=True, exist_ok=True)
        self.database = self.directory / "experiments.sqlite"
        with self._connection() as db:
            db.execute("PRAGMA journal_mode=WAL")
        with self._transaction() as db:
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if tables and "metadata" not in tables:
                raise StrategyError("Existing database is not an experiment store")
            db.execute("CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            version = db.execute("SELECT value FROM metadata WHERE key='version'").fetchone()
            if version is not None and version[0] != "1":
                raise StrategyError("Unsupported experiment store version")
            db.execute("INSERT OR IGNORE INTO metadata VALUES ('version', '1')")
            db.execute('''CREATE TABLE IF NOT EXISTS attempts (
                id TEXT PRIMARY KEY, trial_key TEXT NOT NULL, attempt_no INTEGER NOT NULL,
                retry_of TEXT, spec TEXT NOT NULL, status TEXT NOT NULL,
                created REAL NOT NULL, started REAL, finished REAL,
                cancel_requested INTEGER NOT NULL DEFAULT 0, processed INTEGER NOT NULL DEFAULT 0,
                worker_token TEXT, worker_pid INTEGER, worker_host TEXT, heartbeat REAL,
                error TEXT, result TEXT, UNIQUE(trial_key, attempt_no))''')
            db.execute("CREATE INDEX IF NOT EXISTS attempts_status ON attempts(status, created)")

    @contextmanager
    def _connection(self):
        db = sqlite3.connect(str(self.database), timeout=30, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout=30000")
        db.execute("PRAGMA synchronous=FULL")
        try:
            yield db
        finally:
            db.close()

    @contextmanager
    def _transaction(self):
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
            except BaseException:
                db.execute("ROLLBACK")
                raise
            else:
                db.execute("COMMIT")

    @staticmethod
    def _decode(row):
        if row is None:
            raise StrategyError("Unknown experiment attempt")
        result = dict(row)
        for key in ("spec", "error", "result"):
            result[key] = json.loads(result[key]) if result[key] is not None else None
        result["cancel_requested"] = bool(result["cancel_requested"])
        return result

    def get(self, attempt_id):
        with self._connection() as db:
            return self._decode(db.execute("SELECT * FROM attempts WHERE id=?", (_id(attempt_id),)).fetchone())

    def list(self, status=None):
        if status is not None and status not in TERMINAL | {"queued", "running"}:
            raise StrategyError("Unknown experiment status")
        with self._connection() as db:
            rows = db.execute("SELECT * FROM attempts" + (" WHERE status=?" if status else "") + " ORDER BY rowid",
                              (status,) if status else ()).fetchall()
            return [self._decode(row) for row in rows]

    def _insert(self, db, spec, trial_key, retry_of=None):
        attempt_id = uuid.uuid4().hex
        number = db.execute("SELECT COALESCE(MAX(attempt_no),0)+1 FROM attempts WHERE trial_key=?", (trial_key,)).fetchone()[0]
        db.execute("INSERT INTO attempts(id,trial_key,attempt_no,retry_of,spec,status,created) VALUES(?,?,?,?,?,'queued',?)",
                   (attempt_id, trial_key, number, retry_of, _json(spec), time.time()))
        return attempt_id

    def _archive_runtime(self):
        directory = Path(__file__).parent
        sources = {p.name: p.read_bytes() for p in [*directory.glob("*.py"), *directory.glob("*.hpp")]}
        fingerprint = _sources_fingerprint(sources)
        root = self.directory / "runtimes"
        root.mkdir(exist_ok=True)
        target = root / fingerprint
        expected = {name: hashlib.sha256(data).hexdigest() for name, data in sources.items()}
        if not target.exists():
            with tempfile.TemporaryDirectory(prefix=".preparing-", dir=root) as temporary:
                bundle = Path(temporary) / "bundle"
                package = bundle / "strategy_dsl"
                package.mkdir(parents=True)
                for name, data in sources.items():
                    (package / name).write_bytes(data)
                (bundle / "runtime.json").write_text(_json(dict(version=1, runtime=fingerprint, files=expected)), encoding="utf-8")
                if runtime_fingerprint() != fingerprint:
                    raise StrategyError("Runtime source changed during archival; retry submission")
                try:
                    bundle.rename(target)
                except OSError:
                    if not target.is_dir():
                        raise
                    # A concurrent submitter may have published the same version.
        manifest = load_json(target / "runtime.json")
        if manifest != dict(version=1, runtime=fingerprint, files=expected):
            raise StrategyError("Archived runtime manifest was modified")
        package = target / "strategy_dsl"
        actual = {p.name: p.read_bytes() for p in [*package.glob("*.py"), *package.glob("*.hpp")]}
        if _sources_fingerprint(actual) != fingerprint:
            raise StrategyError("Archived runtime sources were modified")
        return fingerprint, str(target)

    def _prepare(self, strategy, dataset_directory, parameters=None, backend="reference"):
        if backend not in ("reference", "native"):
            raise StrategyError("Experiment backend must be reference or native")
        strategy.validate()
        if parameters is not None and (not isinstance(parameters, dict) or any(not isinstance(k, str) for k in parameters)):
            raise StrategyError("Parameters must be a JSON object with string keys")
        parameters = json.loads(_json(parameters or {}))
        dataset = dataset_directory if isinstance(dataset_directory, Dataset) else Dataset(dataset_directory, strategy)
        types = lambda s: {n.config["field"]: n.dtype for n in s.nodes if n.op == "input"}
        if types(dataset.strategy) != types(strategy):
            raise StrategyError("Dataset inputs do not match this strategy")
        runtime, runtime_directory = self._archive_runtime()
        compiler = _compiler_identity() if backend == "native" else None
        spec = dict(version=1, strategy=strategy.to_dict(), strategy_fingerprint=strategy.fingerprint,
                    dataset_directory=str(dataset.directory), dataset_identity=dataset.identity,
                    parameters=parameters, backend=backend, compiler=compiler,
                    runtime=runtime, runtime_directory=runtime_directory,
                    environment=dict(python=platform.python_version(), system=platform.system(), machine=platform.machine()))
        identity = dict(strategy=strategy.fingerprint, dataset=dataset.fingerprint,
                        parameters=parameters, backend=backend, compiler=compiler,
                        runtime=spec["runtime"], environment=spec["environment"])
        trial_key = hashlib.sha256(_json(identity).encode()).hexdigest()
        return spec, trial_key

    def submit(self, strategy, dataset_directory, parameters=None, backend="reference"):
        spec, trial_key = self._prepare(strategy, dataset_directory, parameters, backend)
        with self._transaction() as db:
            return self._insert(db, spec, trial_key)

    def submit_grid(self, factory, grid, dataset_directory, backend="reference", max_trials=1024):
        """Build all graphs before submission. Factory is trusted local Python code.

        Parameters are recorded metadata; the frozen IR is the actual executable
        definition. There is no implicit modification of arbitrary IR constants.
        """
        if not isinstance(grid, dict) or any(not isinstance(k, str) for k in grid):
            raise StrategyError("Grid must map parameter names to finite lists")
        if type(max_trials) is not int or max_trials < 1:
            raise StrategyError("max_trials must be positive")
        total = 1
        for choices in grid.values():
            if not isinstance(choices, (list, tuple)) or not choices:
                raise StrategyError("Each parameter requires a nonempty list")
            total *= len(choices)
        if total > max_trials:
            raise StrategyError("Grid exceeds max_trials")
        plans = []
        for values in itertools.product(*grid.values()):
            parameters = dict(zip(grid, values))
            _json(parameters)
            strategy = factory(**parameters)
            if not isinstance(strategy, Strategy):
                raise StrategyError("Factory must return a Strategy")
            strategy.validate()
            plans.append((strategy, parameters))
        # Validate bytes once for the grid; workers independently verify before
        # each replay. All graph/schema/metadata checks precede the atomic enqueue.
        dataset = Dataset(dataset_directory, plans[0][0])
        specs = [self._prepare(strategy, dataset, parameters, backend) for strategy, parameters in plans]
        with self._transaction() as db:
            return [self._insert(db, spec, key) for spec, key in specs]

    def cancel(self, attempt_id):
        with self._transaction() as db:
            row = db.execute("SELECT status FROM attempts WHERE id=?", (_id(attempt_id),)).fetchone()
            if row is None:
                raise StrategyError("Unknown experiment attempt")
            if row[0] in TERMINAL:
                return False
            if row[0] == "queued":
                db.execute("UPDATE attempts SET status='cancelled',cancel_requested=1,finished=? WHERE id=?",
                           (time.time(), attempt_id))
            else:
                db.execute("UPDATE attempts SET cancel_requested=1 WHERE id=?", (attempt_id,))
            return True

    def retry(self, attempt_id):
        with self._transaction() as db:
            row = self._decode(db.execute("SELECT * FROM attempts WHERE id=?", (_id(attempt_id),)).fetchone())
            if row["status"] not in {"failed", "cancelled"}:
                raise StrategyError("Only failed or cancelled attempts can be retried")
            return self._insert(db, row["spec"], row["trial_key"], row["id"])

    def _claim(self, worker_token, attempts=None):
        with self._transaction() as db:
            clause = " AND id IN (%s)" % ",".join("?" for _ in attempts) if attempts else ""
            row = db.execute("SELECT * FROM attempts WHERE status='queued'" + clause + " ORDER BY rowid LIMIT 1",
                             tuple(attempts) if attempts else ()).fetchone()
            if row is None:
                return None
            now = time.time()
            db.execute("UPDATE attempts SET status='running',started=?,heartbeat=?,worker_token=?,worker_pid=?,worker_host=? WHERE id=?",
                       (now, now, worker_token, os.getpid(), socket.gethostname(), row["id"]))
            return self._decode(row)

    def _control(self, attempt_id, token, processed):
        with self._transaction() as db:
            row = db.execute("SELECT status,worker_token,cancel_requested FROM attempts WHERE id=?", (attempt_id,)).fetchone()
            if row is None or row[0] != "running" or row[1] != token or row[2]:
                raise Cancelled("Cancellation requested or worker ownership lost")
            db.execute("UPDATE attempts SET processed=?,heartbeat=? WHERE id=?", (processed, time.time(), attempt_id))

    def _finish_error(self, attempt_id, token, error, processed):
        with self._transaction() as db:
            row = db.execute("SELECT status,worker_token,cancel_requested FROM attempts WHERE id=?", (attempt_id,)).fetchone()
            if row is not None and row[0] == "running" and row[1] == token:
                status = "cancelled" if row[2] or error["type"] == "Cancelled" else "failed"
                db.execute("UPDATE attempts SET status=?,finished=?,processed=?,error=? WHERE id=?",
                           (status, time.time(), processed, _json(error), attempt_id))

    def _publish(self, attempt_id, token, summary, partial):
        summary_path = partial.with_name("summary.json")
        summary_path.write_text(_json(summary), encoding="utf-8")
        # Hash potentially large files before taking the write lock, so one
        # publisher does not stall cancellation/heartbeats of other workers.
        result = dict(summary=summary, files={"outputs.jsonl": sha256_file(partial),
                                              "summary.json": sha256_file(summary_path)})
        # Serialize final publication with cancellation. A completed attempt wins
        # only if it commits before cancel(); otherwise no success is published.
        with self._transaction() as db:
            row = db.execute("SELECT status,worker_token,cancel_requested FROM attempts WHERE id=?", (attempt_id,)).fetchone()
            if row is None or row[0] != "running" or row[1] != token or row[2]:
                raise Cancelled("Cancelled before publication")
            final = partial.with_name("outputs.jsonl")
            partial.rename(final)
            db.execute("UPDATE attempts SET status='succeeded',finished=?,processed=?,result=? WHERE id=?",
                       (time.time(), summary["events"], _json(result), attempt_id))

    def result(self, attempt_id):
        attempt = self.get(attempt_id)
        if attempt["status"] != "succeeded":
            raise StrategyError("Attempt has no completed result: " + attempt["status"])
        result = attempt["result"]
        if set(result["files"]) != {"outputs.jsonl", "summary.json"}:
            raise StrategyError("Invalid result file layout")
        for name, expected in result["files"].items():
            if sha256_file(self.directory / "runs" / attempt_id / name) != expected:
                raise StrategyError("Experiment output checksum mismatch: " + name)
        return result

    def recover_orphaned(self):
        """Recover only confirmed absent local PIDs, never heartbeat timeouts."""
        recovered = []
        for attempt in self.list("running"):
            if attempt["worker_host"] != socket.gethostname():
                continue
            try:
                os.kill(attempt["worker_pid"], 0)
            except ProcessLookupError:
                error = dict(type="WorkerLost", message="Local worker PID no longer exists")
                self._finish_error(attempt["id"], attempt["worker_token"], error, attempt["processed"])
                recovered.append(attempt["id"])
            except PermissionError:
                pass  # Liveness cannot be disproved; leave state unchanged.
        return recovered

    def run(self, workers=1, attempts=None):
        """Drain queued attempts in foreground; may be called by multiple runners.

        Returns attempts owned by this runner, not historical failures. Ctrl-C
        requests cooperative cancellation of this runner's active jobs; queued
        jobs and other runners are untouched.
        """
        if type(workers) is not int or not 1 <= workers <= 32:
            raise StrategyError("workers must be an integer between 1 and 32")
        if attempts is not None:
            if not isinstance(attempts, (list, tuple)) or not attempts or len(attempts) > 1024:
                raise StrategyError("attempts must be a nonempty list of at most 1024 IDs")
            attempts = tuple(_id(attempt) for attempt in attempts)
            for attempt in attempts:
                self.get(attempt)
        context = multiprocessing.get_context("spawn")
        stop = context.Event()
        processes = [(uuid.uuid4().hex, None) for _ in range(workers)]
        started = []
        def stop_owned():
            stop.set()
            owned = {token for token, _ in started}
            for attempt in self.list("running"):
                if attempt["worker_token"] in owned:
                    self.cancel(attempt["id"])
            for _, process in started:
                process.join()
        try:
            for token, _ in processes:
                process = context.Process(target=_worker, args=(str(self.directory), token, stop, attempts))
                process.start()
                started.append((token, process))
            while any(process.is_alive() for _, process in started):
                for _, process in started:
                    process.join(timeout=0.1)
        except KeyboardInterrupt:
            stop_owned()
            raise
        except BaseException:
            stop_owned()
            raise
        finally:
            for token, process in started:
                if process.exitcode is not None:
                    for attempt in self.list("running"):
                        if attempt["worker_token"] == token:
                            self._finish_error(attempt["id"], token,
                                               dict(type="WorkerExited", message="Worker exited with code %s" % process.exitcode),
                                               attempt["processed"])
        owned = {token for token, _ in started}
        rows = [row for row in self.list() if row["worker_token"] in owned]
        if not rows and any(process.exitcode for _, process in started):
            raise StrategyError("Experiment worker failed before claiming a task")
        return rows

    def export_report(self):
        """Static offline snapshot, never a claim of live status or strategy PnL."""
        rows = self.list()
        counts = {status: sum(row["status"] == status for row in rows)
                  for status in ("queued", "running", "succeeded", "failed", "cancelled")}
        table = []
        for row in rows:
            row["result_integrity"] = "not_applicable"
            if row["status"] == "succeeded":
                try:
                    self.result(row["id"])
                    row["result_integrity"] = "verified"
                except (OSError, StrategyError) as exc:
                    row["result_integrity"] = "error: " + str(exc)
            result = row["result"]["summary"] if row["result"] else {}
            link = ('<a href="../../runs/%s/outputs.jsonl">输出 JSONL</a>' % row["id"]
                    if row["result_integrity"] == "verified" else "")
            error = row["error"]["message"] if row["error"] else ""
            cells = [row["id"], str(row["attempt_no"]), row["status"] + ("（已请求取消）" if row["cancel_requested"] else ""),
                     _json(row["spec"]["parameters"]), row["spec"]["backend"], str(row["processed"]),
                     _json(result.get("outputs", {})), error, row["result_integrity"]]
            table.append("<tr>" + "".join("<td><pre>%s</pre></td>" % html.escape(c) for c in cells) + "<td>" + link + "</td></tr>")
        reports = self.directory / "reports"
        reports.mkdir(exist_ok=True)
        target = Path(tempfile.mkdtemp(prefix="snapshot-", dir=reports))
        payload = dict(version=1, generated_at=time.time(), counts=counts, attempts=rows)
        (target / "experiments.json").write_text(_json(payload), encoding="utf-8")
        markup = '''<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>参数实验记录</title>
<style>body{font:14px system-ui;margin:28px;background:#f7f9fb;color:#192833}table{border-collapse:collapse;background:white}
th,td{padding:10px;text-align:left;vertical-align:top;border:1px solid #dbe2e9}pre{white-space:pre-wrap;overflow-wrap:anywhere;max-width:300px;margin:0}
input{padding:10px;width:300px}section{overflow:auto;margin-top:20px}a{color:#075eb5}</style>
<h1>参数实验记录</h1><p>这是导出时的状态快照，不是实时监控。统计是因子/信号输出分布，不是收益或回测表现。</p>
<p>%s</p><p><a href="experiments.json">完整记录 JSON</a></p>
<label>筛选参数、状态或错误 <input id="filter" placeholder="例如 failed 或 window"></label>
<section><table><thead><tr><th>尝试 ID</th><th>次数</th><th>状态</th><th>参数</th><th>后端</th><th>已处理事件</th>
<th>输出统计</th><th>失败原因</th><th>结果完整性</th><th>结果</th></tr></thead><tbody>%s</tbody></table></section>
<script>document.getElementById('filter').addEventListener('input',function(){const q=this.value.toLowerCase();
document.querySelectorAll('tbody tr').forEach(function(row){row.hidden=!row.textContent.toLowerCase().includes(q);});});</script></html>''' % (
            html.escape(_json(counts)), "".join(table))
        (target / "report.html").write_text(markup, encoding="utf-8")
        return target


def _execute(store, attempt, token, stop=None):
    attempt_id, spec = attempt["id"], attempt["spec"]
    target = store.directory / "runs" / attempt_id
    engine, processed = None, 0
    started = time.perf_counter()
    def control():
        if stop is not None and stop.is_set():
            raise Cancelled("Runner stopped")
        store._control(attempt_id, token, processed)
    try:
        target.mkdir(parents=True, exist_ok=False)
        (target / "spec.json").write_text(_json(spec), encoding="utf-8")
        control()
        if runtime_fingerprint() != spec["runtime"]:
            raise StrategyError("Runtime changed since submission; submit a new trial for the new code")
        environment = dict(python=platform.python_version(), system=platform.system(), machine=platform.machine())
        if environment != spec["environment"]:
            raise StrategyError("Execution environment differs from the submitted experiment")
        strategy = Strategy.from_dict(spec["strategy"])
        if strategy.fingerprint != spec["strategy_fingerprint"]:
            raise StrategyError("Frozen strategy fingerprint mismatch")
        dataset = Dataset(spec["dataset_directory"], strategy)
        if dataset.identity != spec["dataset_identity"]:
            raise StrategyError("Dataset version changed since submission")
        if spec["backend"] == "native":
            if _compiler_identity(spec["compiler"]["path"]) != spec["compiler"]:
                raise StrategyError("Compiler changed since submission")
            artifact = build(strategy, target / "builds", compiler=spec["compiler"]["path"])
            if load_json(artifact / "manifest.json")["compiler"] != spec["compiler"]["version"]:
                raise StrategyError("Compiler changed during build")
        else:
            artifact = None
        engine = Native(strategy, artifact) if artifact else Interpreter(strategy)
        control()
        metrics = {}
        for name, index in strategy.outputs:
            dtype = strategy.nodes[index].dtype
            metrics[name] = dict(dtype=dtype, valid=0, invalid=0)
            metrics[name].update(dict(true=0, false=0) if dtype == "bool" else dict(min=None, max=None))
        partial = target / "outputs.partial.jsonl"
        replay_start, last_poll = time.perf_counter(), 0.0
        with partial.open("w", encoding="utf-8") as stream:
            for event in dataset:
                now = time.perf_counter()
                if processed % 128 == 0 or now - last_poll >= 0.25:
                    control()
                    last_poll = now
                outputs = engine.step(event)
                stream.write(_json(dict(symbol=event.symbol, arrival_seq=event.arrival_seq,
                                        event_time=event.event_time, available_at=event.available_at,
                                        outputs=outputs)) + "\n")
                processed += 1
                for name, value in outputs.items():
                    stat = metrics[name]
                    stat["invalid" if value is None else "valid"] += 1
                    if value is not None:
                        if stat["dtype"] == "bool":
                            stat["true" if value else "false"] += 1
                        else:
                            stat["min"] = value if stat["min"] is None else min(stat["min"], value)
                            stat["max"] = value if stat["max"] is None else max(stat["max"], value)
        summary = dict(events=processed, outputs=metrics, dataset=dataset.fingerprint,
                       strategy=strategy.fingerprint, parameters=spec["parameters"], backend=spec["backend"],
                       runtime=spec["runtime"], environment=environment,
                       compiler=spec["compiler"],
                       artifact=str(artifact) if artifact else None,
                       replay_seconds=time.perf_counter() - replay_start,
                       wall_seconds=time.perf_counter() - started)
        control()
        store._publish(attempt_id, token, summary, partial)
    except Exception as exc:
        error = dict(type=type(exc).__name__, message=str(exc), traceback=traceback.format_exc())
        store._finish_error(attempt_id, token, error, processed)
    finally:
        if isinstance(engine, Native):
            engine.close()


def _worker(directory, token, stop, attempts=None):
    # The foreground runner handles Ctrl-C and requests cooperative cancellation.
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    store = ExperimentStore(directory)
    while not stop.is_set():
        attempt = store._claim(token, attempts)
        if attempt is None:
            return
        _execute(store, attempt, token, stop)
