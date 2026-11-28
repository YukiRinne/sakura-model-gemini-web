# Gemini Web 模型服务插件（Sakura 原生方式 1）

仿照 Sakura 官方 `sakura_codex` 模式，直接将你本机浏览器中登录好的 **Gemini 网页版** 接入 Sakura 的模型服务体系，**无需 API Key，也无需再单独启动本地 OpenAI HTTP 反代进程**。

## 安装与使用

1. 保持 Sakura 内置基础插件 **「OpenAI 兼容模型」（`sakura.model.openai_compatible`）** 处于启用状态。
2. 在 Sakura **设置 → 插件 → 从文件夹安装**，选择本目录 `sakura_model_gemini_web`，启用并应用（安装器会自动在该插件独立环境中安装 `playwright`）。
3. 打开 **设置 → 模型服务 → 添加模型服务**，选择 **Gemini Web**。
4. 首次使用点击 **打开可见窗口登录**，在弹出的 Edge/Chrome 窗口中手动登录你的 Google 账号；登录完成后可点击 **后台无头静默运行**（或把运行模式改为“后台无头静默”），以后重启桌宠会自动在后台静默拉起无窗口浏览器并复用登录态，退出桌宠时自动清理无头进程。
5. 点击 **同步网页模型** 读取你账号可用的 Gemini 网页模型（如自动 / Hydrogen / Neon 等），即可直接在 Sakura 内切换；同时可点击 **刷新额度** 查看 `gemini.google.com/usage` 官方实时额度进度条。
6. 前往 **设置 → 模型** 页把对话模型切换为：
   - `gemini-web`（推荐：每个角色维护独立 Gemini 会话，自动按“角色名+序号”重命名如 `朱雀院椿1`，满 100 轮自动新开 `朱雀院椿2` 并重新注入角色卡，重启桌宠自动恢复最新会话与轮次）
   - `gemini-web-newchat`（每次请求新建对话，配合 Sakura 多轮历史不串台）

## 屏幕感知与多模态说明

- 插件已声明 `inputModalities: ["text", "image"]`，并自动兼容 Sakura 主动屏幕感知、手动框选截图、“看看屏幕”语音/文字指令以及立绘主题配色。
- 发送带图消息时，插件会通过 CDP 自动把截图粘贴上传到 Gemini Web 输入框（单次最多自动取最新 10 张截图），等待上传完成后再发送，并自动附带 Sakura 的结构化 JSON Schema（含 `visual_observation` 与立绘控制字段）。
