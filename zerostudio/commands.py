"""Pure functions that turn a job spec (plain dicts) into MKVToolNix arguments.

Arguments are written to a UTF-8 JSON option file and passed as `@file.json`, which keeps
non-ASCII file names and titles safe on every Windows code page.
"""
import os
import re

from .languages import normalize

TYPE_FLAGS = {
    "video": ("--video-tracks", "--no-video"),
    "audio": ("--audio-tracks", "--no-audio"),
    "subtitles": ("--subtitle-tracks", "--no-subtitles"),
    "buttons": ("--button-tracks", "--no-buttons"),
}


def build_mux_args(spec: dict) -> list:
    """spec = {output, title, chapters_file, split, attach_files, track_order, inputs:[{path, append,
    tracks:[{id,type,use,language,name,default,forced,delay,charset}], attachments:[{id,use}],
    chapters, tags}]}"""
    a = ["--gui-mode", "-o", spec["output"]]
    if spec.get("title") is not None:
        a += ["--title", spec["title"]]
    if spec.get("chapters_file"):
        a += ["--chapters", spec["chapters_file"]]
    if spec.get("split"):
        a += ["--split", spec["split"]]
    for f in spec.get("attach_files", []):
        a += ["--attach-file", f]

    for inp in spec["inputs"]:
        tracks = inp.get("tracks", [])
        # Track selection per type
        for ttype, (sel, none) in TYPE_FLAGS.items():
            of_type = [t for t in tracks if t["type"] == ttype]
            if not of_type:
                continue
            used = [t for t in of_type if t.get("use", True)]
            if not used:
                a.append(none)
            elif len(used) != len(of_type):
                a += [sel, ",".join(str(t["id"]) for t in used)]
        for t in tracks:
            if not t.get("use", True):
                continue
            tid = t["id"]
            if t.get("language"):
                a += ["--language", f"{tid}:{t['language']}"]
            if t.get("name") is not None:
                a += ["--track-name", f"{tid}:{t['name']}"]
            if "default" in t:
                a += ["--default-track-flag", f"{tid}:{1 if t['default'] else 0}"]
            if "forced" in t:
                a += ["--forced-display-flag", f"{tid}:{1 if t['forced'] else 0}"]
            if t.get("delay"):
                a += ["--sync", f"{tid}:{int(t['delay'])}"]
            if t.get("charset") and t["type"] == "subtitles":
                a += ["--sub-charset", f"{tid}:{t['charset']}"]
        atts = inp.get("attachments", [])
        if atts:
            used = [x for x in atts if x.get("use", True)]
            if not used:
                a.append("--no-attachments")
            elif len(used) != len(atts):
                a += ["--attachments", ",".join(str(x["id"]) for x in used)]
        if not inp.get("chapters", True):
            a.append("--no-chapters")
        if not inp.get("tags", True):
            a += ["--no-global-tags", "--no-track-tags"]
        if inp.get("append"):
            a.append("+")
        a.append(inp["path"])

    order = spec.get("track_order")
    if order:
        a += ["--track-order", ",".join(f"{fi}:{tid}" for fi, tid in order)]
    return a


def build_extract_args(spec: dict) -> list:
    """spec = {path, tracks:[{id, file, timestamps(file|''), cues(file|'')}], attachments:[{id,file}],
    chapters(file|''), chapters_simple, tags(file|''), cuesheet(file|'')}"""
    a = [spec["path"]]
    tracks = spec.get("tracks", [])
    if tracks:
        a.append("tracks")
        a += [f"{t['id']}:{t['file']}" for t in tracks]
    ts = [t for t in tracks if t.get("timestamps")]
    if ts:
        a.append("timestamps_v2")
        a += [f"{t['id']}:{t['timestamps']}" for t in ts]
    if spec.get("attachments"):
        a.append("attachments")
        a += [f"{x['id']}:{x['file']}" for x in spec["attachments"]]
    if spec.get("chapters"):
        a.append("chapters")
        if spec.get("chapters_simple"):
            a.append("--simple")
        a.append(spec["chapters"])
    if spec.get("tags"):
        a += ["tags", spec["tags"]]
    if spec.get("cuesheet"):
        a += ["cuesheet", spec["cuesheet"]]
    cues = [t for t in tracks if t.get("cues")]
    if cues:  # last: mkvextract stops at the first failing mode
        a.append("cues")
        a += [f"{t['id']}:{t['cues']}" for t in cues]
    a.append("--gui-mode")
    return a


