"""Regression tests for two edge cases reported on the watchdog / queue-restore PR.

1. Multi-format validation: a corrupt secondary format must not be reported done.
2. Queue restore ordering: a snapshot must be read before new imports can overwrite it.
"""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

from PyQt5.QtCore import Qt, QTimer
from PyQt5.QtWidgets import QApplication

import app as desktop
from backend import DATA, ROOT, Runner, Settings

# Fake engine: writes a valid SRT and an intentionally corrupt VTT for the
# "half_bad" source. Other sources get valid output in every selected format.
FAKE_ENGINE = r'''
import sys, pathlib
args = sys.argv[1:]
def option(name):
    return args[args.index(name) + 1]
inputs = args[args.index('--log_level') + 2:]
inputs = [i for i in inputs if i != '--overwrite']
outdir = pathlib.Path(option('--output_dir'))
formats = option('--sub_formats').split(',')
for i, value in enumerate(inputs):
    p = pathlib.Path(value)
    print(f'Processing (translate) ({i+1}/{len(inputs)}): {p}', flush=True)
    for fmt in formats:
        out = outdir / (p.stem + '.' + fmt)
        if p.stem == 'half_bad' and fmt == 'vtt':
            out.write_text('this is not a valid vtt', encoding='utf-8')
        else:
            out.write_text('WEBVTT\n\n00:00:00.000 --> 00:00:01.000\n你好\n\n', encoding='utf-8')
'''


class Fixture(unittest.TestCase):
    def setUp(self):
        DATA.mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(prefix="regress-", dir=DATA)
        self.root = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)
        self.engine = self.root / "engine" / "infer.exe"
        self.engine.parent.mkdir()
        self.engine.write_bytes(b"fixture")
        for name in ("models/whisper_vad.onnx", "models/whisper-base/preprocessor_config.json"):
            p = self.engine.parent / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("{}")
        self.model = self.root / "model"
        self.model.mkdir()
        for name in ("model.bin", "config.json", "tokenizer.json"):
            (self.model / name).write_text("{}")
        self.settings = Settings(translate_model=str(self.model), transcribe_model=str(self.model),
                                 output=str(self.root / "out"), formats="srt,vtt")
        self.fake = self.root / "fake.py"
        self.fake.write_text(FAKE_ENGINE, encoding="utf-8")

    def source(self, name):
        p = self.root / "input" / (name + ".wav")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"fixture")
        return p

    def runner(self):
        return Runner(lambda *_: None, self.root / "runs", self.engine,
                      [sys.executable, str(self.fake)])


class WatchdogMultiFormatTests(Fixture):
    def test_corrupt_secondary_format_is_failed_not_done(self):
        """SRT 正常、VTT 损坏时，不能因为第一个格式有效就判定完成。"""
        result = self.runner().run([self.source("half_bad")], self.settings)
        item = result["results"][0]
        self.assertEqual(item["status"], "failed",
                         "损坏的 VTT 必须让整项标记为 failed，而不是 done")

    def test_all_formats_valid_is_done(self):
        """所有格式都有效时仍正常判定完成（确保修复不误伤正常结果）。"""
        result = self.runner().run([self.source("all_good")], self.settings)
        self.assertEqual(result["results"][0]["status"], "done")


class QueueRestoreOrderTests(Fixture):
    @classmethod
    def setUpClass(cls):
        cls.qt = QApplication.instance() or QApplication([])

    def test_import_before_restore_fires_does_not_overwrite_old_snapshot(self):
        """恢复计时器触发前导入新文件，不能把旧队列的快照覆盖掉。"""
        old = self.source("old")
        snapshot = self.root / "queue_restore.json"
        snapshot.write_text(json.dumps({"version": 1, "files": [
            {"path": str(old), "status": "done", "message": "已生成 · 3 条字幕"}]},
            ensure_ascii=False), encoding="utf-8")
        new = self.source("new")
        settings_path = self.root / "gui-settings.json"
        with patch.object(desktop, "QUEUE_RESTORE_FILE", snapshot):
            w = desktop.Window(self.settings, settings_path)
            w.setAttribute(Qt.WA_DontShowOnScreen)
            # 计时器尚未触发：此刻模拟用户导入新文件。
            # 恢复完成前 _save_queue_snapshot 必须是 no-op，旧快照不能被覆盖。
            self.assertFalse(w._queue_restored)
            w.add_paths([new])
            self.assertEqual(json.loads(snapshot.read_text(encoding="utf-8"))["files"][0]["path"],
                             str(old), "恢复前导入不应覆盖旧快照")
            # 驱动事件循环，让 400ms 恢复计时器触发。
            deadline = time.time() + 3
            while not w._queue_restored and time.time() < deadline:
                self.qt.processEvents()
                time.sleep(0.02)
            self.assertTrue(w._queue_restored, "恢复计时器应触发")
            # 恢复后旧队列与新导入的文件都应保留，且快照包含两者。
            self.assertIn(old, w.sources)
            self.assertIn(new, w.sources)
            saved = [entry["path"] for entry in
                     json.loads(snapshot.read_text(encoding="utf-8"))["files"]]
            self.assertIn(str(old), saved)
            self.assertIn(str(new), saved)
            # 上次的处理结果也要恢复，否则队列会把已完成的文件显示成「等待处理」。
            self.assertEqual(w.records[str(old)]["status"], "done")
            self.assertEqual(w.records[str(old)]["message"], "已生成 · 3 条字幕")
            w.close()

    def test_unreadable_snapshot_is_ignored_and_queue_starts_empty(self):
        """快照损坏时按空队列启动，不能让恢复流程抛错。"""
        snapshot = self.root / "queue_restore.json"
        snapshot.write_text("not json at all", encoding="utf-8")
        with patch.object(desktop, "QUEUE_RESTORE_FILE", snapshot):
            w = desktop.Window(self.settings, self.root / "gui-settings.json")
            w.setAttribute(Qt.WA_DontShowOnScreen)
            deadline = time.time() + 3
            while not w._queue_restored and time.time() < deadline:
                self.qt.processEvents()
                time.sleep(0.02)
            self.assertTrue(w._queue_restored)
            self.assertEqual(w.sources, [])
            w.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
