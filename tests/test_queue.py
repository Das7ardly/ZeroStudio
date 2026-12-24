"""Job queue with a fake engine (a small Python script), so no MKVToolNix is needed. Needs PySide6."""
import json
import os
import sys
import time

import pytest

pytest.importorskip("PySide6.QtCore")
from PySide6.QtCore import QCoreApplication  # noqa: E402

from zerostudio import jobs as jobs_module  # noqa: E402
from zerostudio.commands import build_mux_args, redirect_outputs, split_parts  # noqa: E402
from zerostudio.jobs import DONE, ERROR, QUEUED, RUNNING, STOPPED, WARN, Job, JobQueue  # noqa: E402
from zerostudio.mediainfo import Track  # noqa: E402
from zerostudio.settings import Settings  # noqa: E402

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the fake engine is a shebang script")

# args: [-o FILE | N:FILE | steps]. "fail" = exit 2, "slow" = 30 s, "progress" = 2 s of progress, "split" = 2 parts
ENGINE = f"""#!{sys.executable}
import json, os, sys, time
args = json.load(open(sys.argv[1][1:], encoding="utf-8"))[2:]
out = [args[i + 1] for i, a in enumerate(args) if a == "-o"] + [a.split(":", 1)[1] for a in args if a[:2] == "0:"]
for f in out:
    if "split" in args:
        root, ext = os.path.splitext(f)
        for n in (1, 2):
            open(f"{{root}}-00{{n}}{{ext}}", "w").write("new")
    else:
        open(f, "w").write("new")
if "slow" in args:
    time.sleep(30)
if "progress" in args:
    for i in range(20):
        print(f"#GUI#progress {{i}}%", flush=True)
        time.sleep(0.1)
sys.exit(2 if "fail" in args else 0)
"""


class FakeEngine:
    def __init__(self, path):
        self.path = str(path)

    def tool(self, _name):
        return self.path


@pytest.fixture
def make_queue(tmp_path, monkeypatch):
    monkeypatch.setenv("ZEROSTUDIO_DATA_DIR", str(tmp_path / "data"))
    app = QCoreApplication.instance() or QCoreApplication([])
    exe = tmp_path / "engine"
    exe.write_text(ENGINE, encoding="utf-8")
    exe.chmod(0o755)
    made = []

    def make():
        q = JobQueue(FakeEngine(exe), Settings(max_parallel=4))
        made.append(q)
        return q
    make.app = app
    yield make
    for q in made:
        q.shutdown()


def wait(cond, secs=10):
    end = time.time() + secs
    while not cond() and time.time() < end:
        QCoreApplication.processEvents()
        time.sleep(0.01)
    return cond()


def mux(out, *extra, **kw):
    return Job("mux", "m", ["-o", str(out), *extra], output=str(out), outputs=[str(out)], **kw)


def leftovers(folder):
    return [n for n in os.listdir(folder) if n.startswith(".zs-")]


def test_success_replaces_old_file(make_queue, tmp_path):
    out = tmp_path / "a.mkv"
    out.write_text("old")
    q = make_queue()
    job = q.add(mux(out))
    assert wait(lambda: not q.busy())
    assert (job.status, out.read_text(), leftovers(tmp_path)) == (DONE, "new", [])


def test_failure_and_stop_keep_old_file(make_queue, tmp_path):
    q = make_queue()
    a, b = tmp_path / "a.mkv", tmp_path / "b.mkv"
    a.write_text("old")
    b.write_text("old")
    failed, slow = q.add(mux(a, "fail")), q.add(mux(b, "slow"))
    assert wait(lambda: failed.status == ERROR and os.path.exists(os.path.join(slow.work_dir, "b.mkv")))
    q.stop(slow.id)
    assert wait(lambda: slow.status == STOPPED)
    assert (a.read_text(), b.read_text(), leftovers(tmp_path)) == ("old", "old", [])


def test_stopped_extraction_leaves_nothing(make_queue, tmp_path):
    q = make_queue()
    out = tmp_path / "x.srt"
    job = q.add(Job("extract", "x", ["in.mkv", "tracks", f"0:{out}", "slow"], output=str(tmp_path), outputs=[str(out)]))
    assert wait(lambda: os.path.exists(os.path.join(job.work_dir, "x.srt")))
    q.stop(job.id)
    assert wait(lambda: job.status == STOPPED)
    assert not out.exists() and not leftovers(tmp_path)


