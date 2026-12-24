"""Check and fix the timing of added subtitles with alass (github.com/kaegi/alass, GPL-3.0, separate download).

The reference is a text subtitle inside the episode when there is one, else the episode's audio. alass only says
how to move the lines, never whether the result makes sense, so the match is scored here before and after."""
import hashlib
import os
import re
import shutil
import subprocess
import sys
import time
import zipfile

from . import mkvsetup, subconv
from .batch import is_image_sub, is_sdh
from .engine import IS_WIN, NO_WINDOW, child_env
from .paths import data_dir, sub_dir

URL = "https://github.com/kaegi/alass/releases/download/v2.0.0/alass-windows64.zip"
SHA256 = "e81a72f97f592910e909a2352d6b8c0de0801c51ac1383bad4ebf3f2ecdd2fd8"
SYNC_EXTS = (".srt", ".ass", ".ssa")
IN_SYNC, SHIFTED, AUDIO, NO_MATCH, FAILED = "In sync", "Shifted", "Shifted (from audio)", "No reliable match", "Failed"
MIN_SCORE = 0.45          # unrelated dialogue lands around 0.1-0.2, the same dialogue in two languages at 0.6-0.9
TOLERANCE = 200           # ms; smaller shifts are not worth a new file


class SyncError(Exception):
    pass


class Cancelled(SyncError):
    pass


# ---------- alass itself ----------
def _folder():
    return data_dir() / "bin" / "alass"


def alass_exe():
    """Path of alass, or '' when it is not installed."""
    if IS_WIN:
        exe = _folder() / "bin" / "alass-cli.exe"
        return str(exe) if exe.exists() else (shutil.which("alass-cli") or "")
    return shutil.which("alass-cli") or shutil.which("alass") or ""


def supported():
    return sys.platform == "win32"


def install(progress=None, cancelled=None, status=None):
    """Download alass (with the ffmpeg it uses for audio) into ZeroStudio's data folder."""
    say = status or (lambda _t: None)
    say("Downloading alass 2.0.0...")
    archive = sub_dir("tmp") / "alass.zip"
    mkvsetup.download(URL, archive, progress, cancelled)
    try:
        say("Unpacking alass...")
        h = hashlib.sha256()
        with open(archive, "rb") as f:
            for block in iter(lambda: f.read(1 << 20), b""):
                h.update(block)
        if h.hexdigest() != SHA256:
            raise mkvsetup.SetupError("The downloaded file is not the expected alass 2.0.0. Nothing was installed.")
        work = sub_dir("tmp") / "alass-unpack"
        shutil.rmtree(work, ignore_errors=True)
        with zipfile.ZipFile(archive) as z:
            z.extractall(work)
        shutil.rmtree(_folder(), ignore_errors=True)
        _folder().parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(work / "alass-windows64"), str(_folder()))
        shutil.rmtree(work, ignore_errors=True)
    finally:
        try:
            os.remove(archive)
        except OSError:
            pass
    return str(_folder()), "2.0.0"


def _env():
    env = child_env()
    for var, exe in (("ALASS_FFMPEG_PATH", "ffmpeg.exe"), ("ALASS_FFPROBE_PATH", "ffprobe.exe")):
        p = _folder() / "ffmpeg" / "bin" / exe
        if IS_WIN and p.exists():
            env[var] = str(p)
    return env


def _run(cmd, cancelled=None, ok=(0,)):
    """Run a tool to its end; output goes through a file so a chatty tool never blocks."""
    log = sub_dir("tmp") / f"sync-{os.getpid()}-{time.time_ns()}.log"
    try:
        with open(log, "wb") as out:
            try:
                proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                        creationflags=NO_WINDOW, env=_env())
            except OSError as e:
                raise SyncError(f"Could not start {os.path.basename(cmd[0])}: {e}")
            while proc.poll() is None:
                if cancelled and cancelled():
                    proc.kill()
                    proc.wait()
                    raise Cancelled("Cancelled")
                time.sleep(0.05)
        text = log.read_bytes().decode("utf-8", "replace")
        if proc.returncode not in ok:
            lines = [x.strip() for x in re.split(r"[\r\n]+", text) if x.strip()]
            raise SyncError(next((x for x in lines if "rror" in x), lines[-1] if lines else f"exit code {proc.returncode}"))
        return text
    finally:
        try:
            os.remove(log)
        except OSError:
            pass


