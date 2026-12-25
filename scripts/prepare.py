"""Prepare the Windows workbench from pinned upstream releases and model revisions."""
from __future__ import annotations

import argparse
import errno
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import traceback
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
import zipfile

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "gui"))
from amd_rocblas import (BIN, BUNDLED, ORIGINAL_DLL, PACKAGES, RESOURCES, dll_digest, gpu_arch,
                         has_library, library_digest, library_path, verified_library)

BLOCK = 1024 * 1024


def matches(path, spec):
    if not path.is_file() or path.stat().st_size != spec["size"]:
        return False
    if "sha256" in spec:
        digest, expected = hashlib.sha256(), spec["sha256"]
    else:
        digest, expected = hashlib.sha1(), spec["git_sha1"]
        digest.update(f"blob {spec['size']}\0".encode())
    with path.open("rb") as source:
        for block in iter(lambda: source.read(BLOCK), b""):
            digest.update(block)
    return digest.hexdigest() == expected


def download(url, target, spec, label="所需文件"):
    """Only promote a partial file after both its size and digest match."""
    if matches(target, spec):
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(target.name + ".part")
    for attempt in range(3):
        if matches(partial, spec):
            partial.replace(target)
            return
        offset = partial.stat().st_size if partial.exists() else 0
        if offset >= spec["size"]:
            partial.unlink()
            offset = 0
        headers = {"User-Agent": "ChickenRice-Setup/1.0", "Accept-Encoding": "identity"}
        if offset:
            headers["Range"] = f"bytes={offset}-"
        try:
            try:
                response = urlopen(Request(url, headers=headers), timeout=30)
            except HTTPError as error:
                if not offset or error.code not in (400, 416, 501):
                    raise
                headers.pop("Range")
                response = urlopen(Request(url, headers=headers), timeout=30)
            with response:
                if response.status == 206:
                    content_range = response.headers.get("Content-Range", "")
                    if content_range != f"bytes {offset}-{spec['size'] - 1}/{spec['size']}":
                        raise OSError("下载站返回的续传位置不正确。")
                elif response.status == 200:
                    offset = 0  # A server may ignore Range; never append a full response.
                else:
                    raise OSError("下载站没有返回文件。")
                done, last = offset, 0.0
                with partial.open("ab" if offset else "wb") as output:
                    while block := response.read(BLOCK):
                        output.write(block)
                        done += len(block)
                        if done > spec["size"]:
                            raise OSError("下载文件大小不正确。")
                        if spec["size"] >= 10 * BLOCK and time.monotonic() - last >= 1:
                            print(f"\r  {label}  {done / spec['size']:.0%}", end="", flush=True)
                            last = time.monotonic()
            if last:
                print()
            if not matches(partial, spec):
                raise OSError("下载的文件还不完整。")
            partial.replace(target)
            return
        except (OSError, URLError, http.client.HTTPException) as error:
            if getattr(error, "errno", None) == errno.ENOSPC:
                raise RuntimeError("磁盘空间不足。请腾出空间后，再双击下载脚本继续。") from error
            if attempt == 2:
                raise RuntimeError(f"{label}下载未完成。重新双击下载脚本即可继续。") from error
            print("\n下载尚未完成，正在重试…", flush=True)
            time.sleep(1)


def select_engine(gpu_name, cuda_version):
    if not gpu_name:
        return "cu118", "cpu"
    if cuda_version < (11, 8):
        raise RuntimeError("请先更新 NVIDIA 显卡驱动，再运行下载脚本。")
    if re.search(r"RTX\s*50\d{2}", gpu_name, re.I):
        if cuda_version < (12, 8):
            raise RuntimeError("请先更新 NVIDIA 显卡驱动，再运行下载脚本。")
        return "cu128", "cuda"
    if re.search(r"GTX\s*(10|16)\d{2}", gpu_name, re.I):
        return "cu118", "cuda"
    return ("cu122" if cuda_version >= (12, 2) else "cu118"), "cuda"


def select_amd_engine(gpu_name):
    # Model families documented by the pinned v1.10 upstream release.
    model = re.search(r"\bRadeon(?:\s*\(TM\))?\s+RX\s*(\d{4})(?!\d)", gpu_name, re.I)
    if not model:
        return None
    families = {
        "gfx101x_dgpu": {5300, 5500, 5600, 5700},
        "gfx103x_dgpu": {6300, 6400, 6450, 6500, 6550, 6600, 6650, 6700, 6750,
                         6800, 6850, 6900, 6950},
        "gfx110x_all": {7400, 7600, 7650, 7700, 7800, 7900},
        "gfx120x_all": {9060, 9070},
    }
    return next((variant for variant, models in families.items() if int(model[1]) in models), None)


