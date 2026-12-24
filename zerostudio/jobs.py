"""Job queue: runs mkvmerge / mkvextract / mkvpropedit with QProcess (non-blocking)."""
import json
import os
import re
import shutil
import time
import uuid
from dataclasses import asdict, dataclass, field

from PySide6.QtCore import QLockFile, QObject, QProcess, QProcessEnvironment, QTimer, Signal

from .commands import compare_result, quote_cmd, redirect_outputs, unique_path
from .engine import child_env
from .mediainfo import IdentifyError, parse_identify
from .paths import data_dir, sub_dir

QUEUED, RUNNING, DONE, WARN, ERROR, STOPPED = "Queued", "Running", "Done", "Done (warnings)", "Error", "Stopped"
ACTIVE = (QUEUED, RUNNING)
FINISHED = (DONE, WARN, ERROR, STOPPED)
KIND_TOOL = {"mux": "mkvmerge", "extract": "mkvextract", "edit": "mkvpropedit"}
INTERRUPTED = "Interrupted (app closed)"
_PROGRESS = re.compile(r"#GUI#progress\s+(\d+)%")


@dataclass
class Job:
    kind: str                     # mux | extract | edit
    title: str
    args: list
    output: str = ""              # file or folder to open/show
    outputs: list = field(default_factory=list)   # files the job creates; written to work_dir first, moved when done
    inputs: list = field(default_factory=list)    # files the job reads (edit: the file it changes)
    expect: dict = field(default_factory=dict)    # mux: what the result must contain (commands.expected_result)
    originals: list = field(default_factory=list)  # mux: files that may go to the Recycle Bin once checked
    checked: bool = False         # the finished file was read back and has everything that was planned, full length
    pre_args: list = field(default_factory=list)  # optional mkvmerge step run first (remux non-MKV for extract)
    temp_file: str = ""           # removed when the job ends, whatever the result
    stage: int = 0                # 0 = pre step (if any), 1 = main tool
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    status: str = QUEUED
    progress: int = 0
    message: str = ""
    log: list = field(default_factory=list)
    created: float = field(default_factory=time.time)
    started: float = 0.0
    finished: float = 0.0

    @property
    def in_pre(self):
        return bool(self.pre_args) and self.stage == 0

    @property
    def tool(self):
        return "mkvmerge" if self.in_pre else KIND_TOOL[self.kind]

    @property
    def work_dir(self):
        """Temporary folder next to the output (same drive, so moving the finished file is instant)."""
        return os.path.join(os.path.dirname(os.path.abspath(self.outputs[0])), f".zs-{self.id}") if self.outputs else ""

    def files(self):
        """(files it writes, files it reads), comparable between jobs."""
        def norm(paths):
            return {os.path.normcase(os.path.abspath(p)) for p in paths if p}
        if self.kind == "edit":
            return norm(self.inputs or self.args[:1]), set()
        return norm(self.outputs), norm(self.inputs)

    def to_dict(self):
        d = asdict(self)
        d["log"] = self.log[-50:]
        return d

    @classmethod
    def from_dict(cls, d):
        names = cls.__dataclass_fields__.keys()
        if d.get("kind") == "mux" and d.get("delete_on_fail") and not d.get("outputs"):   # queue saved by 1.9.0
            d = dict(d, outputs=[d["delete_on_fail"]])
        return cls(**{k: v for k, v in d.items() if k in names})


