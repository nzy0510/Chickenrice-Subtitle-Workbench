"""Local-only adapter for the packaged ChickenRice CLI. No shell commands for inference."""
from __future__ import annotations

import json
import math
import os
import queue
import re
import subprocess
import threading
import time
import uuid
from collections import defaultdict
from dataclasses import asdict, dataclass, fields
from datetime import datetime
from pathlib import Path

if os.name == "nt":
    if __package__:
        from .windows_job import EngineJob
    else:
        from windows_job import EngineJob

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / ".gui"

# 看门狗：引擎推理完成后偶发卡在退出阶段（stdout 不关闭），GUI 会永久等待。
# 仅当进程仍存活、超过空闲阈值且本批字幕已全部落盘时，判定假死并主动结束。
WATCHDOG_IDLE_SECONDS = 120


def resolve_engine(root=ROOT):
    """Return the packaged runtime executable. Releases unpack into engine/; older releases
    used extracted/, so keep using that folder after an upgrade instead of asking for a
    redownload. The download script still migrates it to engine/ when it runs."""
    primary = root / "engine"
    if (primary / "infer.exe").is_file():
        return primary / "infer.exe"
    legacy = root / "extracted"
    if (legacy / "infer.exe").is_file():
        return legacy / "infer.exe"
    return primary / "infer.exe"


ENGINE = resolve_engine()
MODEL_ROOT = ROOT / "models"
SUFFIXES = "wav,flac,mp3,m4a,aac,ogg,wma,mp4,mkv,avi,mov,webm,flv,wmv"
SUPPORTED = {"." + s for s in SUFFIXES.split(",")}
PRESETS = {
    "标准": (0.5, 300, 100, 200),
    "轻声 / 耳语": (0.35, 100, 250, 400),
}


@dataclass
class Settings:
    task: str = "translate"
    translate_model: str = str(MODEL_ROOT / "whisper-large-v2-translate-zh-v0.2-st-ct2")
    transcribe_model: str = str(MODEL_ROOT / "whisper-ja-1.5B-ct2")
    device: str = "cuda"
    compute: str = "int8_float16"
    formats: str = "srt"
    output: str = ""
    output_source: bool = False
    overwrite: bool = False
    threshold: float = 0.5
    min_speech: int = 300
    min_silence: int = 100
    padding: int = 200
    smart_split: bool = True
    chunk_seconds: float = 30
    merge: bool = True
    merge_gap: int = 2000
    merge_duration: int = 20000

    @property
    def model(self):
        return Path(self.translate_model if self.task == "translate" else self.transcribe_model)

    @property
    def language_dir(self):
        return "中文" if self.task == "translate" else "日文"

    def generation_config(self):
        return {
            "language": "ja", "task": self.task, "vad_filter": True,
            "vad_parameters": {
                "threshold": self.threshold, "min_speech_duration_ms": self.min_speech,
                "min_silence_duration_ms": self.min_silence, "speech_pad_ms": self.padding,
            },
            "max_initial_timestamp": 30, "repetition_penalty": 1.1,
            "smart_split_with_vad": self.smart_split,
            "target_chunk_duration_s": self.chunk_seconds,
            "segment_merge": {
                "enabled": self.merge, "max_gap_ms": self.merge_gap,
                "max_duration_ms": self.merge_duration,
            },
        }


def load_settings(path=DATA / "settings.json"):
    if not path.exists():
        return Settings()
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("设置文件应为 JSON 对象。")
    allowed = {f.name for f in fields(Settings)}
    defaults = Settings()
    for key, value in raw.items():
        if key not in allowed:
            continue
        expected = type(getattr(defaults, key))
        if expected in (int, float):
            if type(value) not in (int, float) or not math.isfinite(value):
                raise ValueError(f"设置 {key} 必须是有限数值。")
        elif type(value) is not expected:
            raise ValueError(f"设置 {key} 类型错误。")
    return Settings(**{k: v for k, v in raw.items() if k in allowed})


