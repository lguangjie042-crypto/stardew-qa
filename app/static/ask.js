(function () {
  const DRAFT_KEY = "stardew-ask-draft";
  const CHAT_KEY = "stardew-ask-chat"; // 只存在这个标签页里，关掉就没了
  const KEEP_TURNS = 20;
  let busy = false;
  let active = null;
  let reply = null; // 正在写的那条回答
  let follow = true; // 用户自己滚动后，就不再跟着新内容滚

  const MODE_LABELS = {
    langchain: "由本地模型整理",
    ollama: "由本地模型整理",
    cloud: "由 AI 根据 Wiki 资料整理",
    llm: "由在线模型整理",
    wiki: "直接查自 Wiki，没有用 AI",
    off: "小谷提示",
  };

  function escapeHtml(text) {
    return String(text || "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;");
  }

  function questionBox() {
    return document.getElementById("question");
  }

  function resultBox() {
    return reply;
  }

  function logBox() {
    return document.getElementById("ask-log");
  }

  function cancelBtn() {
    return document.getElementById("ask-cancel");
  }

  function statusBox() {
    return document.getElementById("ask-status");
  }

  function submitBtn(form) {
    return form ? form.querySelector('button[type="submit"]') : null;
  }

  /* ---------- 小谷就绪状态灯 ---------- */

  function primeStatusBox() {
    const box = statusBox();
    if (box && !box.textContent) {
      box.className = "ask-status";
      box.textContent = "检测中…";
      box.title = "正在检查小谷能不能用";
    }
  }

  function renderStatus(status) {
    const box = statusBox();
    if (!box) return;
    if (!status) return;
    // 检索用的是网站自己的 Wiki 库，所以只看写答案的模型能不能用。
    if (status.quota_out) {
      box.className = "ask-status warming";
      box.textContent = "模型额度用完了，还能查资料";
      box.title = "本站不盈利，要等额度补上，AI 才能继续回答";
    } else if (status.chat_ready) {
      box.className = "ask-status ready";
      box.textContent = "小谷就绪";
      box.title = "可以提问";
    } else {
      box.className = "ask-status offline";
      box.textContent = "小谷暂时不在";
      box.title = "写答案的模型没有连上";
    }
  }

  async function fetchStatus() {
    primeStatusBox();
    try {
      const response = await fetch("/api/ask/status", { credentials: "same-origin" });
      if (!response.ok) return;
      const status = await response.json();
      renderStatus(status);
    } catch (_) {}
  }

  /* ---------- 草稿与多轮历史 ---------- */

  function restoreDraft() {
    const box = questionBox();
    if (!box || box.value.trim()) return;
    try {
      const draft = sessionStorage.getItem(DRAFT_KEY);
      if (draft) box.value = draft;
    } catch (_) {}
  }

  function clearDraft() {
    try {
      sessionStorage.removeItem(DRAFT_KEY);
    } catch (_) {}
  }

  function loadTurns() {
    try {
      const raw = JSON.parse(sessionStorage.getItem(CHAT_KEY) || "[]");
      return Array.isArray(raw) ? raw : [];
    } catch (_) {
      return [];
    }
  }

  function saveTurn(question, answer, mode, sources) {
    if (!question || !answer) return;
    const turn = { q: question, a: String(answer), mode: mode || "", sources: sources || [] };
    if (reply) reply.askTurn = turn; // 点「有帮助」时用
    try {
      sessionStorage.setItem(CHAT_KEY, JSON.stringify(loadTurns().concat(turn).slice(-KEEP_TURNS)));
    } catch (_) {}
  }

  /* ---------- 对话记录 ---------- */

  function showChat(on) {
    const log = logBox();
    if (log) log.hidden = !on;
    const samples = document.getElementById("ask-samples");
    if (samples) samples.hidden = on;
    const fresh = document.getElementById("ask-new");
    if (fresh) fresh.hidden = !on;
  }

  // 新的一问一答排在最下面，返回放回答的那一格。
  function addTurn(question) {
    const turn = document.createElement("div");
    turn.className = "ask-turn";
    turn.innerHTML =
      '<p class="ask-mine"></p><div class="ask-reply"><img src="/static/pumpkin.png?v=2" alt="小谷"><div class="result"></div></div>';
    turn.querySelector(".ask-mine").textContent = question;
    logBox().appendChild(turn);
    showChat(true);
    return turn.querySelector(".result");
  }

  // 短回答滚到底，长回答停在问题那一行，从头读起。
  function scrollToReply() {
    const log = logBox();
    if (!follow || !log || !reply || !log.contains(reply)) return;
    const turn = reply.closest(".ask-turn");
    log.scrollTop += turn.getBoundingClientRect().top - log.getBoundingClientRect().top - 4;
  }

  function restoreChat() {
    const log = logBox();
    if (!log || log.childElementCount) return;
    const turns = loadTurns();
    showChat(turns.length > 0);
    turns.forEach(function (turn) {
      reply = addTurn(turn.q);
      reply.innerHTML = resultHtml(turn.a, turn.mode, turn.sources);
      reply.askTurn = turn;
    });
    follow = true;
    scrollToReply();
  }

  /* ---------- 忙碌状态与加载动画 ---------- */

  // 回答时，发送按钮换成停止按钮。
  function showBusy() {
    const btn = submitBtn(document.getElementById("ask-form"));
    if (btn) btn.hidden = busy;
    const cancel = cancelBtn();
    if (cancel) cancel.disabled = !busy;
    const fresh = document.getElementById("ask-new");
    if (fresh) fresh.disabled = busy;
  }

  function renderLoading(text) {
    const result = resultBox();
    if (!result) return;
    result.innerHTML =
      '<div class="loading-box">' +
      '<span class="loading-dots" aria-hidden="true"></span>' +
      '<p class="loading-text">' + escapeHtml(text || "小谷正在根据你的问题思考…") + "</p>" +
      "</div>";
    scrollToReply();
  }

  function setLoadingText(text) {
    const result = resultBox();
    if (!result) return;
    const el = result.querySelector(".loading-text");
    if (el) el.textContent = text || "";
  }

  function showError(text) {
    const result = resultBox();
    if (!result) return;
    result.innerHTML = '<p class="error">' + escapeHtml(text) + "</p>";
    result.failed = true;
    scrollToReply();
  }

  /* ---------- 渲染答案 ---------- */

  function modeLineHtml(mode, sources) {
    const label = MODE_LABELS[mode] || "来自 Wiki 资料";
    const count = (sources || []).length;
    let suffix = "";
    if (mode !== "off") {
      suffix = count > 0 ? " · 依据 " + count + " 条 Wiki 资料" : " · 未命中具体资料";
    }
    return '<p class="mode-line">' + escapeHtml(label + suffix) + "</p>";
  }

  function answerHtml(text) {
    return String(text || "")
      .split("\n")
      .filter(function (line) {
        return line.trim();
      })
      .map(function (line) {
        return "<p>" + escapeHtml(line) + "</p>";
      })
      .join("");
  }

  function sourcesHtml(sources) {
    const list = sources || [];
    if (!list.length) return "";
    const links = list
      .map(function (s) {
        return '<li><a href="/wiki/' + s.pageid + '">' + escapeHtml(s.title) + "</a></li>";
      })
      .join("");
    return '<div class="sources"><strong>参考资料</strong><ul>' + links + "</ul></div>";
  }

  function disclaimerHtml(mode) {
    if (mode === "off" || mode === "wiki") return ""; // 出错提示和直接查到的答案不是 AI 写的
    return '<p class="ask-disclaimer">本文字由AI生成，请注意辨别真伪。</p>';
  }

  function extrasHtml() {
    return (
      '<div class="ask-feedback"><span>这个回答有帮助吗？</span>' +
      '<button type="button" class="ask-fb-btn" data-helpful="1">有帮助</button>' +
      '<button type="button" class="ask-fb-btn" data-helpful="0">没帮助</button>' +
      "</div>"
    );
  }

  function renderSkeleton(mode, sources) {
    const result = resultBox();
    if (!result) return;
    result.innerHTML = modeLineHtml(mode, sources) + '<div class="answer"></div>' + sourcesHtml(sources);
  }

  function setAnswerText(text, streaming, mode) {
    const result = resultBox();
    if (!result) return;
    const el = result.querySelector(".answer");
    if (!el) return;
    el.innerHTML =
      answerHtml(text) +
      (streaming ? '<span class="stream-caret"></span>' : disclaimerHtml(mode));
    scrollToReply();
  }

  function resultHtml(text, mode, sources) {
    return (
      modeLineHtml(mode, sources) +
      '<div class="answer">' +
      answerHtml(text) +
      disclaimerHtml(mode) +
      "</div>" +
      sourcesHtml(mode === "off" ? [] : sources) +
      (mode === "off" ? "" : extrasHtml())
    );
  }

  function finalize(question, raw, mode, sources) {
    const result = resultBox();
    if (!result) return;
    if (!raw || !raw.trim()) raw = "小谷这次没能生成回答，换个问法再试一次。";
    result.innerHTML = resultHtml(raw, mode, sources);
    saveTurn(question, raw, mode, sources);
    scrollToReply();
  }

  function renderResultJson(question, data) {
    if (!data || !data.answer) showError("提问失败，请再试一次。");
    else finalize(question, data.answer, data.mode || "wiki", data.sources || []);
  }

  /* ---------- 流式提问 ---------- */

  async function askJson(question, signal) {
    const response = await fetch("/api/ask", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ question: question }),
      credentials: "same-origin",
      signal: signal,
    });
    let data = {};
    try {
      data = await response.json();
    } catch (_) {
      data = {};
    }
    if (!response.ok) {
      return { error: data.detail || "提问失败，请再试一次。" };
    }
    return { data: data };
  }

  async function askStream(question, signal) {
    const response = await fetch("/api/ask/stream", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ question: question }),
      credentials: "same-origin",
      signal: signal,
    });
    const ctype = response.headers.get("content-type") || "";
    if (!response.ok || ctype.indexOf("text/event-stream") < 0) {
      // 服务器不支持流式（或出错）：回退到 JSON 接口。
      if (response.ok) {
        const json = await askJson(question, signal);
        if (json.error) showError(json.error);
        else renderResultJson(question, json.data);
        return;
      }
      let detail = "";
      try {
        const data = await response.json();
        detail = data.detail || "";
      } catch (_) {}
      showError(detail || "提问失败，请再试一次。");
      return;
    }

    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    let skeleton = false;
    let raw = "";
    let mode = "wiki";
    let sources = [];
    let finished = false;

    function ensureSkeleton() {
      if (!skeleton) {
        renderSkeleton(mode, sources);
        skeleton = true;
      }
    }

    function handleEvent(event) {
      if (!event || !event.kind) return;
      if (event.kind === "status") {
        setLoadingText(event.text || "");
        return;
      }
      if (event.kind === "meta") {
        mode = event.mode || mode;
        sources = event.sources || sources;
        renderSkeleton(mode, sources);
        skeleton = true;
        return;
      }
      if (event.kind === "delta") {
        ensureSkeleton();
        raw += event.text || "";
        setAnswerText(raw, true);
        return;
      }
      if (event.kind === "replace") {
        raw = event.text || "";
        if (event.mode) mode = event.mode;
        if (event.sources) sources = event.sources;
        renderSkeleton(mode, sources);
        skeleton = true;
        setAnswerText(raw, true);
        return;
      }
      if (event.kind === "done") {
        if (event.sources) sources = event.sources;
        finalize(question, raw, mode, sources);
        finished = true;
        return;
      }
      if (event.kind === "error") {
        showError(event.message || "回答生成中断，请再问一次。");
        finished = true;
      }
    }

    function pump(frame) {
      frame.split("\n").forEach(function (line) {
        if (line.indexOf("data: ") !== 0) return;
        try {
          handleEvent(JSON.parse(line.slice(6)));
        } catch (_) {}
      });
    }

    while (true) {
      const chunk = await reader.read();
      if (chunk.done) break;
      buffer += decoder.decode(chunk.value, { stream: true });
      let cut;
      while ((cut = buffer.indexOf("\n\n")) >= 0) {
        const frame = buffer.slice(0, cut);
        buffer = buffer.slice(cut + 2);
        pump(frame);
      }
    }
    if (!finished) {
      // 流意外结束：有文本就按最终答案收尾，否则报错。
      if (raw.trim()) finalize(question, raw, mode, sources);
      else showError("回答生成中断，请再问一次。");
    }
  }

  /* ---------- 反馈 ---------- */

  function sendFeedback(helpful, btn) {
    const result = btn.closest(".result");
    const turn = result && result.askTurn;
    if (!turn) return;
    const row = btn.closest(".ask-feedback");
    if (row) row.innerHTML = '<span class="muted">感谢反馈！</span>';
    fetch("/api/ask/feedback", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        question: turn.q,
        answer: turn.a.slice(0, 6000),
        mode: turn.mode,
        helpful: helpful,
      }),
      credentials: "same-origin",
    }).catch(function () {});
  }

  /* ---------- 事件绑定（全部用委托，软导航换页后依然有效） ---------- */

  document.addEventListener("click", function (event) {
    const cancel = event.target.closest("#ask-cancel");
    if (cancel) {
      if (active) {
        try {
          active.abort();
        } catch (_) {}
      }
      return;
    }
    if (event.target.closest("#ask-new")) {
      if (busy) return;
      try {
        sessionStorage.removeItem(CHAT_KEY);
      } catch (_) {}
      reply = null;
      logBox().textContent = "";
      showChat(false);
      questionBox().focus();
      return;
    }
    const fb = event.target.closest(".ask-fb-btn");
    if (fb && !fb.disabled) {
      sendFeedback(fb.getAttribute("data-helpful") === "1", fb);
      return;
    }
    const chip = event.target.closest(".ask-chip");
    if (chip) {
      const q = chip.getAttribute("data-question");
      if (!q) return;
      const box = questionBox();
      const form = document.getElementById("ask-form");
      if (!box || !form) return;
      if (busy) return;
      box.value = q;
      form.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
    }
  });

  document.addEventListener("input", function (event) {
    if (event.target && event.target.id === "question") {
      try {
        sessionStorage.setItem(DRAFT_KEY, event.target.value);
      } catch (_) {}
    }
  });

  // 电脑上按 Enter 发送，Shift+Enter 换行。输入法选字时的 Enter 不算；手机键盘的回车照常换行。
  document.addEventListener("keydown", function (event) {
    if (event.key !== "Enter" || !event.target || event.target.id !== "question") return;
    if (event.shiftKey || event.isComposing || event.keyCode === 229) return;
    if (window.matchMedia("(hover: none) and (pointer: coarse)").matches) return;
    event.preventDefault();
    if (!busy && event.target.value.trim()) event.target.form.requestSubmit();
  });

  ["wheel", "touchmove"].forEach(function (kind) {
    document.addEventListener(
      kind,
      function (event) {
        if (event.target.closest && event.target.closest("#ask-log")) follow = false;
      },
      { passive: true }
    );
  });

  document.addEventListener(
    "submit",
    async function (event) {
      const form = event.target;
      if (!(form instanceof HTMLFormElement) || form.id !== "ask-form") return;
      event.preventDefault();
      event.stopPropagation();

      const box = questionBox();
      if (!box || !logBox()) return;

      const question = box.value.trim();
      if (!question) return;
      if (busy) return;

      box.value = "";
      clearDraft();
      follow = true;
      reply = addTurn(question);
      const mine = reply;

      if (active) {
        try {
          active.abort();
        } catch (_) {}
      }
      active = typeof AbortController !== "undefined" ? new AbortController() : null;
      const timer =
        active &&
        setTimeout(function () {
          try {
            active.abort();
          } catch (_) {}
        }, 180000);

      busy = true;
      showBusy();
      renderLoading("小谷正在 Wiki 里检索相关资料…");

      try {
        await askStream(question, active ? active.signal : undefined);
      } catch (err) {
        if (err && err.name === "AbortError") {
          showError("这次提问已取消或超时，请再问一次。");
        } else {
          showError("提问失败，请再试一次。");
        }
      } finally {
        if (timer) clearTimeout(timer);
        active = null;
        busy = false;
        showBusy();
        fetchStatus(); // 额度可能刚用完，也可能刚补上
        const now = questionBox();
        // 没答成就把问题放回输入框，不用重打。
        if (mine.failed && now && !now.value.trim()) now.value = question;
        // 中途去过别的页面，回来的是新的一页，补上这次的回答。
        if (!mine.isConnected && logBox()) {
          logBox().textContent = "";
          restoreChat();
        }
      }
    },
    true
  );

  /* ---------- 初始化与软导航 ---------- */

  restoreDraft();
  restoreChat();
  primeStatusBox();
  fetchStatus();

  const main = document.querySelector("main.wrap");
  if (main && typeof MutationObserver !== "undefined") {
    const observer = new MutationObserver(function () {
      restoreDraft();
      if (!busy) restoreChat();
      fetchStatus();
      showBusy();
    });
    observer.observe(main, { childList: true });
  }
})();
