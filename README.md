# 知纹 · zhiwen

> 个人专用的**指纹浏览器机群管理器**：在一台机器上管理任意多个隔离的浏览器环境，把调试端口安全地给局域网用，并且能在多台电脑之间同步登录态。
> 全中文文档 · AI 原生（MCP + 自描述端点）· Windows / Linux 双平台 · 局域网内零 HTTPS 依赖

当前版本 **0.8.41**。最近一版的内容：Windows 任务栏按环境独立分组并在图标底部显示短字徽标；
SOCKS5 环境限制 Chromium 本地 DNS 解析并支持直接导入 `socks5h://`；新增 `ZW_SOFTWARE_GL`（默认关闭）
在无显卡机器上恢复 WebGL；扩展库目录固定不再随版本漂移、扩展 ID 推导修正为 Windows 的 UTF-16LE 编码，
并新增 `POST /api/v1/maintenance/extensions/repair` 迁移历史存储。逐条清单见 [CHANGELOG](CHANGELOG.md)，
当前验收状态见 [v0.8.41 交付说明](docs/交付说明-v0.8.41.md)。

---

## 两种用法，选一个

### A. 下载客户端，填个 IP 就能用（推荐）

从 [Releases](https://github.com/pscly/zhiwen-brwo/releases) 下载对应系统的安装包：

| 系统 | 文件 | 说明 |
|---|---|---|
| Windows 10/11 | `zhiwen-client-Windows-x64-setup.exe` | **安装版（推荐）**：装进开始菜单、可选开机自启、可从「设置 → 应用」卸载。安装目录是纯英文 `ZhiwenClient` |
| Windows 10/11 | `zhiwen-client-Windows-x64.exe` | 免安装版：拷到哪都能跑，双击即用，不弹黑框 |
| Linux x86_64 | `zhiwen-client-Linux-x86_64` | `chmod +x` 后跑 |
| macOS | `zhiwen-client-macOS.zip` | 解压后右键打开（未签名） |

Windows 两个文件功能一样，只是"装"和"免装"的区别：安装版会写开始菜单与卸载项，
开机自启默认**不勾**（勾了也能在 Windows「设置 → 应用 → 启动」里关掉）；免安装版删文件即卸载。

打开后**只填一个服务器地址**（例如 `192.168.3.5:8700`），点「连接并开始」——
它会自动注册这台电脑、起本机浏览器服务、打开控制台。

默认**不需要对接码**。服务器端主控台就是 `http://<服务器>:8700/`（登录后能看机器、
浏览器、CDP 地址与令牌），
能按机器码把某台电脑**踢下线**（被踢的设备重连也不能自愈，必须你放行），
也能直接在面板里对那台电脑**执行命令**（实时终端，边跑边出字；
默认开启，客户端可关，见 [远程命令行](docs/14-远程命令行.md)）。

客户端自己的控制台（`:8730`）**本机打开免密码**，远程打开输入机器码即可。
带用户名密码的代理（`socks5://u:p@h:port`）通过本机中继跑通，不依赖浏览器扩展
（Chrome 137+ 已忽略 `--load-extension`）—— 见 [代理与扩展包](docs/16-代理与扩展包.md)。

详见 [客户端与服务器端](docs/11-客户端与服务器端.md)。

### B. 单机自用（不连服务器）

就是下面这一整套：每台机器各跑一个 core，用 `.env` 配好，`zw serve` 起服务。
不需要 hub，也不需要客户端。适合"只在一台电脑上管几个环境"。

---

## 这是什么

市面上的指纹浏览器（Roxy / AdsPower / GoLogin…）都卡在一个地方：**免费额度只给几个窗口，而自动化接口往往还要另外付费**。

知纹换了一条路：**指纹引擎用开源的，管控层自己造。**

```
┌──────────────────────────────────────────────┐
│  zw-core（每台电脑一个）                      │
│   · 环境编排：建/开/关/重启/批量/租约          │
│   · CDP 网关：把只绑 127.0.0.1 的调试端口      │
│                安全暴露给局域网                │
│   · 数据桥：cookie / localStorage 明文读写     │
│   · 代理：库 + 凭据注入（带密码的代理也能用）  │
│   · AI 层：MCP 工具 + 自描述端点               │
└──────────────────┬───────────────────────────┘
                   │ 局域网 HTTP（包体自带 AEAD 加密）
┌──────────────────▼───────────────────────────┐
│  zw-hub（一台就够，建议放 NAS / 小主机）        │
│   · 加密快照存储（CAS，绝不静默覆盖）           │
│   · 跨机租约（防两台机器同时用一个号）          │
│   · 全 Docker，一个容器一个卷                   │
└──────────────────────────────────────────────┘
```

指纹本身由 **fingerprint-chromium**（BSD-3，C++ 引擎级指纹，`--fingerprint=<种子>` 可持久化）或你系统里已有的 Chrome/Chromium 负责 —— 知纹不重复造这个轮子。

## 四个核心特性

### 1. 无限环境，一个入口

控制台、CLI、MCP 三条路都能管同一批环境，改任何一边另一边立刻看到。

```bash
zw profile create --name 小红一号 --timezone Asia/Shanghai --lang zh-CN
zw profile start 小红一号
zw profile cdp   小红一号
zw profile probe 小红一号        # 指纹体检：读真机实际暴露的值并指出自相矛盾处
```

每条命令都能加 `--json`，输出给脚本或 AI 直接消费。

### 2. CDP 能出局域网（这是全行业的空白）

Chrome 只肯监听 `127.0.0.1`，而且它的发现接口里**写死了回环地址**，所以"把 CDP 转发出去"不是加个 nginx 就行 —— 必须重写响应。

```bash
# 在另一台机器上
curl -s 'http://<core>:8730/cdp/<环境id>/json/version?token=...' | jq -r .webSocketDebuggerUrl
# → ws://<core>:8730/cdp/<环境id>/devtools/browser/<GUID>?token=...   ← 地址已被改写
```

然后 Playwright / Puppeteer 直接接管：

```js
const browser = await chromium.connectOverCDP(gateway_ws_url);
```

### 3. 跨机同步登录态 —— 但**不搬文件**

这是最容易做错的地方。Chromium 的 `Cookies` 和 `Login Data` 用操作系统密钥加密（Windows DPAPI / macOS Keychain），**直接拷目录到另一台机器必然解不开**；更糟的是 Chromium 解不开时会把 cookie 当"损坏"删掉，一次错配就全线掉登录。

知纹的做法：

```
源机：用 CDP 把运行中的 cookie 以明文取出来 → 打包（排除加密文件）→ AEAD 加密 → 推到 hub
目标机：校验密钥指纹（不一致立刻中止，一个字节都不落盘）→ 原子换目录 → 用 CDP 把 cookie 写回去
```

包内还带**环境自身的设置**（代理、扩展、窗口、时区、分组、标签），所以换台机器拉过去就能直接用，不是一个"裸环境"。

### 4. 带密码的代理真的能用

Chromium 的 `--proxy-server` **不支持用户名密码**：写成 `http://user:pass@host:port` 时它会把整串当主机名，结果连不上而且报错完全看不出原因。

知纹会自动为带凭据的代理生成一个 MV3 认证扩展（挂 `chrome.proxy` + `onAuthRequired`），和用户扩展一起加载。凭据不会进命令行、不会回显到接口响应、也不会写进日志。

## 界面

控制台是单文件、零构建、无外部依赖（内网离线环境要求），深色/浅色双主题。

| 总览 | 环境列表 |
|---|---|
| ![总览（深色）](docs/screenshots/01-总览-深色.png) | ![环境（深色）](docs/screenshots/02-环境-深色.png) |
| **指纹体检**（详情抽屉里读真机指纹并指出自相矛盾处） | **数据**（cookie / localStorage / 页面操作） |
| ![指纹体检](docs/screenshots/10-指纹体检.png) | ![数据](docs/screenshots/03-数据-深色.png) |

其余截图在 [docs/screenshots/](docs/screenshots/)：总览浅色、环境浅色、新建表单、同步、运维。

---

## 已验证 / 未验证

> 下表是**真跑过**的结果。测试环境：Linux（Ubuntu 24.04）+ Windows 云电脑（192.168.12.162，
> ungoogled-chromium 157）；跨机部分是 192.168.3.6 ↔ 192.168.3.5 两台真机器，中间过真实局域网。
> 最近一次全量门禁（九项）见 [v0.8.41 交付说明](docs/交付说明-v0.8.41.md)。

| 项 | 结果 |
|---|---|
| 单元测试 | ✅ **771 passed / 2 skipped（共 773 项）**（`pytest tests -q`，需先装 dev 依赖，见下） |
| 单机全能力自检 | ✅ **69 项**通过、0 失败、4 项按环境跳过（未配 hub；配了 hub 为 73/0/3）（`scripts/e2e-check.py`） |
| 跨机端到端（两台真机器 + 真 hub） | ✅ **30 项**全通过（`scripts/e2e-cross-machine.py`） |
| 网关接管（Playwright over CDP） | ✅ **23 项**全通过（`scripts/gateway-check.cjs`） |
| Web 控制台 | ✅ 七个视图 + 新建表单 + 详情抽屉，深色/浅色两套主题，真实浏览器点通、console 零报错 |
| 建环境 → 启动浏览器 → 拿 CDP → 地址重写 | ✅ |
| cookie 写 / 读 / netscape 导出 / 清空 | ✅ |
| localStorage 写 / 读（在专属管理页里，不劫持用户页面） | ✅ |
| 页面导航 / 可见文字 / 执行 JS / 截图 | ✅ |
| 推到 hub（真实网络上的 3.5）→ 另一台机器拉取 → 自动导入 → cookie 真的还原 | ✅ |
| 跨机搬运环境设置（代理/窗口/时区/分组/种子） | ✅ |
| 错主密码必须在落盘前被拦 | ✅ 返回 `412 KEY_FINGERPRINT_MISMATCH`，本地不留半成品 |
| 导出 `.zwp` → 删除 → 导入还原 | ✅ |
| 代理库增删查 + 出口检测 + 凭据不泄漏 | ✅ |
| 扩展库安装/绑定/解绑/删除 + 被绑定时的保护 | ✅ |
| 带凭据代理走本机中继 | ✅ SOCKS5 用户名密码认证走 RFC 1929 握手、目标域名交给上游解析（实测 2026-11-23，临时浏览器出口与代理 IP 一致） |
| MCP 工具清单 + 调用 + 鉴权 | ✅ |
| 客户端注册 → 服务器可见 → 踢下线 → 拒绝重连 → 恢复 | ✅ 真机跨机验证（3.6 客户端 ↔ 3.5 服务器） |
| 客户端打包产物（PyInstaller onefile） | ✅ Linux 产物实测可启动、`--selftest` 14 项全过；Windows 便携版在云电脑真机运行 v0.8.41 |
| 管理面板登录/鉴权/设备操作 | ✅ 13 项 HTTP 测试 + 真实浏览器点通、console 零报错 |
| 设备注册表（幂等/踢下线不可自愈/只影响单台） | ✅ 13 项单测 |
| **Windows 实机整体跑通** | ✅ 云电脑 Windows 上跑 v0.8.41：4 个环境并发起、任务栏分组与徽标、扩展自动加载与数据同步、SOCKS5 DNS 设置均在真机验证 |
| Windows 安装包（Inno Setup） | ✅ CI 用 Inno Setup 6.7.1 编译成功（4.6 秒，25.9MB）；`check-iss.py` 35 项静态检查全过 |
| **Windows 安装包（Inno Setup）实机运行** | ⚠️ CI 能构建并过静态检查；便携版在真机跑通，但安装版在真 Windows 上完整装/卸未复验 |
| **Windows 安装包（Inno Setup）静态检查** | ✅ `packaging/windows/check-iss.py` 35 通过 / 0 失败 / 1 警告 / 1 跳过（共 37 项） |
| 指纹能否过 browserscan | ⬜ 未验证。当前内核 ungoogled-chromium 157，`--fingerprint` 不被识别；四个环境指纹字段仍相同 |
| 指纹种子的一致性（同种子两次启动是否同指纹） | ⬜ 未验证。需要 fingerprint-chromium 内核；试过 150 版与其 CDP 会话不兼容，已回退 |

## 五分钟上手

### Windows（推荐路径）

```powershell
git clone https://github.com/pscly/zhiwen-brwo.git C:\dev\zhiwen_brwo
cd C:\dev\zhiwen_brwo
.\scripts\windows\部署.cmd
```

它会建虚拟环境、装依赖、**随机生成**访问令牌与同步主密码写进 `.env`、自动找系统里的 Chrome，然后启动服务。
控制台在 <http://127.0.0.1:8730>。详见 [快速开始](docs/01-快速开始.md)。

### Linux

```bash
git clone https://github.com/pscly/zhiwen-brwo.git && cd zhiwen_brwo
uv venv .venv && uv pip install --python .venv/bin/python -e ./core -e ./hub

export ZW_CHROME_BIN=/path/to/chrome      # 或用系统自带的 chrome/chromium
export ZW_ADMIN_TOKEN=换成你的令牌
.venv/bin/python -m zw_core.main          # 打开 http://127.0.0.1:8730
```

### 同步中心（可选，但强烈建议）

```bash
cd hub && cp .env.example .env       # 填一个足够长的令牌
sudo docker compose up -d
```

已经部署在 `192.168.3.5:8700`，见 [部署指南](docs/03-部署指南.md)。

## 给 AI 用

知纹从一开始就是按"AI 是主要使用者"设计的，不只是暴露接口：

| 入口 | 说明 |
|---|---|
| `GET /api/v1/ai/manifest` | **自描述端点**：AI 一进来就知道这是什么、怎么调、错误码怎么解，不用先读文档 |
| `zw mcp` | MCP over stdio，Claude Desktop / Cursor / Codex 直接挂载（进程内直调，无需令牌） |
| `POST /mcp` | MCP over HTTP，远端 AI 可用（**需要 Bearer 令牌**） |
| `AGENTS.md` / `SKILL.md` | 仓库内给 AI 的工作手册与技能描述 |
| 统一错误形状 | `{ok:false, code, message, hint}`，`code` 稳定可编程，`hint` 给人看 |

```json
{"mcpServers": {"zhiwen": {"url": "http://192.168.3.6:8730/mcp",
  "headers": {"Authorization": "Bearer <ZW_ADMIN_TOKEN>"}}}}
```

详见 [AI 接入指南](docs/05-AI接入指南.md)。

## 文档

| 文档 | 内容 |
|---|---|
| [01-快速开始](docs/01-快速开始.md) | Windows / Linux 两条路径，含一键脚本 |
| [02-架构设计](docs/02-架构设计.md) | 分层、状态机、五条数据流、为什么这么设计 |
| [03-部署指南](docs/03-部署指南.md) | hub 上 Docker、core 裸装、多机拓扑、开机自启 |
| [04-接口文档](docs/04-接口文档.md) | 全部 REST / WS 端点、错误码表、示例 |
| [05-AI接入指南](docs/05-AI接入指南.md) | MCP、自描述端点、给 AI 的提示词模板 |
| [06-同步与加密](docs/06-同步与加密.md) | 包格式、白黑名单、密钥指纹门禁、冲突处理 |
| [07-排错手册](docs/07-排错手册.md) | 按现象查原因的排查表 |
| [08-运维与日志](docs/08-运维与日志.md) | 日志在哪、怎么看、怎么归档 |
| [09-交接说明](docs/09-交接说明.md) | **明天怎么验收**，以及哪些没验过 |
| [10-前端对接契约](docs/10-前端对接契约.md) | 前端与后端的接口形状（改端点先改这里） |
| [11-客户端与服务器端](docs/11-客户端与服务器端.md) | **下载安装包后怎么用、服务器怎么踢设备** |
| [13-远程命令行协议](docs/13-远程命令行协议.md) | 远程命令行的接口契约（改形状先改这里） |
| [14-远程命令行](docs/14-远程命令行.md) | **在面板里对某台电脑执行命令**、开关与安全边界 |
| [16-代理与扩展包](docs/16-代理与扩展包.md) | **带密码的代理怎么跑通**、批量导入、扩展包、启动检测页 |
| [CHANGELOG](CHANGELOG.md) | 各版本逐条改动（当前 0.8.41） |

## 自检脚本

先装测试依赖（`pyproject.toml` 里它们是可选依赖，默认不装 —— 生产环境不需要 pytest）：

```bash
uv pip install --python .venv/bin/python -e "./core[dev]" pytest-asyncio
# 或者：uv pip install --python .venv/bin/python pytest pytest-asyncio
```

然后：

```bash
# 单机：真开浏览器，把全部能力过一遍（69 项，未配 hub 时 4 项跳过）
ZW_CORE=http://127.0.0.1:8730 ZW_ADMIN_TOKEN=xxx ZW_SYNC_PASSWORD=xxx \
  python scripts/e2e-check.py

# 跨机：两台 core + 一台 hub（30 项）
ZW_A=http://192.168.3.6:8730 ZW_TA=xx ZW_B=http://192.168.3.5:8731 ZW_TB=xx \
  ZW_SYNC_PASSWORD=xx python scripts/e2e-cross-machine.py

# 网关：Playwright 通过网关接管（23 项）
ZW_CORE=http://127.0.0.1:8730 ZW_ADMIN_TOKEN=xx node scripts/gateway-check.cjs
```

## 许可

MIT。见 [LICENSE](LICENSE)。

## 已知限制（写在最前面，别当成 bug）

1. **指纹质量取决于内核，不取决于本项目**。知纹管的是编排与同步，不是伪造指纹。用系统 Chrome 时 `--fingerprint` 会被忽略，多环境之间只剩 cookie 隔离。
2. **无 GPU 的机器上 WebGL 默认不可用**：可用 `ZW_SOFTWARE_GL=warp` 打开微软 Basic Render Driver（真实无显卡 Windows 的原生渲染路径），`swiftshader` 会暴露软件渲染字符串。有独立显卡的机器保持默认关闭。
3. **同一环境同一时刻只能一个持有者**。这是刻意的，为了不让两台机器同时用一个号。
4. **主密码丢了，远端快照就解不开了**。端到端加密的必然代价。
5. **传输层是明文 HTTP**（局域网）。机密性靠包体自带加密，完整性靠 AEAD 认证标签。跨公网请走隧道，别直接开端口。
6. **控制面与浏览器不是同一个进程**。core 重启不会杀掉正在跑的浏览器（启动时会重新接管），但 core 挂了期间没人做健康巡检。
