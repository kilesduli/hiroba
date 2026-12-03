# Hiroba

# ATTENSION: THIS APP IS FULLY VIBED FOR PERSONAL USE. NOT GUARANTEE ANYTHING.

小巧紧凑的 Python GTK4 + Libadwaita Anki 制卡工具，通过 **AnkiConnect** 原生适配 **Lapis** 模板，专为记录**复合词**（如词典里分开的 `中国` + `人` → 整体记录 `中国人` `ちゅうごくじん`）和**完整句子**设计。

## 核心特性

- **原生适配 Lapis 22 字段模板**：完整支持 `Expression`、`ExpressionReading`、`ExpressionFurigana`（自动对齐 Anki 振假名语法如 `中国人[ちゅうごくじん]` / `食[た]べる`）、`ExpressionAudio`、`MainDefinition`（自动保留换行转 `<br>`）、`Glossary`、`Sentence`、`SentenceFurigana`、`Picture`、`PitchPosition`、`PitchCategories`、`Frequency`、`FreqSort`、`MiscInfo` 以及全部 5 种 Lapis 卡片模式（词汇 / 词+句 / 句子 / 点击 / 音频），仅在检测到重复词条或提交重复时弹窗确认是否强制重复添加。
- **形态素引擎 + 双格式词典联合查词（MeCab / Sudachi + Yomitan + MDict `.mdx`）**：
  - **三阶段混合查词**：优先导入词典精确命中 → 调用外部日语形态素引擎（自动按 `SudachiPy` → `fugashi` → 系统 `mecab` 顺序探测）联合导入词典做分词、词典引导合并与子拆分 → 未安装时无缝回退内置词典 DP 切分。
  - 支持导入 **Yomitan `.zip`** 词典（v1/v2/v3，含 structured-content、声调 `pitch`、词频 `freq`、标签）。
  - 支持**直接挂载本地 `.mdx` 词典**（MDict v1.2/v2.0，含 zlib/LZO 解压、RIPEMD-128 索引解密与 `@@@LINK=` 跳转）及文件夹递归扫描，按需直读磁盘无需复制词条数据。
- **Lapis 声调标注（Pitch Accent）**：支持通过导入 Yomitan 声调词典（如 `Kanjium` / `NHK`）、LLM AI 查词（内置日语标准拍数规则：促音/长音/拨音各 1 拍、拗音合并 1 拍）或主界面紧凑「声调」输入框直接生成 Lapis 标准 `PitchPosition` 与 `PitchCategories`，在 Anki 中完整渲染高低音折线与声调配色。
- **读音与发音管理**：支持拖拽排序与单独开关音源（JapanesePod101 真人发音 / 本地 VOICEVOX / Google Translate TTS），内置在线状态绿/红点检测与麦克风本地录音；查词或 AI 查词后可按优先级自动获取并复用缓存音频，避免重复拉取。
- **截图 OCR 取词/取句**：支持拖拽排序与开关 OCR 引擎（Vision LLM / `manga-ocr` / `rapidocr` / `tesseract`），内置状态指示灯与行内参数配置；支持 GNOME/KDE Wayland (`xdg-desktop-portal`)、Sway/Hyprland (`grim + slurp`)、`spectacle`、剪贴板图片，并可将截图附带到 Lapis 的 `Picture` 字段。
- **后台常驻、系统托盘与日志调试**：原生 D-Bus `StatusNotifierItem` + `DBusMenu`（兼容 GNOME AppIndicator / KDE / Waybar），支持 `--background` 静默驻留托盘；内置 `Ctrl+Shift+L` 实时日志窗口，默认 `INFO` 级别记录 LLM 请求与返回，支持 `HIROBA_DEBUG=1` 查看完整分词/MDX/OCR/音频过程。
- **配套浏览器插件（`browser-extension/`）**：零构建 Manifest V3 插件（Chrome / Edge / Firefox），支持 `Shift`/自定义修饰键悬停取词、划词浮动按钮、右键菜单与快捷键，一键发送到本地 GTK 窗口。

## 依赖安装

### 1. 基础运行依赖（必需）

本项目直接使用系统 GTK4 / Libadwaita 与 Python 依赖（`PyGObject`、`Pillow`、`requests`）：

```bash
# Fedora
sudo dnf install gtk4 libadwaita python3-gobject python3-pillow python3-requests

# Ubuntu / Debian
sudo apt install libgtk-4-1 libadwaita-1-0 python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 python3-pil python3-requests

# Arch Linux
sudo pacman -S gtk4 libadwaita python-gobject python-pillow python-requests
```

