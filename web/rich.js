"use strict";
// No HTML in messages. Never let Markdown initiate network or filesystem requests.
const md = window.markdownit({
  html: false,
  breaks: true,
  linkify: true,
  typographer: false,
});
if (window.cjk?.default) md.use(cjk.default);
md.renderer.rules.image = (tokens, i, opts, env) => {
  const t = tokens[i],
    id =
      env.photos.push({ target: t.attrGet("src"), alt: t.content || "图片" }) -
      1;
  return `<span data-picture="${id}"></span>`;
};
md.inline.ruler.before("escape", "formula", (s, silent) => {
  const delim = ["$$", "\\[", "\\(", "$"].find((x) =>
    s.src.startsWith(x, s.pos),
  );
  if (!delim) return false;
  const end = { "\\[": "\\]", "\\(": "\\)" }[delim] || delim;
  const start = s.pos + delim.length;
  if (delim === "$" && /\s/.test(s.src[start])) return false;
  let stop = s.src.indexOf(end, start);
  while (stop >= 0 && s.src[stop - 1] === "\\")
    stop = s.src.indexOf(end, stop + end.length);
  if (
    stop <= start ||
    stop >= s.posMax ||
    (delim === "$" && /\s/.test(s.src[stop - 1]))
  )
    return false;
  if (!silent) {
    const t = s.push("formula", "", 0);
    t.content = s.src.slice(start, stop);
    t.block = delim === "$$" || delim === "\\[";
  }
  s.pos = stop + end.length;
  return true;
});
md.renderer.rules.formula = (tokens, i, opts, env) =>
  `<span data-formula="${env.math.push(tokens[i]) - 1}"></span>`;