def build_extract_remux(path: str, temp: str, tracks: list, keep_ids: list, chapters: bool, tags: bool):
    """mkvextract only reads Matroska. For MP4/AVI/TS/... ZeroStudio first copies the wanted tracks into a temp
    MKV (stream copy, no re-encode) and extracts from that.
    tracks = [(id, type)] of the source in order; keep_ids = source IDs to keep, in extract order.
    Returns (mkvmerge args, {source id: id in the temp file})."""
    keep = [i for i in keep_ids if any(t[0] == i for t in tracks)]
    if not keep and tracks:      # chapters/tags only: mkvmerge still needs one track to write a file
        keep = [tracks[0][0]]
    a = ["--gui-mode", "-o", temp, "--no-attachments"]
    types = {tid: ttype for tid, ttype in tracks}
    for ttype, (sel, none) in TYPE_FLAGS.items():
        if not any(tt == ttype for tt in types.values()):
            continue
        ids = [i for i in keep if types[i] == ttype]
        a += [sel, ",".join(map(str, ids))] if ids else [none]
    if not chapters:
        a.append("--no-chapters")
    if not tags:
        a += ["--no-global-tags", "--no-track-tags"]
    a.append(path)
    if keep:
        a += ["--track-order", ",".join(f"0:{i}" for i in keep)]
    return a, {old: new for new, old in enumerate(keep)}


def build_propedit_args(spec: dict) -> list:
    """spec = {path, title (None = unchanged), tracks:[{number, language, name, default, forced, enabled}],
    delete_attachments:[ids], add_attachments:[paths]}"""
    a = [spec["path"], "--gui-mode"]
    if spec.get("title") is not None:
        a += ["--edit", "info"]
        a += ["--set", f"title={spec['title']}"] if spec["title"] else ["--delete", "title"]
    for t in spec.get("tracks", []):
        a += ["--edit", f"track:@{t['number']}"]
        if t.get("language"):
            a += ["--set", f"language={t['language']}"]
        if "name" in t:
            a += ["--set", f"name={t['name']}"] if t["name"] else ["--delete", "name"]
        for key, prop in (("default", "flag-default"), ("forced", "flag-forced"), ("enabled", "flag-enabled")):
            if key in t:
                a += ["--set", f"{prop}={1 if t[key] else 0}"]
    for aid in spec.get("delete_attachments", []):
        a += ["--delete-attachment", str(aid)]
    for p in spec.get("add_attachments", []):
        a += ["--add-attachment", p]
    return a


def unique_path(path: str, taken=None, exists=os.path.exists) -> str:
    """Return path, or 'name (2).ext' etc. if it exists on disk or is in `taken`."""
    taken = taken if taken is not None else set()
    root, ext = os.path.splitext(path)
    cand, n = path, 2
    while exists(cand) or os.path.normcase(cand) in taken:
        cand = f"{root} ({n}){ext}"
        n += 1
    taken.add(os.path.normcase(cand))
    return cand


def split_parts(output: str) -> list:
    """Existing parts of a split output: 'name-001.mkv', 'name-002.mkv' ... (or the user's own 'name %02d.mkv')."""
    folder, name = os.path.split(os.path.abspath(output))
    m = re.search(r"%\d*d", name)
    if m:
        rx = re.escape(name[:m.start()]) + r"\d+" + re.escape(name[m.end():])
    else:
        stem, ext = os.path.splitext(name)
        rx = re.escape(stem) + r"-\d{3}" + re.escape(ext)
    try:
        return sorted(os.path.join(folder, f) for f in os.listdir(folder) if re.fullmatch(rx, f, re.I))
    except OSError:
        return []