# ---------- timings ----------
_SRT = re.compile(r"(\d+):(\d+):(\d+)[,.](\d+)[ \t]*-->[ \t]*(\d+):(\d+):(\d+)[,.](\d+)")
_ASS = re.compile(r"(?m)^Dialogue:[^,\n]*,\s*(\d+):(\d+):(\d+)[.:](\d+)\s*,\s*(\d+):(\d+):(\d+)[.:](\d+)")


def timings(text):
    """[(start, end)] in ms, in file order."""
    def ms(h, m, s, f):
        return (int(h) * 3600 + int(m) * 60 + int(s)) * 1000 + int(f.ljust(3, "0")[:3])
    rx = _ASS if _ASS.search(text) else _SRT
    return [(ms(*g[:4]), ms(*g[4:])) for g in rx.findall(text)]


def match_score(a, b):
    """How well two sets of subtitle times agree on when people speak: correlation of the two on/off signals,
    about 0 = no relation, 1 = identical. Lines are compared in steps of 0.1 s."""
    def bits(rows):
        v = 0
        for start, end in rows:
            s, e = max(0, start) // 100, max(0, end) // 100
            if 0 < e - s < 200:          # skip empty lines and 20 s+ credits
                v |= ((1 << (e - s)) - 1) << s
        return v
    x, y = bits(a), bits(b)
    n = max(x.bit_length(), y.bit_length())
    if not x or not y:
        return 0.0
    nx, ny, both = x.bit_count(), y.bit_count(), (x & y).bit_count()
    den = (nx * (n - nx) * ny * (n - ny)) ** 0.5
    return (n * both - nx * ny) / den if den else 0.0


def seconds(ms):
    return f"{ms / 1000:+.1f} s"


