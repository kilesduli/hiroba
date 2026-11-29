# Hiroba

小巧紧凑的 Python GTK4 + Libadwaita Anki 制卡工具，通过 **AnkiConnect** 原生适配 **Lapis** 模板，专为记录**复合词**（如字典里分开的 `中国` + `人` → 整体记录 `中国人` `ちゅうごくじん`）和**完整句子**设计。

## 核心特性

- **原生适配 Lapis 22 字段模板**：完整支持 `Expression`、`ExpressionReading`、`ExpressionFurigana`（自动对齐 Anki 振假名语法如 `中国人[ちゅうごくじん]` / `食[た]べる`）、`ExpressionAudio`、`MainDefinition`、`Glossary`、`Sentence`、`SentenceFurigana`、`Picture`、`PitchPosition`、`PitchCategories`、`Frequency`、`FreqSort`、`MiscInfo` 以及全部 5 种 Lapis 卡片模式（词汇 / 词+句 / 句子 / 点击 / 音频）。
- **复合词拆解与双格式词典支持（Yomitan + MDict `.mdx` 直读）**：
  - 支持导入 Yomitan `.zip` 词典（v1/v2/v3，含 structured-content、音调 `pitch`、词频 `freq`、标签）。
  - 支持**直接挂载本地 `.mdx` 词典**（MDict v1.2/v2.0，含 zlib/LZO 解压、RIPEMD-128 索引解密与 `@@@LINK=` 跳转），按需直读磁盘无需复制词条数据，与 Yomitan 词典统一优先级排序，同样支持日语活用还原与**复合词自动拆解合并读音**（如 `中国 [ちゅうごく]` + `人 [じん]` → `ちゅうごくじん`）。
- **后台常驻与右上角系统托盘**：原生基于 D-Bus `StatusNotifierItem` + `DBusMenu`（兼容 GNOME AppIndicator / KDE / Waybar），点击右上角 `H` 托盘图标可一键显示/隐藏窗口，关闭窗口自动最小化到后台保持浏览器取词服务运行；支持 `Ctrl+Q` 或托盘菜单「退出 Hiroba」彻底退出，也支持 `PYTHONPATH=src python3 -m hiroba --background` 静默启动到托盘。
- **手动输入 + LLM API 一键补全**：支持 OpenAI 兼容 API（内置 OpenAI、DeepSeek、Gemini、Ollama、自定义预设），一键生成假名读音、振假名、中文/英文释义、词条拆解与例句翻译。
- **读音与发音记录**：同时记录假名读音、振假名，并支持自动获取日语发音（JapanesePod101 / 本地 VOICEVOX / Google TTS）或麦克风录音，预览试听后通过 `storeMediaFile` 自动上传到 Anki。
- **截图 OCR 取词/取句**：支持 GNOME/KDE Wayland (`xdg-desktop-portal`)、Sway/Hyprland (`grim + slurp`)、`spectacle`、剪贴板图片粘贴；支持 Vision LLM OCR、本地 `manga-ocr`、`rapidocr`、`tesseract`，并可将截图直接附带到 Lapis 的 `Picture` 字段。
- **配套浏览器插件（`browser-extension/`）**：零构建步骤的 Manifest V3 插件（Chrome / Edge / Firefox），支持 `Shift`/自定义修饰键**鼠标悬停取词**、**划词浮动按钮**（`+ Hiroba 制卡` / `查词`）、右键菜单和 `Alt+L` 快捷键，一键将词条与上下文例句发送到本地 GTK 窗口。

## 快速运行

### 1. 系统依赖（Fedora / Ubuntu / Arch）

本项目直接使用系统 GTK4 / Libadwaita 与 Python 依赖（`PyGObject`、`Pillow`、`requests`）：

```bash
# 运行桌面应用（小窗口默认 460x640）
PYTHONPATH=src python3 -m hiroba

# 或可编辑安装后直接运行命令
pip install --no-build-isolation --no-deps -e .
hiroba
```

### 2. 导入 Yomitan 词典

点击右上角 **设置（齿轮） → 词典 → 导入 Yomitan ZIP**，选择任意标准 Yomitan `.zip` 词典文件（支持词条词典、音调词典、词频词典）。

### 3. 配置 LLM API 与截图 OCR

- **LLM**：**设置 → LLM**，选择预设（OpenAI / DeepSeek / Gemini / Ollama 等）并填入 API Key 与模型名，点击「测试连接」。
- **OCR**：**设置 → OCR 与扩展**，可选择 `auto`、`vision_llm`（推荐，配置多模态 LLM 即可精准识别日语横排/竖排文本）、`manga_ocr`、`rapidocr` 或 `tesseract`。若使用本地 Tesseract 识别日语，可安装日语语言包：
  ```bash
  # Fedora
  sudo dnf install tesseract-langpack-jpn tesseract-langpack-jpn_vert
  ```

### 4. 加载浏览器取词插件

1. 打开 Chrome / Edge 的 `chrome://extensions/` 并启用「开发者模式」。
2. 点击「加载已解压的扩展程序」，选择本项目下的 `browser-extension/` 目录。
3. 可直接用浏览器打开 `browser-extension/test_page.html` 测试悬停取词（按住 `Shift` 悬停）和划词取词。

详细说明见 [browser-extension/README.md](browser-extension/README.md)。

## 快捷键（均可在「设置 → 快捷键」自定义）

### 窗口内快捷键

| 快捷键 | 功能 |
| :--- | :--- |
| `Alt + R` | 一键清空当前卡片表单 |
| `Alt + C` | 从剪贴板文本取词并查词 |
| `Ctrl + Enter` | 添加当前卡片到 Anki |
| `Ctrl + L` | 聚焦词条输入框 |
| `Ctrl + Shift + A` | 调用 LLM AI 补全读音与释义 |
| `Ctrl + Shift + S` | 区域截图 OCR 取词/取句 |
| `Ctrl + Shift + V` | 从剪贴板图片 OCR |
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
PYTHONPATH=src python3 -m unittest discover -s tests -v
```