def detect_nvidia_engine():
    program = shutil.which("nvidia-smi")
    if not program:
        return None
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    try:
        names = subprocess.check_output([program, "--query-gpu=name", "--format=csv,noheader"],
                                        timeout=10, creationflags=flags, stderr=subprocess.DEVNULL).decode()
        status = subprocess.check_output([program], timeout=10, creationflags=flags,
                                         stderr=subprocess.DEVNULL).decode(errors="replace")
    except (OSError, subprocess.SubprocessError) as error:
        raise RuntimeError("暂时无法读取 NVIDIA 显卡信息，请检查显卡驱动后重试。") from error
    version = re.search(r"CUDA(?: UMD)? Version:\s*(\d+)\.(\d+)", status)
    if not version or not names.strip():
        raise RuntimeError("请先更新 NVIDIA 显卡驱动，再运行下载脚本。")
    return select_engine(names.splitlines()[0], tuple(map(int, version.groups())))


def detect_engine(preferred=None):
    nvidia_error = None
    if preferred != "amd":
        try:
            nvidia = detect_nvidia_engine()
            if nvidia:
                return nvidia
        except RuntimeError as error:
            nvidia_error = error
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    try:
        names = subprocess.check_output([
            "powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
            "[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new(); "
            "Get-CimInstance Win32_VideoController -ErrorAction Stop | Select-Object -ExpandProperty Name",
        ], timeout=15, creationflags=flags, stderr=subprocess.DEVNULL).decode("utf-8-sig", errors="replace")
    except (OSError, subprocess.SubprocessError):
        if nvidia_error:
            raise nvidia_error
        print("无法读取显卡型号，将使用 CPU。可检查显卡驱动后重新运行下载脚本。")
        return "cu118", "cpu"
    for name in names.splitlines():
        variant = select_amd_engine(name)
        if variant:
            return variant, "amd"
    if nvidia_error:
        raise nvidia_error
    if re.search(r"AMD|Radeon", names, re.I):
        print("检测到的 AMD 显卡不在当前引擎支持列表中，将使用 CPU。")
    return "cu118", "cpu"


def engine_ready(directory):
    required = ("infer.exe", "models/whisper_vad.onnx", "models/whisper-base/preprocessor_config.json")
    return (all((directory / name).is_file() and (directory / name).stat().st_size for name in required)
            and any((directory / "_internal").glob("python3*.dll")))


def engine_matches(directory, variant, device=None):
    if not engine_ready(directory):
        return False
    if device == "cpu":
        return True
    marker = directory / "engine-variant.txt"
    if marker.is_file():
        if marker.read_text(encoding="utf-8").strip() != variant:
            return False
        if variant in BUNDLED and (directory / BIN).is_dir():
            return (directory / BIN / "rocblas.dll").is_file() and all(
                has_library(directory / BIN / "rocblas/library", arch) for arch in BUNDLED[variant])
        return True
    # v1.10 uses the same HIP core and CT2 binaries for RDNA1/2. Recognize
    # manually unpacked copies only when their runtime matches this build.
    if variant in ("gfx101x_dgpu", "gfx103x_dgpu"):
        hip = directory / "_internal/_rocm_sdk_core/bin/amdhip64_7.dll"
        return (hip.is_file() and hashlib.sha256(hip.read_bytes()).hexdigest()
                == "9d369377a68f23442e37c4c4a824b003d116357da98f9e6a308b01685b963c8b"
                and (directory / BIN / "rocblas.dll").is_file())
    # Keep older, unmarked CUDA installations usable.
    return not variant.startswith("gfx") and not any(directory.rglob("amdhip64*.dll"))


def unpack_directory(parent):
    """Create the unpack folder ourselves. tempfile asks Windows for mode 0o700, and Python
    replaces that mode with a protected ACL that drops the inherited permissions (gh-118486),
    which can deny the running program access to the folder it just made."""
    while True:
        path = parent / f"unpack-{time.time_ns():x}"
        try:
            path.mkdir()
            return path.resolve()
        except FileExistsError:
            continue