def describe(before, after):
    """('+2.4 s', biggest shift in ms, number of parts with their own shift). Lines that ended up before the start of the film are left out."""
    d = [(b[0], a[0] - b[0]) for b, a in zip(before, after) if a[1] > 0 and a[0] > 0]
    if not d:
        return "", 0, 0
    shifts = [x for _, x in d]
    big = max(shifts, key=abs)
    if max(shifts) - min(shifts) <= TOLERANCE:
        mid = sorted(shifts)[len(shifts) // 2]
        return seconds(mid), abs(mid), 1
    # another frame rate: the shift grows evenly from the first to the last line
    (t0, s0), (t1, s1) = d[0], d[-1]
    slope = (s1 - s0) / max(1, t1 - t0)
    if all(abs(s0 + slope * (t - t0) - s) <= 300 for t, s in d):
        return f"{seconds(s0)} to {seconds(s1)}, other frame rate", abs(big), 1
    parts = [shifts[0]]
    for a, b in zip(shifts, shifts[1:]):
        if abs(b - a) > TOLERANCE:
            parts.append(b)
    if len(parts) > 4:
        return f"{len(parts)} parts, {seconds(min(shifts))} to {seconds(max(shifts))}", abs(big), len(parts)
    return f"{len(parts)} parts: " + ", ".join(seconds(p) for p in parts), abs(big), len(parts)


def drop_lines_before_start(text, before, after):
    """alass puts lines that would end before 0:00 at 0:00, where they would all flash at once: remove them."""
    shift = next((a[0] - b[0] for b, a in zip(before, after) if a[0] > 0), 0)
    gone = {i for i, (b, a) in enumerate(zip(before, after)) if a[0] == 0 and b[1] + shift <= 0}
    if not gone:
        return text
    text = text.replace("\r\n", "\n")
    if _ASS.search(text):
        n, out = -1, []
        for line in text.split("\n"):
            if _ASS.match(line):
                n += 1
                if n in gone:
                    continue
            out.append(line)
        return "\n".join(out)
    n, out = -1, []
    for block in re.split(r"\n[ \t]*\n(?=\s*\d+[ \t]*\n)", text):
        if _SRT.search(block):
            n += 1
            if n in gone:
                continue
        out.append(block)
    return "\n\n".join(out).rstrip("\n") + "\n\n"


# ---------- one episode ----------
def reference_track(mf):
    """The best embedded text subtitle to compare with: full dialogue (not forced, not signs), most lines."""
    def lines(t):
        try:
            return int(t.props.get("tag_number_of_frames") or t.props.get("num_index_entries") or 0)
        except ValueError:
            return 0
    c = [t for t in mf.tracks if t.type == "subtitles" and not is_image_sub(t) and not t.forced
         and is_sdh(t) != "Signs" and t.ext in ("srt", "ass", "ssa")]
    # SDH has sound descriptions between the lines; regular subtitles first unless they are much shorter
    return max(c, key=lambda t: lines(t) * (0.6 if is_sdh(t) else 1), default=None)


def extract_reference(engine, mf, track, work, cancelled=None):
    src, tid = mf.path, track.id
    if not mf.is_matroska:                    # mkvextract reads only Matroska
        src = os.path.join(work, "ref.mks")
        _run([engine.tool("mkvmerge"), "-q", "-o", src, "--no-video", "--no-audio", "--no-attachments", "--no-chapters",
              "--subtitle-tracks", str(tid), mf.path], cancelled, ok=(0, 1))
        tid = 0
    out = os.path.join(work, "ref." + ("ass" if track.ext in ("ass", "ssa") else "srt"))
    _run([engine.tool("mkvextract"), src, "tracks", f"{tid}:{out}"], cancelled, ok=(0, 1))
    return out


def cache_dir():
    return sub_dir("synced")


def prune(days=60):
    limit = time.time() - days * 86400
    for f in os.scandir(cache_dir()):
        try:
            if f.stat().st_mtime < limit:
                os.remove(f.path)
        except OSError:
            pass


def check(engine, mf, subs, fallback="cp1251", cancelled=None, say=None):
    """Check the added subtitle files of one episode. Returns a list of results:
    {episode, sub, status, reference, shift, before, after, file}; file = corrected copy ('' if none)."""
    say = say or (lambda _t: None)
    exe = alass_exe()
    if not exe:
        raise SyncError("alass is not installed")
    work = str(sub_dir("tmp") / f"sync-{time.time_ns()}")
    os.makedirs(work)
    results = []
    try:
        ref, ref_times, ref_name = mf.path, None, "audio"
        track = reference_track(mf)
        if track:
            say("reading its subtitles")
            f = extract_reference(engine, mf, track, work, cancelled)
            text = open(f, encoding="utf-8", errors="replace").read()
            times = timings(text)
            if len(times) >= 20:
                ref, ref_times = f, times
                ref_name = f"{track.language} subtitles" + (f" “{track.name}”" if track.name else "")
        for path in subs:
            r = {"episode": mf.path, "sub": path, "status": FAILED, "reference": ref_name, "shift": "",
                 "before": None, "after": None, "file": ""}
            results.append(r)
            try:
                _check_one(exe, ref, ref_times, path, r, work, fallback, cancelled, say)
            except Cancelled:
                raise
            except (SyncError, OSError, UnicodeError) as e:
                r["status"], r["shift"] = FAILED, str(e)[:200]
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return results


def _check_one(exe, ref, ref_times, path, r, work, fallback, cancelled, say):
    ext = os.path.splitext(path)[1].lower()
    raw = subconv.read(path)
    enc, _ = subconv.detect(raw, fallback)
    text = subconv.decode(raw, enc).lstrip("\ufeff")
    before = timings(text)
    if len(before) < 5:
        raise SyncError("too few lines to compare")
    src, out = os.path.join(work, "in" + ext), os.path.join(work, "out" + ext)
    with open(src, "w", encoding="utf-8", newline="") as f:
        f.write(text)
    say("comparing" if ref_times else "listening to its audio (takes a while)")
    cmd = [exe, "--encoding-inc", "utf-8"] + (["--encoding-ref", "utf-8"] if ref_times else [])
    _run(cmd + [ref, src, out], cancelled)
    fixed = open(out, encoding="utf-8", errors="replace", newline="").read()
    after = timings(fixed)
    if len(after) != len(before):
        raise SyncError("the corrected file does not have the same lines")
    r["shift"], biggest, parts = describe(before, after)
    if ref_times:
        r["before"], r["after"] = match_score(ref_times, before), match_score(ref_times, after)
        if r["after"] < MIN_SCORE and r["before"] < MIN_SCORE:
            r["status"] = NO_MATCH
            return
        if biggest <= TOLERANCE or r["after"] <= r["before"] + 0.02:
            r["status"], r["shift"] = IN_SYNC, ""
            return
        r["status"] = SHIFTED
    else:
        if biggest <= TOLERANCE:
            r["status"], r["shift"] = IN_SYNC, ""
            return
        if parts > 4:                 # cut into many pieces: alass found nothing that really fits
            r["status"] = NO_MATCH
            return
        r["status"] = AUDIO
    fixed = drop_lines_before_start(fixed, before, after)
    st = os.stat(path)
    key = hashlib.sha1(f"{r['episode']}|{path}|{st.st_size}|{st.st_mtime_ns}".encode("utf-8", "replace")).hexdigest()[:16]
    dest = cache_dir() / f"{key}{ext}"
    tmp = str(dest) + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as f:
        f.write(fixed)
    os.replace(tmp, dest)
    r["file"] = str(dest)