def test_locked_old_file_saves_beside(make_queue, tmp_path, monkeypatch):
    out = tmp_path / "a.mkv"
    out.write_text("old")
    real = os.replace

    def replace(src, dst):
        if os.path.basename(dst) == "a.mkv":
            raise PermissionError(13, "in use")
        real(src, dst)
    monkeypatch.setattr(jobs_module.os, "replace", replace)
    q = make_queue()
    job = q.add(mux(out))
    assert wait(lambda: not q.busy())
    assert job.status == WARN and out.read_text() == "old"
    assert job.output == str(tmp_path / "a (2).mkv") and (tmp_path / "a (2).mkv").read_text() == "new"


def test_split_output_points_at_first_part(make_queue, tmp_path):
    q = make_queue()
    out = tmp_path / "a.mkv"
    job = q.add(mux(out, "split"))
    assert wait(lambda: not q.busy())
    assert job.output == str(tmp_path / "a-001.mkv") and os.path.exists(job.output)
    assert [os.path.basename(p) for p in split_parts(str(out))] == ["a-001.mkv", "a-002.mkv"]
    q.retry(job.id)
    assert wait(lambda: job.status == DONE) and job.output.endswith("a-001.mkv")


def test_jobs_on_one_file_wait(make_queue, tmp_path):
    f, other = str(tmp_path / "a.mkv"), str(tmp_path / "b.mkv")
    q = make_queue()
    one = q.add(Job("edit", "1", [f, "progress"], inputs=[f]))
    two = q.add(Job("edit", "2", [f, "progress"], inputs=[f]))
    three = q.add(mux(tmp_path / "out.mkv", inputs=[f]))
    free = q.add(Job("edit", "4", [other, "progress"], inputs=[other]))
    assert [j.status for j in (one, two, three, free)] == [RUNNING, QUEUED, QUEUED, RUNNING]
    assert wait(lambda: two.status == RUNNING)
    assert one.status == DONE and three.status == QUEUED
    assert wait(lambda: not q.busy()) and three.status == DONE


def test_queue_saved_during_progress_and_cleaned_after_crash(make_queue, tmp_path):
    q = make_queue()
    job = q.add(mux(tmp_path / "a.mkv", "progress"))
    path = tmp_path / "data" / "queue.json"
    assert wait(lambda: path.exists() and job.id in path.read_text(encoding="utf-8"), 1.5)
    assert job.status == RUNNING
    saved = path.read_text(encoding="utf-8")
    second = make_queue()                 # another window: must not touch the first one's work
    second.restore()
    assert second.jobs == [] and os.path.isdir(job.work_dir)
    assert wait(lambda: not q.busy())
    q.shutdown()
    path.write_text(saved, encoding="utf-8")          # as if the PC had lost power while the job ran
    os.makedirs(job.work_dir)
    third = make_queue()
    third.restore()
    assert [j.status for j in third.jobs] == [STOPPED] and not leftovers(tmp_path)


def test_queue_from_190(tmp_path):
    job = Job.from_dict({"kind": "mux", "title": "t", "args": [], "delete_on_fail": str(tmp_path / "a.mkv")})
    assert job.outputs == [str(tmp_path / "a.mkv")]


def test_redirect_only_outputs():
    src, out = "/v/a.mkv", "/v/b.mkv"
    assert redirect_outputs("mux", ["-o", out, src, out], [out], "/t") == ["-o", os.path.join("/t", "b.mkv"), src, out]
    assert redirect_outputs("extract", [src, "tracks", "2:/v/x.srt", "tags", "/v/t.xml"], ["/v/x.srt", "/v/t.xml"], "/t") \
        == [src, "tracks", "2:" + os.path.join("/t", "x.srt"), "tags", os.path.join("/t", "t.xml")]


def test_regional_language_kept():
    t = Track(id=0, type="subtitles", codec="SRT", language="por", props={"language_ietf": "pt-BR"})
    assert (t.language_tag("por"), t.language_tag("bul")) == ("pt-BR", "bul")
    spec = {"output": "o", "inputs": [{"path": "p", "tracks": [{"id": 0, "type": "subtitles", "language": t.language_tag("por")}]}]}
    assert "0:pt-BR" in build_mux_args(spec)
