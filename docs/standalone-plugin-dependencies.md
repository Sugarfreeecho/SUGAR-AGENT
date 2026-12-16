# Standalone 插件依赖清单与获取方式

适用于不随安装包分发的 6 个 `standalone` 插件：`voice-input`、`chatgpt-subscription`、
`feishu-transport`、`game-arena`、`repo-engineering`、`sugar-bili-scroll`。

每个插件目录下的 `requirements.txt` 就是它的依赖清单；文件里只有注释表示“无第三方依赖”。

## 1. 依赖总表

| 插件 | 第三方依赖 | 用途 | 是否必需 |
|---|---|---|---|
| `voice-input` | `sherpa-onnx==1.13.8`、`numpy>=1.24,<2` | 本地 SenseVoice 离线识别 | 可选（API 语音不需要） |
| `chatgpt-subscription` | `PyJWT[crypto]>=2.10,<3`、`pywin32>=306; win32` | 订阅令牌解析 / DPAPI 保存凭据 | 必需 |
| `feishu-transport` | `lark-oapi>=1.0` | 飞书长连接与消息 API（传输实现已在本插件内） | 必需 |
| `game-arena` | 无（标准库 + `myagent_plugin_sdk`） | 五子棋 / 围棋 worker | — |
| `repo-engineering` | 无（纯声明式 skills） | 仓库工程流程 | — |
| `sugar-bili-scroll` | `mcp==1.28.1`、`aiohttp>=3.9,<4`、`bilibili-api-python==17.4.2`、`pillow>=10`、`faster-whisper>=1.0,<2` | 同进程 MCP 服务、B站接口、表情处理、视频转写 | `faster-whisper` 可选 |

## 2. 装到哪里

| 场景 | 解释器 | 说明 |
|---|---|---|
| 桌面版机主依赖区（推荐） | `<安装目录>\resources\runtime\python\python.exe` + `--target <安装目录>\resources\runtime\.config\python-site` | `trusted_host` 插件在应用进程内运行；`.config` 在覆盖安装与卸载时都保留，依赖不会随升级丢失 |
| 源码环境内置运行时 | `python\python.exe`（装进 `python\Lib\site-packages`） | 仅限源码/开发环境；桌面版直接这样装升级时会保留，但主动卸载会随安装目录删除，仍推荐装到 `.config\python-site` |
| 插件本地 venv | 安装器自动创建 `plugins/<id>/.myagent-runtime/python` | 仅 `runtime` worker 插件需要；安装器读 `requirements.txt` 自动装 |

`requirements.txt` 只有注释时，安装器不会创建 venv（按“无依赖”处理）。

进程内（无 `runtime` 声明）插件的依赖由应用内“安装依赖”按钮安装时，会自动落到
`.config\python-site`；该目录在启动时追加到 `sys.path` 末尾，内置包优先、机主包补位。

## 3. 获取方式

### 3.1 外网 PyPI

```powershell
python\python.exe -m pip install -r plugins\sugar-bili-scroll\requirements.txt
```

### 3.2 华为云镜像（外网可访问）

```powershell
python\python.exe -m pip install -r plugins\sugar-bili-scroll\requirements.txt `
  --index-url https://mirrors.huaweicloud.com/repository/pypi/simple
```

### 3.3 华为内网镜像

把 `--index-url` 换成公司内网 PyPI 源（由 IT/镜像站提供，形如 `https://<内网镜像>/repository/pypi/simple`）：

```powershell
$env:PIP_INDEX_URL = 'https://<内网镜像>/repository/pypi/simple'
$env:PIP_TRUSTED_HOST = '<内网镜像>'
python\python.exe -m pip install -r plugins\sugar-bili-scroll\requirements.txt
```

- 插件安装器创建的本地 venv 也继承 `PIP_INDEX_URL` / `PIP_TRUSTED_HOST`，无需额外参数。
- 离线环境可先在有网机器 `pip download -r requirements.txt -d wheels`，再拷贝目录并 `--no-index --find-links wheels` 安装。
- 桌面版补装依赖推荐同样用内置 pip `--target` 到 `.config\python-site`（升级、卸载都保留；直接装进内置 `site-packages` 升级时也会保留，但卸载时会被删）：

```powershell
"%LOCALAPPDATA%\Programs\SugarAgent\resources\runtime\python\python.exe" -m pip install ^
  --target "%LOCALAPPDATA%\Programs\SugarAgent\resources\runtime\.config\python-site" ^
  --upgrade --no-warn-script-location ^
  -r "%LOCALAPPDATA%\Programs\SugarAgent\resources\runtime\plugins\sugar-bili-scroll\requirements.txt" ^
  --index-url https://mirrors.huaweicloud.com/repository/pypi/simple
```

`--target` 会把整条依赖链都装进该目录，与内置 site-packages 同名的包不会覆盖内置版本
（`sys.path` 里排在后面），只是多占一份磁盘；不想要重复可加 `--no-deps` 只补缺的包。

## 4. 安装后自检

```powershell
python\python.exe -c "import sherpa_onnx, numpy; print('voice ok')"
python\python.exe -c "import jwt, cryptography, win32crypt; print('chatgpt ok')"
python\python.exe -c "import lark_oapi; print('feishu ok')"
python\python.exe -c "import mcp, aiohttp, bilibili_api, PIL, faster_whisper; print('bili ok')"
```

`game-arena` / `repo-engineering` 无第三方依赖，跳过即可。

桌面版自检要走机主依赖区（不在默认 site-packages），先把它加进 `PYTHONPATH`：

```powershell
$env:PYTHONPATH = "$LOCALAPPDATA\Programs\SugarAgent\resources\runtime\.config\python-site"
& "$LOCALAPPDATA\Programs\SugarAgent\resources\runtime\python\python.exe" -c "import lark_oapi; print('feishu ok')"
```

## 5. 版本口径

- 版本来自各插件 `requirements.txt`；`sherpa-onnx` 固定为 `1.13.8`（与语音插件内置模型匹配），`bilibili-api-python` 固定为 `17.4.2`。
- `numpy` 限制 `<2`，与 `sherpa-onnx` / `faster-whisper` 的 ABI 兼容。
- 这些包**不进入**桌面安装包（`standalone` 不打包），因此不影响安装包体积。