### 2. 日语形态素分词引擎（强烈推荐）

安装后即可在 **设置 → 词典 → 日语形态素分词引擎** 自动启用「MeCab + 词典」联合分词，大幅提升未收录复合词与整句的分词/读音/振假名准确度（未安装时会自动回退内置词典 DP 算法）：

```bash
# Fedora（原生系统包，零编译，兼容 Python 3.15）
sudo dnf install mecab mecab-ipadic

# Ubuntu / Debian
sudo apt install mecab mecab-ipadic-utf8

# Arch Linux（或通过 AUR 安装 mecab / mecab-ipadic）
sudo pacman -S mecab mecab-ipadic
```

也支持可选的 Python 形态素库（自动按 `sudachipy` → `fugashi` → `mecab` 优先级探测）：

```bash
# 可选（需匹配当前 Python 版本的预编译 wheel）
pip install sudachipy sudachidict_core
# 或
pip install fugashi unidic-lite
```

### 2.5 英文上下文词性标注引擎（可选，强烈推荐用于英文制卡）

当英文查词带有原句时（如 `Annie loved pretend thing.`），Hiroba 会完全独立于本地词典推断目标词在原句中的词性，并将对应词性的释义排在首位。自动按 **`spaCy` → `NLTK` 平均感知机 → 内置零依赖句法规则** 顺序探测（可在 **设置 → 词典** 查看状态与开关）：

```bash
# 推荐：NLTK 平均感知机（纯 Python，兼容 Python 3.15，离线 ~96.5% 准确率）
pip install nltk
python3 -c "import nltk, nltk.pathsec as ps; ps.ENFORCE = False; nltk.download('averaged_perceptron_tagger_eng')"

# 或（如当前 Python 版本有预编译 wheel）：spaCy 英文小模型
pip install spacy && python3 -m spacy download en_core_web_sm
```

### 3. 可选功能依赖（MDX / 音频 / 截图 / 本地 OCR）

| 功能 | 依赖项 | Fedora 安装命令 | Ubuntu / Debian 安装命令 |
| :--- | :--- | :--- | :--- |
| **MDX LZO 压缩词典** | `liblzo2` | `sudo dnf install lzo` | `sudo apt install liblzo2-2` |
| **音频播放与录音** | `mpv`、`ffmpeg` | `sudo dnf install mpv ffmpeg` | `sudo apt install mpv ffmpeg` |
| **Wayland 剪贴板取词/取图** | `wl-clipboard` | `sudo dnf install wl-clipboard` | `sudo apt install wl-clipboard` |
| **Sway/Hyprland 区域截图** | `grim`、`slurp` | `sudo dnf install grim slurp` | `sudo apt install grim slurp` |
| **本地 Tesseract 日语 OCR** | `tesseract` + 日语数据包 | `sudo dnf install tesseract tesseract-script-japanese tesseract-script-japanese_vert`（或 `tesseract-langpack-jpn`） | `sudo apt install tesseract-ocr tesseract-ocr-jpn tesseract-ocr-jpn-vert` |
| **本地深度学习 OCR（可选）** | `manga-ocr` / `rapidocr` | `pip install manga-ocr` 或 `pip install rapidocr-onnxruntime` | 同左 |

> 提示：如果在 GNOME Wayland 下使用托盘图标，请确保已启用 AppIndicator 扩展（如 `appindicatorsupport@rgcjonas.gmail.com`）。

## 安装与运行（推荐：独立 venv / pipx / uv）

由于 GTK4 / Libadwaita (`PyGObject`) 依赖系统动态库与 GI typelib，建议在创建虚拟环境时启用 `--system-site-packages` 复用系统 `python3-gobject`（零 C 编译），同时把其余 Python 依赖隔离在独立 venv 中：

### 方式一：一键安装脚本（推荐）

自动创建隔离 venv（优先 `uv` → `pipx` → 内置 `venv`）、安装 `hiroba` 与 `hiroba-setup` 到 `~/.local/bin`，并自动下载 NLTK 英文词性标注模型：

```bash
# 默认安装（含英文上下文词性模型 nltk）
./scripts/install.sh

# 指定方式或开发可编辑模式 / 桌面快捷方式 / 可选 OCR
./scripts/install.sh --method pipx --desktop
./scripts/install.sh --method uv -e --with-ocr
```

### 方式二：使用 `pipx` 安装

