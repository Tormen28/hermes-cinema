"""Verifier tests: parsers, thresholds and the verdict tiers.

The verifier is pure measurement plus a small rule table, so most of it is tested
without ffmpeg. The two integration cases build a tiny clip with the shipped
binary and check that a real verdict comes out (and skips when it is missing).
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import _support

sys.path.insert(0, str(_support.CORE / "scripts"))
import ve_verify as vv  # noqa: E402


def metrics(**over) -> dict:
    base = {
        "probe": {"duration": 10.0, "width": 1280, "height": 720, "fps": 30.0,
                  "has_audio": True, "video_codec": "h264", "audio_codec": "aac", "size_bytes": 1},
        "cuts": [2.0, 6.0],
        "black": [],
        "freeze": [],
        "audio": {"lufs": -14.2, "true_peak_db": -2.0, "silences": []},
        "captions": None,
    }
    for key, value in over.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            base[key].update(value)
        else:
            base[key] = value
    return base


class TestParsers(unittest.TestCase):
    def test_timecode_with_comma_and_dot(self):
        self.assertAlmostEqual(vv._seconds("00:00:01,250"), 1.25)
        self.assertAlmostEqual(vv._seconds("00:00:01.250"), 1.25)
        self.assertAlmostEqual(vv._seconds("01:02:03.5"), 3723.5)

    def test_spans_pair_starts_with_ends(self):
        text = ("[blackdetect] black_start:1.2 black_end:2.0\n"
                "[blackdetect] black_start:4.0 black_end:4.5\n")
        self.assertEqual(vv._spans(text, "black_start", "black_end"), [(1.2, 2.0), (4.0, 4.5)])

    def test_spans_drop_unpaired(self):
        self.assertEqual(vv._spans("freeze_start: 1.0", "freeze_start", "freeze_end"), [])


class TestCaptions(unittest.TestCase):
    def test_srt_coverage_and_speed(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.srt"
            path.write_text("1\n00:00:00,000 --> 00:00:02,000\nHola mundo\n\n"
                            "2\n00:00:03,000 --> 00:00:05,000\nOtra frase\n", encoding="utf-8")
            got = vv.captions_metrics(path)
        self.assertEqual(got["entries"], 2)
        self.assertAlmostEqual(got["coverage_s"], 4.0)
        self.assertGreater(got["chars_per_s"], 0)

    def test_ass_font_size(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.ass"
            path.write_text("[V4+ Styles]\n"
                            "Style: Default,Arial,24,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,0,2,10,10,10,1\n"
                            "[Events]\n"
                            "Dialogue: 0,0:00:01.00,0:00:03.00,Default,,0,0,0,,Hola\n", encoding="utf-8")
            got = vv.captions_metrics(path)
        self.assertEqual(got["font_px"], 24.0)
        self.assertEqual(got["entries"], 1)

    def test_skipped_check_no_cuenta_para_el_veredicto(self):
        checks = [
            vv.Check("format", True, "error", "1280x720"),
            vv.Check("captions", None, "warn", "no captions supplied (not checked)", {}, True),
        ]
        self.assertEqual(vv.verdict_of(checks), "APROBADO")
        checks.append(vv.Check("silence", False, "warn", "1.5s"))
        self.assertEqual(vv.verdict_of(checks), "OBSERVADO")

    def test_missing_captions_is_none(self):
        self.assertIsNone(vv.captions_metrics(None))


class TestVerdicts(unittest.TestCase):
    def run_eval(self, spec_over=None, **metric_over):
        spec = vv.deep_merge(vv.DEFAULT_SPEC, spec_over or {})
        checks = vv.evaluate(metrics(**metric_over), spec)
        return checks, vv.verdict_of(checks)

    def test_clean_pass_is_approved(self):
        checks, verdict = self.run_eval({"duration": {"target": 10.0}})
        self.assertEqual(verdict, "APROBADO", [c.message for c in checks])

    def test_loudness_off_is_observed_not_rejected(self):
        checks, verdict = self.run_eval(audio={"lufs": -21.8, "true_peak_db": -3.0, "silences": []})
        self.assertEqual(verdict, "OBSERVADO")
        self.assertFalse(next(c for c in checks if c.name == "loudness").ok)

    def test_black_is_rejected(self):
        checks, verdict = self.run_eval(black=[(3.0, 3.6)])
        self.assertEqual(verdict, "RECHAZADO")
        self.assertEqual(next(c for c in checks if c.name == "black").severity, "error")

    def test_wrong_format_is_rejected(self):
        _, verdict = self.run_eval(probe={"width": 640})
        self.assertEqual(verdict, "RECHAZADO")

    def test_duration_outside_tolerance(self):
        _, verdict = self.run_eval({"duration": {"target": 20.0}})
        self.assertEqual(verdict, "RECHAZADO")

    def test_short_shot_warns(self):
        checks, _ = self.run_eval(cuts=[1.0, 1.2])
        shot = next(c for c in checks if c.name == "shots")
        self.assertIn("shortest", shot.message)

    def test_low_caption_font_warns(self):
        checks, verdict = self.run_eval(
            captions={"entries": 10, "coverage_s": 8.0, "chars_per_s": 12.0, "font_px": 18})
        self.assertEqual(verdict, "OBSERVADO")
        self.assertFalse(next(c for c in checks if c.name == "captions").ok)


@unittest.skipUnless(_support.tooling_available(), "ffmpeg/ffprobe not available")
class TestIntegration(unittest.TestCase):
    def build(self, tmp: Path, *, with_black: bool) -> Path:
        out = tmp / "clip.mp4"
        colors = ["black", "blue"] if with_black else ["red", "green"]
        cmd = [_support.FFMPEG, "-y", "-v", "error",
               "-f", "lavfi", "-i", f"color=c={colors[0]}:s=320x240:d=1:r=30",
               "-f", "lavfi", "-i", f"color=c={colors[1]}:s=320x240:d=1:r=30",
               "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
               "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[v]",
               "-map", "[v]", "-map", "2:a", "-c:v", "libx264", "-pix_fmt", "yuv420p",
               "-c:a", "aac", "-shortest", str(out)]
        done = subprocess.run(cmd, capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr[-400:])
        return out

    def test_real_clip_without_black_is_approved_or_observed(self):
        with tempfile.TemporaryDirectory() as tmp:
            clip = self.build(Path(tmp), with_black=False)
            spec = vv.deep_merge(vv.DEFAULT_SPEC, {
                "duration": {"target": 2.0, "tolerance": 0.25},
                "format": {"width": 320, "height": 240, "fps": 30},
                "loudness": {"target": -14.0, "tolerance": 40.0},
            })
            checks, verdict, probed = vv.verify(clip, spec)
        self.assertIn(verdict, {"APROBADO", "OBSERVADO"}, [c.message for c in checks])
        self.assertEqual(probed["probe"]["width"], 320)
        self.assertTrue(probed["probe"]["has_audio"])

    def test_real_clip_with_black_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            clip = self.build(Path(tmp), with_black=True)
            spec = vv.deep_merge(vv.DEFAULT_SPEC, {
                "duration": {"target": 2.0, "tolerance": 0.25},
                "format": {"width": 320, "height": 240, "fps": 30},
                "loudness": {"target": -14.0, "tolerance": 40.0},
            })
            checks, verdict, _ = vv.verify(clip, spec)
        self.assertEqual(verdict, "RECHAZADO", [c.message for c in checks])
        black = next(c for c in checks if c.name == "black")
        self.assertFalse(black.ok)
        self.assertGreaterEqual(black.measured["total"], 0.5)


if __name__ == "__main__":
    unittest.main()