function decoded(s) {
  try {
    return decodeURIComponent(s);
  } catch {
    return s;
  }
}
function localTarget(target, encoded = true) {
  if (
    !target ||
    target.length > 4096 ||
    /^(?:[a-z][\w+.-]*:|\/\/|[?#])/i.test(target)
  )
    return null;
  const location = target.match(
    /(?:#L(\d+)(?:C\d+)?(?:-L?\d+)?|:(\d+)(?::\d+)?)$/i,
  );
  const raw = location ? target.slice(0, location.index) : target;
  const path = encoded ? decoded(raw) : raw;
  if (!path || /[\x00-\x1f\\]|^\/\//.test(path) || path.endsWith("/"))
    return null;
  return { path, line: Number(location?.[1] || location?.[2]) || 0 };
}
function fileLink(label, target, openFile = openChatFile) {
  const btn = el("button", label || target.path.split("/").pop(), "fileLink");
  btn.type = "button";
  btn.title = target.path;
  btn.setAttribute("aria-haspopup", "dialog");
  btn.onclick = () => openFile(target);
  return btn;
}
function photo({ src, alt, target, openFile = openChatFile }) {
  const btn = el("button", "", "photo");
  btn.type = "button";
  const local = localTarget(target);
  const valid = /^\/picture\/[a-f0-9]{40}$/.test(src);
  function missing() {
    btn.classList.add("missing");
    if (local) {
      btn.replaceChildren(
        icon("files"),
        el("span", "打开原图 · " + (alt || "图片")),
      );
      btn.onclick = () => openFile(local);
    } else if (valid) {
      btn.replaceChildren(
        icon("refresh-cw"),
        el("span", "图片加载失败，点击重试"),
      );
      btn.onclick = () => load(true);
    } else {
      btn.replaceChildren(el("span", (alt || "图片") + " · 未提供可用图源"));
      btn.disabled = true;
    }
  }
  function load(retry) {
    const img = el("img");
    img.alt = alt || "图片";
    img.loading = retry ? "eager" : "lazy";
    img.decoding = "async";
    img.onerror = () => {
      if (!navigator.onLine || disconnected) {
        img.dataset.retry = "yes";
      } else if (!retry) {
        setTimeout(() => {
          if (btn.isConnected) load(true);
        }, 900);
      } else missing();
    };
    img.src = retry ? src + "?retry=" + Date.now() : src;
    btn.classList.remove("missing");
    btn.replaceChildren(img);
    btn.onclick = () => {
      if (img.naturalWidth) zoomPhoto(img);
    };
  }
  if (valid) load(false);
  else missing();
  return btn;
}
// The formula library is the largest script. Ordinary conversations don't need it.
let mathLoading;
function renderFormula(slot, t) {
  slot.className = t.block ? "formula block" : "formula";
  slot.textContent = t.content;
  const render = () => {
    try {
      window.katex.render(t.content, slot, {
        displayMode: t.block,
        output: "mathml",
        trust: false,
        strict: "ignore",
        maxExpand: 500,
        maxSize: 20,
      });
    } catch {
      slot.textContent = t.content;
    }
  };
  if (window.katex) return render();
  if (!mathLoading) {
    mathLoading = new Promise((resolve, reject) => {
      const script = document.createElement("script");
      script.src = "/katex.min.js";
      script.onload = resolve;
      script.onerror = reject;
      document.head.append(script);
    }).finally(() => {
      mathLoading = null;
    });
  }
  mathLoading.then(
    () => {
      if (slot.isConnected) render();
    },
    () => {},
  );
}
// A source line can belong to several nested blocks. Mark the innermost one
// without adding any text to the Markdown (especially inside fenced code).
function renderMarkdown(text, env, line) {
  if (!line) return md.render(text, env);
  const tokens = md.parse(text, env);
  // Blank source lines have no DOM node. Prefer the next visible block.
  const blocks = tokens.filter((t) => t.map && t.type !== "inline" && !t.hidden);
  const match = blocks.findLast((t) => t.map[0] < line && line <= t.map[1]) ||
    blocks.find((t) => t.map[0] >= line) || blocks.at(-1);
  if (match) match.attrSet("data-source-line", String(line));
  return md.renderer.render(tokens, md.options, env);
}
function rich(item, file) {
  const env = { photos: [], math: [] };
  const body = el("div", "", "rich");
  // Desktop links sometimes use literal spaces instead of angle-bracket destinations.
  const text = file ? item.text : item.text
    .replace(/(\]\(<?)file:\/\/(?=\/(?!\/))/gi, "$1")
    .replace(
      /(\]\()((?:\/|~\/|\.\.?\/)[^\n)<>]* [^\n)<>]*)(\))/g,
      (_, open, path, close) => open + "<" + path + ">" + close,
    );
  const fragment = DOMPurify.sanitize(renderMarkdown(text, env, file?.line), {
    RETURN_DOM_FRAGMENT: true,
    ALLOWED_TAGS: [
      "p",
      "br",
      "em",
      "strong",
      "s",
      "code",
      "pre",
      "a",
      "blockquote",
      "hr",
      "h1",
      "h2",
      "h3",
      "h4",
      "h5",
      "h6",
      "ul",
      "li",
      "ol",
      "table",
      "thead",
      "tbody",
      "tr",
      "th",
      "td",
      "span",
    ],
    ALLOWED_ATTR: [
      "href",
      "title",
      "start",
      "class",
      "data-picture",
      "data-formula",
      "data-source-line",
    ],
    ALLOW_DATA_ATTR: false,
  });
  body.append(fragment);
  for (const slot of body.querySelectorAll("[data-picture]")) {
    const { target, alt } = env.photos[+slot.dataset.picture];
    const src = item.refs?.[target] || item.refs?.[decoded(target)];
    slot.replaceWith(photo({ src, alt, target, openFile: file?.openFile }));
  }
  for (const slot of body.querySelectorAll("[data-formula]")) {
    const t = env.math[+slot.dataset.formula];
    renderFormula(slot, t);
  }
  for (const a of body.querySelectorAll("a")) {
    const target = a.getAttribute("href") || "";
    if (/^https?:\/\//i.test(target)) {
      a.rel = "noopener noreferrer";
      if (!android) a.target = "_blank";
    } else if (file && target.startsWith("#")) {
      a.onclick = (event) => {
        event.preventDefault();
        file.jump(decoded(target.slice(1)));
      };
    } else {
      const local = localTarget(target);
      if (local && !a.querySelector(".photo"))
        a.replaceWith(fileLink(a.textContent, local, file?.openFile));
      else a.replaceWith(...a.childNodes);
    }
  }
  for (const code of body.querySelectorAll("code")) {
    if (code.closest("pre, a, button")) continue;
    const path = code.textContent;
    if (
      !/^(?:\/|~\/|\.\.?\/|[\w.-]+\/).+\.[\w-]+(?:(?:#L|:)\d+(?::\d+)?)?$/.test(
        path,
      )
    )
      continue;
    const target = localTarget(path, false);
    if (target) code.replaceChildren(fileLink(path, target, file?.openFile));
  }
  for (const table of body.querySelectorAll("table")) {
    const scroll = el("div", "", "tableScroll");
    table.replaceWith(scroll);
    scroll.append(table);
  }
  for (const pre of body.querySelectorAll("pre")) {
    const wrap = el("div", "", "codeBox"),
      top = el("div", "", "line"),
      copy = el("button", "复制");
    const lang =
      pre.firstElementChild?.className.replace(/^language-/, "") || "代码";
    copy.prepend(icon("copy"));
    copy.onclick = async () => {
      try {
        await navigator.clipboard.writeText(pre.textContent);
        if (file) {
          copy.replaceChildren(icon("check"), "已复制");
          setTimeout(() => copy.replaceChildren(icon("copy"), "复制"), 1800);
        } else notify("已复制代码");
      } catch {
        if (file) copy.textContent = "请长按代码复制";
        else notify("请长按代码复制");
      }
    };
    top.append(el("span", lang), copy);
    pre.replaceWith(wrap);
    wrap.append(top, pre);
  }
  return body;
}
function renderItem(item) {
  if (item.kind === "turnProcess") {
    const group = el("details", "", "turnProcess"),
      heading = el("summary", "思考过程");
    heading.prepend(icon("brain"));
    heading.append(
      el("small", `${item.count ?? item.items.length} 项`),
      icon("chevron-down"),
    );
    group.append(heading);
    const id = current?.id;
    let loading = false;
    const expand = async () => {
      if (!group.open || loading || !group.isConnected || id !== current?.id) return;
      loading = true;
      const steps = el("div", "", "processSteps");
      group.querySelector(".processSteps")?.remove();
      group.append(steps);
      try {
        let items = item.items;
        if (item.deferred) {
          steps.textContent = "正在读取完整过程…";
          const result = await api("process", { ...item.deferred, id });
          if (!group.isConnected || id !== current?.id) return;
          items = result.items;
          if (!Array.isArray(items) || items.length !== item.count)
            throw Error("记录已变化，请重新打开会话");
        }
        steps.replaceChildren();
        for (const step of items) steps.append(renderItem(step));
        group.ontoggle = null;
      } catch (error) {
        const retry = el("button", "重新读取", "soft");
        retry.onclick = expand;
        steps.replaceChildren(el("small", error.message), retry);
      } finally {
        loading = false;
      }
    };
    group.ontoggle = expand;
    return group;
  }
  let box;
  if (
    [
      "agentMessage",
      "userMessage",
      "plan",
      "imageView",
      "imageGeneration",
    ].includes(item.kind)
  ) {
    box = el("div", "", `msg ${item.kind} ${item.phase || ""}`);
    if (item.text) box.append(rich(item));
  } else {
    const names = {
      commandExecution: "终端",
      fileChange: "文件变更",
      mcpToolCall: "工具调用",
      functionCallOutput: "工具输出",
      dynamicToolCall: "工具调用",
      reasoning: "思考摘要",
      webSearch: "网页搜索",
      enteredReviewMode: "开始审查",
      exitedReviewMode: "审查结果",
      collabAgentToolCall: "协作任务",
      subAgentActivity: "子任务",
      contextCompaction: "上下文",
      sleep: "等待",
    };
    const status =
      {
        completed: "已完成",
        inProgress: "执行中",
        failed: "失败",
        declined: "已拒绝",
      }[item.status] || item.status;
    box = el("details", "", item.kind);
    box.open = item.kind === "reasoning";
    box.append(
      el(
        "summary",
        (names[item.kind] || "操作") + (status ? " · " + status : ""),
      ),
    );
    const kindIcon = {
      commandExecution: "terminal",
      fileChange: "files",
      webSearch: "globe",
      reasoning: "brain",
    };
    box.querySelector("summary").prepend(icon(kindIcon[item.kind] || "wrench"));
    box.querySelector("summary").append(icon("chevron-down"));
    for (const path of item.files || []) {
      const target = localTarget(path, false);
      if (!target) continue;
      const button = fileLink(path, target);
      button.prepend(icon("files"));
      box.append(button);
    }
    box.append(
      ["reasoning", "exitedReviewMode"].includes(item.kind)
        ? rich(item)
        : el("pre", item.text),
    );
  }
  if (item.images?.length) {
    const grid = el(
      "div",
      "",
      item.images.length > 1 ? "pictures grid" : "pictures",
    );
    grid.append(...item.images.map(photo));
    box.append(grid);
  }
  return box;
}
