"""Static fixtures only. No MMD process or user assets are needed."""

from contextlib import ExitStack
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import wave


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import mmd_preflight as preflight


class PreflightTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.project = self.base / "工 程 甲"
        self.project.mkdir()
        self.default = self.base / "_preflight"

    def scene(self, name, refs="", folder=None):
        path = (folder or self.project) / "scenes" / f"{name}.emm"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("[Object]\n[Effect]\n" + refs, encoding="utf-8")
        return path

    def check(self, code, *args):
        result = subprocess.run([sys.executable, "-B", "-X", "utf8", ROOT / "mmd_preflight.py", *args],
                                cwd=self.base, capture_output=True, encoding="utf-8")
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        if code == 2:
            return result.stderr
        md, index = map(Path, result.stdout.splitlines()[-2:])
        self.assertTrue(md.is_file())
        self.assertEqual(md.parent, index.parent)
        return index

    def test_single_keeps_pair_and_missing_references_without_walking(self):
        target = self.scene("成片", "pmd1=missing.fx\n")
        target.with_suffix(".pmm").touch()
        self.scene("废稿", "pmd2=archive.fx\n")
        for name in ("备用.vmd", "备用.wav", "备用.pmx"):
            (self.project / name).touch()
        with mock.patch.object(preflight, "project_files", side_effect=AssertionError("walked project")):
            data = preflight.audit(target, self.project, 2, referenced_only=True).data
        self.assertEqual(len(data["scenes"]), 1)
        self.assertEqual(data["scenes"][0]["pmm"], str(target.with_suffix(".pmm")))
        self.assertEqual([r["raw"] for r in data["references"]], ["missing.fx"])
        codes = {i["code"] for i in data["findings"]}
        self.assertTrue({"pmm_read", "missing_reference", "vmd_missing", "audio_missing"} <= codes)
        self.assertFalse({"vmd_read", "audio_read"} & codes)
        self.assertEqual(data["models"], [])
        index = self.check(1, target, "--referenced-only")
        self.assertTrue(json.loads(index.read_text(encoding="utf-8"))["referenced_only"])
        page = index.with_suffix(".md").read_text(encoding="utf-8")
        self.assertIn("仅检查场景引用", page)
        self.assertIn("未核验独立动作", page)
        full = self.check(1, target)
        self.assertEqual(full, index)
        data = json.loads(full.read_text(encoding="utf-8"))
        self.assertFalse(data["referenced_only"])
        self.assertTrue({"vmd_read", "audio_read"} <= {i["code"] for i in data["findings"]})

    def test_referenced_invalid_media_still_reported(self):
        target = self.scene("当前", "[Media]\naudio=track.wav\nmotion=move.vmd\n")
        for name in ("track.wav", "move.vmd", "备用.wav", "备用.vmd"):
            (self.project / name).touch()
        index = self.check(0, target, "--referenced-only")
        data = json.loads(index.read_text(encoding="utf-8"))
        media = {Path(f["file"]).name for f in data["findings"] if f["code"] in {"vmd_read", "audio_read"}}
        self.assertEqual(media, {"move.vmd", "track.wav"})
        self.assertEqual(data["scenes"][0]["vmd"], [str(self.project / "move.vmd")])

    def test_directory_pairs_audio_only_with_co_referenced_motion(self):
        for name, duration in (("A", 1), ("B", 2), ("备用", 3)):
            # One zero-weight marker gives the static parser a known end frame.
            (self.project / f"{name}.vmd").write_bytes(struct.pack(
                "<30s20sII15sIf", b"Vocaloid Motion Data 0002", b"", 0, 1, b"marker", duration * 30 - 1, 0))
            with wave.open(str(self.project / f"{name}.wav"), "wb") as wav:
                wav.setparams((1, 2, 8000, 0, "NONE", ""))
                wav.writeframes(bytes(duration * 8000 * 2))
        self.scene("场景一", "[Media]\naudio=A.wav\nmotion=A.vmd\n")
        self.scene("场景二", "[Media]\naudio=B.wav\nmotion=B.vmd\n")
        self.scene("重复音轨", "[Media]\naudio=A.wav\nmotion=A.vmd\n")
        observed = {}

        def record(report, path, motions, scenes):
            observed[path.name] = [p.name for p in motions]

        with mock.patch.object(preflight, "check_audio", side_effect=record):
            result = preflight.audit(self.project, self.project, 2, referenced_only=True)
        self.assertEqual(len(result.data["scenes"]), 3)
        self.assertEqual(observed, {"A.wav": ["A.vmd"], "B.wav": ["B.vmd"]})
        if all(os.getenv(f"{name.upper()}_BIN") or shutil.which(name) for name in ("ffmpeg", "ffprobe")):
            index = self.check(0, self.project, "--referenced-only")
            data = json.loads(index.read_text(encoding="utf-8"))
            comparisons = {Path(a["path"]).name: [Path(c["file"]).name for c in a["comparisons"]]
                           for a in data["audio"]}
            self.assertEqual(comparisons, observed)
            self.assertFalse(any(i["code"] == "audio_vmd_duration" and i["level"] == "warn"
                                 for i in data["findings"]))

    def test_distinct_projects_and_scenes_keep_separate_stable_reports(self):
        first = self.scene("成片")
        second = self.scene("成片", "pmd1=missing.fx\n", self.base / "工程乙")
        third = self.scene("另一版")
        a = self.check(0, first)
        self.assertEqual(a, self.default / "preflight_report.json")
        before = a.read_bytes()
        b = self.check(1, second)
        c = self.check(0, third)
        self.assertEqual(len({a, b, c}), 3)
        self.assertEqual(b, self.check(1, second))
        self.assertEqual(c, self.check(0, third))
        self.assertEqual(before, a.read_bytes())
        self.assertEqual(json.loads(b.read_text(encoding="utf-8"))["target"], str(second))

    def test_unowned_primary_and_fallback_slots_survive(self):
        target = self.scene("成片")
        self.default.mkdir()
        page = self.default / "preflight_report.md"
        page.write_bytes(b"only markdown exists")
        alternate = self.check(0, target)
        self.assertNotEqual(alternate.parent, self.default)
        self.assertFalse(page.with_suffix(".json").exists())
        alternate.write_bytes(b"{bad json")
        next_slot = self.check(0, target)
        self.assertNotEqual(next_slot, alternate)
        self.assertEqual(next_slot, self.check(0, target))
        self.assertEqual(alternate.read_bytes(), b"{bad json")
        self.assertEqual(page.read_bytes(), b"only markdown exists")
        page.with_suffix(".json").write_text("{}", encoding="utf-8")
        self.assertEqual(next_slot, self.check(0, target))
        self.assertEqual(page.with_suffix(".json").read_bytes(), b"{}")
        next_slot.with_suffix(".md").write_bytes(b"personal note")
        self.assertNotEqual(next_slot, self.check(0, target))
        self.assertEqual(next_slot.with_suffix(".md").read_bytes(), b"personal note")

    def test_fallback_and_explicit_output_respect_project_and_baseline(self):
        target = self.scene("成片")
        other = self.scene("另一个")
        first = self.check(0, other)
        fallback = self.check(0, target)
        before = fallback.read_bytes()
        self.assertIn("基线目录之外", self.check(2, target, "--baseline-dir", fallback.parent))
        self.assertEqual(fallback.read_bytes(), before)
        self.assertIn("工程与基线目录之外", self.check(2, target, "--out", self.project / "result"))
        self.assertFalse((self.project / "result").exists())
        self.assertEqual(first, self.check(0, target, "--out", self.default))
        self.assertEqual(json.loads(first.read_text(encoding="utf-8"))["target"], str(target))

    def test_keep_json_only_review_notes_and_unmarked_legacy_pair(self):
        target = self.scene("成片")
        first = self.check(0, target)
        data = json.loads(first.read_text(encoding="utf-8"))
        data["reviewer"] = "手工补的意见，不会显示在 Markdown"
        first.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        notes = first.read_bytes()
        second = self.check(0, target)
        self.assertNotEqual(first, second)
        page = second.with_suffix(".md")
        self.assertIn("json-sha256=", page.read_text(encoding="utf-8"))
        legacy = preflight.markdown(json.loads(second.read_text(encoding="utf-8"))).encode("utf-8")
        page.write_bytes(legacy)
        third = self.check(0, target)
        self.assertEqual(len({first, second, third}), 3)
        self.assertEqual(third, self.check(0, target))
        self.assertEqual(first.read_bytes(), notes)
        self.assertEqual(page.read_bytes(), legacy)

    def test_busy_slots_are_skipped_and_only_our_own_reservation_is_released(self):
        target = self.scene("成片")
        other = self.default / ".preflight-writing"
        other.mkdir(parents=True)
        with self.assertRaisesRegex(RuntimeError, "模拟中断"):
            with preflight.default_report_directory(target, self.project, None) as fallback:
                self.assertNotEqual(fallback, self.default)
                self.assertTrue((fallback / ".preflight-writing").is_dir())
                third = self.check(0, target)
                self.assertNotIn(third.parent, {self.default, fallback})
                raise RuntimeError("模拟中断")
        self.assertTrue(other.is_dir())
        self.assertFalse((fallback / ".preflight-writing").exists())
        self.assertFalse((third.parent / ".preflight-writing").exists())

    def test_simultaneous_sibling_projects_keep_three_report_pairs(self):
        targets = [self.scene("成片", folder=self.base / name) for name in ("甲", "乙", "丙")]
        with ExitStack() as stack:
            workers = [stack.enter_context(subprocess.Popen(
                [sys.executable, "-B", "-X", "utf8", ROOT / "mmd_preflight.py", target],
                cwd=self.base, stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8"))
                for target in targets]
            outputs = [p.communicate(timeout=30) for p in workers]
        indices = set()
        for target, worker, (out, err) in zip(targets, workers, outputs):
            self.assertEqual(worker.returncode, 0, out + err)
            index = Path(out.splitlines()[-1])
            indices.add(index)
            self.assertEqual(json.loads(index.read_text(encoding="utf-8"))["target"], str(target))
            self.assertTrue(preflight.reusable_report(index.parent, target))
        self.assertEqual(len(indices), 3)
        self.assertFalse(list(self.default.rglob(".preflight-writing")))