def save_settings(settings, path=DATA / "settings.json"):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(asdict(settings), ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(path)


def discover_files(paths):
    found, ignored = {}, 0
    for value in paths:
        path = Path(value).resolve()
        if not path.exists():
            raise ValueError(f"文件不存在：{path}")
        candidates = sorted(path.rglob("*")) if path.is_dir() else [path]
        for item in candidates:
            if not item.is_file():
                continue
            if item.suffix.lower() in SUPPORTED:
                found[str(item.resolve()).casefold()] = item.resolve()
            else:
                ignored += 1
    return list(found.values()), ignored


def output_dir(source, settings):
    if settings.output:
        base = Path(settings.output)
    elif settings.output_source:
        return source.parent
    else:
        base = source.parent / "ChickenRice字幕"
    return base / settings.language_dir


def expected_outputs(source, settings):
    return [output_dir(source, settings) / (source.stem + "." + fmt)
            for fmt in settings.formats.split(",")]


def engine_supports_device(device, engine=ENGINE):
    if not engine.is_file():
        return False
    if device == "cpu":
        return True
    marker = engine.parent / "engine-variant.txt"
    amd_engine = (marker.read_text(encoding="utf-8").strip().startswith("gfx") if marker.is_file()
                  else any(engine.parent.rglob("amdhip64*.dll")))
    return (device == "amd") == amd_engine


def uses_desktop_gfx1030():
    """Only apply the workaround when the AMD adapter model is unambiguous."""
    try:
        names = subprocess.check_output([
            "powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
            "Get-CimInstance Win32_VideoController -ErrorAction Stop | Select-Object -ExpandProperty Name",
        ], timeout=8, creationflags=subprocess.CREATE_NO_WINDOW, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return False
    amd = [name for name in names.splitlines() if re.search(rb"AMD|Radeon", name, re.I)]
    return bool(amd) and all(re.search(rb"\bRX\s*(?:6800(?:\s*XT)?|69[05]0\s*XT)\s*$", name, re.I)
                             for name in amd)


def gfx1030_library(engine):
    """Locate the external rocBLAS catalog for an affected Windows AMD engine."""
    if os.name != "nt" or os.environ.get("ROCBLAS_TENSILE_LIBPATH"):
        return None
    marker = engine.parent / "engine-variant.txt"
    bundled = engine.parent / "_internal/_rocm_sdk_libraries_custom/bin/rocblas/library"
    if marker.is_file():
        if marker.read_text(encoding="utf-8").strip() != "gfx103x_dgpu":
            return None
    elif not bundled.is_dir():
        return None
    catalogs = ("TensileLibrary_lazy_gfx1030.dat", "TensileLibrary_gfx1030.dat")
    if any((bundled / name).is_file() for name in (*catalogs, "TensileLibrary.dat")):
        return None
    if not uses_desktop_gfx1030():
        return None
    sdk_roots = []
    if os.environ.get("HIP_PATH"):
        sdk_roots.append(Path(os.environ["HIP_PATH"]))
    sdk_roots.append(Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "AMD/ROCm/6.4")
    for sdk in sdk_roots:
        library = sdk / "bin/rocblas/library"
        if (any((library / name).is_file() for name in catalogs)
                and any(p.suffix.lower() in {".co", ".hsaco"} for p in library.glob("*gfx1030*"))):
            return library.resolve()
    raise ValueError("缺少 RX 6800/6900 系列显卡（gfx1030）的 rocBLAS 计算库。"
                     "请安装 Windows 版 AMD HIP SDK 6.4.2（含 rocBLAS）并重新启动工作台，"
                     "或在参数设置中切换到 CPU。自定义安装路径见 README 的 AMD 显卡说明。")


def validate(settings, sources, engine=ENGINE):
    if not engine.is_file():
        raise ValueError(f"找不到推理程序：{engine}")
    if not sources:
        raise ValueError("请先添加音频或视频文件。")
    if settings.task not in {"translate", "transcribe"}:
        raise ValueError("请选择翻译或转录任务。")
    if settings.device not in {"cuda", "amd", "cpu"}:
        raise ValueError("请选择 NVIDIA GPU、AMD GPU 或 CPU。")
    choices = {"cuda": {"int8_float16", "float16", "float32"},
               "amd": {"auto", "int8_float16", "float16", "float32"}, "cpu": {"int8", "float32"}}
    if settings.compute not in choices[settings.device]:
        raise ValueError("计算精度与运行设备不匹配。")
    if not engine_supports_device(settings.device, engine):
        raise ValueError("运行设备与已安装引擎不匹配。请关闭工作台保存当前选择，"
                         "再双击“首次使用-下载所需文件.cmd”安装对应引擎。")
    for name in ("model.bin", "config.json", "tokenizer.json"):
        if not (settings.model / name).is_file() or (settings.model / name).stat().st_size == 0:
            raise ValueError(f"模型文件缺失：{settings.model / name}\n请在“参数设置”中选择完整的本地模型目录。")
    for relative in ("models/whisper_vad.onnx", "models/whisper-base/preprocessor_config.json"):
        if not (engine.parent / relative).is_file():
            raise ValueError(f"本地语音检测资源缺失：{relative}")
    if not settings.formats or not set(settings.formats.split(",")) <= {"srt", "vtt", "lrc"}:
        raise ValueError("至少选择一种字幕格式。")
    ranges = {"threshold": (0.1, 0.9), "min_speech": (0, 3000), "min_silence": (0, 5000),
              "padding": (0, 2000), "chunk_seconds": (5, 30),
              "merge_gap": (0, 5000), "merge_duration": (1000, 60000)}
    for name, (low, high) in ranges.items():
        if not low <= getattr(settings, name) <= high:
            raise ValueError(f"参数 {name} 应在 {low} 到 {high} 之间。")
    if settings.output and not Path(settings.output).is_absolute():
        raise ValueError("输出文件夹必须是完整路径，请点击“浏览”选择。")
    targets = {}
    for source in sources:
        if not source.is_file() or source.suffix.lower() not in SUPPORTED:
            raise ValueError(f"输入文件不可用：{source}")
        for target in expected_outputs(source, settings):
            key = str(target.resolve()).casefold()
            if key in targets and targets[key] != source:
                raise ValueError(f"两个输入会生成同名字幕：\n{targets[key]}\n{source}\n"
                                 "请分批处理、重命名音频，或选择“源文件旁”。")
            targets[key] = source


def build_args(settings, sources, destination, config):
    # argparse.REMAINDER in the engine requires every option before the input paths.
    args = ["--model_name_or_path", str(settings.model.resolve()), "--device", settings.device,
            "--compute_type", settings.compute, "--task", settings.task,
            "--sub_formats", settings.formats, "--audio_suffixes", SUFFIXES]
    # In "源文件旁" mode the engine defaults to writing each subtitle next to its own
    # input file (see infer.py), which matches output_dir() and lets files from
    # different folders share a single engine process.
    if destination is not None:
        args += ["--output_dir", str(destination.resolve())]
    args += ["--generation_config", str(config.resolve()), "--log_level", "DEBUG"]
    if settings.overwrite:
        args.append("--overwrite")
    return args + [str(p.resolve()) for p in sources]


def read_cues(path):
    """Return SRT/VTT timing and text for preview; malformed timed subtitles fail explicitly."""
    text = path.read_text(encoding="utf-8-sig")
    if path.suffix.lower() == ".lrc":
        cues = [(stamp, "", body.strip()) for stamp, body in
                re.findall(r"\[(\d+:\d+(?:\.\d+)?)\](.*)", text) if body.strip()]
        if text.strip() and not cues:
            raise ValueError(f"无法解析歌词字幕：{path.name}")
        return cues
    pattern = r"(?m)^(\d{2,}:\d{2}:\d{2}[,.]\d{3}) --> (\d{2,}:\d{2}:\d{2}[,.]\d{3})[^\n]*\n([^\n]+(?:\n(?!\s*$)[^\n]+)*)"
    cues = [(a, b, c.strip()) for a, b, c in re.findall(pattern, text)]
    if text.strip().upper() not in {"", "WEBVTT"} and not cues:
        raise ValueError(f"无法解析字幕时间轴：{path.name}")
    return cues


def parse_progress(line):
    chunk = re.search(r"Smart VAD chunk (\d+)/(\d+)", line)
    if chunk:
        return "chunk", (int(chunk[1]), int(chunk[2]))
    current = re.search(r"Processing \((?:translate|transcribe)\) \((\d+)/(\d+)\): (.+)", line)
    if not current:
        current = re.search(r"正在处理（[^，]+，(\d+)/(\d+)）：(.+)", line)
    if current:
        return "file", current[3].strip()
    if "Loading Whisper model" in line or "正在加载Whisper" in line or "加载 Whisper" in line:
        return "stage", "正在加载模型，首次加载需要一些时间…"
    return None


class WorkQueue:
    """Thread-safe source queue shared by the GUI and an active run.

    The GUI may append files while a run is in progress; the runner drains the queue in
    rounds, so new files are processed after the current batch instead of being dropped."""

    def __init__(self, initial=()):
        self._items = list(initial)
        self._lock = threading.Lock()

    def extend(self, items):
        with self._lock:
            self._items.extend(items)

    def take(self):
        with self._lock:
            return self._items.pop(0) if self._items else None

    def __len__(self):
        with self._lock:
            return len(self._items)


class Runner:
    """One inference process per output group; model stays loaded across tracks in a group.

    Files are grouped by output folder, except in "源文件旁" mode where every subtitle lands
    next to its own input file, so all sources share one group and one engine process."""
    def __init__(self, emit, runs_dir=DATA / "runs", engine=ENGINE, command=None):
        self.emit = emit
        self.runs_dir = runs_dir
        self.engine = engine
        self.command = command or [str(engine)]
        self.cancelled = threading.Event()

    def cancel(self):
        self.cancelled.set()

    def _stop(self, process, job):
        if job is not None:
            job.close()
            return
        if process.poll() is not None:
            return
        if os.name == "nt":
            # Fallback for environments that disallow assigning a nested job.
            try:
                subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                               capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW, timeout=10)
            except (OSError, subprocess.TimeoutExpired):
                pass
        if process.poll() is None:
            process.kill()

    def run(self, sources, settings, work_queue=None):
        validate(settings, sources, self.engine)
        env = {}
        work_queue = work_queue if work_queue is not None else WorkQueue(sources)
        run_dir = self.runs_dir / (datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6])
        run_dir.mkdir(parents=True)
        config = run_dir / "generation.json"
        config.write_text(json.dumps(settings.generation_config(), ensure_ascii=False, indent=2), encoding="utf-8")
        inputs = [str(p) for p in sources]
        manifest = {"settings": asdict(settings), "inputs": inputs, "results": [], "engine_errors": []}
        self.emit("run_dir", str(run_dir))
        results = {}

        def result(source, status, message, outputs=()):
            item = {"source": str(source), "status": status, "message": message,
                    "outputs": [str(p) for p in outputs]}
            results[str(source)] = item
            self.emit("result", item)

        def collect_batches(destination, group):
            # Stay below Windows' command-line length limit even with long Unicode paths.
            batches, batch = [], []
            for source in group:
                candidate = batch + [source]
                if batch and len(subprocess.list2cmdline(self.command + build_args(settings, candidate, destination, config))) > 28000:
                    batches.append(batch)
                    batch = []
                batch.append(source)
            if batch:
                batches.append(batch)
            return batches

        def process(round_sources, log):
            # In "源文件旁" mode all outputs land beside their own sources, so every
            # source can share one engine process regardless of folder. Other modes
            # keep grouping by output directory.
            source_mode = settings.output_source and not settings.output
            groups = defaultdict(list)
            for source in round_sources:
                outputs = expected_outputs(source, settings)
                if not settings.overwrite and all(p.exists() for p in outputs):
                    result(source, "skipped", "已有字幕，已跳过", outputs)
                else:
                    groups[None if source_mode else output_dir(source, settings)].append(source)

            for destination, group in groups.items():
                for batch in collect_batches(destination, group):
                    if self.cancelled.is_set():
                        break
                    if destination is not None:
                        destination.mkdir(parents=True, exist_ok=True)
                    before = {str(p): (p.stat().st_mtime_ns, p.stat().st_size) if p.exists() else None
                              for source in batch for p in expected_outputs(source, settings)}

                    def collect_output(source):
                        outputs = expected_outputs(source, settings)
                        written = all(p.exists() and (not settings.overwrite and before[str(p)] is not None
                                      or (p.stat().st_mtime_ns, p.stat().st_size) != before[str(p)]) for p in outputs)
                        if not written:
                            return False
                        try:
                            # 校验所有选中的字幕格式：任一格式损坏即整体失败，
                            # 不能只看第一个格式就判定完成（否则 SRT 正常、VTT 损坏也会被记为 done）。
                            cues = [read_cues(output) for output in outputs]
                            count = len(cues[0])
                            result(source, "done" if count else "empty",
                                   f"已生成 · {count} 条字幕" if count else "未检测到对白", outputs)
                        except (ValueError, OSError, UnicodeError) as error:
                            result(source, "failed", str(error))
                        return True

                    command = self.command + build_args(settings, batch, destination, config)
                    if not env:
                        env.update(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1",
                                   HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1")
                        library = gfx1030_library(self.engine) if settings.device == "amd" else None
                        if library:
                            env["ROCBLAS_TENSILE_LIBPATH"] = str(library)
                            log.write(f"使用 gfx1030 计算库：{library}\n")
                            self.emit("log", f"使用 gfx1030 计算库：{library}")
                    log.write("COMMAND " + subprocess.list2cmdline(command) + "\n")
                    log.flush()
                    self.emit("stage", "正在加载模型…")
                    process = subprocess.Popen(command, cwd=str(self.engine.parent), env=env,
                                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                               stderr=subprocess.STDOUT,
                                               creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
                    lines = queue.Queue()

                    def read_stdout():
                        try:
                            for raw in iter(process.stdout.readline, b""):
                                lines.put(raw.decode("utf-8", errors="replace").rstrip())
                        finally:
                            lines.put(None)

                    reader = threading.Thread(target=read_stdout, daemon=True)
                    current_source = None
                    job = None
                    last_line_at = time.monotonic()
                    watchdog_triggered = False
                    try:
                        if os.name == "nt":
                            try:
                                job = EngineJob(process)
                            except OSError as error:
                                if process.poll() is None:
                                    log.write(f"无法绑定推理进程，停止时将使用 taskkill：{error}\n")
                        log.write(f"推理进程 PID {process.pid} 已启动\n")
                        log.flush()
                        reader.start()
                        output_closed = False
                        while not output_closed or process.poll() is None:
                            # A child can keep the pipe open after infer.exe exits.
                            if self.cancelled.is_set() or (job is not None and process.poll() is not None):
                                self._stop(process, job)
                            try:
                                line = lines.get(timeout=0.1)
                            except queue.Empty:
                                if (process.poll() is None
                                        and time.monotonic() - last_line_at >= WATCHDOG_IDLE_SECONDS
                                        and all(str(s) in results or collect_output(s) for s in batch)):
                                    self.emit("log", "看门狗：引擎已完成任务但未退出，自动结束并继续。")
                                    watchdog_triggered = True
                                    self._stop(process, job)
                                    break
                                continue
                            last_line_at = time.monotonic()
                            if line is None:
                                output_closed = True
                                continue
                            log.write(line + "\n")
                            log.flush()
                            self.emit("log", line)
                            if (settings.device == "amd" and "rocBLAS error: Cannot read" in line
                                    and "TensileLibrary" in line and re.search(r"\bgfx1030\b", line)):
                                hint = ("gfx1030 计算库加载失败。请检查 ROCBLAS_TENSILE_LIBPATH 指向的目录，"
                                        "按 README 的 AMD 显卡说明设置 HIP SDK 6.4.2，或切换到 CPU。")
                                self.emit("log", hint)
                                log.write(hint + "\n")
                            event = parse_progress(line)
                            if event:
                                if event[0] == "file":
                                    if current_source in batch:
                                        collect_output(current_source)
                                    current_source = Path(event[1])
                                self.emit(*event)
                    finally:
                        self._stop(process, job)
                        exit_code = process.wait()
                        if reader.ident is not None:
                            reader.join(timeout=3)
                        process.stdout.close()
                    log.write(f"推理进程 PID {process.pid} 已退出，退出码 {exit_code}\n")
                    if exit_code and not self.cancelled.is_set() and not watchdog_triggered:
                        manifest["engine_errors"].append(exit_code)
                        self.emit("log", f"推理程序退出码：{exit_code}。请查看上方错误信息。")
                    for source in batch:
                        if str(source) in results or collect_output(source):
                            continue
                        if self.cancelled.is_set():
                            result(source, "cancelled", "已停止，当前文件未完成")
                        else:
                            result(source, "failed", f"未生成完整字幕（退出码 {exit_code}），详情见日志")
            for source in round_sources:
                if str(source) not in results:
                    result(source, "cancelled", "已停止，未处理")

        with (run_dir / "engine.log").open("w", encoding="utf-8") as log:
            while not self.cancelled.is_set():
                round_sources = []
                while (source := work_queue.take()) is not None:
                    if str(source) not in inputs:
                        inputs.append(str(source))
                    round_sources.append(source)
                if not round_sources:
                    break
                process(round_sources, log)
            while (source := work_queue.take()) is not None:
                if str(source) not in inputs:
                    inputs.append(str(source))
                if str(source) not in results:
                    result(source, "cancelled", "已停止，未处理")
        manifest["results"] = list(results.values())
        manifest["cancelled"] = self.cancelled.is_set()
        (run_dir / "result.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        return manifest