def move_into_place(source, target):
    """Antivirus and search indexers can hold files under a freshly unpacked folder, so moving it
    fails with a bare access error. Retry, then install a copy instead of losing the download."""
    for attempt in range(5):
        try:
            source.rename(target)
            return
        except OSError:
            if attempt == 4:
                break
            time.sleep(0.5 * (attempt + 1))
    print("文件夹被其他程序占用，正在改用复制方式安装…", flush=True)
    shutil.copytree(source, target)


def install_engine(variant, root, cache, device=None):
    target = root / "engine"
    legacy = root / "extracted"
    if not target.exists() and legacy.resolve().is_relative_to(root.resolve()) and engine_ready(legacy):
        legacy.rename(target)
    if engine_matches(target, variant, device):
        print("字幕处理程序已准备好。")
        return
    spec = RESOURCES["engines"][variant]
    name = f"faster_whisper_transwithai_windows_{variant}-nomodel.zip"
    archive = cache / name
    parts = [cache / f"{name}.{i:04d}" for i in range(len(spec["parts"]))]
    if not matches(archive, spec):
        print("正在下载字幕处理程序…", flush=True)
        for index, (part, info) in enumerate(zip(parts, spec["parts"]), 1):
            download(RESOURCES["engine_url"] + part.name, part, info,
                     f"字幕处理程序（{index}/{len(parts)}）")
        combined = archive.with_name(archive.name + ".part")
        with combined.open("wb") as output:
            for part in parts:
                with part.open("rb") as source:
                    shutil.copyfileobj(source, output, BLOCK)
        if not matches(combined, spec):
            raise RuntimeError("字幕处理程序校验失败，请重新运行下载脚本。")
        combined.replace(archive)
    for part in parts:
        part.unlink(missing_ok=True)
    print("正在安装字幕处理程序…", flush=True)
    staging = unpack_directory(cache)
    try:
        assert staging.is_relative_to(root.resolve())
        with zipfile.ZipFile(archive) as package:
            for item in package.infolist():
                member = item.filename.replace("\\", "/")
                if ":" in member or not (staging / member).resolve().is_relative_to(staging):
                    raise RuntimeError("下载包中包含不正确的文件路径。")
            needed = sum(item.file_size for item in package.infolist())
            if shutil.disk_usage(staging).free < needed + 32 * BLOCK:
                raise RuntimeError("磁盘剩余空间不足，请腾出空间后重新运行。下载的文件已保留。")
            # Long ROCm kernel names can exceed MAX_PATH in the temporary directory.
            package.extractall("\\\\?\\" + str(staging) if os.name == "nt" and not str(staging).startswith("\\\\") else staging)
        candidates = [p.parent for p in staging.rglob("infer.exe") if engine_ready(p.parent)]
        if len(candidates) != 1:
            raise RuntimeError("下载包中缺少字幕处理程序，请检查下载版本。")
        (candidates[0] / "engine-variant.txt").write_text(variant, encoding="utf-8")
        # Preserve the previous installation, including when switching GPU backends.
        assert target.resolve().is_relative_to(root.resolve())
        backup = None
        if target.exists():
            backup = cache / f"engine-backup-{time.time_ns()}"
            assert backup.resolve().is_relative_to(root.resolve())
            target.rename(backup)
        try:
            move_into_place(candidates[0], target)
        except OSError:
            if backup is not None and not target.exists():
                backup.rename(target)
            raise
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    archive.unlink()


