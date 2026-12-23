# Votype

> 这是 [README.md](../../../README.md) 的中文版，供作者自己检查用。两份不一样时，以英文版为准。命令里的注释保留英文。

Linux 上的全局语音输入：开口说话，文字就出现在任何应用的光标处。用离线的语音识别模型，不需要云服务。

## 功能

- **离线语音识别**，有好几个模型可选（FunASR、FireRedASR）
- 支持**中英文混着说**
- **系统托盘图标**，实时显示录音状态
- **快捷键触发**，按一下开始，再按一下结束
- **聪明的粘贴**：自动分辨终端和图形界面，用对的方式粘贴（`Ctrl+Shift+V` 或 `Ctrl+V`）
- **GTK 设置窗口**，用来换模型、设置热词
- **守护进程模式**：模型一直留在内存里，随时识别（约 800MB–1GB 内存）

## 支持的模型

| 模型 | 说明 | 显存 |
|------|------|------|
| `firered-asr` | 小红书的 AED 模型，中文效果最好，自动加标点（FireRedPunc） | 约 7.5GB |
| `fun-asr-nano` | 最新的端到端模型，31 种语言，准确率高 | 约 800MB |
| `paraformer` | 又快又轻，针对中文优化（CPU 模式） | 约 800MB |
| `sensevoice`（默认） | 中英文混合，多语言 | 约 900MB |

## 先要有

- Ubuntu 22.04 或更新的版本，X11 会话
- Python 3.8 或更新的版本
- 推荐有 NVIDIA 显卡（支持 CUDA，识别更快）
- 系统软件包：`pw-record`（PipeWire）、`xdotool`、`xclip`、`libnotify-bin`
- **注意：** 没有 PipeWire 的系统，可以改用 `arecord`（ALSA）

## 安装

```bash
cd voice_input
chmod +x install.sh
./install.sh
```

安装脚本会做这几件事：

1. 安装系统依赖（`ffmpeg`、`xdotool`、`xclip`、`portaudio` 等）
2. 在 `~/.local/share/voice-input/venv` 建一个 Python 虚拟环境
3. 安装 Python 依赖（FunASR、ModelScope 等）
4. 在 `~/.local/bin/` 里建一个 `voice-input` 命令

第一次使用时会自动下载模型（每个约 1GB）。

### 安装其他模型框架

要装好所有支持的模型框架（FunASR、Transformers、FireRedASR）的依赖：

```bash
chmod +x install_dependencies.sh
./install_dependencies.sh
```

## 使用

### 命令

```bash
voice-input daemon                        # Start the daemon (default model: sensevoice)
voice-input daemon --model sensevoice     # Start with a specific model
voice-input toggle                        # Toggle recording (auto-starts daemon if needed)
voice-input status                        # Show current status and model info
voice-input models                        # List available models
voice-input post-processors               # List available LLM post-processors
voice-input post-processor <id>           # Switch post-processor (none/haiku-fix/chinese-text-correction/qwen3-0.6b/minicpm4-0.5b)
voice-input kill                          # Stop the daemon
```

### 设置全局快捷键

1. 打开 **系统设置 > 键盘 > 键盘快捷键 > 自定义快捷键**
2. 新加一个快捷键：
   - **名称：** `Voice Input`
   - **命令：** `/home/YOUR_USERNAME/.local/bin/voice-input toggle`
   - **快捷键：** `Super+Space`（或者你喜欢的任何组合）

### 流程

1. **按快捷键**：守护进程没在运行时，会自动启动（第一次加载模型约 20–30 秒）
2. **再按一次快捷键**：开始录音（托盘图标变红）
3. **说话**（可以中英文混着说）
4. **再按一次快捷键**：停止录音，转成文字，打在光标处

### 系统托盘图标

| 图标颜色 | 状态 |
|----------|------|
| 灰色 | 空闲，可以输入 |
| 红色 | 正在录音 |
| 橙色 | 正在处理、转文字 |

右键点托盘图标可以：

- 换语音识别模型
- 打开设置（配置热词、看日志）
- 退出程序

### 终端支持

工具会自动分辨当前窗口是哪一种：

- **Kitty 终端**：用自带的 `kitty @ send-text` 接口直接输入文字，完全不经过剪贴板，所以不会动你的剪贴板
- **其他终端**（gnome-terminal、konsole、xfce4-terminal 等）：用 `Ctrl+Shift+V` 粘贴
- **图形界面应用**（浏览器、编辑器等）：用 `Ctrl+V` 粘贴

粘贴以后，剪贴板里原来的内容会恢复（Kitty 除外，它根本不用剪贴板）。

#### 配置 Kitty

要在 Kitty 里直接输入文字，把下面两行加进 `~/.config/kitty/kitty.conf`：

```
allow_remote_control socket-only
listen_on unix:/tmp/kitty-socket
```

改完重启 Kitty。Votype 会自动找到 Kitty 的 socket，用它自带的接口。

## 通过 SSH 用 Haiku 修正文字

`haiku-fix` 这个后处理器通过 SSH 把识别结果发给 Claude Haiku 纠错，能改正听错的英文词、同音字和重复的词。

### 需要什么

- 能用 SSH 连上一台装了 Claude 命令行的服务器
- 这台服务器在 `~/.ssh/config` 里的名字是 `oracle-cloud`

### SSH ControlMaster（推荐）