def expected_result(spec: dict, files: dict) -> dict:
    """What the finished file must contain, for the check after muxing. files = {input path: MediaFile}.
    {} = cannot be checked (split output)."""
    if spec.get("split"):
        return {}
    by_id = {(i, t["id"]): t for i, inp in enumerate(spec["inputs"]) for t in inp.get("tracks", [])}
    tracks = [[by_id[(i, tid)]["type"], normalize(by_id[(i, tid)].get("language") or "und")]
              for i, tid in spec["track_order"]]
    durations = [files[inp["path"]].duration_ns if inp["path"] in files else 0
                 for n, inp in enumerate(spec["inputs"]) if n == 0 or inp.get("append")]
    first = files.get(spec["inputs"][0]["path"])
    return {"tracks": tracks, "duration_ns": sum(durations) if all(durations) else 0,
            "chapters": bool(first and first.chapters and spec["inputs"][0].get("chapters", True))}


def compare_result(expect: dict, mf) -> list:
    """Problems found in the finished file (mf = its MediaFile); [] = as planned."""
    names = {"video": "video", "audio": "audio", "subtitles": "subtitle"}
    out, got = [], [[t.type, t.language] for t in mf.tracks]
    left = list(got)
    missing = []
    for t in expect["tracks"]:
        if t in left:
            left.remove(t)
        else:
            missing.append(f"{t[1]} {names.get(t[0], t[0])}")
    if missing:
        out.append("missing: " + ", ".join(missing))
    if left:
        out.append(f"{len(left)} track(s) that were not planned")
    if not out and got != expect["tracks"]:
        out.append("tracks are in another order")
    want = expect.get("duration_ns") or 0
    if want and mf.duration_ns < want - max(2e9, want * 0.01):
        out.append(f"shorter than the source ({mf.duration_ns / 6e10:.1f} instead of {want / 6e10:.1f} min)")
    if expect.get("chapters") and not mf.chapters:
        out.append("chapters are missing")
    return out


def mux_inputs(spec: dict) -> list:
    """Every file a mux job reads."""
    files = [i["path"] for i in spec["inputs"]] + list(spec.get("attach_files", []))
    return files + ([spec["chapters_file"]] if spec.get("chapters_file") else [])


def extract_outputs(spec: dict) -> list:
    """Every file an extract job writes."""
    out = []
    for t in spec.get("tracks", []):
        out += [t["file"], t.get("timestamps"), t.get("cues")]
    out += [x["file"] for x in spec.get("attachments", [])]
    out += [spec.get("chapters"), spec.get("tags"), spec.get("cuesheet")]
    return [f for f in out if f]


def redirect_outputs(kind: str, args: list, outputs: list, folder: str) -> list:
    """The same arguments, but writing into `folder`. Jobs write there and the finished files are moved to
    their real place afterwards, so a failed job never damages a file that already exists."""
    new = {f: os.path.join(folder, os.path.basename(f)) for f in outputs}
    out = []
    for i, a in enumerate(args):
        if kind == "mux":
            out.append(new.get(a, a) if i and args[i - 1] == "-o" else a)
            continue
        head, sep, tail = a.partition(":")          # mkvextract: '2:C:\\folder\\file.srt'
        out.append(f"{head}:{new[tail]}" if sep and head.isdigit() and tail in new else new.get(a, a))
    return out


def quote_cmd(program: str, args: list) -> str:
    """Human-readable command line for display/copy."""
    def q(s):
        s = str(s)
        if not s or any(c in s for c in ' "&|<>^()'):
            return '"' + s.replace('"', '\\"') + '"'
        return s
    return " ".join(q(x) for x in [program] + list(args))
