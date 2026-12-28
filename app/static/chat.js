// 私聊页：输入框、回车发送、自动出现新消息。整页打开和站内切页后都会调用 startChat。
(function () {
  const BUSY_WAIT = 4000; // 正在聊时，每隔几毫秒问一次有没有新消息
  const IDLE_WAIT = 15000; // 两分钟没动静就放慢
  const IDLE_AFTER = 120000;
  const MAX_WAIT = 60000; // 连不上时逐渐放慢，最多等这么久

  let current = null;
  let lastActive = Date.now();

  function nearBottom(log) {
    return log.scrollHeight - log.scrollTop - log.clientHeight < 80;
  }

  function bindForm(layout) {
    const form = layout.querySelector(".chat-form");
    if (!form) return;
    const box = form.querySelector("textarea");
    const send = form.querySelector("button");
    box.addEventListener("input", function () {
      box.style.height = "auto";
      box.style.height = box.scrollHeight + "px";
    });
    // 电脑上回车发送，Shift+回车换行；手机键盘的回车仍是换行。选拼音时的回车不算。
    box.addEventListener("keydown", function (event) {
      if (event.key !== "Enter" || event.shiftKey || event.isComposing || event.keyCode === 229) return;
      if (!window.matchMedia("(hover: hover) and (pointer: fine)").matches) return;
      event.preventDefault();
      if (box.value.trim() && !send.disabled) form.requestSubmit();
    });
    // 发送中先锁住按钮，避免连按发出两条。
    form.addEventListener("submit", function () { send.disabled = true; });
  }

  function sending(layout) {
    const send = layout.querySelector(".chat-form button");
    return !!(send && send.disabled);
  }

  // 只把多出来的消息接在后面，已有的不动，选中的文字和滚动位置都还在。
  function addMessages(layout, fresh) {
    const log = layout.querySelector(".chat-log");
    const next = fresh.querySelector(".chat-log");
    if (!log || !next) return;
    const stick = nearBottom(log);
    const said = log.querySelectorAll(".say");
    const last = said.length ? said[said.length - 1].dataset.id : "";
    const from = last ? next.querySelector('.say[data-id="' + last + '"]') : null;
    let incoming = false;
    if (from) {
      while (from.nextElementSibling) {
        const node = from.nextElementSibling;
        if (node.classList.contains("say")) {
          node.classList.add("is-new");
          if (!node.classList.contains("mine")) incoming = true;
        }
        log.appendChild(node);
      }
    } else {
      incoming = !!next.querySelector(".say:not(.mine)");
      log.innerHTML = next.innerHTML;
    }
    if (stick) log.scrollTop = log.scrollHeight;
    else if (incoming) layout.querySelector(".chat-more").hidden = false;
  }

  function patch(layout, fresh) {
    addMessages(layout, fresh);
    const list = layout.querySelector(".chat-list");
    const nextList = fresh.querySelector(".chat-list");
    if (list.innerHTML !== nextList.innerHTML) list.innerHTML = nextList.innerHTML;
    // 对方回复后，“等对方回复”的提示要换成输入框。反过来不换，免得丢掉正在写的字。
    const note = layout.querySelector(".chat-note");
    const form = fresh.querySelector(".chat-form");
    if (note && form) {
      note.replaceWith(form);
      bindForm(layout);
    }
    layout.dataset.latest = fresh.dataset.latest;
  }

  function watch(layout) {
    const peer = layout.dataset.peer;
    let timer = 0;
    let fails = 0;
    let asking = false;

    function alive() { return current === layout && layout.isConnected; }

    function later() {
      window.clearTimeout(timer);
      if (!alive()) return;
      const calm = Date.now() - lastActive > IDLE_AFTER ? IDLE_WAIT : BUSY_WAIT;
      timer = window.setTimeout(look, Math.min(MAX_WAIT, calm * Math.pow(2, fails)));
    }

    async function look() {
      if (!alive() || asking) return;
      // 标签页在后台时不问，切回来马上问一次。
      if (document.hidden) return;
      asking = true;
      try {
        const res = await fetch("/api/chat/latest", { credentials: "same-origin", cache: "no-store" });
        if (res.status === 401) return stop();
        if (!res.ok) throw new Error("chat");
        const now = await res.json();
        if (alive() && !sending(layout) && String(now.latest) !== layout.dataset.latest) {
          const page = await fetch(peer ? "/chat/" + peer : "/chat", { credentials: "same-origin", cache: "no-store" });
          if (!page.ok) throw new Error("chat");
          const doc = new DOMParser().parseFromString(await page.text(), "text/html");
          const fresh = doc.querySelector(".chat-layout");
          if (!fresh) return stop();
          if (alive() && !sending(layout)) {
            patch(layout, fresh);
            lastActive = Date.now();
          }
        }
        fails = 0;
      } catch (err) {
        fails = Math.min(fails + 1, 4);
      } finally {
        asking = false;
        later();
      }
    }

    function stop() {
      if (current === layout) current = null;
    }

    layout.lookNow = look;
    later();
  }

  window.startChat = function () {
    const layout = document.querySelector(".chat-layout");
    if (!layout || layout === current) return;
    current = layout;
    lastActive = Date.now();
    const log = layout.querySelector(".chat-log");
    const more = layout.querySelector(".chat-more");
    if (log) {
      log.scrollTop = log.scrollHeight;
      log.addEventListener("scroll", function () {
        if (nearBottom(log)) more.hidden = true;
      }, { passive: true });
      more.addEventListener("click", function () {
        log.scrollTop = log.scrollHeight;
        more.hidden = true;
      });
    }
    bindForm(layout);
    watch(layout);
  };

  ["keydown", "pointerdown"].forEach(function (name) {
    document.addEventListener(name, function () { lastActive = Date.now(); }, { passive: true });
  });
  document.addEventListener("visibilitychange", function () {
    if (!document.hidden && current) {
      lastActive = Date.now();
      current.lookNow();
    }
  });
  // 从别的网页按返回回来时，解开发送按钮。
  window.addEventListener("pageshow", function (event) {
    if (!event.persisted) return;
    const send = document.querySelector(".chat-form button");
    if (send) send.disabled = false;
    if (current) current.lookNow();
  });

  window.startChat();
})();