def prepare_rocblas(root, arch, check=False):
    engine = root / "engine"
    target = library_path(engine, arch)
    dll = engine / BIN / "rocblas.dll"
    if not all(path.resolve().is_relative_to(engine.resolve()) for path in (target, dll)):
        raise RuntimeError("rocBLAS 安装目录指向了引擎以外的位置。")
    name, spec = PACKAGES[arch]
    if verified_library(engine, arch):
        print(f"{arch} 计算库已准备好。")
        return
    if check:
        print(f"{arch} 计算库尚需安装或修复：{name}.7z")
        return
    current = dll_digest(engine)
    if current not in (None, ORIGINAL_DLL) and not any(current == info["dll_sha256"] for _, info in PACKAGES.values()):
        if not target.parent.exists() and has_library(dll.parent / "rocblas/library", arch):
            print(f"保留已有的 {arch} 自定义计算库。")
            return
        raise RuntimeError(f"检测到自定义 rocblas.dll，已保留。请先还原 v1.10 原版 DLL，再修复 {arch}。")
    cache = root / ".setup"
    archive = cache / (name + ".7z")
    print(f"正在检查 {arch} 社区计算库（包含 rocblas.dll）：{archive.name}")
    download(RESOURCES["rocblas_url"] + archive.name, archive, spec, f"{arch} 计算库")
    tar = shutil.which("tar.exe")
    if not tar:
        raise RuntimeError("解压 rocBLAS 计算库需要 Windows 的 tar.exe，请检查系统工具后重试。")
    staging = unpack_directory(cache)
    try:
        result = subprocess.run([tar, "-xf", str(archive)], cwd=staging, check=False)
        source = staging if name == "official.rocm" else staging / name
        library = source / "library"
        replacement = source / "rocblas.dll"
        if (result.returncode or not replacement.is_file() or not library.is_dir()
                or hashlib.sha256(replacement.read_bytes()).hexdigest() != spec["dll_sha256"]
                or library_digest(library) != spec["library_sha256"] or not has_library(library, arch)):
            raise RuntimeError(f"{arch} 计算库解压或校验失败，请检查磁盘空间和工作台路径。")
        # Preserve the original DLL. Replace it only after its matching data is in place.
        backup = dll.with_suffix(".dll.v1.10")
        if current == ORIGINAL_DLL and not backup.exists():
            shutil.copyfile(dll, staging / "original")
            (staging / "original").rename(backup)
        target.parent.mkdir(exist_ok=True)
        previous = staging / "previous"
        if target.exists():
            target.rename(previous)
        try:
            library.rename(target)
            replacement.replace(dll)
        except OSError:
            if target.exists():
                target.rename(staging / "incomplete")
            if previous.exists():
                previous.rename(target)
            raise
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    print(f"{arch} 计算库已准备好。")


def prepare_model(task, settings, root, check=False):
    spec = RESOURCES["models"][task]
    default = root / "models" / spec["repo"].split("/")[-1]
    selected = Path(settings.get(task + "_model") or default)
    print(f"正在检查{spec['title']}…", flush=True)
    # Local model cards are sometimes edited; only inference files determine reuse.
    files = {name: info for name, info in spec["files"].items() if name != "README.md"}
    if all(matches(selected / name, info) for name, info in files.items()):
        print(f"{spec['title']}已准备好。")
        return selected
    if selected != default and (selected / "model.bin").is_file():
        raise RuntimeError(f"已配置的{spec['title']}与下载版本不同，原文件和设置已保留。请先在工作台确认模型路径。")
    if check:
        print(f"{spec['title']}尚需下载。")
        return None
    if not default.resolve().is_relative_to(root.resolve()):
        raise RuntimeError("模型下载目录指向了项目外部，请在参数设置中选择已有模型。")
    base = f"https://huggingface.co/{spec['repo']}/resolve/{spec['revision']}/"
    print(f"正在下载{spec['title']}…", flush=True)
    for name, info in spec["files"].items():
        download(base + name + "?download=true", default / name, info, spec["title"])
    return default


def prepare_gui(root, cache):
    python = root / ".venv" / "Scripts" / "python.exe"
    with (cache / "install.log").open("a", encoding="utf-8") as log:
        if not python.is_file():
            print("正在准备工作台…", flush=True)
            subprocess.run([sys.executable, "-m", "venv", str(root / ".venv")],
                           stdout=log, stderr=log, check=True)
        result = subprocess.run([str(python), "-c", "from PyQt5.QtWidgets import QApplication"],
                                stdout=log, stderr=log)
        if result.returncode:
            print("正在安装界面…", flush=True)
            subprocess.run([str(python), "-m", "pip", "--isolated", "--disable-pip-version-check",
                            "install", "--no-input",
                            "-r", str(root / "gui" / "requirements.txt")],
                           stdout=log, stderr=log, check=True)
            subprocess.run([str(python), "-c", "from PyQt5.QtWidgets import QApplication"],
                           stdout=log, stderr=log, check=True)
    print("工作台界面已准备好。")


