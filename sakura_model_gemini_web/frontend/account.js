export function mount(context) {
  const { document, read, action, signal, isCurrent, onCatalogChanged } = context;
  const root = document.createElement("div");
  root.hidden = true;
  const style = new document.defaultView.CSSStyleSheet();
  style.replaceSync(`
    .gemini-web-card { display: grid; gap: 12px; padding: 16px; border: 1px solid var(--hairline); border-radius: var(--radius-sm); }
    .gemini-web-card h3 { margin: 0; font-size: 14px; }
    .gemini-web-card-heading, .gemini-web-quota-heading { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; }
    .gemini-web-quota-windows { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 16px; }
    .gemini-web-quota-window { display: grid; gap: 6px; font-size: 13px; }
    .gemini-web-quota-heading strong { color: var(--sakura-primary); font-variant-numeric: tabular-nums; }
    .gemini-web-quota-window progress { appearance: none; width: 100%; height: 6px; border: 0; border-radius: 99px; overflow: hidden; background: var(--tint-soft); }
    .gemini-web-quota-window progress::-webkit-progress-bar { background: var(--tint-soft); }
    .gemini-web-quota-window progress::-webkit-progress-value { background: var(--sakura-primary); border-radius: 99px; }
    .gemini-web-quota-window progress::-moz-progress-bar { background: var(--sakura-primary); }
    .gemini-web-test-controls { display: flex; align-items: center; flex-wrap: wrap; gap: 10px; }
    .gemini-web-test-controls > select, .gemini-web-test-controls > .custom-select { flex: 1 1 180px; min-width: 0; }
    .gemini-web-status, .gemini-web-reply { margin: 0; max-height: 180px; overflow: auto; white-space: pre-wrap; overflow-wrap: anywhere; }
    .gemini-web-reply { padding: 12px; background: var(--tint-faint); border-radius: var(--radius-sm); font-size: 13px; }
    .gemini-web-copy { justify-self: start; }
    .gemini-web-feedback { display: grid; gap: 8px; min-width: 0; }
    .gemini-web-session-list { display: grid; gap: 6px; font-size: 13px; }
    .gemini-web-session-item { display: flex; align-items: center; justify-content: space-between; gap: 12px; padding: 6px 10px; background: var(--tint-faint); border-radius: var(--radius-sm); }
    .gemini-web-session-item strong { color: var(--sakura-primary); font-variant-numeric: tabular-nums; }
  `);
  document.adoptedStyleSheets = [...document.adoptedStyleSheets, style];

  const panels = new Map();
  let snapshot = "";
  let disposed = false;
  const current = () => !disposed && !signal.aborted && isCurrent();
  const serviceId = profileId => `sakura.model.gemini_web:${profileId}`;
  const catalogValue = profiles => JSON.stringify(
    profiles.map(({ profileId, label, cdpUrl, browser, headless, webModel, thinkingLevel, createdAt, models, usage }) => ({
      profileId,
      label,
      cdpUrl,
      browser,
      headless: Boolean(headless),
      webModel: webModel || "",
      thinkingLevel: thinkingLevel || "",
      createdAt,
      models,
      email: usage?.email || "",
      plan: usage?.plan || "",
    }))
  );

  function apply(result) {
    if (!current() || !result?.values?.profiles) return;
    const profiles = result.values.profiles;
    const catalogChanged = catalogValue(profiles) !== catalogValue([...panels.values()].map(panel => panel.value()));
    for (const [id, panel] of panels) {
      if (!profiles.some(profile => profile.profileId === id)) {
        panel.dispose();
        panels.delete(id);
      }
    }
    for (const profile of profiles) {
      if (panels.has(profile.profileId)) {
        panels.get(profile.profileId).update(profile);
      } else {
        panels.set(profile.profileId, createProfilePanel(context, profile, apply));
      }
    }
    if (catalogChanged) onCatalogChanged();
  }

  function update() {
    const profiles = read("profiles") || [];
    const next = JSON.stringify(profiles);
    if (snapshot !== next) {
      snapshot = next;
      apply({ values: { profiles } });
    }
  }

  update();
  return {
    element: root,
    update,
    cancel: () => Promise.all([...panels.values()].map(panel => panel.cancel())),
    contributions: () => ({
      modelServicePresets: [{
        id: "sakura.model.gemini_web",
        label: "Gemini Web",
        iconName: "sparkles",
        async add({ createdAt }) {
          const result = await action("add", { operationRequest: { createdAt } });
          if (!current()) return;
          apply(result);
          return serviceId(result.values.profiles.at(-1).profileId);
        },
      }],
      modelServices: [...panels.values()].map(panel => {
        const profile = panel.value();
        const conn = profile.connection || {};
        const usage = profile.usage || null;
        const identity = [usage?.email, usage?.plan].filter(Boolean).join(" · ");
        const modeTag = profile.headless ? "无头后台" : "";
        const desc = identity || [modeTag, conn.inputReady ? "已连接 Gemini Web" : "浏览器 CDP 桥接（免 API Key）"].filter(Boolean).join(" · ");
        return {
          id: serviceId(profile.profileId),
          label: profile.label,
          iconName: "sparkles",
          createdAt: profile.createdAt,
          description: desc,
          configured: Boolean(profile.models?.length),
          models: (profile.models || []).map(model => model.modelId),
          element: panel.element,
          cancel: panel.cancel,
          select: panel.select,
        };
      }),
      modelCatalog: [{
        serviceKey: "sakura.model.gemini_web",
        label: "Gemini Web",
        profiles: [...panels.values()].map(panel => {
          const { profileId, label, models } = panel.value();
          return { profileId, label, models };
        }),
      }],
    }),
    dispose() {
      disposed = true;
      for (const panel of panels.values()) panel.dispose();
      document.adoptedStyleSheets = document.adoptedStyleSheets.filter(sheet => sheet !== style);
      root.remove();
    },
  };
}

