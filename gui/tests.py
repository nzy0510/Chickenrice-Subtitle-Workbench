"""Behavior checks: safe CLI routing, result verification, cancellation, and GUI controls."""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
# The bundled Windows Qt runtime hangs while initializing its offscreen plugin.
# Use its normal platform with hidden widgets instead.

import json
import subprocess
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from unittest.mock import patch

from PyQt5.QtCore import QMimeData, QPoint, QPointF, Qt, QUrl
from PyQt5.QtGui import QDragEnterEvent, QDropEvent
from PyQt5.QtWidgets import QApplication

import amd_rocblas as amd
import app as desktop
import backend
from backend import (DATA, PRESETS, ROOT, Runner, Settings, WorkQueue, build_args, discover_files,
                     expected_outputs, load_settings, output_dir, parse_progress, read_cues,
                     save_settings, validate)

FAKE_ENGINE = r'''
import sys, pathlib, time
args = sys.argv[1:]
def option(name):
    return args[args.index(name) + 1]
def optional(name):
    return args[args.index(name) + 1] if name in args else None
inputs = args[args.index('--log_level') + 2:]
overwrite = '--overwrite' in inputs
inputs = [i for i in inputs if i != '--overwrite']
outdir = optional('--output_dir')
for i, value in enumerate(inputs):
    p = pathlib.Path(value)
    print(f'Processing ({option("--task")}) ({i+1}/{len(inputs)}): {p}', flush=True)
    print('Smart VAD chunk 1/2: 00:00:00,000 --> 00:00:01,000', flush=True)
    if p.stem == 'slow':
        time.sleep(60)
    if p.stem == 'slow2':
        time.sleep(1.2)
    if p.stem == 'failure':
        print('ERROR: requested test failure', flush=True)
        sys.exit(7)
    if p.stem == 'missing':
        continue
    base = pathlib.Path(outdir) if outdir else p.parent
    for fmt in option('--sub_formats').split(','):
        output = base / (p.stem + '.' + fmt)
        if output.exists() and not overwrite:
            continue
        text = '' if p.stem == 'silence' else '1\n00:00:00,000 --> 00:00:01,000\n' + '\u4f60\u597d' + '\n\n'
        if p.stem == 'malformed':
            text = 'no timestamps'
        output.write_text(text.replace('\\n', '\n').replace('\\u4f60\u597d', '\u4f60\u597d'), encoding='utf-8')
'''

# Writes every subtitle and then hangs in exit with stdout still open, like the engine
# occasionally does after a batch; the watchdog must end it once the output is complete.
HANGING_ENGINE = r'''
import sys, pathlib, time
args = sys.argv[1:]
def option(name):
    return args[args.index(name) + 1]
inputs = [i for i in args[args.index('--log_level') + 2:] if i != '--overwrite']
outdir = pathlib.Path(option('--output_dir'))
for i, value in enumerate(inputs):
    p = pathlib.Path(value)
    print(f'Processing (translate) ({i+1}/{len(inputs)}): {p}', flush=True)
    outdir.joinpath(p.stem + '.srt').write_text(
        '1\n00:00:00,000 --> 00:00:01,000\n\u4f60\u597d\n\n', encoding='utf-8')
print('finished, now hanging in exit', flush=True)
time.sleep(45)
'''

# Announces work and then stays silent without writing anything: the watchdog must not
# treat that as a hang, because no subtitle exists yet.
SILENT_ENGINE = r'''
import sys, time
args = sys.argv[1:]
inputs = [i for i in args[args.index('--log_level') + 2:] if i != '--overwrite']
for i, value in enumerate(inputs):
    print(f'Processing (translate) ({i+1}/{len(inputs)}): {value}', flush=True)
print('loading the model, nothing to report for a while', flush=True)
time.sleep(45)
'''


