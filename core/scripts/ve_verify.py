"""Video verifier: measure a rendered MP4 against a spec and return a verdict.

The editor renders and hopes. This does the other half: it reads the finished
file and answers, with numbers, whether it is fit to deliver.

Nine assertions, all computable with the FFmpeg already shipped:

  duration        final length vs a target, inside a tolerance
  format          resolution and frame rate
  shots           number of cuts, and how long the shortest and longest shot are
  loudness        integrated LUFS vs a target (EBU R128)
  silence         total dead air and the longest single gap
  black           total black time and the longest black stretch
  freeze          total frozen time (a stuck frame is a bug, not a style)
  clipping        true peak; anything above the ceiling is distortion
  captions        coverage, reading speed, and font size when an .ass is given

Each assertion is an *error* or a *warn*. Any error means RECHAZADO; only warns
mean OBSERVADO; everything inside means APROBADO. Exit codes follow that:
0 approved, 1 rejected, 2 observed.

  ve_verify.py film.mp4                          # defaults for 720p30 delivery
  ve_verify.py film.mp4 --spec spec.json         # your own thresholds
  ve_verify.py film.mp4 --captions subs.ass      # adds the caption assertions
  ve_verify.py film.mp4 --json                   # machine-readable report

No network, no keys, no dependencies outside ffmpeg/ffprobe.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

#: Same resolution as ``service.worker``: the tools directory, overridable.
TOOLS = Path(os.environ.get("VIDEO_EDITOR_TOOLS", r"C:/Users/EgtYP/AppData/Local/hermes/tools/ffmpeg-9.0.1-win32-x64/bin"))
FFMPEG = TOOLS / "ffmpeg.exe"
FFPROBE = TOOLS / "ffprobe.exe"

#: Defaults tuned for a 720p30 delivery: social-safe, not cinema-safe.
DEFAULT_SPEC: dict = {
    "duration": {"target": None, "tolerance": 0.05, "severity": "error"},
    "format": {"width": 1280, "height": 720, "fps": 30, "severity": "error"},
    "shots": {"max_count": None, "min_s": 0.6, "max_s": 12.0, "severity": "warn"},
    "loudness": {"target": -14.0, "tolerance": 1.0, "severity": "warn"},
    "silence": {"max_total_s": 1.5, "max_gap_s": 0.8, "severity": "warn"},
    "black": {"max_total_s": 0.4, "max_gap_s": 0.2, "severity": "error"},
    "freeze": {"max_total_s": 0.5, "severity": "warn"},
    "clipping": {"ceiling_db": -1.0, "severity": "error"},
    "captions": {"max_chars_per_s": 20.0, "min_coverage": 0.6, "min_font_px": 28, "severity": "warn"},
}


def deep_merge(base: dict, override: dict) -> dict:
    out = json.loads(json.dumps(base))
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key].update(value)
        else:
            out[key] = value
    return out


@dataclass
class Check:
    name: str
    ok: bool | None       # None = not evaluated (skipped), never a pass
    severity: str
    message: str
    measured: dict = field(default_factory=dict)
    skipped: bool = False


# --------------------------------------------------------------------------- probe


def run(args: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace")


def probe(path: Path) -> dict:
    done = run([str(FFPROBE), "-v", "error", "-show_entries",
                "format=duration,size:stream=codec_type,codec_name,width,height,r_frame_rate",
                "-of", "json", str(path)])
    if done.returncode != 0:
        raise SystemExit(f"ffprobe failed on {path}: {done.stderr.strip()[:300]}")
    data = json.loads(done.stdout or "{}")
    streams = data.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), {})
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    num, _, den = (video.get("r_frame_rate") or "0/1").partition("/")
    try:
        fps = round(float(num) / float(den or 1), 3)
    except (ValueError, ZeroDivisionError):
        fps = 0.0
    return {
        "duration": round(float(data.get("format", {}).get("duration", 0.0)), 3),
        "size_bytes": int(data.get("format", {}).get("size", 0) or 0),
        "width": int(video.get("width") or 0),
        "height": int(video.get("height") or 0),
        "fps": fps,
        "video_codec": video.get("codec_name"),
        "audio_codec": (audio or {}).get("codec_name"),
        "has_audio": audio is not None,
    }


# ------------------------------------------------------------------ measurements


def video_metrics(path: Path) -> dict:
    """One decode pass: cuts, black spans and frozen spans."""
    graph = ",".join([
        "blackdetect=d=0.1:pix_th=0.10",
        "freezedetect=n=-60dB:d=0.4",
        "select='gt(scene,0.15)',metadata=print",
    ])
    done = run([str(FFMPEG), "-hide_banner", "-loglevel", "info", "-i", str(path),
                "-vf", graph, "-an", "-f", "null", "-"])
    text = done.stderr
    cuts = [round(float(x), 3) for x in re.findall(r"pts_time:([0-9.]+)", text)]
    black = _spans(text, "black_start", "black_end")
    freeze = _spans(text, "freeze_start", "freeze_end")
    return {"cuts": cuts, "black": black, "freeze": freeze}


def _spans(text: str, start_key: str, end_key: str) -> list[tuple[float, float]]:
    starts = [float(x) for x in re.findall(rf"{start_key}:\s*([0-9.]+)", text)]
    ends = [float(x) for x in re.findall(rf"{end_key}:\s*([0-9.]+)", text)]
    return [(round(s, 3), round(e, 3)) for s, e in zip(starts, ends) if e >= s]


def audio_metrics(path: Path, has_audio: bool) -> dict:
    """One decode pass: loudness (EBU R128), true peak and silences."""
    if not has_audio:
        return {"lufs": None, "true_peak_db": None, "silences": []}
    graph = "ebur128=peak=true,silencedetect=noise=-35dB:d=0.4"
    done = run([str(FFMPEG), "-hide_banner", "-i", str(path), "-af", graph, "-vn", "-f", "null", "-"])
    text = done.stderr
    lufs = [float(x) for x in re.findall(r"I:\s*(-?[0-9.]+)\s*LUFS", text)]
    peaks = [float(x) for x in re.findall(r"Peak:\s*(-?[0-9.]+)\s*dBFS", text)]
    return {
        "lufs": lufs[-1] if lufs else None,
        "true_peak_db": max(peaks) if peaks else None,
        "silences": _spans(text, "silence_start", "silence_end"),
    }


TIMECODE = re.compile(r"(\d+):(\d{2}):(\d{2})[.,](\d{1,3})")


def _seconds(stamp: str) -> float:
    h, m, s, frac = TIMECODE.match(stamp.strip()).groups()
    return int(h) * 3600 + int(m) * 60 + int(s) + int(frac.ljust(3, "0")) / 1000.0


def captions_metrics(captions: Path | None) -> dict | None:
    """Coverage, reading speed and declared font size from .ass or .srt."""
    if captions is None or not captions.is_file():
        return None
    text = captions.read_text(encoding="utf-8", errors="replace")
    entries: list[tuple[float, float, str]] = []
    font_px = None
    if captions.suffix.lower() in {".ass", ".ssa"}:
        style_size = re.search(r"^Style:\s*[^,]*,\s*[^,]*,\s*(\d+(?:\.\d+)?)", text, re.M)
        if style_size:
            font_px = float(style_size.group(1))
        for line in text.splitlines():
            if not line.lower().startswith("dialogue:"):
                continue
            parts = line.split(",", 9)
            if len(parts) < 10:
                continue
            try:
                entries.append((_seconds(parts[1]), _seconds(parts[2]), parts[9]))
            except AttributeError:
                continue
    else:
        for block in re.split(r"\n\s*\n", text.strip()):
            lines = [l for l in block.splitlines() if l.strip()]
            times = [l for l in lines if "-->" in l]
            if not times:
                continue
            start, _, end = times[0].partition("-->")
            body = " ".join(lines[lines.index(times[0]) + 1:])
            try:
                entries.append((_seconds(start), _seconds(end), body))
            except AttributeError:
                continue
    if not entries:
        return {"entries": 0, "coverage_s": 0.0, "chars_per_s": None, "font_px": font_px}
    covered = sum(max(0.0, e - s) for s, e, _ in entries)
    chars = sum(len(re.sub(r"<[^>]+>|\{[^}]*\}", "", body).strip()) for _, _, body in entries)
    return {
        "entries": len(entries),
        "coverage_s": round(covered, 2),
        "chars_per_s": round(chars / covered, 2) if covered else None,
        "font_px": font_px,
    }


# -------------------------------------------------------------------- evaluation


def evaluate(metrics: dict, spec: dict) -> list[Check]:
    checks: list[Check] = []
    info = metrics["probe"]
    duration = info["duration"]

    def add(name, ok, severity, message, skipped=False, **measured):
        checks.append(Check(name, ok, severity, message, measured, skipped))

    # duration
    target = spec["duration"].get("target")
    if target:
        tolerance = float(spec["duration"].get("tolerance", 0.05))
        low, high = target * (1 - tolerance), target * (1 + tolerance)
        add("duration", low <= duration <= high, spec["duration"].get("severity", "error"),
            f"{duration:.2f}s vs target {target}s ({low:.2f}-{high:.2f})",
            value=duration, low=round(low, 2), high=round(high, 2))

    # format
    fmt = spec["format"]
    ok = True
    details = []
    for key in ("width", "height", "fps"):
        want = fmt.get(key)
        if want is None:
            continue
        got = info[key]
        same = abs(got - float(want)) <= 0.01
        ok = ok and same
        if not same:
            details.append(f"{key} {got} != {want}")
    add("format", ok, fmt.get("severity", "error"),
        "; ".join(details) or f"{info['width']}x{info['height']} @ {info['fps']}",
        width=info["width"], height=info["height"], fps=info["fps"])

    # shots
    shots = [round(b - a, 3) for a, b in zip([0.0] + metrics["cuts"], metrics["cuts"] + [duration])]
    shots_spec = spec["shots"]
    problems = []
    if shots_spec.get("max_count") and len(shots) > int(shots_spec["max_count"]):
        problems.append(f"{len(shots)} shots > {shots_spec['max_count']}")
    if shots and min(shots) < float(shots_spec.get("min_s", 0)):
        problems.append(f"shortest {min(shots):.2f}s < {shots_spec['min_s']}s")
    if shots and max(shots) > float(shots_spec.get("max_s", 1e9)):
        problems.append(f"longest {max(shots):.2f}s > {shots_spec['max_s']}s")
    add("shots", not problems, shots_spec.get("severity", "warn"),
        "; ".join(problems) or f"{len(shots)} shots, {min(shots):.2f}-{max(shots):.2f}s",
        count=len(shots), shortest=min(shots) if shots else None, longest=max(shots) if shots else None)

    # loudness
    audio = metrics["audio"]
    loud_spec = spec["loudness"]
    if not info["has_audio"]:
        add("loudness", False, "warn", "no audio stream", lufs=None)
    elif audio["lufs"] is None:
        add("loudness", False, loud_spec.get("severity", "warn"), "could not measure loudness")
    else:
        target_l = float(loud_spec.get("target", -14.0))
        tol = float(loud_spec.get("tolerance", 1.0))
        add("loudness", abs(audio["lufs"] - target_l) <= tol, loud_spec.get("severity", "warn"),
            f"{audio['lufs']} LUFS vs {target_l}±{tol}", lufs=audio["lufs"], target=target_l)

    # silence
    sil = audio.get("silences") or []
    total_sil = round(sum(e - s for s, e in sil), 2)
    longest = round(max((e - s for s, e in sil), default=0.0), 2)
    sil_spec = spec["silence"]
    ok = total_sil <= float(sil_spec.get("max_total_s", 99)) and longest <= float(sil_spec.get("max_gap_s", 99))
    add("silence", ok, sil_spec.get("severity", "warn"),
        f"{total_sil}s total, longest {longest}s", total=total_sil, longest=longest, spans=len(sil))

    # black
    blk = metrics["black"]
    total_black = round(sum(e - s for s, e in blk), 2)
    longest_black = round(max((e - s for s, e in blk), default=0.0), 2)
    blk_spec = spec["black"]
    ok = total_black <= float(blk_spec.get("max_total_s", 99)) and longest_black <= float(blk_spec.get("max_gap_s", 99))
    add("black", ok, blk_spec.get("severity", "error"),
        f"{total_black}s total, longest {longest_black}s", total=total_black, longest=longest_black)

    # freeze
    frz = metrics["freeze"]
    total_freeze = round(sum(e - s for s, e in frz), 2)
    frz_spec = spec["freeze"]
    add("freeze", total_freeze <= float(frz_spec.get("max_total_s", 99)), frz_spec.get("severity", "warn"),
        f"{total_freeze}s frozen", total=total_freeze, spans=len(frz))

    # clipping
    clip_spec = spec["clipping"]
    ceiling = float(clip_spec.get("ceiling_db", -1.0))
    peak = audio.get("true_peak_db")
    if peak is None:
        add("clipping", not info["has_audio"], clip_spec.get("severity", "error"),
            "no audio to clip" if not info["has_audio"] else "peak unknown", peak=None)
    else:
        add("clipping", peak <= ceiling, clip_spec.get("severity", "error"),
            f"true peak {peak} dBFS vs ceiling {ceiling}", peak=peak, ceiling=ceiling)

    # captions
    caps = metrics.get("captions")
    cap_spec = spec["captions"]
    if caps is None:
        add("captions", None, "warn", "no captions supplied (not checked)", skipped=True, entries=0)
    else:
        problems = []
        if caps["entries"] == 0:
            problems.append("caption file has no events")
        coverage = caps["coverage_s"] / duration if duration else 0.0
        if coverage < float(cap_spec.get("min_coverage", 0.0)):
            problems.append(f"coverage {coverage:.0%} < {cap_spec['min_coverage']:.0%}")
        if caps.get("chars_per_s") and caps["chars_per_s"] > float(cap_spec.get("max_chars_per_s", 999)):
            problems.append(f"{caps['chars_per_s']} chars/s > {cap_spec['max_chars_per_s']}")
        if caps.get("font_px") and caps["font_px"] < float(cap_spec.get("min_font_px", 0)):
            problems.append(f"font {caps['font_px']}px < {cap_spec['min_font_px']}px")
        add("captions", not problems, cap_spec.get("severity", "warn"),
            "; ".join(problems) or f"{caps['entries']} cues, {coverage:.0%} covered",
            entries=caps["entries"], coverage=round(coverage, 3), chars_per_s=caps.get("chars_per_s"),
            font_px=caps.get("font_px"))
    return checks


def verdict_of(checks: list[Check]) -> str:
    """Only evaluated checks count: a skipped one is neither pass nor fail."""
    evaluated = [c for c in checks if c.ok is not None]
    if any(c.ok is False and c.severity == "error" for c in evaluated):
        return "RECHAZADO"
    if any(c.ok is False for c in evaluated):
        return "OBSERVADO"
    return "APROBADO"


def report(path: Path, checks: list[Check], verdict: str) -> str:
    icon = {"APROBADO": "OK", "OBSERVADO": "!!", "RECHAZADO": "XX"}[verdict]
    lines = [f"{icon}  {verdict}  ·  {path.name}"]
    for check in checks:
        mark = "skip" if check.ok is None else ("ok" if check.ok else ("error" if check.severity == "error" else "warn"))
        lines.append(f"  [{mark:5}] {check.name:9} {check.message}")
    return "\n".join(lines)


def verify(video: Path, spec: dict, captions: Path | None = None) -> tuple[list[Check], str, dict]:
    if not video.is_file():
        raise SystemExit(f"not a file: {video}")
    info = probe(video)
    metrics = {
        "probe": info,
        "cuts": [],
        "black": [],
        "freeze": [],
        "audio": {"lufs": None, "true_peak_db": None, "silences": []},
        "captions": captions_metrics(captions),
        **video_metrics(video),
    }
    metrics["audio"] = audio_metrics(video, info["has_audio"])
    checks = evaluate(metrics, spec)
    return checks, verdict_of(checks), metrics


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Measure a rendered video against a spec and give a verdict.")
    parser.add_argument("video", type=Path)
    parser.add_argument("--spec", type=Path, help="JSON file with the thresholds")
    parser.add_argument("--captions", type=Path, help=".ass or .srt to check")
    parser.add_argument("--json", action="store_true", help="machine-readable report")
    args = parser.parse_args(argv)

    spec = DEFAULT_SPEC
    if args.spec:
        spec = deep_merge(DEFAULT_SPEC, json.loads(args.spec.read_text(encoding="utf-8")))
    checks, verdict, metrics = verify(args.video, spec, args.captions)

    if args.json:
        print(json.dumps({
            "video": str(args.video),
            "verdict": verdict,
            "checks": [{"name": c.name, "ok": c.ok, "severity": c.severity,
                        "message": c.message, "measured": c.measured} for c in checks],
            "probe": metrics["probe"],
        }, indent=2, ensure_ascii=False))
    else:
        print(report(args.video, checks, verdict))
    return {"APROBADO": 0, "RECHAZADO": 1, "OBSERVADO": 2}[verdict]


if __name__ == "__main__":
    sys.exit(main())