class JobQueue(QObject):
    job_added = Signal(str)
    job_changed = Signal(str)
    job_removed = Signal(str)
    job_finished = Signal(str)
    counts_changed = Signal()

    def __init__(self, engine, settings, history=None, parent=None):
        super().__init__(parent)
        self.engine = engine
        self.settings = settings
        self.history = history
        self.jobs = []                 # ordered list of Job
        self.procs = {}                # job id -> QProcess
        self._buffers = {}
        self._stopping = set()
        self._checking = {}            # job id -> exit code of the mux whose result is being read back
        self._removed = {}             # job id -> Job removed from the list while its engine was still running
        self._save_timer = QTimer(self, singleShot=True, interval=500, timeout=self.save)
        # Only one ZeroStudio window owns the saved queue; a second one must not clean up or overwrite its jobs
        self._lock = QLockFile(str(data_dir() / "queue.lock"))
        self._lock.setStaleLockTime(0)
        self._owner = self._lock.tryLock(100)

    # ---------- public API ----------
    def get(self, job_id):
        for j in self.jobs:
            if j.id == job_id:
                return j
        return None

    def index_of(self, job_id):
        for i, j in enumerate(self.jobs):
            if j.id == job_id:
                return i
        return -1

    def add(self, job: Job):
        self.jobs.append(job)
        self.job_added.emit(job.id)
        self._changed_counts()
        self._pump()
        return job

    def stop(self, job_id):
        job = self.get(job_id)
        if not job:
            return
        if job.status == RUNNING and job_id in self.procs:
            self._stopping.add(job_id)
            self.procs[job_id].kill()
        elif job.status == QUEUED:
            job.status = STOPPED
            job.message = "Stopped before start"
            self._emit(job)

    def retry(self, job_id):
        job = self.get(job_id)
        if job and job.status in (ERROR, STOPPED, WARN, DONE):
            job.status, job.progress, job.message, job.log = QUEUED, 0, "", []
            job.stage = 0
            job.checked = False
            self._emit(job)
            self._pump()

    def remove(self, job_id):
        job = self.get(job_id)
        if not job:
            return
        if job.status == RUNNING and job_id in self.procs:
            self._removed[job_id] = job    # _done() deletes its partial output once the engine has exited
            self.stop(job_id)
        self.jobs.remove(job)
        self.job_removed.emit(job_id)
        self._changed_counts()

    def clear_finished(self):
        for j in [j for j in self.jobs if j.status in (DONE, WARN)]:
            self.remove(j.id)

    def stop_all(self):
        for j in list(self.jobs):
            if j.status in ACTIVE:
                self.stop(j.id)

    def counts(self):
        r = sum(1 for j in self.jobs if j.status == RUNNING)
        q = sum(1 for j in self.jobs if j.status == QUEUED)
        e = sum(1 for j in self.jobs if j.status == ERROR)
        return r, q, e

    def busy(self):
        return any(j.status in ACTIVE for j in self.jobs)

    def command_line(self, job):
        main = quote_cmd(self.engine.tool(KIND_TOOL[job.kind]) or KIND_TOOL[job.kind], job.args)
        if job.pre_args:
            return quote_cmd(self.engine.tool("mkvmerge") or "mkvmerge", job.pre_args) + "\n" + main
        return main

    # ---------- running ----------
    def _pump(self):
        running = sum(1 for j in self.jobs if j.status == RUNNING)
        limit = max(1, int(self.settings.max_parallel or 1))
        # A job waits while an earlier or running one writes a file it needs, or needs a file it writes
        # (two edits of one MKV, an edit of a file that is being muxed ...)
        writes, reads = set(), set()
        for job in [j for j in self.jobs if j.status == RUNNING] + list(self._removed.values()):
            w, r = job.files()
            writes |= w
            reads |= r
        for job in [j for j in self.jobs if j.status == QUEUED]:
            if running >= limit:
                break
            w, r = job.files()
            if not (w & (writes | reads) or r & writes):
                self._start(job)
                running += 1
            writes |= w
            reads |= r
        self._changed_counts()

    def _start(self, job, keep_log=False):
        program = self.engine.tool(job.tool)
        if not program:
            job.status, job.message = ERROR, "MKVToolNix not found. Set its folder in Settings."
            self._remove_temp(job)
            self._finish_bookkeeping(job)
            return
        args = job.pre_args if job.in_pre else job.args
        if job.outputs and not job.in_pre:
            if job.kind == "mux":
                job.output = job.outputs[0]      # a split job run again points at its first part
            try:
                self._remove_partial(job)
                os.makedirs(job.work_dir)
            except OSError as e:
                job.status, job.message = ERROR, f"Cannot write to the output folder: {e.strerror or e}"
                self._remove_temp(job)
                self._finish_bookkeeping(job)
                return
            args = redirect_outputs(job.kind, args, job.outputs, job.work_dir)
        optfile = sub_dir("tmp") / f"{job.id}.json"
        # Force UTF-8 console output so logs with Cyrillic names read correctly on any Windows code page
        optfile.write_text(json.dumps(["--output-charset", "UTF-8"] + args, ensure_ascii=False), encoding="utf-8")
        proc = QProcess(self)
        env = QProcessEnvironment()
        for k, v in child_env().items():
            env.insert(k, v)
        proc.setProcessEnvironment(env)
        proc.setProcessChannelMode(QProcess.MergedChannels)
        proc.readyReadStandardOutput.connect(lambda jid=job.id: self._read(jid))
        proc.finished.connect(lambda code, st, jid=job.id: self._done(jid, code, st))
        proc.errorOccurred.connect(lambda err, jid=job.id: self._error(jid, err))
        self.procs[job.id] = proc
        self._buffers[job.id] = b""
        if keep_log:
            job.status = RUNNING
        else:
            job.status, job.progress, job.message, job.log = RUNNING, 0, "", []
            job.started = time.time()
        job.log.append("$ " + quote_cmd(program, args))
        self._emit(job)
        proc.start(program, ["@" + str(optfile)])

    def _read(self, job_id):
        proc, job = self.procs.get(job_id), self.get(job_id)
        if not proc or not job:
            return
        buf = self._buffers.get(job_id, b"") + bytes(proc.readAllStandardOutput())
        *lines, rest = re.split(rb"\r\n|\n|\r", buf)
        self._buffers[job_id] = rest
        changed = progressed = False
        for raw in lines:
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            m = _PROGRESS.match(line)
            if m:
                pct = int(m.group(1))
                if job.pre_args:  # two steps: remux = 0-50 %, extract = 50-100 %
                    pct = pct // 2 + (0 if job.in_pre else 50)
                progressed = progressed or pct != job.progress
                job.progress = pct
                continue
            if line.startswith("#GUI#error"):
                line = "Error: " + line[len("#GUI#error"):].strip()
                job.message = line
            elif line.startswith("#GUI#warning"):
                line = "Warning: " + line[len("#GUI#warning"):].strip()
                if not job.message:
                    job.message = line
            elif line.startswith("#GUI#"):
                continue
            job.log.append(line)
            if len(job.log) > 2000:
                del job.log[1:500]
            changed = True
        if changed or progressed:
            self._emit(job, save=changed)

    def _error(self, job_id, err):
        job = self.get(job_id)
        if job and err == QProcess.FailedToStart and job_id in self._checking:
            code = self._checking.pop(job_id)
            self._cleanup(job_id)
            self._checked(job, b"", code)
        elif job and err == QProcess.FailedToStart:
            job.status, job.message = ERROR, f"Could not start {job.tool}"
            self._cleanup(job_id)
            self._remove_partial(job)
            self._remove_temp(job)
            self._finish_bookkeeping(job)

    def _done(self, job_id, code, status):
        job = self.get(job_id)
        if job_id in self._checking:
            mux_code = self._checking.pop(job_id)
            raw = self._buffers.get(job_id, b"") + bytes(self.procs[job_id].readAllStandardOutput())
            self._cleanup(job_id)
            if job and job_id not in self._stopping:
                self._checked(job, raw, mux_code)
                return
        else:
            self._read(job_id)
        rest = self._buffers.get(job_id, b"").decode("utf-8", "replace").strip()
        if job and rest and not rest.startswith("#GUI#"):
            job.log.append(rest)
        self._cleanup(job_id)
        if not job:
            gone = self._removed.pop(job_id, None)
            self._stopping.discard(job_id)
            if gone:
                self._remove_partial(gone)
                self._remove_temp(gone)
                QTimer.singleShot(0, self._pump)
            return
        if job_id in self._stopping:
            self._stopping.discard(job_id)
            job.status, job.message = STOPPED, "Stopped by user"
        elif status == QProcess.CrashExit:
            job.status, job.message = ERROR, job.message or f"{job.tool} crashed"
        elif job.in_pre and code in (0, 1):
            job.stage = 1             # remux done: run the real tool on the temp file
            job.log.append("Remux to temporary MKV finished, extracting...")
            self._start(job, keep_log=True)
            return
        elif code in (0, 1) and job.kind == "mux" and job.expect and self._start_check(job, code):
            return
        elif code in (0, 1):
            job.status, job.progress = (WARN if code else DONE), 100
            if not code:
                job.message = ""
            self._deliver(job)
        else:
            job.status = ERROR
            if not job.message:
                tail = [line for line in job.log[1:] if line.strip()]
                job.message = tail[-1] if tail else f"{job.tool} exited with code {code}"
        if job.status == STOPPED or (job.status == ERROR and code not in (0, 1)) or status == QProcess.CrashExit:
            self._remove_partial(job)
        self._remove_temp(job)
        self._finish_bookkeeping(job)

    # ---------- check after muxing ----------
    def _start_check(self, job, code):
        """Read the new file back with mkvmerge -J before it replaces anything. False = nothing to read."""
        path = os.path.join(job.work_dir, os.path.basename(job.outputs[0])) if job.outputs else ""
        if not os.path.isfile(path):
            return False
        proc = QProcess(self)
        env = QProcessEnvironment()
        for k, v in child_env().items():
            env.insert(k, v)
        proc.setProcessEnvironment(env)
        self._checking[job.id] = code
        self._buffers[job.id] = b""
        self.procs[job.id] = proc
        proc.finished.connect(lambda c, st, jid=job.id: self._done(jid, c, st))
        proc.errorOccurred.connect(lambda err, jid=job.id: self._error(jid, err))
        job.progress = 100
        job.log.append("Reading the new file back to check it...")
        self._emit(job)
        proc.start(self.engine.tool("mkvmerge"), ["-J", path])
        return True

    def _checked(self, job, raw, code):
        try:
            problems = compare_result(job.expect, parse_identify(json.loads(raw.decode("utf-8", "replace")), job.output))
        except (ValueError, KeyError, IdentifyError) as e:
            problems = [f"could not be read back ({e})"]
        job.progress = 100
        job.status = WARN if code or problems else DONE
        if problems:
            job.message = "Check the result: " + "; ".join(problems)
            job.log.append(job.message)
        else:
            job.message = job.message if code else ""
            job.checked = bool(job.expect.get("duration_ns"))
            job.log.append("Checked: all planned tracks are there" + (", full length" if job.checked else
                           " (the source does not say how long it is, so the length was not compared)"))
        self._deliver(job, keep_old=bool(problems))
        if job.status == ERROR:
            job.checked = False
        self._remove_temp(job)
        self._finish_bookkeeping(job)

    def recyclable(self, jobs=None):
        """[(job, [files])]: originals of checked jobs that nothing else in the queue still needs."""
        busy = set()
        for j in self.jobs:
            if j.status not in (DONE, WARN):        # waiting, running, or failed and may be run again
                w, r = j.files()
                busy |= w | r | {os.path.normcase(os.path.abspath(p)) for p in j.originals}
        results = {os.path.normcase(os.path.abspath(j.output)) for j in self.jobs if j.kind == "mux" and j.output}
        out = []
        for j in (self.jobs if jobs is None else jobs):
            if not (j.checked and j.status in (DONE, WARN) and os.path.isfile(j.output)):
                continue
            files = [p for p in j.originals if os.path.isfile(p)
                     and os.path.normcase(os.path.abspath(p)) not in busy | results]
            if files:
                out.append((j, files))
        return out

    @staticmethod
    def _remove_partial(job):
        if job.outputs:
            shutil.rmtree(job.work_dir, ignore_errors=True)

    @staticmethod
    def _replace(src, dst):
        """os.replace, with a short retry: virus scanners hold new files open for a moment."""
        for wait in (0.1, 0.3, 0):
            try:
                os.replace(src, dst)
                return
            except PermissionError:
                if not wait:
                    raise
                time.sleep(wait)

    def _deliver(self, job, keep_old=False):
        """The engine succeeded: move everything it wrote from work_dir to the real output folder."""
        if not job.outputs:
            return
        work = job.work_dir
        target = os.path.dirname(work)
        moved, renamed = [], []
        try:
            for name in sorted(os.listdir(work)):
                src, dst = os.path.join(work, name), os.path.join(target, name)
                if keep_old and os.path.exists(dst):      # the check found something: don't replace the old file
                    dst = unique_path(dst)
                try:
                    self._replace(src, dst)
                except OSError:           # the old file is open in a player: keep it, save the new one beside it
                    dst = unique_path(dst)
                    self._replace(src, dst)
                    renamed.append(os.path.basename(dst))
                moved.append(dst)
        except OSError as e:
            job.status, job.message = ERROR, f"Finished, but the result could not be moved out of {work}: {e.strerror or e}"
            job.log.append(job.message)
            return
        shutil.rmtree(work, ignore_errors=True)
        if job.kind == "mux":
            if not moved:
                job.status, job.message = ERROR, "mkvmerge finished without writing a file"
                return
            if job.output not in moved:
                job.output = moved[0]
            if len(moved) > 1:
                job.log.append(f"{len(moved)} parts: " + ", ".join(os.path.basename(m) for m in moved))
        if renamed:
            job.status = WARN
            job.message = (job.message + ". " if job.message else "") + "The old file could not be replaced (is it open?), saved as " + ", ".join(renamed)
            job.log.append(job.message)

    @staticmethod
    def _remove_temp(job):
        if job.temp_file:
            try:
                os.remove(job.temp_file)
            except OSError:
                pass

    def _cleanup(self, job_id):
        proc = self.procs.pop(job_id, None)
        if proc:
            proc.deleteLater()
        self._buffers.pop(job_id, None)
        try:
            os.remove(sub_dir("tmp") / f"{job_id}.json")
        except OSError:
            pass

    def _finish_bookkeeping(self, job):
        job.finished = time.time()
        self._emit(job)
        if self.history is not None:
            try:
                self.history.add(job.kind, job.title, job.output, job.status, job.message,
                                 "\n".join(job.log[-300:]), self.command_line(job))
            except Exception:
                pass
        self.job_finished.emit(job.id)
        QTimer.singleShot(0, self._pump)

    def _emit(self, job, save=True):
        self.job_changed.emit(job.id)
        if save:
            self._changed_counts()

    def _changed_counts(self):
        self.counts_changed.emit()
        if not self._save_timer.isActive():     # restarting it would put the save off for as long as things change
            self._save_timer.start()

    def shutdown(self):
        """Kill running engines (app is closing); partial mux outputs are removed."""
        for job_id, proc in list(self.procs.items()):
            job = self.get(job_id) or self._removed.pop(job_id, None)
            proc.blockSignals(True)
            proc.kill()
            proc.waitForFinished(3000)
            if job:
                self._remove_partial(job)
                self._remove_temp(job)
            self._cleanup(job_id)
        self._save_timer.stop()
        self.save()
        self._lock.unlock()

    # ---------- persistence ----------
    @staticmethod
    def _path():
        return data_dir() / "queue.json"

    def save(self):
        if not self._owner:
            return
        keep = [j.to_dict() for j in self.jobs if j.status in (QUEUED, RUNNING, STOPPED, ERROR)]
        for d in keep:
            if d["status"] in (RUNNING, QUEUED):
                d["status"], d["message"], d["progress"] = STOPPED, INTERRUPTED, 0
            d["stage"] = 0
        try:
            tmp = self._path().with_suffix(".tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(keep, f, ensure_ascii=False, indent=1)
                f.flush()
                os.fsync(f.fileno())
            tmp.replace(self._path())
        except OSError:
            pass

    def restore(self):
        if not self._owner:
            return
        try:
            items = json.loads(self._path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        for d in items:
            try:
                job = Job.from_dict(d)
            except TypeError:
                continue
            if job.message == INTERRUPTED:      # after a crash or power cut the unfinished files are still there
                self._remove_partial(job)
                self._remove_temp(job)
            self.jobs.append(job)
            self.job_added.emit(job.id)
        self.counts_changed.emit()