class Fixture(unittest.TestCase):
    def setUp(self):
        DATA.mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(prefix="test-", dir=DATA)
        self.root = Path(self.temp.name)
        # All temporary test cleanup is confined to the workspace's dedicated GUI directory.
        assert self.root.resolve().is_relative_to(DATA.resolve())
        self.addCleanup(self.temp.cleanup)
        # 队列快照是全局共享的；每个测试用独立路径避免相互污染。
        self._queue_file_patch = patch.object(desktop, "QUEUE_RESTORE_FILE", self.root / "queue_restore.txt")
        self._queue_file_patch.start()
        self.addCleanup(self._queue_file_patch.stop)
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
        self.settings = Settings(translate_model=str(self.model), transcribe_model=str(self.model), output=str(self.root / "out"))
        self.fake = self.root / "fake.py"
        self.fake.write_text(FAKE_ENGINE, encoding="utf-8")

    def source(self, name="音声 & test", folder="input"):
        p = self.root / folder / (name + ".wav")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"fixture")
        return p

    def runner(self, emit=lambda *_: None):
        return Runner(emit, self.root / "runs", self.engine, [sys.executable, str(self.fake)])


class BackendTests(Fixture):
    def test_recursive_import_deduplicates_supported_paths(self):
        source = self.source()
        (source.parent / "note.txt").write_text("x")
        files, ignored = discover_files([source.parent, source])
        self.assertEqual(files, [source])
        self.assertEqual(ignored, 1)

    def test_model_validation_blocks_missing_local_weights(self):
        (self.model / "model.bin").unlink()
        with self.assertRaisesRegex(ValueError, "模型文件缺失"):
            validate(self.settings, [self.source()], self.engine)

    def test_task_pairs_correct_model_and_separate_language_output(self):
        source = self.source()
        ja = replace(self.settings, task="transcribe", transcribe_model=str(self.root / "ja"))
        args = build_args(ja, [source], output_dir(source, ja), self.root / "generation.json")
        self.assertEqual(args[1], str(self.root / "ja"))
        self.assertEqual(args[args.index("--task") + 1], "transcribe")
        self.assertEqual(args[-1], str(source))
        self.assertNotEqual(expected_outputs(source, ja), expected_outputs(source, self.settings))

    def test_output_collision_stops_before_inference(self):
        with self.assertRaisesRegex(ValueError, "同名字幕"):
            validate(self.settings, [self.source("track", "one"), self.source("track", "two")], self.engine)

    def test_cpu_rejects_float16(self):
        with self.assertRaisesRegex(ValueError, "精度"):
            validate(replace(self.settings, device="cpu"), [self.source()], self.engine)

    def test_amd_settings_reach_the_engine_with_automatic_precision(self):
        (self.engine.parent / "engine-variant.txt").write_text("gfx110x_all")
        settings = replace(self.settings, device="amd", compute="auto")
        source = self.source()
        validate(settings, [source], self.engine)
        args = build_args(settings, [source], output_dir(source, settings), self.root / "generation.json")
        self.assertEqual(args[args.index("--device") + 1], "amd")
        self.assertEqual(args[args.index("--compute_type") + 1], "auto")

    @unittest.skipUnless(os.name == "nt", "Windows HIP SDK")
    def test_rx6800xt_uses_sdk_library_only_in_engine_process(self):
        (self.engine.parent / "engine-variant.txt").write_text("gfx103x_dgpu")
        lib = self.root / "HIP SDK/bin/rocblas/library"
        lib.mkdir(parents=True)
        (lib / "TensileLibrary_lazy_gfx1030.dat").write_bytes(b"index")
        (lib / "Kernels.so-000-gfx1030.hsaco").write_bytes(b"kernel")
        self.fake.write_text("import os\nprint('TENSILE=' + os.environ['ROCBLAS_TENSILE_LIBPATH'], flush=True)\n"
                             + FAKE_ENGINE, encoding="utf-8")
        with patch.dict(os.environ, {"HIP_PATH": str(self.root / "HIP SDK")}), \
                patch("backend.subprocess.check_output", return_value=b"AMD Radeon RX 6800 XT\r\n"):
            os.environ.pop("ROCBLAS_TENSILE_LIBPATH", None)
            events = []
            run = self.runner(lambda *e: events.append(e)).run(
                [self.source()], replace(self.settings, device="amd", compute="auto"))
            self.assertEqual(run["results"][0]["status"], "done")
            self.assertIn(("log", "TENSILE=" + str(lib.resolve())), events)
            self.assertNotIn("ROCBLAS_TENSILE_LIBPATH", os.environ)

    @unittest.skipUnless(os.name == "nt", "Windows HIP SDK")
    def test_rx6800xt_missing_kernels_stops_before_launch_and_honors_manual_override(self):
        (self.engine.parent / "engine-variant.txt").write_text("gfx103x_dgpu")
        # An SDK index without its GPU kernels cannot repair the upstream package.
        lib = self.root / "bin/rocblas/library"
        lib.mkdir(parents=True)
        (lib / "TensileLibrary_lazy_gfx1030.dat").write_bytes(b"index")
        settings = replace(self.settings, device="amd", compute="auto")
        with patch.dict(os.environ, {"HIP_PATH": str(self.root), "ProgramFiles": str(self.root)}), \
                patch("backend.subprocess.check_output", return_value=b"AMD Radeon RX 6800 XT\r\n"):
            os.environ.pop("ROCBLAS_TENSILE_LIBPATH", None)
            with self.assertRaisesRegex(ValueError, "HIP SDK 6.4.2"):
                self.runner().run([self.source()], settings)
            os.environ["ROCBLAS_TENSILE_LIBPATH"] = str(self.root / "missing")
            with self.assertRaisesRegex(ValueError, "gfx1030"):
                self.runner().run([self.source()], settings)
            (lib / "Kernels.so-000-gfx1030.hsaco").write_bytes(b"kernel")
            os.environ["ROCBLAS_TENSILE_LIBPATH"] = str(lib)
            run = self.runner().run([self.source()], settings)
            self.assertEqual(run["results"][0]["status"], "done")

    @unittest.skipUnless(os.name == "nt", "Windows ROCm")
    def test_verified_radeon_library_reaches_only_child_despite_stale_sdk(self):
        runtime = self.engine.parent / amd.BIN
        runtime.mkdir(parents=True)
        (runtime / "rocblas.dll").write_bytes(b"matching DLL")
        for arch, variant, name in (("gfx1010", "gfx101x_dgpu", b"RX 5700 XT"),
                                    ("gfx1031", "gfx103x_dgpu", b"RX 6750 XT")):
            (self.engine.parent / "engine-variant.txt").write_text(variant)
            library = amd.library_path(self.engine.parent, arch)
            library.mkdir(parents=True)
            (library / f"TensileLibrary_lazy_{arch}.dat").write_bytes(b"index")
            kernel = library / f"Kernels.so-000-{arch}.hsaco"
            kernel.write_bytes(b"kernel")
            self.fake.write_text("import os\nprint('LIB=' + os.environ['ROCBLAS_TENSILE_LIBPATH'], flush=True)\n"
                                 + FAKE_ENGINE, encoding="utf-8")
            stale = str(self.root / "old-sdk")
            settings = replace(self.settings, device="amd", compute="auto")
            with patch.dict(os.environ, {"ROCBLAS_TENSILE_LIBPATH": stale}), \
                    patch("backend.subprocess.check_output", return_value=b"AMD Radeon " + name), \
                    patch.dict(amd.PACKAGES[arch][1], dll_sha256=amd.dll_digest(self.engine.parent),
                               library_sha256=amd.library_digest(library)):
                events = []
                run = self.runner(lambda *e: events.append(e)).run([self.source(arch)], settings)
                self.assertEqual(run["results"][0]["status"], "done")
                self.assertIn(("log", "LIB=" + str(library.resolve())), events)
                self.assertEqual(os.environ["ROCBLAS_TENSILE_LIBPATH"], stale)
                kernel.write_bytes(b"broken")
                with self.assertRaisesRegex(ValueError, arch):
                    self.runner().run([self.source(arch + "-broken")], settings)

    @unittest.skipUnless(os.name == "nt", "Windows ROCm")
    def test_5700_missing_library_stops_before_vad_for_manual_and_marked_engines(self):
        runtime = self.engine.parent / "_internal/_rocm_sdk_libraries_custom/bin"
        runtime.mkdir(parents=True)
        (self.engine.parent / "_internal/amdhip64_7.dll").touch()
        settings = replace(self.settings, device="amd", compute="auto")
        with patch("backend.subprocess.check_output", return_value=b"AMD Radeon RX 5700 XT"), \
                patch.dict(os.environ, {"ROCBLAS_TENSILE_LIBPATH": str(self.root / "old")}):
            for marked in (False, True):
                if marked:
                    (self.engine.parent / "engine-variant.txt").write_text("gfx101x_dgpu")
                with self.subTest(marked=marked), self.assertRaisesRegex(ValueError, "gfx1010.*首次使用"):
                    self.runner().run([self.source()], settings)

    def test_newer_amd_uses_bundled_library_when_override_is_for_an_old_card(self):
        (self.engine.parent / "engine-variant.txt").write_text("gfx110x_all")
        library = self.engine.parent / amd.BIN / "rocblas/library"
        library.mkdir(parents=True)
        (library / "TensileLibrary_lazy_gfx1101.dat").write_bytes(b"index")
        (library / "Kernels.so-000-gfx1101.hsaco").write_bytes(b"kernel")
        with patch.dict(os.environ, {"ROCBLAS_TENSILE_LIBPATH": str(self.root / "old")}), \
                patch("backend.gpu_arch", return_value="gfx1101"):
            self.assertEqual(backend.amd_library(self.engine), library.resolve())

    def test_wrong_gpu_engine_is_blocked_but_cpu_can_use_either(self):
        source = self.source()
        with self.assertRaisesRegex(ValueError, "引擎"):
            validate(replace(self.settings, device="amd", compute="auto"), [source], self.engine)
        (self.engine.parent / "engine-variant.txt").write_text("gfx110x_all")
        with self.assertRaisesRegex(ValueError, "引擎"):
            validate(self.settings, [source], self.engine)
        validate(replace(self.settings, device="cpu", compute="int8"), [source], self.engine)

    def test_settings_roundtrip_and_snapshot(self):
        path = self.root / "settings.json"
        save_settings(self.settings, path)
        self.assertEqual(load_settings(path), self.settings)
        self.assertEqual(self.settings.generation_config()["language"], "ja")

    def test_malformed_saved_settings_have_actionable_error(self):
        path = self.root / "settings.json"
        path.write_text('{"threshold": "wrong"}')
        with self.assertRaisesRegex(ValueError, "数值"):
            load_settings(path)

    def test_actual_subprocess_handles_unicode_spaces_and_shell_metacharacters(self):
        source = self.source("音声 ' & test")
        events = []
        result = self.runner(lambda *e: events.append(e)).run([source], self.settings)
        self.assertEqual(result["results"][0]["status"], "done")
        self.assertEqual(len(read_cues(expected_outputs(source, self.settings)[0])), 1)
        self.assertTrue(any(e[0] == "chunk" for e in events))

    def test_two_tracks_share_process_and_first_result_arrives_before_second(self):
        sources = [self.source("one"), self.source("two")]
        events = []
        runner = self.runner(lambda *e: events.append(e))
        result = runner.run(sources, self.settings)
        self.assertEqual([r["status"] for r in result["results"]], ["done", "done"])
        done_one = next(i for i, e in enumerate(events) if e[0] == "result" and e[1]["source"] == str(sources[0]))
        start_two = next(i for i, e in enumerate(events) if e == ("file", str(sources[1])))
        self.assertLess(done_one, start_two)
        log = next((self.root / "runs").glob("*/engine.log")).read_text(encoding="utf-8")
        self.assertEqual(log.count("COMMAND "), 1)

    def test_source_side_mode_shares_one_process_and_writes_next_to_sources(self):
        # "源文件旁" writing is per source file, so folders must not split the batch:
        # the engine loads the model once instead of once per folder.
        sources = [self.source("one", "A"), self.source("two", "B"),
                   self.source("same", "C"), self.source("same", "D")]
        settings = replace(self.settings, output="", output_source=True, formats="srt,vtt")
        result = self.runner().run(sources, settings)
        self.assertEqual([r["status"] for r in result["results"]], ["done"] * len(sources))
        log = next((self.root / "runs").glob("*/engine.log")).read_text(encoding="utf-8")
        self.assertEqual(log.count("COMMAND "), 1)
        self.assertNotIn("--output_dir", log)
        for source in sources:
            for target in expected_outputs(source, settings):
                self.assertEqual(target.parent, source.parent)
                self.assertTrue(target.exists(), target)

    def test_watchdog_ends_a_hung_engine_once_every_subtitle_is_written(self):
        self.fake.write_text(HANGING_ENGINE, encoding="utf-8")
        logs = []
        runner = self.runner(lambda kind, data: logs.append(data) if kind == "log" else None)
        with patch.object(backend, "WATCHDOG_IDLE_SECONDS", 1):
            started = time.monotonic()
            result = runner.run([self.source("one"), self.source("two")], self.settings)
        self.assertLess(time.monotonic() - started, 20, "看门狗应及时结束卡住的引擎")
        self.assertEqual([r["status"] for r in result["results"]], ["done", "done"])
        self.assertEqual(result["engine_errors"], [], "看门狗结束进程不应记为引擎报错")
        self.assertTrue(any("看门狗" in line for line in logs))

    def test_watchdog_does_not_fire_while_no_subtitle_is_written(self):
        self.fake.write_text(SILENT_ENGINE, encoding="utf-8")
        runner = self.runner()
        results = []
        with patch.object(backend, "WATCHDOG_IDLE_SECONDS", 1):
            worker = threading.Thread(target=lambda: results.append(runner.run([self.source("one")], self.settings)))
            worker.start()
            time.sleep(4)
            self.assertTrue(worker.is_alive(), "还没有字幕时不能判定假死")
            runner.cancel()
            worker.join(20)
        self.assertFalse(worker.is_alive())
        self.assertEqual([r["status"] for r in results[0]["results"]], ["cancelled"])

    def test_existing_manual_subtitle_is_not_changed(self):
        source = self.source()
        target = expected_outputs(source, self.settings)[0]
        target.parent.mkdir(parents=True)
        target.write_text("手工字幕", encoding="utf-8")
        result = self.runner().run([source], self.settings)
        self.assertEqual(result["results"][0]["status"], "skipped")
        self.assertEqual(target.read_text(encoding="utf-8"), "手工字幕")

    def test_overwrite_does_not_treat_stale_output_as_success(self):
        source = self.source("missing")
        target = expected_outputs(source, self.settings)[0]
        target.parent.mkdir(parents=True)
        target.write_text("1\n00:00:00,000 --> 00:00:01,000\nold\n")
        result = self.runner().run([source], replace(self.settings, overwrite=True))
        self.assertEqual(result["results"][0]["status"], "failed")

    def test_explicit_overwrite_updates_subtitle(self):
        source = self.source()
        target = expected_outputs(source, self.settings)[0]
        target.parent.mkdir(parents=True)
        target.write_text("old")
        result = self.runner().run([source], replace(self.settings, overwrite=True))
        self.assertEqual(result["results"][0]["status"], "done")
        self.assertNotEqual(target.read_text(encoding="utf-8"), "old")

    def test_zero_exit_without_output_is_failure(self):
        result = self.runner().run([self.source("missing")], self.settings)
        self.assertEqual(result["results"][0]["status"], "failed")

    def test_engine_error_and_malformed_output_are_not_success(self):
        result = self.runner().run([self.source("failure")], self.settings)
        self.assertEqual(result["engine_errors"], [7])
        self.assertEqual(result["results"][0]["status"], "failed")
        result = self.runner().run([self.source("malformed")], self.settings)
        self.assertEqual(result["results"][0]["status"], "failed")

    def test_silence_is_distinct_from_failure(self):
        result = self.runner().run([self.source("silence")], self.settings)
        self.assertEqual(result["results"][0]["status"], "empty")

    def test_cancel_terminates_running_process_and_does_not_start_next(self):
        began = threading.Event()
        runner = self.runner(lambda kind, data: began.set() if kind == "file" else None)
        results = []
        thread = threading.Thread(target=lambda: results.append(runner.run([self.source("slow"), self.source("next")], self.settings)))
        thread.start()
        self.assertTrue(began.wait(10))
        runner.cancel()
        thread.join(15)
        self.assertFalse(thread.is_alive())
        self.assertTrue(results[0]["cancelled"])
        self.assertEqual([r["status"] for r in results[0]["results"]], ["cancelled", "cancelled"])

    @unittest.skipUnless(os.name == "nt", "Windows process lifetime")
    def test_forced_workbench_exit_terminates_the_running_engine(self):
        # Simulate inference that doesn't need to write another progress update.
        self.fake.write_text("import os, sys, time\nos.chdir(os.path.dirname(sys.executable))\n"
                             "print(os.getpid(), flush=True)\ntime.sleep(10)\n")
        host = """
import os, sys
from pathlib import Path
from backend import Runner, Settings

def emit(kind, data):
    if kind == 'log' and data.isdecimal():
        print(data, flush=True)
        os._exit(0)  # No Python cleanup, as when Task Manager ends the workbench.

root = Path(sys.argv[1])
runner = Runner(emit, root / 'runs', root / 'engine/infer.exe', [sys.executable, str(root / 'fake.py')])
runner.run([Path(sys.argv[2])], Settings(translate_model=str(root / 'model')))
"""
        pid = int(subprocess.check_output(
            [sys._base_executable, "-c", host, str(self.root), str(self.source())],
            cwd=ROOT / "gui", timeout=10, creationflags=subprocess.CREATE_NO_WINDOW))
        self.assert_process_exited(pid)

    @unittest.skipUnless(os.name == "nt", "Windows process lifetime")
    def test_completed_batch_releases_background_engine_child(self):
        self.fake.write_text(
            "import os, subprocess, sys\n"
            "child = subprocess.Popen([sys._base_executable, '-c', 'import time; time.sleep(10)'], "
            "cwd=os.path.dirname(sys.executable), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
            "print(child.pid, flush=True)\n" + FAKE_ENGINE, encoding="utf-8")
        logs = []
        runner = self.runner(lambda kind, data: logs.append(data) if kind == "log" else None)
        run = runner.run([self.source("one"), self.source("two")], self.settings)
        self.assertEqual([r["status"] for r in run["results"]], ["done", "done"])
        self.assert_process_exited(int(logs[0]))

    def assert_process_exited(self, pid):
        import _winapi

        try:
            handle = _winapi.OpenProcess(_winapi.SYNCHRONIZE, False, pid)
        except OSError as error:
            if error.winerror == 87:  # The engine already exited.
                return
            raise
        try:
            self.assertEqual(_winapi.WaitForSingleObject(handle, 2000), _winapi.WAIT_OBJECT_0,
                             f"Inference process {pid} is still running")
        finally:
            _winapi.CloseHandle(handle)

    @unittest.skipUnless(os.name == "nt", "Windows process lifetime")
    def test_cancel_still_works_when_job_assignment_is_denied(self):
        runner = self.runner(lambda kind, data: runner.cancel() if kind == "file" else None)
        with patch("backend.EngineJob", side_effect=PermissionError("nested job denied")):
            result = runner.run([self.source("slow")], self.settings)
        self.assertTrue(result["cancelled"])
        self.assertEqual(result["results"][0]["status"], "cancelled")

    def test_release_upgrade_reuses_legacy_extracted_engine(self):
        from backend import resolve_engine
        self.assertEqual(resolve_engine(self.root), self.engine)
        legacy = self.root / "legacy"
        (legacy / "extracted").mkdir(parents=True)
        (legacy / "extracted" / "infer.exe").write_bytes(b"fixture")
        self.assertEqual(resolve_engine(legacy), legacy / "extracted" / "infer.exe")

    def test_work_queue_accepts_files_added_while_running(self):
        first, second = self.source("slow2"), self.source("early")
        queue = WorkQueue([first])
        started = threading.Event()

        def emit(kind, data):
            if kind == "file" and data == str(first) and not started.is_set():
                started.set()
                queue.extend([second])

        runner = self.runner(emit)
        results = []
        thread = threading.Thread(target=lambda: results.append(runner.run([first], self.settings, queue)))
        thread.start()
        self.assertTrue(started.wait(10))
        thread.join(15)
        self.assertFalse(thread.is_alive())
        statuses = {r["source"]: r["status"] for r in results[0]["results"]}
        self.assertEqual(statuses[str(first)], "done")
        self.assertEqual(statuses[str(second)], "done")

    def test_chinese_progress_and_srt_vtt_lrc_preview(self):
        self.assertEqual(parse_progress("正在处理（translate，1/2）：D:\\音声.wav"), ("file", "D:\\音声.wav"))
        for suffix, body in (("srt", "1\n00:00:00,000 --> 00:00:01,000\n你好\n第二行\n\n"),
                             ("vtt", "WEBVTT\n\n00:00:00.000 --> 00:00:01.000\n你好\n\n"),
                             ("lrc", "[00:01.20]你好\n")):
            path = self.root / ("subtitle." + suffix)
            path.write_text(body, encoding="utf-8")
            self.assertEqual(len(read_cues(path)), 1)
        path = self.root / "silence.vtt"
        path.write_text("WebVTT\n\n")
        self.assertEqual(read_cues(path), [])
        path = self.root / "subtitle.lrc"
        path.write_text("[00:01.20]hello\n[00:02.00]\n")
        self.assertEqual(len(read_cues(path)), 1)


