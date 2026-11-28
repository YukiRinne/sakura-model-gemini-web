# Sakura × Gemini Web 插件 (`sakura.model.gemini_web`)

适用于桌面宠物 **[Rvosy/Sakura](https://github.com/Rvosy/Sakura)**（Plugin API v4）的原生 `ModelProvider` 模型服务插件。

无需 Gemini API Key、无需额外运行本地 OpenAI HTTP 反代进程，直接通过本机 Chrome / Edge 浏览器 CDP 连接已登录的 **Gemini 网页版（`gemini.google.com`）**，原生接入 Sakura 的气泡对话、PNG 立绘表情控制、主动屏幕感知与历史记忆。

## 核心特性

- **原生 `ModelProvider` 集成**：直接出现在 Sakura「设置 → 模型服务」与「设置 → 模型」工作台，零修改 Sakura 主程序源码。
- **每角色独立会话与自动命名（满 100 轮自动换新）**：通过 `sakura.host.chat` 读取当前角色名，每个角色自动维护独立 Gemini 会话并按 `角色名+序号`（如 `朱雀院椿1`、`朱雀院椿2`）自动重命名；切换角色无缝跳回各自专属会话，重启桌宠自动恢复最新会话与轮次，每满设定轮数（默认 `100` 轮）自动开启新会话并重新注入角色卡。
- **后台无头静默运行（`--headless=new`）**：首次在可见窗口手动完成 Google 登录，之后一键切换为后台无头模式；下次启动桌宠自动静默拉起并复用独立 Profile 登录态，退出桌宠自动清理后台无头进程。
- **Sakura 内置切换 Gemini 网页模型与思考档位**：自动读取账号可用的 Gemini 网页模型（自动 / Hydrogen / Neon 等）与思考档位（低 / 中 / 高），自动模型智能禁用思考档位选项。
- **多模态屏幕感知**：声明 `inputModalities: ["text", "image"]`，通过 CDP 自动将 Sakura 主动屏幕感知、手动框选截图等图片粘贴上传到 Gemini Web，并透传结构化 JSON Schema（`segments` / `visual_observation` / 立绘 `control`）。
- **官方实时额度监控**：后台抓取 `gemini.google.com/usage`，在设置页以原生双进度条展示「当前用量」与「每周限额」剩余百分比及重置时间，并每 5 分钟自动静默刷新。

## 目录结构

- [`sakura_model_gemini_web/`](sakura_model_gemini_web/)：可直接安装到 Sakura 的 Plugin API v4 插件源码
- [`tests/test_model_gemini_web.py`](tests/test_model_gemini_web.py)：插件清单校验、生命周期、多模态、网页模型与额度解析自动化测试

## 安装与使用

1. 打开 Sakura Desktop Pet，保持内置 **OpenAI 兼容模型（`sakura.model.openai_compatible`）** 启用。
2. 进入 **设置 → 插件 → 从文件夹安装**，选择本仓库中的 `sakura_model_gemini_web` 目录，启用并点击 **应用**（Sakura 会自动在插件独立环境安装 `playwright`，无需下载额外浏览器内核）。
3. 打开 **设置 → 模型服务 → 添加模型服务**，选择 **Gemini Web**。
4. 首次使用点击 **打开可见窗口登录**（默认回环端口 `127.0.0.1:9333`），在弹出的 Edge / Chrome 窗口中手动登录 Google 账号。
5. 登录完成后，可点击 **同步网页模型** 选择模型与思考档位、点击 **刷新额度** 查看实时用量，再点击 **后台无头静默运行** 切入无窗口模式。
6. 前往 **设置 → 模型** 页，将对话模型切换为：
   - `gemini-web-newchat`（推荐：每次请求新建对话，配合 Sakura 上下文不串台）
   - `gemini-web`（复用当前标签页连续对话）

## 运行单元测试

单元测试依赖 Sakura 官方源码中的 Plugin SDK（默认读取同级 `Sakura/` 目录）：

```bash
git clone --depth 1 https://github.com/Rvosy/Sakura.git
python -m pytest -v tests/
```

## 隐私与安全说明

- 浏览器登录配置目录仅保存在本机 Sakura 插件私有数据目录（`browser_profiles/<profileId>`），绝不上传或写入本仓库。
- CDP 地址严格限制为本机回环地址（`127.0.0.1` / `localhost`），拒绝非本机地址连接。