```bash
# 从本地仓库或 Git 仓库安装（--system-site-packages 复用系统 GTK4 绑定）
pipx install --system-site-packages --python /usr/bin/python3 ".[en]"
# 或从 GitHub 直接安装
pipx install --system-site-packages --python /usr/bin/python3 "git+https://github.com/kilesduli/Hiroba.git#egg=hiroba[en]"

# 一键补齐 Python 可选依赖与离线模型数据（NLTK averaged_perceptron_tagger_eng 等）
hiroba-setup
```

### 方式三：使用 `uv` 安装

```bash
# 1) 如果系统已安装 gobject-introspection-devel / cairo-devel，可直接 uv tool install：
uv tool install --python /usr/bin/python3 ".[en]"
hiroba-setup

# 2) 或使用 --system-site-packages 创建零编译隔离 venv（推荐，无需 -devel 头文件）：
./scripts/install.sh --method uv
```

### 一键检测 / 安装 Python 依赖（`hiroba-setup`）

```bash
hiroba-setup --check        # 检查 Python / GTK4 / NLTK / MeCab / Tesseract / 音频工具状态
hiroba-setup                # 一键安装默认 Python 依赖（nltk + 词性模型）
hiroba-setup --ocr          # 额外安装本地 RapidOCR
hiroba-setup --ja --all     # 额外安装 Python 日语分词与全部本地 OCR
# 也可用 hiroba --setup-deps ... 调用
```

### 直接运行

```bash
# 安装后直接运行命令
hiroba                # 打开桌面窗口（默认 460x640）
hiroba --background   # 静默启动到右上角系统托盘（后台常驻）
hiroba --debug        # 开启 DEBUG 日志（显示完整分词/MDX/OCR/音频过程）

# 不安装直接从源码运行
PYTHONPATH=src python3 -m hiroba
```

## 快速配置

1. **导入词典**：点击右上角 **设置（齿轮） → 词典**
   - 导入 **Yomitan `.zip`**（支持释义词典、声调词典如 `Kanjium` / `NHK`、词频词典如 `JPDB`）。
   - 添加单个 **`.mdx`** 文件或递归扫描整个词典目录，按需直读不占额外磁盘空间。
   - 在顶部可查看 **MeCab / Sudachi** 状态并一键开关形态素联合分词。
2. **配置 LLM API**：**设置 → LLM**，选择预设（OpenAI / DeepSeek / Gemini / Ollama 等），填入 API Key 与模型名后点击「测试连接」。
3. **配置 OCR 与发音音频**：**设置 → OCR 与扩展**，通过左侧 `::` 拖拽手柄调整引擎/音源优先级，使用右侧开关启用或关闭，点击 `⚙` 配置 Tesseract 语言包或 VOICEVOX 地址与说话人。
4. **加载浏览器取词插件**：
   - 打开 Chrome / Edge 的 `chrome://extensions/` 并启用「开发者模式」。
   - 点击「加载已解压的扩展程序」，选择本项目下的 `browser-extension/` 目录。
   - 可直接用浏览器打开 `browser-extension/test_page.html` 测试悬停取词（按住 `Shift` 悬停）和划词取词。
   - 详细说明见 [browser-extension/README.md](browser-extension/README.md)。

## 快捷键（均可在「设置 → 快捷键」自定义）

### 窗口内快捷键

| 快捷键 | 功能 |
| :--- | :--- |
| `Alt + R` | 一键清空当前卡片表单 |
| `Alt + C` | 从剪贴板文本取词并查词 |
| `Ctrl + Enter` | 添加当前卡片到 Anki |
| `Ctrl + L` | 聚焦词条输入框 |
| `Ctrl + Shift + A` | 调用 LLM AI 补全读音、声调、释义与例句翻译 |
| `Ctrl + Shift + S` | 区域截图 OCR 取词/取句 |
| `Ctrl + Shift + V` | 从剪贴板图片 OCR |
| `Ctrl + Shift + L` | 打开实时处理日志窗口 |
| `Ctrl + Q` | 彻底退出 Hiroba |

### 全局快捷键（后台常驻生效，可在设置页一键同步到 GNOME）

| 默认快捷键 | 功能 |
| :--- | :--- |
| `Alt + Shift + C` | 全局剪贴板文本取词（自动呼出窗口并查词） |
| `Alt + Shift + S` | 全局区域截图 OCR 取词 |
| `Alt + Shift + V` | 全局剪贴板图片 OCR |
| `Alt + Shift + H` | 全局显示 / 隐藏 Hiroba 窗口 |

## 运行测试

```bash
PYTHONPATH=src python3 -W ignore::DeprecationWarning -m unittest discover -s tests -v
```

## 开源协议

本项目基于 [GNU Affero General Public License v3.0 or later (AGPL-3.0-or-later)](LICENSE) 开源。
