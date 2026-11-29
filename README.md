# Gemini Web 模型服务插件 (`sakura.model.gemini_web`)

适用于桌面宠物 **[Sakura](https://github.com/Rvosy/Sakura)**（Plugin API v4）的原生 `ModelProvider` 模型服务插件。

无需 Gemini API Key、无需额外运行本地 HTTP 反代服务，直接通过本机 Chrome / Edge 浏览器的 CDP 调试端口连接已登录的 **Gemini 网页版（`gemini.google.com`）**，原生接入 Sakura 的气泡对话、立绘表现控制、主动屏幕感知与记忆系统。

## 核心特性

- **原生 `ModelProvider` 集成**：直接接入 Sakura「设置 → 模型服务」与「设置 → 模型」工作台，零侵入主程序。
- **每角色独立会话与自动命名（满百轮自动换新）**：自动读取当前角色名称，为每个角色维护独立的 Gemini 网页会话并自动重命名为 `角色名+序号`（如 `角色1`、`角色2`）；切换角色无缝回到各自专属会话，重启桌宠自动恢复最新会话与轮次，达到单会话轮数上限（默认 `100` 轮，可自定义）后自动新开会话并重新注入完整角色卡。
- **后台无头静默运行（`--headless=new`）**：首次在可见浏览器窗口中手动完成 Google 账号登录，之后一键切换为后台无头模式；下次启动桌宠自动静默拉起并复用独立浏览器 Profile，退出桌宠时自动清理后台无头进程。
- **内置网页模型与思考档位切换**：自动同步当前账号可用的 Gemini 网页模型与思考档位（低 / 中 / 高），选择自动模型时智能禁用思考档位选项。
- **多模态屏幕感知**：支持 `["text", "image"]` 输入模态，自动将 Sakura 主动屏幕感知、手动截图粘贴上传到 Gemini Web，并透传结构化 JSON Schema（`segments` / `visual_observation` / 立绘 `control`）。
- **官方实时额度监控**：后台读取 `gemini.google.com/usage`，在设置页展示「当前用量」与「每周限额」进度条及重置时间，并每 5 分钟自动静默刷新。
- **干净的连接测试**：在独立临时标签页发起连接测试，完成后自动删除临时会话并关闭标签页，不污染角色对话记录。

## 运行依赖

- **Sakura Desktop Pet**（支持 Plugin API v4），需保持内置 **OpenAI 兼容模型（`sakura.model.openai_compatible`）** 启用。
- **Python 依赖**：`playwright>=1.40`（由 Sakura 在插件独立环境中自动安装，无需额外下载 Playwright 内置浏览器内核）。
- **本机浏览器**：已安装 Google Chrome 或 Microsoft Edge，并拥有可访问 `gemini.google.com` 的网络环境与 Google 账号。

## 安装与配置

1. 在 Sakura 中打开 **设置 → 插件**，从插件市场安装 **Gemini Web**（或通过 **更多 → 从 ZIP / 文件夹安装**），启用插件并点击 **应用**。
2. 打开 **设置 → 模型服务 → 添加模型服务**，选择 **Gemini Web**。
3. 首次使用点击 **打开可见窗口登录**（默认使用本机回环地址 `http://127.0.0.1:9333`），在弹出的浏览器窗口中手动登录 Google 账号。
4. 登录完成后：
   - 点击 **同步网页模型** 选择要使用的 Gemini 网页模型与思考档位；
   - 可点击 **刷新额度** 查看当前账号实时用量，或点击 **测试连接** 验证连通性；
   - 确认可用后，点击 **后台无头静默运行** 切换为无窗口后台模式。
5. 前往 **设置 → 模型** 页，将对话模型选择为：
   - `gemini-web`（**推荐**：每角色独立会话 / 自动命名 / 满百轮自动换新）
   - `gemini-web-newchat`（每次请求均新开空白对话）

## 隐私与安全说明

- 本插件不收集、不上传任何账号凭据或对话内容；Google 登录流程完全由用户在本机正常浏览器窗口中手动完成，不绕过任何登录或人机验证。
- 浏览器独立 Profile 与会话索引仅保存在本机 Sakura 插件私有数据目录中。
- CDP 地址严格限制为本机回环地址（`127.0.0.1` / `localhost` / `[::1]`），拒绝任何非本机网络地址。

## 开发与测试

单元测试依赖 Sakura 官方源码中的 Plugin SDK（默认读取同级 `Sakura/` 目录）：

```bash
git clone --depth 1 https://github.com/Rvosy/Sakura.git
python -m pytest -v tests/
```

## 开源协议

本项目基于 [MIT License](LICENSE) 开源。
