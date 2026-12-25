# ChickenRice 字幕工作台

日语ASMR特化！！！把日语 ASMR、音声或视频拖进窗口，就能生成中文字幕，也可以使用转模型，生成日文原文。

- 可一次处理多个文件，也能直接拖入整个文件夹；生成字幕过程中可继续拖入文件加入队列。
- 支持轻声、耳语场景，可在窗口中切换预设。
- 生成后直接预览字幕，导出 SRT、VTT 或 LRC。
- 全程在电脑上处理音频，无需账号。

适用于 Windows 10 / 11。支持 NVIDIA、AMD 显卡加速，也支持 CPU。

## 开始使用

1. **安装 [Python 3.12](https://www.python.org/downloads/windows/)**，安装时勾选 **Add python.exe to PATH**。
2. **双击 `首次使用-下载所需文件.cmd`**。按回车只下载中文翻译模型；需要日文原文，要下载日语转录模型时选 `2`，这会同时下载翻译和转录模型。脚本会自动下载、安装并放好所需文件。
3. **双击 `启动字幕工作台.bat`**，拖入音频，点击“开始生成字幕”。

如果工作台打不开或启动后闪退，双击 `启动字幕工作台-诊断.cmd` 查看报错。反馈问题时，可以附上命令行窗口最后几行的截图。

工作台可以放在包含中文的路径下，中文音频文件名同样支持；如遇到个别系统的兼容问题，可优先尝试纯英文、无空格的安装路径。

首次下载需要一些时间；中途断开后，重新双击下载脚本即可继续。已经准备好的文件会直接复用。

字幕默认保存在音频旁的 **`ChickenRice字幕`** 文件夹中，中文和日文分别存放。

## AMD 显卡

### RX 5700、6750 XT 等显卡报错找不到 TensileLibrary

如果日志在 VAD 完成后出现 `rocBLAS error: Cannot read ... TensileLibrary.dat`，请使用 **v0.1.4 或更新版本**。上游 v1.10 的 RX 5000 和 RX 6000 引擎缺少这些显卡对应的 rocBLAS 内核和索引。单独重装同一个引擎包仍会缺文件。

1. 在原工作台选择 **AMD GPU** 和 **自动精度**，关闭窗口。把新版 Windows 压缩包解压后的内容复制到原工作台目录，覆盖同名文件。
2. **重新双击 `首次使用-下载所需文件.cmd`**。已有的匹配引擎和模型会复用。脚本优先读取 HIP 的第一个可见设备，必要时再按显卡型号判断，自动下载对应的 [Windows ROCm 7.1.1 社区补充包](https://github.com/likelovewant/ROCmLibs-for-gfx1103-AMD780M-APU/releases/tag/v0.7.1.1)。无需另装 HIP SDK。
3. 看到“准备完成”后重新打开工作台，用一段有对白的短音频测试。日志应显示“使用 rocBLAS 计算库”和 `engine\rocblas-7.1.1` 下的目录。确认生成的字幕有内容。

**手动下载或离线安装**时，把下表中对应的一个 `.7z` 原样放进工作台的 `.setup` 文件夹，再运行上面的脚本。无需解压或手动覆盖 DLL。RX 5700 / 5700 XT 选第一行。脚本窗口也会打印所需文件名。

| 日志中的架构 | 常见显卡 | 下载文件 |
| --- | --- | --- |
| `gfx1010`、`gfx1011`、`gfx1012` | RX 5300、5500、5600、5700 系列 | [gfx1010-gfx1011-gfx1012.7z](https://github.com/likelovewant/ROCmLibs-for-gfx1103-AMD780M-APU/releases/download/v0.7.1.1/gfx1010-gfx1011-gfx1012.7z) |
| `gfx1030` | RX 6800、6900 XT、6950 XT 桌面卡 | [official.rocm.7z](https://github.com/likelovewant/ROCmLibs-for-gfx1103-AMD780M-APU/releases/download/v0.7.1.1/official.rocm.7z) |
| `gfx1031`、`gfx1032` | RX 6600、6650、6700、6750 系列 | [gfx1031-gfx1032.7z](https://github.com/likelovewant/ROCmLibs-for-gfx1103-AMD780M-APU/releases/download/v0.7.1.1/gfx1031-gfx1032.7z) |
| `gfx1034` | RX 6400、6500 XT | [gfx1034-gfx1035-gfx1036.7z](https://github.com/likelovewant/ROCmLibs-for-gfx1103-AMD780M-APU/releases/download/v0.7.1.1/gfx1034-gfx1035-gfx1036.7z) |

安装脚本会校验压缩包、DLL 和计算库目录的 SHA-256，在引擎内将原版 DLL 备份为 `rocblas.dll.v1.10`，再安装配套文件。工作台只给推理子进程设置库路径。若仍出错，请附上显卡完整型号、下载窗口和运行日志中的 `gfx` 报错。可先切换 **CPU** 生成字幕。

### 其他 AMD 显卡

RX 7000 和 RX 9000 系列独显使用引擎自带的计算库。请先安装 AMD 显卡驱动，具体型号见[上游说明](https://github.com/TransWithAI/Faster-Whisper-TransWithAI-ChickenRice/blob/v1.10/README.md#amd-显卡rocmhip-amd-gpu-rocmhip)。同时有 NVIDIA 和 AMD 显卡时默认使用 NVIDIA。要切换设备，先在工作台保存选择并关闭窗口，再运行下载脚本。RX 580、Vega、890M / 8060S / 860M 等未适配型号可使用 CPU。

## 日常使用

- **只想要日文字幕**：将任务切换为“日语音频 → 日文转录”。
- **轻声对白漏掉了**：试试“轻声 / 耳语”预设。
- **想重新生成**：选择新的输出文件夹，或勾选“覆盖已有字幕”。

更多操作见 [使用说明](GUI使用说明.md)。

## 常见问题

**启动脚本后显示下载失败怎么办？** 检查网络是否能访问 GitHub 和 Hugging Face，必要时开启代理（挂梯），然后重新双击下载脚本继续。

**若无法使用脚本直接下载，则采用手动下载的方式**

## 怎么手动安装引擎？

1. **查显卡，对照下表选包。** 先看首次使用窗口里的“将使用……处理字幕”。如果显示 **CPU**，直接选 `cu118`。如果显示显卡，按 `Ctrl+Shift+Esc` 打开任务管理器，在「性能 → GPU」查看完整型号。有多个 GPU 时逐个查看；如果同时有 NVIDIA 和 AMD 独显，以首次使用窗口显示的品牌为准。

   **NVIDIA 用户**再打开 PowerShell，输入 `nvidia-smi`，查看顶部的 `CUDA Version` 或 `CUDA UMD Version`。这个数字表示当前驱动支持的最高 CUDA 版本。例如 RTX 4060 显示 12.8，按下表仍选 `cu122`（CUDA 12.2 引擎）。**AMD 用户**直接用 Radeon RX 型号中的四位数字查表，例如 RX 7800 XT 查 7800。

   | 电脑或运行设备 | 自查结果 | 手动下载的引擎代号 |
   |---|---|---|
   | NVIDIA GeForce RTX 50 系列 | CUDA ≥ 12.8 | `cu128` |
   | NVIDIA GeForce GTX 10 / 16 系列 | CUDA ≥ 11.8 | `cu118` |
   | 其他 NVIDIA 显卡（含 RTX 20 / 30 / 40 系列） | CUDA ≥ 12.2 | `cu122` |
   | 其他 NVIDIA 显卡（含 RTX 20 / 30 / 40 系列） | 11.8 ≤ CUDA < 12.2 | `cu118` |
   | AMD Radeon RX 5000 系列 | 5300、5500、5600、5700 | `gfx101x_dgpu` |
   | AMD Radeon RX 6000 系列 | 6300、6400、6450、6500、6550、6600、6650、6700、6750、6800、6850、6900、6950 | `gfx103x_dgpu` |
   | AMD Radeon RX 7000 系列 | 7400、7600、7650、7700、7800、7900 | `gfx110x_all` |
   | AMD Radeon RX 9000 系列 | 9060、9070 | `gfx120x_all` |
   | CPU（含仅有 Intel 核显或未适配 AMD 显卡的电脑） | 首次使用窗口显示“将使用 CPU 处理字幕” | `cu118`，实际使用 CPU |

   如果 RTX 50 系列显示的 CUDA 低于 12.8，或其他 NVIDIA 显卡低于 11.8，请先更新 NVIDIA 显卡驱动，再运行首次使用脚本。

   **也可以直接查询脚本选中的代号。** 打开 `首次使用-下载所需文件.cmd` 所在的文件夹，在资源管理器地址栏输入 `powershell` 并按回车，运行下面这行命令。记下输出的代号，继续第 2 步。

   ```powershell
   .\.venv\Scripts\python.exe -c "from gui.backend import load_settings; from scripts.prepare import detect_engine; d=load_settings().device; print('cu118' if d=='cpu' else detect_engine(d)[0])"
   ```

2. **只下载本机代号的 `nomodel` 数字分卷。** 在[引擎 v1.10 的下载文件列表](https://github.com/TransWithAI/Faster-Whisper-TransWithAI-ChickenRice/releases/expanded_assets/v1.10)按 `Ctrl+F` 搜索“代号-nomodel.zip.000”，例如 `cu122-nomodel.zip.000`。代号以 `cu` 开头时下载 `.0000` 和 `.0001` 两卷，以 `gfx` 开头时只下载 `.0000`。跳过 `.manifest` 和带 `-transcribe`、`-translate` 的文件。也可以在另一台电脑下载后拷回来。
3. **放好分卷，再运行脚本。** RX 5000、RX 6000 用户如果无法联网，还要把 [AMD 补充包](#amd-显卡)一起放入 `.setup`。 保留下载文件的原名和分卷格式，把它们直接放进工作台的 `.setup` 文件夹。例如第一卷的路径是 `.setup\faster_whisper_transwithai_windows_cu122-nomodel.zip.0000`。再次双击 `首次使用-下载所需文件.cmd`，脚本会校验本地分卷，自动合并并安装到 `engine`。看到 **“准备完成！”** 后，双击 `启动字幕工作台.bat` 即可使用。

## 怎么手动下载所需模型？

**下方提供度盘直链下载。**

## 准备好以上两项，重新启动 `首次使用-下载所需文件.cmd`,等待一会儿，应当能直接启动。

## 下载来源

下载脚本会自动获取以下文件，也可以点击链接自行下载。

| 文件 | 用途 |
|---|---|
| [ChickenRice 引擎](https://github.com/TransWithAI/Faster-Whisper-TransWithAI-ChickenRice/releases/tag/v1.10) | 处理音频、生成字幕 |
| [中文翻译模型](https://huggingface.co/chickenrice0721/whisper-large-v2-translate-zh-v0.2-st-ct2) | 日语音频 → 中文字幕 |
| [日文转录模型](https://huggingface.co/TransWithAI/whisper-ja-1.5B-ct2) | 日语音频 → 日文字幕，按需下载 |
| [度盘直链](https://pan.baidu.com/s/1ZHx8lRGg4lYb1KsrJFXGIg?pwd=6767) | 包含两种模型，解压后放在根目录即可(针对手动下载的人) |

## 致谢与许可

感谢 [TransWithAI](https://github.com/TransWithAI/Faster-Whisper-TransWithAI-ChickenRice) 与模型作者。工作台采用 [GPL-3.0](LICENSE) 许可证。