def prepare(root, both=False, check=False):
    cache = root / ".setup"
    cache.mkdir(exist_ok=True)
    for folder in (cache, root / "models", root / "engine", root / ".venv"):
        if not folder.resolve().is_relative_to(root.resolve()):
            raise RuntimeError("安装目录指向了项目外部，请将工作台放在独立文件夹后重试。")
    path = root / ".gui" / "settings.json"
    settings = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    if not isinstance(settings, dict):
        raise RuntimeError("工作台设置无法读取，请先通过诊断启动检查。")
    variant, device = (("cu118", "cpu") if settings.get("device") == "cpu"
                       else detect_engine(settings.get("device")))
    device_name = {"cuda": "NVIDIA 显卡", "amd": "AMD 显卡", "cpu": "CPU"}[device]
    print(f"将使用 {device_name} 处理字幕。")
    if check:
        print("字幕处理程序已准备好。" if engine_matches(root / "engine", variant, device)
              else "字幕处理程序尚需下载。")
    else:
        prepare_gui(root, cache)
        install_engine(variant, root, cache, device)
    if device == "amd" and variant in ("gfx101x_dgpu", "gfx103x_dgpu"):
        arch = gpu_arch(root / "engine")
        if arch not in PACKAGES or not arch.startswith(variant[:6]):
            raise RuntimeError(f"无法为 {variant} 匹配当前 HIP 设备（{arch or '未知'}）。请检查显卡驱动和多显卡设置。")
        prepare_rocblas(root, arch, check)
    model_paths = {}
    for task in (("translate", "transcribe") if both else ("translate",)):
        model = prepare_model(task, settings, root, check)
        if model:
            model_paths[task + "_model"] = str(model)
    if check:
        return
    # Preserve changes made in an open workbench while downloads were running.
    current = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    if not isinstance(current, dict):
        raise RuntimeError("工作台设置无法读取，下载的文件已保留。")
    updated = dict(current)
    for key, value in model_paths.items():
        if current.get(key) == settings.get(key):
            updated[key] = value
    if current.get("device") == settings.get("device"):
        updated["device"] = device
        if current.get("compute") == settings.get("compute") and (
                device != settings.get("device") or "compute" not in current):
            updated["compute"] = {"cpu": "int8", "amd": "auto", "cuda": "int8_float16"}[device]
    if updated != current:
        path.parent.mkdir(exist_ok=True)
        temporary = path.with_suffix(".prepare.tmp")
        temporary.write_text(json.dumps(updated, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(path)
    print("\n准备完成！双击“启动字幕工作台.bat”，即可开始生成字幕。")


def main():
    parser = argparse.ArgumentParser(description="下载并准备字幕工作台")
    parser.add_argument("--check", action="store_true", help="只检查本地文件，不下载")
    args = parser.parse_args()
    if sys.version_info < (3, 10) or sys.maxsize < 2**32:
        raise RuntimeError("请安装 64 位 Python 3.12 后重试。")
    if os.name != "nt":
        raise RuntimeError("请在 Windows 电脑上运行下载脚本。")
    cache = ROOT / ".setup"
    if not cache.resolve().is_relative_to(ROOT.resolve()):
        raise RuntimeError("请将工作台放在独立文件夹后重试。")
    cache.mkdir(exist_ok=True)
    import msvcrt
    with (cache / "download.lock").open("a+b") as lock:
        if lock.tell() == 0:
            lock.write(b"0")
            lock.flush()
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as error:
            raise RuntimeError("已有下载窗口正在运行，请到原窗口查看进度。") from error
        print("ChickenRice 字幕工作台\n")
        both = True
        if not args.check:
            print("1. 中文翻译模型（生成中文字幕，直接按回车）\n2. 中文翻译和日文转录模型（生成中文字幕和日文字幕）\n")
            choice = input("请选择：").strip()
            while choice not in ("", "1", "2"):
                choice = input("请输入 1 或 2：").strip()
            both = choice == "2"
        prepare(ROOT, both, args.check)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n下载已暂停。下次双击下载脚本即可继续。")
        sys.exit(1)
    except Exception as error:
        cache = ROOT / ".setup"
        if cache.resolve().is_relative_to(ROOT.resolve()):
            try:
                cache.mkdir(exist_ok=True)
                (cache / "error.log").write_text(traceback.format_exc(), encoding="utf-8")
            except OSError:
                pass
        if isinstance(error, subprocess.CalledProcessError):
            print("\n界面准备未完成，请查看 .setup/install.log 后重试。")
        elif isinstance(error, RuntimeError):
            print(f"\n{error}")
        else:
            print(f"\n准备未完成：{error}\n详情已保存到 .setup/error.log。")
        sys.exit(1)