class GuiTests(Fixture):
    @classmethod
    def setUpClass(cls):
        cls.qt = QApplication.instance() or QApplication([])
        cls.qt.setStyle("Fusion")

    def setUp(self):
        super().setUp()
        self.window = desktop.Window(self.settings, self.root / "gui-settings.json")
        self.window.setAttribute(Qt.WA_DontShowOnScreen)
        self.window.show()
        self.qt.processEvents()
        self.addCleanup(self.window.close)

    def test_task_device_presets_and_settings_persist(self):
        w = self.window
        w.task.setCurrentIndex(1)
        w.device.setCurrentIndex(w.device.findData("cpu"))
        w.set_preset("轻声 / 耳语")
        w.save_and_return()
        saved = load_settings(self.root / "gui-settings.json")
        self.assertEqual((saved.task, saved.device, saved.compute), ("transcribe", "cpu", "int8"))
        self.assertEqual((saved.threshold, saved.min_speech, saved.min_silence, saved.padding), PRESETS["轻声 / 耳语"])
        w.threshold.setValue(0.4)
        self.assertEqual(w.preset.currentText(), "自定义")

    def test_amd_device_defaults_to_auto_and_persists(self):
        w = self.window
        self.assertGreaterEqual(w.device.findData("amd"), 0)
        w.device.setCurrentIndex(w.device.findData("amd"))
        self.assertEqual(w.compute.currentData(), "auto")
        w.save_and_return()
        saved = load_settings(self.root / "gui-settings.json")
        self.assertEqual((saved.device, saved.compute), ("amd", "auto"))
        w.settings = saved
        w.apply_settings()
        self.assertEqual((w.device.currentData(), w.compute.currentData()), ("amd", "auto"))
        w.device.setCurrentIndex(w.device.findData("cpu"))
        self.assertEqual(w.compute.currentData(), "int8")

    def test_engine_badge_tracks_the_selected_gpu_backend(self):
        w = self.window
        with patch.object(desktop, "ENGINE", self.engine):
            w.device.setCurrentIndex(w.device.findData("amd"))
            self.assertEqual(w.engine_badge.text(), "需下载 AMD 引擎")
            self.assertTrue(w.engine_detail.isVisible())
            self.assertIn("首次使用-下载所需文件.cmd", w.engine_detail.text())
            w.device.setCurrentIndex(w.device.findData("cpu"))
            self.assertEqual(w.engine_badge.text(), "引擎已就绪")
            self.assertFalse(w.engine_detail.isVisible())
            (self.engine.parent / "engine-variant.txt").write_text("gfx110x_all")
            w.device.setCurrentIndex(w.device.findData("amd"))
            self.assertEqual(w.engine_badge.text(), "引擎已就绪")
        with patch.object(desktop, "ENGINE", self.root / "missing.exe"):
            w.device.setCurrentIndex(w.device.findData("cpu"))
            self.assertEqual(w.engine_badge.text(), "需下载 CPU 引擎")
            self.assertTrue(w.engine_detail.isVisible())

    def test_small_window_keeps_start_and_settings_actions_on_correct_pages(self):
        w = self.window
        w.resize(1020, 720)
        self.qt.processEvents()
        self.assertTrue(w.start_button.isVisible())
        self.assertFalse(w.settings_actions.isVisible())
        w.navigate(1)
        self.qt.processEvents()
        self.assertTrue(w.settings_actions.isVisible())
        self.assertFalse(w.start_button.isVisible())

    def test_native_dialog_import_queue_remove_and_drag_drop(self):
        source = self.source()
        w = self.window
        with patch.object(desktop.QFileDialog, "getOpenFileNames", return_value=([str(source)], "")):
            w.add_button.click()
        self.assertEqual(w.sources, [source])
        w.table.selectRow(0)
        w.remove_button.click()
        self.assertEqual(w.sources, [])
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(source))])
        enter = QDragEnterEvent(QPoint(250, 180), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier)
        QApplication.sendEvent(w, enter)
        self.assertTrue(enter.isAccepted())
        drop = QDropEvent(QPointF(250, 180), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier)
        QApplication.sendEvent(w, drop)
        self.assertEqual(w.sources, [source])

    def test_background_worker_updates_gui_and_restores_controls(self):
        w = self.window
        w.add_paths([self.source()])
        worker_class = desktop.Worker
        def fake_worker(sources, settings, parent, **kwargs):
            return worker_class(sources, settings, parent, runner_factory=self.runner, **kwargs)
        with patch.object(desktop, "Worker", side_effect=fake_worker), \
                patch.object(desktop, "ENGINE", self.engine):
            w.start_button.click()
        self.assertTrue(w.busy)
        self.assertFalse(w.add_button.isEnabled())
        self.assertTrue(w.stop_button.isEnabled())
        deadline = time.monotonic() + 15
        while w.busy and time.monotonic() < deadline:
            self.qt.processEvents()
            time.sleep(0.01)
        self.assertFalse(w.busy)
        self.assertTrue(w.start_button.isEnabled())
        self.assertEqual(w.cues.rowCount(), 1)
        self.assertEqual(w.records[str(w.sources[0])]["status"], "done")

    def test_qt_platform_plugin_path_points_at_bundled_plugins(self):
        platforms = Path(os.environ.get("QT_QPA_PLATFORM_PLUGIN_PATH", ""))
        self.assertTrue((platforms / "qwindows.dll").is_file())

    def test_settings_page_documents_every_parameter(self):
        w = self.window
        texts = [child.text() for child in w.settings_content.findChildren(desktop.QLabel)]
        for phrase in ("置信度阈值", "短于此值的语音片段会被忽略", "语音之间安静达到该时长时才切段",
                       "每段语音前后额外保留的音频", "按目标时长把长音频切块识别",
                       "智能分段时每块的目标时长", "合并成一条字幕", "相邻字幕间隔不超过此值时才合并",
                       "合并后单条字幕的最长时长"):
            self.assertTrue(any(phrase in text for text in texts), phrase)
        help_texts = [browser.toPlainText() for browser in w.findChildren(desktop.QTextBrowser)]
        self.assertTrue(any("参数速查" in text for text in help_texts))

    def test_drag_drop_while_running_joins_the_waiting_queue(self):
        w = self.window
        first, second = self.source("slow2"), self.source("early")
        w.add_paths([first])
        worker_class = desktop.Worker

        def fake_worker(sources, settings, parent, **kwargs):
            return worker_class(sources, settings, parent, runner_factory=self.runner, **kwargs)

        with patch.object(desktop, "Worker", side_effect=fake_worker), \
                patch.object(desktop, "ENGINE", self.engine):
            w.start_button.click()
        self.assertTrue(w.busy)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and w.records.get(str(first), {}).get("status") != "running":
            self.qt.processEvents()
            time.sleep(0.01)
        self.assertEqual(w.records.get(str(first), {}).get("status"), "running")
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(second))])
        enter = QDragEnterEvent(QPoint(250, 180), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier)
        QApplication.sendEvent(w, enter)
        self.assertTrue(enter.isAccepted())
        drop = QDropEvent(QPointF(250, 180), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier)
        QApplication.sendEvent(w, drop)
        self.assertFalse(w.add_button.isEnabled())  # buttons stay locked; dropping is the path
        self.assertEqual(w.sources, [first, second])
        deadline = time.monotonic() + 15
        while w.busy and time.monotonic() < deadline:
            self.qt.processEvents()
            time.sleep(0.01)
        self.assertFalse(w.busy)
        self.assertEqual(w.records[str(first)]["status"], "done")
        self.assertEqual(w.records[str(second)]["status"], "done")


if __name__ == "__main__":
    unittest.main(verbosity=2)