想让后面每次调用的 SSH 连接时间从约 1 秒降到接近 0，把下面这段加进 `~/.ssh/config`：

```
Host oracle-cloud
    HostName <your-server-ip>
    User ubuntu
    IdentityFile ~/.ssh/id_ed25519_oracle
    ControlMaster auto
    ControlPath ~/.ssh/cm-%r@%h:%p
    ControlPersist 600
```

`ControlPersist 600` 表示最后一次使用之后，连接再保持 10 分钟。这样只有第一次转写要花时间建立连接，后面的都复用它。

### 词汇表

Votype 会自动从 Haiku 的修正里学习。Haiku 改了一个词（例如 “Raf” → “Ralph”），这个修正就存进 `~/.local/share/voice-input/vocab.json`。出现够多次以后（默认 3 次），发给 Haiku 之前就在本机用正则直接改好，减少等待。

## 常见问题

### 没有录到声音

```bash
# Test recording and playback with PipeWire (preferred)
pw-record --target 0 test.wav & sleep 3 && kill %1 && pw-play test.wav

# Fallback: test with ALSA (non-PipeWire systems)
arecord -d 3 test.wav && aplay test.wav
```

### 第一次运行很慢

这是正常的。第一次启动要下载语音识别模型（约 1GB），再加载进内存（约 20–30 秒）。模型已经存在本机，以后启动会快一些。

### 转写的文字没有出现

确认装了 `xdotool` 和 `xclip`：

```bash
sudo apt install xdotool xclip
```

### 显卡加速

默认配置用 CUDA（`cuda:0`）。没有 NVIDIA 显卡，或者 CUDA 报错时，可以改 `model_presets.py`，把 `DEVICE` 改成 `"cpu"`。

### 系统托盘图标不显示

托盘图标需要 `PyGObject` 和 `AyatanaAppIndicator3`，它们是系统软件包：

```bash
sudo apt install python3-gi gir1.2-ayatanaappindicator3-0.1
```

虚拟环境**必须**用 `--system-site-packages` 创建，才能用到这些系统库。如果创建时没有加这个选项，可以重新创建：

```bash
/usr/bin/python3 -m venv --system-site-packages ~/.local/share/voice-input/venv
```

或者编辑 `~/.local/share/voice-input/venv/pyvenv.cfg`，改成：

```
include-system-site-packages = true
```

### FunASR 导入报错（Fun-ASR-Nano）

FunASR 1.3.x 有一个已知的 bug：`fun_asr_nano/model.py` 用了隐式的相对导入，在标准的虚拟环境里会失败。表现是：

- `cannot access local variable 'AutoTokenizer'`：缺 `transformers` 包
- `cannot access local variable 'get_tokenizer'`：缺 `tiktoken` 包
- `FunASRNano is not registered`：FunASR 源码里的导入坏了

**补上缺的包：**

```bash
~/.local/share/voice-input/venv/bin/pip install transformers tiktoken
```

**改正 FunASR 的相对导入**（用 Fun-ASR-Nano 模型时必须做）：

编辑 `~/.local/share/voice-input/venv/lib/python3.*/site-packages/funasr/models/fun_asr_nano/model.py`，改成：

```python
# Before (broken)
from ctc import CTC
from tools.utils import forced_align

# After (fixed)
from .ctc import CTC
from .tools.utils import forced_align
```

### 转写失败，报错 “0”

这是 FunASR 的 bug：它的 VAD（语音检测）后处理代码以为时间戳是 `[start, end]` 这样的列表，但 Fun-ASR-Nano 返回的是字典（`{"start_time": ..., "end_time": ...}`）。

**改法：** 编辑 `~/.local/share/voice-input/venv/lib/python3.*/site-packages/funasr/auto/auto_model.py`，在第 557 行附近找到 `inference_with_vad` 方法，把：

```python
for t in restored_data[j][k]:
    t[0] += vadsegments[j][0]
    t[1] += vadsegments[j][0]
```

换成：

```python
for t in restored_data[j][k]:
    if isinstance(t, dict):
        if "start_time" in t:
            t["start_time"] += vadsegments[j][0]
        if "end_time" in t:
            t["end_time"] += vadsegments[j][0]
    else:
        t[0] += vadsegments[j][0]
        t[1] += vadsegments[j][0]
```

## 开发

### 部署改动

改完源代码以后，运行部署脚本让改动生效：

```bash
./deploy.sh
```

它会停掉现在的守护进程，更新图标，核对软链接，再重新启动守护进程。

### 日志

```bash
# Daemon log (startup, model loading, errors)
cat /tmp/voice-input-daemon.log

# Notification log (recording events, transcription results)
cat /tmp/voice-input-notify.log
```

### 项目结构

```
voice_input.py              # Main entry point (CLI, daemon, recording logic)
model_presets.py            # Model configuration (presets, device, hotwords)
model_configs.py            # Model loading and inference logic
post_processor_presets.py   # Post-processor definitions (LLM text refinement)
post_processor_configs.py   # Post-processor loading and inference logic
settings_dialog.py          # GTK settings dialog
install.sh                  # System installation script
deploy.sh                   # Development deployment script
icons/                      # Tray icon assets (idle, recording, processing)
```

## 卸载

```bash
# Stop the daemon
voice-input kill

# Remove installed files
rm -rf ~/.local/share/voice-input
rm ~/.local/bin/voice-input
rm -rf ~/.config/voice-input
```

## 许可证

[MIT](../../../LICENSE)