function createProfilePanel(context, initial, apply) {
  const {
    document, window, action, signal, isCurrent, onError,
    createIcon, enhanceSelect, refreshSelect, closeSelects,
  } = context;
  const node = (tag, className = "", text = "") => {
    const el = document.createElement(tag);
    el.className = className;
    el.textContent = text;
    return el;
  };

  const panel = node("div", "provider-account");
  const heading = node("h2", "provider-account-title");
  const title = node("span");
  heading.append(createIcon(document, "sparkles"), title);

  const nameRow = node("div", "form-row");
  const nameLabel = node("label", "", "名称");
  const nameInput = node("input", "wide-input");
  nameInput.type = "text";
  nameInput.id = `gemini-web-name-${initial.profileId}`;
  nameLabel.htmlFor = nameInput.id;
  nameInput.value = initial.label;
  nameRow.append(nameLabel, nameInput);

  const cdpRow = node("div", "form-row");
  const cdpLabel = node("label", "", "CDP 地址");
  const cdpInput = node("input", "wide-input");
  cdpInput.type = "text";
  cdpInput.id = `gemini-web-cdp-${initial.profileId}`;
  cdpLabel.htmlFor = cdpInput.id;
  cdpInput.value = initial.cdpUrl || "http://127.0.0.1:9333";
  cdpRow.append(cdpLabel, cdpInput);

  const browserRow = node("div", "form-row");
  const browserLabel = node("label", "", "浏览器");
  const browserSelect = node("select");
  browserSelect.id = `gemini-web-browser-${initial.profileId}`;
  browserLabel.htmlFor = browserSelect.id;
  for (const [val, text] of [["auto", "自动选择（Edge / Chrome）"], ["edge", "Microsoft Edge"], ["chrome", "Google Chrome"]]) {
    const opt = node("option", "", text);
    opt.value = val;
    browserSelect.append(opt);
  }
  browserSelect.value = initial.browser || "auto";
  browserRow.append(browserLabel, browserSelect);

  const modeRow = node("div", "form-row");
  const modeLabel = node("label", "", "运行模式");
  const modeSelect = node("select");
  modeSelect.id = `gemini-web-mode-${initial.profileId}`;
  modeLabel.htmlFor = modeSelect.id;
  for (const [val, text] of [["visible", "可见浏览器窗口"], ["headless", "后台无头静默（自动拉起）"]]) {
    const opt = node("option", "", text);
    opt.value = val;
    modeSelect.append(opt);
  }
  modeSelect.value = initial.headless ? "headless" : "visible";
  modeRow.append(modeLabel, modeSelect);

  const maxTurnsRow = node("div", "form-row");
  const maxTurnsLabel = node("label", "", "单会话轮数上限");
  const maxTurnsInput = node("input");
  maxTurnsInput.type = "number";
  maxTurnsInput.min = "0";
  maxTurnsInput.max = "1000";
  maxTurnsInput.step = "1";
  maxTurnsInput.id = `gemini-web-max-turns-${initial.profileId}`;
  maxTurnsLabel.htmlFor = maxTurnsInput.id;
  maxTurnsInput.value = String(initial.maxTurnsPerSession ?? 100);
  maxTurnsRow.append(maxTurnsLabel, maxTurnsInput);

  const sessionCard = node("section", "gemini-web-card");
  sessionCard.setAttribute("aria-label", "角色独立会话");
  const sessionList = node("div", "gemini-web-session-list");
  const sessionHint = node(
    "p",
    "detail-desc",
    "使用“角色独立会话”模型时，每个角色会自动维护独立 Gemini 会话并命名为“角色名+序号”；满设定轮数后自动新开会话并重新注入角色卡（填 0 表示不自动换新）。"
  );

  const accountLabel = node("p", "provider-account-identity");
  const hint = node("p", "detail-desc");

  const statusEl = node("p", "detail-desc gemini-web-status");
  statusEl.setAttribute("role", "status");
  const replyEl = node("pre", "gemini-web-reply");
  const feedback = node("div", "gemini-web-feedback");

  const webModelCard = node("section", "gemini-web-card");
  webModelCard.setAttribute("aria-label", "Gemini 网页模型");
  const webModelHeading = node("div", "gemini-web-card-heading");
  const webModelControls = node("div", "gemini-web-test-controls");
  const webModelSelect = node("select");
  webModelSelect.setAttribute("aria-label", "Gemini 网页模型");
  const thinkingRow = node("div", "form-row");
  const thinkingLabel = node("label", "", "思考档位");
  const thinkingSelect = node("select");
  thinkingSelect.id = `gemini-web-thinking-${initial.profileId}`;
  thinkingLabel.htmlFor = thinkingSelect.id;
  thinkingRow.append(thinkingLabel, thinkingSelect);
  const webModelHint = node(
    "p",
    "detail-desc",
    "无头模式下发消息前会自动切换到这里选中的 Gemini 网页模型与思考档位；自动模型没有思考档位。"
  );

  const usageCard = node("section", "gemini-web-card");
  usageCard.setAttribute("aria-label", "账号额度");
  const usageHeading = node("div", "gemini-web-card-heading");
  const usageWindows = node("div", "gemini-web-quota-windows");
  const usageUpdated = node("p", "detail-desc gemini-web-usage-updated");

  const testCard = node("section", "gemini-web-card");
  const testControls = node("div", "gemini-web-test-controls");
  const testModel = node("select");
  testModel.setAttribute("aria-label", "测试使用的模型");
  const testHint = node("p", "detail-desc", "通过本地浏览器向 Gemini Web 发送一条测试消息，不会修改对话设置。");

  const actions = node("div", "detail-actions");

  const messages = {
    check_status: "正在检查浏览器与 Gemini 登录状态…",
    usage: "正在从 gemini.google.com/usage 获取官方额度…",
    sync_web_models: "正在从 Gemini 网页读取可用模型列表…",
    switch_web_model: "正在切换 Gemini 网页模型…",
    test_connection: "正在向 Gemini Web 发送测试消息…",
  };

  let state = initial;
  let pending = null;
  let revision = 0;
  let busy = false;
  let disposed = false;
  let modelSnapshot = "";
  let webModelSnapshot = "";
  let thinkingSnapshot = "";
  let usageSnapshot = "";
  let sessionSnapshot = "";
  let launchMessage = "";

  const current = () => !disposed && !signal.aborted && isCurrent();
  const report = error => { if (current()) onError(error); };
  const invoke = (id, values = {}) => action(id, { operationRequest: { profileId: state.profileId, ...values } });
  const button = (label, callback, className = "secondary-button") => {
    const el = node("button", className, label);
    el.type = "button";
    el.addEventListener("click", () => Promise.resolve().then(callback).catch(report));
    return el;
  };

  async function launchMode(mode) {
    if (pending) void cancel().catch(report);
    const ticket = ++revision;
    busy = true;
    render();
    try {
      const result = await invoke("launchBrowser", {
        cdpUrl: cdpInput.value.trim(),
        browser: browserSelect.value,
        mode,
      });
      if (current() && ticket === revision) {
        launchMessage = result?.message || "";
        apply(result);
      }
    } finally {
      busy = false;
      if (current()) render();
    }
  }

  const launchHeadlessBtn = button("后台无头静默运行", () => launchMode("headless"));
  const launchVisibleBtn = button("打开可见窗口登录", () => launchMode("visible"), "primary-button");
  const checkBtn = button("检查连接状态", () => pending?.operation === "check_status" ? cancel() : start("check_status"));
  const syncWebModelsBtn = button(
    "同步网页模型",
    () => pending?.operation === "sync_web_models" ? cancel() : start("sync_web_models"),
    "secondary-button compact-button"
  );
  const applyWebModelBtn = button(
    "立即切换",
    () => pending?.operation === "switch_web_model"
      ? cancel()
      : start("switch_web_model", {
          webModel: webModelSelect.value,
          thinkingLevel: isSelectedModelAuto() ? "" : thinkingSelect.value,
        })
  );
  const refreshUsageBtn = button(
    "刷新额度",
    () => pending?.operation === "usage" ? cancel() : start("usage"),
    "secondary-button compact-button"
  );
  const testBtn = button("测试模型", () => pending?.operation === "test_connection" ? cancel() : start("test_connection", { modelId: testModel.value }));
  const removeBtn = button("删除模型服务", () => mutate("remove"), "danger-button");
  const copyDetailsBtn = button("复制详情", async () => {
    const ticket = revision;
    await window.navigator.clipboard.writeText([statusEl.textContent, replyEl.textContent].filter(Boolean).join("\n\n"));
    if (current() && ticket === revision) copyDetailsBtn.textContent = "已复制";
  }, "secondary-button compact-button gemini-web-copy");

  function isSelectedModelAuto() {
    const selectedId = webModelSelect.value || state.webModel || "";
    const meta = (state.webModels || []).find(item => item.id === selectedId);
    if (meta && meta.supportsThinking === false) return true;
    return false;
  }

  async function saveProfileEdits() {
    const ticket = revision;
    const autoSelected = isSelectedModelAuto();
    try {
      const parsedTurns = Number.parseInt(maxTurnsInput.value, 10);
      const maxTurnsPerSession = Number.isFinite(parsedTurns) ? Math.max(0, Math.min(1000, parsedTurns)) : 100;
      const result = await invoke("updateProfile", {
        label: nameInput.value,
        cdpUrl: cdpInput.value,
        browser: browserSelect.value,
        headless: modeSelect.value === "headless",
        webModel: webModelSelect.value,
        thinkingLevel: autoSelected ? "" : thinkingSelect.value,
        maxTurnsPerSession,
      });
      if (current() && ticket === revision) apply(result);
    } catch (error) {
      report(error);
    }
  }

  nameInput.addEventListener("change", saveProfileEdits);
  cdpInput.addEventListener("change", saveProfileEdits);
  browserSelect.addEventListener("change", saveProfileEdits);
  modeSelect.addEventListener("change", saveProfileEdits);
  maxTurnsInput.addEventListener("change", saveProfileEdits);
  webModelSelect.addEventListener("change", saveProfileEdits);
  thinkingSelect.addEventListener("change", saveProfileEdits);

  sessionCard.append(node("h3", "", "角色独立会话"), maxTurnsRow, sessionList, sessionHint);

  webModelHeading.append(node("h3", "", "Gemini 网页模型"), syncWebModelsBtn);
  webModelControls.append(webModelSelect, applyWebModelBtn);
  webModelCard.append(webModelHeading, webModelControls, thinkingRow, webModelHint);

  usageHeading.append(node("h3", "", "账号额度"), refreshUsageBtn);
  usageCard.append(usageHeading, usageWindows, usageUpdated);

  testControls.append(testModel, testBtn);
  testCard.append(node("h3", "", "连接与模型测试"), testControls, testHint);

  feedback.append(statusEl, replyEl, copyDetailsBtn);
  actions.append(launchVisibleBtn, launchHeadlessBtn, checkBtn, removeBtn);
  panel.append(
    heading,
    nameRow,
    cdpRow,
    browserRow,
    modeRow,
    accountLabel,
    hint,
    webModelCard,
    sessionCard,
    usageCard,
    testCard,
    actions
  );
  enhanceSelect(browserSelect);
  enhanceSelect(modeSelect);
  enhanceSelect(webModelSelect);
  enhanceSelect(thinkingSelect);
  enhanceSelect(testModel);

  const dateText = timestamp => new Date(timestamp * 1000).toLocaleString("zh-CN", {
    month: "numeric",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });

  function renderWebModels() {
    const items = state.webModels || [];
    const selectedId = state.webModel || "";
    const next = JSON.stringify({ items, selectedId });
    if (webModelSnapshot !== next) {
      webModelSnapshot = next;

      webModelSelect.replaceChildren();
      const followOpt = node("option", "", "跟随网页当前选择");
      followOpt.value = "";
      webModelSelect.append(followOpt);

      for (const item of items) {
        const suffix = item.selected ? "（当前）" : "";
        const opt = node("option", "", `${item.label || item.id}${suffix}`);
        opt.value = item.id;
        webModelSelect.append(opt);
      }
      if (selectedId && !items.some(item => item.id === selectedId)) {
        const savedOpt = node("option", "", `${selectedId}（已保存）`);
        savedOpt.value = selectedId;
        webModelSelect.append(savedOpt);
      }
      webModelSelect.value = selectedId;
    }

    const autoSelected = isSelectedModelAuto();
    const levels = state.thinkingLevels || [];
    const selectedThinking = autoSelected ? "" : (state.thinkingLevel || "");
    const nextThinking = JSON.stringify({ levels, selectedThinking, autoSelected });
    if (thinkingSnapshot !== nextThinking) {
      thinkingSnapshot = nextThinking;
      thinkingSelect.replaceChildren();
      if (autoSelected) {
        const naOpt = node("option", "", "自动模型无思考档位");
        naOpt.value = "";
        thinkingSelect.append(naOpt);
      } else {
        const followThinking = node("option", "", "跟随网页当前档位");
        followThinking.value = "";
        thinkingSelect.append(followThinking);
        const displayLevels = levels.length
          ? levels
          : [
              { id: "low", label: "低 · 快速、高效", selected: false },
              { id: "medium", label: "中 · 深度适中", selected: false },
              { id: "high", label: "高 · 超级详尽", selected: false },
            ];
        for (const item of displayLevels) {
          const suffix = item.selected ? "（当前）" : "";
          const opt = node("option", "", `${item.label || item.id}${suffix}`);
          opt.value = item.id;
          thinkingSelect.append(opt);
        }
      }
      thinkingSelect.value = selectedThinking;
    }
    thinkingSelect.disabled = autoSelected;
    webModelHint.textContent = autoSelected
      ? "自动模型不支持手动设置思考档位，将由 Gemini 根据问题自动调整。"
      : "无头模式下发消息前会自动切换到这里选中的 Gemini 网页模型与思考档位；自动模型没有思考档位。";
  }

  function renderSessions() {
    const records = state.characterSessions || [];
    const limit = Number(state.maxTurnsPerSession ?? 100);
    const next = JSON.stringify({ records, limit });
    if (sessionSnapshot === next) return;
    sessionSnapshot = next;
    sessionList.replaceChildren();
    if (!records.length) {
      sessionList.append(node("p", "detail-desc", "尚无角色会话记录，使用“角色独立会话”对话后会自动创建并记录。"));
      return;
    }
    for (const rec of records) {
      const row = node("div", "gemini-web-session-item");
      const titleText = rec.title || `${rec.characterName || "角色"}${rec.sessionIndex || 1}`;
      const progressText = limit > 0 ? `${rec.turnCount || 0} / ${limit} 轮` : `已聊 ${rec.turnCount || 0} 轮`;
      row.append(node("span", "", titleText), node("strong", "", progressText));
      sessionList.append(row);
    }
  }

  function renderUsage() {
    const usage = state.usage;
    const next = JSON.stringify(usage);
    if (usageSnapshot === next) return;
    usageSnapshot = next;
    usageWindows.replaceChildren();
    if (!usage?.windows?.length) {
      usageWindows.append(
        node("p", "detail-desc", usage ? "服务未返回额度窗口。" : "尚未获取额度，点击右上角“刷新额度”即可同步。")
      );
    }
    for (const [index, item] of (usage?.windows || []).entries()) {
      const row = node("div", "gemini-web-quota-window");
      const rowHeading = node("div", "gemini-web-quota-heading");
      const label = item.label || `额度窗口 ${index + 1}`;
      const remaining = item.usedPercent == null ? null : Math.max(0, Math.min(100, 100 - item.usedPercent));
      rowHeading.append(
        node("span", "", label),
        node("strong", "", remaining == null ? "未提供用量" : `剩余 ${Number(remaining.toFixed(1))}%`)
      );
      row.append(rowHeading);
      if (remaining != null) {
        const meter = node("progress");
        meter.max = 100;
        meter.value = remaining;
        meter.setAttribute("aria-label", `${label}剩余额度`);
        row.append(meter);
      }
      row.append(node("span", "detail-desc", item.resetText ? `${item.resetText} 重置` : "未提供重置时间"));
      usageWindows.append(row);
    }
    const metaParts = [];
    if (usage?.updatedAt) metaParts.push(`最近更新：${dateText(usage.updatedAt)}`);
    metaParts.push("每 5 分钟自动刷新");
    if (usage?.extraUsage) metaParts.push(`额外用量：${usage.extraUsage}`);
    usageUpdated.textContent = metaParts.join(" · ");
    usageUpdated.hidden = !usageUpdated.textContent;
  }

  function render() {
    const conn = state.connection || {};
    const usage = state.usage || null;
    const result = state.operationResult || {};
    const blockingOperation = pending?.operation === "usage" ? null : pending?.operation;

    panel.setAttribute("aria-busy", String(Boolean(pending) || busy));
    title.textContent = state.label;

    const identity = [usage?.email, usage?.plan, conn.currentWebModel].filter(Boolean).join(" · ");
    accountLabel.hidden = !identity;
    accountLabel.textContent = identity;

    if (conn.inputReady) {
      hint.textContent = conn.headless
        ? "Gemini Web 无头后台已登录就绪（无可见窗口），可直接对话或在此切换网页模型。"
        : "Gemini Web 已连接并登录就绪。若不想保留桌面浏览器窗口，可点击下方“后台无头静默运行”。";
    } else if (launchMessage) {
      hint.textContent = launchMessage;
    } else if (conn.checked && conn.message) {
      hint.textContent = conn.message;
    } else if (state.headless) {
      hint.textContent = "已开启后台无头自动拉起：首次需先点“打开可见窗口登录”，登录一次后平时无需手动开浏览器。";
    } else {
      hint.textContent = "首次请先点“打开可见窗口登录”完成 Google 登录；登录完成后可切换为“后台无头静默运行”。";
    }

    const timing = result.operation === "test_connection" && result.elapsedMs != null
      ? `耗时 ${(result.elapsedMs / 1000).toFixed(2)} 秒`
      : "";
    const statusMessage = result.message || (pending ? messages[pending.operation] || "正在连接 Gemini Web…" : "");
    statusEl.textContent = [result.modelId, statusMessage, timing].filter(Boolean).join(" · ");
    statusEl.hidden = !statusEl.textContent || (result.operation === "usage" && result.state === "completed");
    statusEl.classList.toggle("error", result.state === "failed");

    replyEl.textContent = result.reply || "";
    replyEl.hidden = !replyEl.textContent;
    copyDetailsBtn.hidden = result.state !== "failed" && !(result.operation === "test_connection" && result.state === "completed");

    const activeOperation = pending?.operation || result.operation;
    const targetCard = activeOperation === "usage"
      ? usageCard
      : (activeOperation === "sync_web_models" || activeOperation === "switch_web_model")
        ? webModelCard
        : testCard;
    const anchor = targetCard === usageCard
      ? usageWindows
      : targetCard === webModelCard
        ? webModelHint
        : testHint;
    if (feedback.parentElement !== targetCard) {
      targetCard.insertBefore(feedback, anchor);
    }
    feedback.hidden = statusEl.hidden && replyEl.hidden && copyDetailsBtn.hidden;

    launchVisibleBtn.className = state.headless ? "secondary-button" : "primary-button";
    launchHeadlessBtn.className = state.headless ? "primary-button" : "secondary-button";
    launchVisibleBtn.disabled = busy || Boolean(blockingOperation);
    launchHeadlessBtn.disabled = busy || Boolean(blockingOperation);
    checkBtn.textContent = pending?.operation === "check_status" ? "取消检查" : "检查连接状态";
    checkBtn.disabled = busy || Boolean(blockingOperation && blockingOperation !== "check_status");
    syncWebModelsBtn.textContent = pending?.operation === "sync_web_models" ? "取消同步" : "同步网页模型";
    syncWebModelsBtn.disabled = busy || Boolean(blockingOperation && blockingOperation !== "sync_web_models");
    applyWebModelBtn.textContent = pending?.operation === "switch_web_model" ? "取消切换" : "立即切换";
    applyWebModelBtn.disabled = busy || Boolean(blockingOperation && blockingOperation !== "switch_web_model");
    refreshUsageBtn.textContent = pending?.operation === "usage" ? "取消刷新" : "刷新额度";
    refreshUsageBtn.disabled = busy || Boolean(blockingOperation);
    testBtn.textContent = pending?.operation === "test_connection" ? "取消测试" : "测试模型";
    testBtn.disabled = busy || !(state.models || []).length || Boolean(blockingOperation && blockingOperation !== "test_connection");
    removeBtn.disabled = busy;

    const nextModels = JSON.stringify(state.models || []);
    if (modelSnapshot !== nextModels) {
      modelSnapshot = nextModels;
      const selected = testModel.value;
      testModel.replaceChildren();
      for (const model of state.models || []) {
        const option = node("option", "", model.label || model.modelId);
        option.value = model.modelId;
        testModel.append(option);
      }
      if (!(state.models || []).length) {
        testModel.append(node("option", "", "暂无可用模型"));
      }
      testModel.value = (state.models || []).some(m => m.modelId === selected)
        ? selected
        : (state.models?.[0]?.modelId || "");
    }
    testModel.disabled = !(state.models || []).length;
    renderWebModels();
    renderSessions();
    refreshSelect(browserSelect);
    refreshSelect(modeSelect);
    refreshSelect(webModelSelect);
    refreshSelect(thinkingSelect);
    refreshSelect(testModel);
    renderUsage();
  }

  async function mutate(id) {
    if (pending) void cancel().catch(report);
    const ticket = ++revision;
    busy = true;
    render();
    try {
      const result = await invoke(id);
      if (current() && ticket === revision) apply(result);
    } finally {
      busy = false;
      if (current()) render();
    }
  }

  async function cancel() {
    closeSelects(panel);
    const previous = pending;
    pending = null;
    revision++;
    state = { ...state, operationResult: {} };
    if (current()) render();
    if (previous) await invoke("cancel", previous);
  }

  async function start(operation, values = {}) {
    if (busy || (pending && pending.operation !== "usage")) return;
    if (pending) void cancel().catch(report);
    const request = {
      ...values,
      cdpUrl: cdpInput.value.trim(),
      browser: browserSelect.value,
      headless: modeSelect.value === "headless",
      operation,
      requestId: window.crypto.randomUUID(),
    };
    pending = request;
    const ticket = ++revision;
    let terminal = false;
    let checkReady = false;
    copyDetailsBtn.textContent = "复制详情";
    state = { ...state, operationResult: { operation, message: messages[operation] || "正在执行…" } };
    render();
    try {
      let result = await invoke("start", request);
      while (current() && ticket === revision) {
        apply(result);
        const value = state.operationResult;
        if (value?.requestId === request.requestId) {
          terminal = ["failed", "completed", "cancelled"].includes(value.state);
          checkReady = operation === "check_status" && value.state === "completed";
          if (terminal) break;
        }
        await new Promise(resolve => window.setTimeout(resolve, 250));
        if (!current() || ticket !== revision) return;
        result = await invoke("status", request);
      }
    } catch (error) {
      if (current() && ticket === revision) {
        state = { ...state, operationResult: { operation, state: "failed", message: error.message } };
      }
    } finally {
      if (pending === request) {
        pending = null;
        if (current()) render();
        if (!terminal) await invoke("cancel", request).catch(report);
        if (checkReady && current() && ticket === revision) {
          if (!(state.webModels || []).length) {
            await start("sync_web_models");
          } else if (!state.usage) {
            await start("usage");
          }
        }
      }
    }
  }

  const USAGE_STALE_SECONDS = 300;
  const autoPollTimer = window.setInterval(() => {
    if (!current() || busy || pending) return;
    void invoke("status").then(result => {
      if (current() && !busy && !pending) apply(result);
    }).catch(() => {});
  }, 30000);

  render();
  return {
    element: panel,
    cancel,
    value: () => state,
    update(value) {
      if (nameInput.value === state.label) nameInput.value = value.label;
      if (cdpInput.value === state.cdpUrl) cdpInput.value = value.cdpUrl;
      if (browserSelect.value === state.browser) browserSelect.value = value.browser;
      if (modeSelect.value === (state.headless ? "headless" : "visible")) {
        modeSelect.value = value.headless ? "headless" : "visible";
      }
      if (maxTurnsInput.value === String(state.maxTurnsPerSession ?? 100)) {
        maxTurnsInput.value = String(value.maxTurnsPerSession ?? 100);
      }
      state = value;
      render();
    },
    async select() {
      const ticket = ++revision;
      const result = await invoke("status");
      if (current() && ticket === revision) {
        apply(result);
        const updatedAt = Number(state.usage?.updatedAt || 0);
        const stale = !updatedAt || (Date.now() / 1000 - updatedAt) >= USAGE_STALE_SECONDS;
        if (stale && !pending) {
          await start("usage");
        }
      }
    },
    dispose() {
      disposed = true;
      window.clearInterval(autoPollTimer);
      void cancel().catch(report);
      panel.remove();
    },
  };
}
