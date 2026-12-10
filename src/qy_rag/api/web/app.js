"use strict";

const messageList = document.querySelector("#message-list");
const welcome = document.querySelector("#welcome");
const form = document.querySelector("#question-form");
const questionInput = document.querySelector("#question-input");
const sendButton = document.querySelector("#send-button");
const stopButton = document.querySelector("#stop-button");
const statusMessage = document.querySelector("#status-message");
const contextIndicator = document.querySelector("#context-indicator");
const serviceStatus = document.querySelector("#service-status");
const newChatButton = document.querySelector("#new-chat-button");
const photoDialog = document.querySelector("#photo-dialog");
const photoStage = document.querySelector("#photo-stage");
const photoImage = document.querySelector("#photo-original");
const photoCaption = document.querySelector("#photo-caption");
const photoStatus = document.querySelector("#photo-status");
const photoZoomInButton = document.querySelector("#photo-zoom-in");
const photoZoomOutButton = document.querySelector("#photo-zoom-out");
const photoZoomResetButton = document.querySelector("#photo-zoom-reset");

let requestInFlight = false;
let requestTimeoutMs = 120_000;
let activeAbortController = null;
let abortedByUser = false;
const conversationHistory = [];
const MAX_HISTORY_TURNS = 4;
const objectUrls = new Set();

function updateContextIndicator() {
  if (!contextIndicator) return;
  const turns = Math.floor(conversationHistory.length / 2);
  if (turns <= 0) {
    contextIndicator.hidden = true;
    contextIndicator.textContent = "";
    return;
  }
  const activeTurns = Math.min(turns, MAX_HISTORY_TURNS);
  contextIndicator.textContent = `已携带最近 ${activeTurns} 轮上下文`;
  contextIndicator.hidden = false;
}

let photoScale = 1;
let photoOffsetX = 0;
let photoOffsetY = 0;
let photoDragPointerId = null;
let photoDragStartX = 0;
let photoDragStartY = 0;
let savedListScrollTop = 0;
let savedWindowScrollY = 0;

function applyPhotoTransform() {
  if (!photoImage) return;
  photoImage.style.transform = `translate(${photoOffsetX}px, ${photoOffsetY}px) scale(${photoScale})`;
  if (photoZoomResetButton) {
    photoZoomResetButton.textContent = `${Math.round(photoScale * 100)}%`;
  }
  if (photoStage) {
    photoStage.classList.toggle("is-zoomed", photoScale > 1.01);
  }
}

function resetPhotoZoom() {
  photoScale = 1;
  photoOffsetX = 0;
  photoOffsetY = 0;
  photoDragPointerId = null;
  photoStage?.classList.remove("is-dragging");
  applyPhotoTransform();
}

function setPhotoScale(nextScale) {
  const clamped = Math.min(5, Math.max(0.5, Number(nextScale.toFixed(2))));
  photoScale = clamped;
  if (photoScale <= 1.01) {
    photoOffsetX = 0;
    photoOffsetY = 0;
  }
  applyPhotoTransform();
}

function restoreChatScroll() {
  window.requestAnimationFrame(() => {
    if (messageList) messageList.scrollTop = savedListScrollTop;
    window.scrollTo(0, savedWindowScrollY);
  });
}

function updateServiceStatus(label, state = "") {
  if (!serviceStatus) return;
  serviceStatus.textContent = label;
  serviceStatus.classList.toggle("is-ready", state === "ready");
  serviceStatus.classList.toggle("is-error", state === "error");
}

async function syncClientConfig() {
  try {
    const response = await fetch("/health");
    if (!response.ok) {
      updateServiceStatus("服务不可用", "error");
      return;
    }
    const data = await response.json();
    const timeoutSec = Number(data?.client_timeout_seconds ?? data?.answer_timeout_seconds);
    if (Number.isFinite(timeoutSec) && timeoutSec > 0) {
      requestTimeoutMs = Math.round(timeoutSec * 1000);
    }
    if (data?.generation_configured) {
      updateServiceStatus("服务就绪", "ready");
    } else {
      updateServiceStatus("生成未配置", "error");
    }
  } catch {
    updateServiceStatus("服务不可用", "error");
  }
}

function setStatus(message, tone = "") {
  statusMessage.textContent = message;
  statusMessage.dataset.tone = tone;
}

function appendText(parent, value) {
  parent.appendChild(document.createTextNode(String(value)));
}

function safeLinkUrl(value) {
  try {
    const parsed = new URL(value, window.location.origin);
    if (["https:", "http:", "mailto:"].includes(parsed.protocol)) return parsed.href;
    if (parsed.origin === window.location.origin && value.startsWith("/")) return parsed.href;
  } catch {
    return null;
  }
  return null;
}

function renderInlineMarkdown(parent, value) {
  const source = String(value);
  const tokens = /`([^`]+)`|\[([^\]]+)\]\(([^)\s]+)\)|\*\*([^*]+)\*\*|\*([^*]+)\*/g;
  let lastIndex = 0;
  for (const match of source.matchAll(tokens)) {
    appendText(parent, source.slice(lastIndex, match.index));
    if (match[1] !== undefined) {
      const code = document.createElement("code");
      appendText(code, match[1]);
      parent.appendChild(code);
    } else if (match[2] !== undefined) {
      const href = safeLinkUrl(match[3]);
      if (href) {
        const anchor = document.createElement("a");
        anchor.href = href;
        anchor.target = "_blank";
        anchor.rel = "noopener noreferrer";
        appendText(anchor, match[2]);
        parent.appendChild(anchor);
      } else {
        appendText(parent, match[2]);
      }
    } else {
      const emphasis = document.createElement(match[4] !== undefined ? "strong" : "em");
      appendText(emphasis, match[4] ?? match[5]);
      parent.appendChild(emphasis);
    }
    lastIndex = match.index + match[0].length;
  }
  appendText(parent, source.slice(lastIndex));
}

function renderMarkdown(container, markdown) {
  const lines = String(markdown).replace(/\r/g, "").split("\n");
  let index = 0;
  while (index < lines.length) {
    const line = lines[index];
    if (!line.trim()) {
      index += 1;
      continue;
    }
    if (/^\s*```/.test(line)) {
      const codeLines = [];
      index += 1;
      while (index < lines.length && !/^\s*```/.test(lines[index])) {
        codeLines.push(lines[index]);
        index += 1;
      }
      index += index < lines.length ? 1 : 0;
      const pre = document.createElement("pre");
      const code = document.createElement("code");
      appendText(code, codeLines.join("\n"));
      pre.appendChild(code);
      container.appendChild(pre);
      continue;
    }
    const heading = line.match(/^(#{1,6})\s+(.+)$/);
    if (heading) {
      const element = document.createElement(`h${heading[1].length}`);
      renderInlineMarkdown(element, heading[2]);
      container.appendChild(element);
      index += 1;
      continue;
    }
    if (/^\s*[-*+]\s+/.test(line) || /^\s*\d+[.)]\s+/.test(line)) {
      const ordered = /^\s*\d+[.)]\s+/.test(line);
      const list = document.createElement(ordered ? "ol" : "ul");
      const itemPattern = ordered ? /^\s*\d+[.)]\s+(.+)$/ : /^\s*[-*+]\s+(.+)$/;
      while (index < lines.length) {
        const item = lines[index].match(itemPattern);
        if (!item) break;
        const listItem = document.createElement("li");
        renderInlineMarkdown(listItem, item[1]);
        list.appendChild(listItem);
        index += 1;
      }
      container.appendChild(list);
      continue;
    }
    if (/^>\s?/.test(line)) {
      const quote = document.createElement("blockquote");
      while (index < lines.length && /^>\s?/.test(lines[index])) {
        const paragraph = document.createElement("p");
        renderInlineMarkdown(paragraph, lines[index].replace(/^>\s?/, ""));
        quote.appendChild(paragraph);
        index += 1;
      }
      container.appendChild(quote);
      continue;
    }
    const paragraph = document.createElement("p");
    renderInlineMarkdown(paragraph, line);
    index += 1;
    while (index < lines.length && lines[index].trim() && !/^(#{1,6})\s|^\s*```|^\s*[-*+]\s|^\s*\d+[.)]\s|^>\s?/.test(lines[index])) {
      paragraph.appendChild(document.createElement("br"));
      renderInlineMarkdown(paragraph, lines[index]);
      index += 1;
    }
    container.appendChild(paragraph);
  }
}

function displayFilename(value) {
  if (typeof value !== "string" || !value.trim()) return "引用资料";
  const segments = value.replace(/\\/g, "/").split("/").filter(Boolean);
  return segments.at(-1) || "引用资料";
}

function createMessage(role) {
  const message = document.createElement("article");
  message.className = `message ${role}`;
  if (role === "assistant") {
    const mark = document.createElement("span");
    mark.className = "message-mark";
    mark.setAttribute("aria-hidden", "true");
    appendText(mark, "瑞");
    message.appendChild(mark);
  }
  const content = document.createElement("div");
  content.className = role === "user" ? "message-content" : "message-body";
  message.appendChild(content);
  messageList.appendChild(message);
  return { message, content };
}

function displayPageNumbers(values) {
  return Array.isArray(values) && values.length
    ? `第 ${values.filter(Number.isSafeInteger).join("、")} 页`
    : "页码未提供";
}

function stripCitationMarkers(text, citationNumbers) {
  if (typeof text !== "string" || !text) return "";
  if (!citationNumbers || citationNumbers.size === 0) return text;
  return text.replace(/\[([1-9][0-9]*)\]/g, (match, rawNum) => {
    const num = Number(rawNum);
    return citationNumbers.has(num) ? "" : match;
  });
}

function dedupeCitations(citations) {
  if (!Array.isArray(citations) || citations.length === 0) return [];
  const seen = new Set();
  const unique = [];
  for (const citation of citations) {
    if (!citation) continue;
    const filename = displayFilename(citation.source_pdf_name);
    const pages = displayPageNumbers(citation.page_numbers);
    const section = Array.isArray(citation.section_path)
      ? citation.section_path.filter((part) => typeof part === "string" && part.trim()).join(" › ")
      : "";
    const key = `${filename}||${pages}||${section}`;
    if (seen.has(key)) continue;
    seen.add(key);
    unique.push({ filename, pages, section });
  }
  return unique;
}

function renderCitations(parent, citations, existingList = null) {
  const unique = dedupeCitations(citations);
  if (unique.length === 0) return existingList;
  const list = existingList || document.createElement("section");
  list.className = "citation-list";
  list.setAttribute("aria-label", "回答引用来源");
  list.textContent = "";
  for (const entry of unique) {
    const item = document.createElement("div");
    item.className = "citation-item";
    const detail = document.createElement("div");
    detail.className = "citation-detail";
    const filename = document.createElement("strong");
    appendText(filename, entry.filename);
    const meta = document.createElement("span");
    meta.className = "citation-meta";
    appendText(meta, [entry.pages, entry.section].filter(Boolean).join(" · "));
    detail.append(filename, meta);
    item.append(detail);
    list.appendChild(item);
  }
  if (!existingList && list.childElementCount) parent.appendChild(list);
  return list;
}

function authorizedAssetUrl(value) {
  if (typeof value !== "string" || !value) return null;
  try {
    const parsed = new URL(value, window.location.origin);
    if (parsed.origin !== window.location.origin || !parsed.pathname.startsWith("/assets/")) return null;
    return parsed.href;
  } catch {
    return null;
  }
}

async function fetchImageObjectUrl(value) {
  const url = authorizedAssetUrl(value);
  if (!url) throw new Error("asset_unavailable");
  const response = await fetch(url);
  if (!response.ok || !response.headers.get("content-type")?.startsWith("image/")) {
    throw new Error("asset_unavailable");
  }
  const objectUrl = URL.createObjectURL(await response.blob());
  objectUrls.add(objectUrl);
  return objectUrl;
}

function renderImages(parent, images) {
  if (!Array.isArray(images) || images.length === 0) return;
  const details = document.createElement("details");
  const summary = document.createElement("summary");
  summary.textContent = `相关图片（${images.length}）`;
  details.appendChild(summary);
  const gallery = document.createElement("div");
  gallery.className = "answer-images";
  for (const image of images) {
    if (!image || !Number.isSafeInteger(image.evidence_rank)) continue;
    const figure = document.createElement("figure");
    figure.className = "answer-image";
    const openButton = document.createElement("button");
    openButton.type = "button";
    openButton.className = "image-open";
    openButton.disabled = true;
    const thumbnail = document.createElement("img");
    const markers = image.evidence_ranks.map((rank) => `[${rank}]`).join("");
    thumbnail.alt = `引用 ${markers} 的相关图片`;
    const caption = document.createElement("figcaption");
    appendText(caption, `${markers} ${displayFilename(image.source_pdf_name)}${Number.isSafeInteger(image.page_no) ? ` · 第 ${image.page_no} 页` : ""}${image.figure_title ? ` · ${image.figure_title}` : ""}`);
    openButton.addEventListener("click", async () => {
      savedListScrollTop = messageList ? messageList.scrollTop : 0;
      savedWindowScrollY = window.scrollY;
      resetPhotoZoom();
      photoImage.removeAttribute("src");
      photoCaption.textContent = caption.textContent;
      photoStatus.textContent = "正在打开原图…";
      photoDialog.showModal();
      restoreChatScroll();
      try {
        photoImage.src = await fetchImageObjectUrl(image.original_url);
        photoStatus.textContent = "滚轮或 +/- 缩放，放大后可拖拽查看细节";
      } catch {
        photoStatus.textContent = "原图暂时无法加载。";
      }
    });
    openButton.append(thumbnail);
    figure.append(openButton, caption);
    gallery.appendChild(figure);
    fetchImageObjectUrl(image.display_url).then((url) => {
      thumbnail.src = url;
      openButton.disabled = false;
    }).catch(() => {
      openButton.textContent = "图片暂时无法加载";
    });
  }
  if (gallery.childElementCount) {
    details.appendChild(gallery);
    parent.appendChild(details);
  }
}

function renderResponse(content, response) {
  if (!response || !["answered", "insufficient_evidence"].includes(response.status) || typeof response.answer !== "string") {
    throw new Error("invalid_answer_response");
  }
  if (response.status === "insufficient_evidence") {
    const note = document.createElement("p");
    note.className = "insufficient-note";
    appendText(note, "证据不足 · 建议补充机型、材料或具体现象");
    content.appendChild(note);
  }
  const citationNums = new Set(
    Array.isArray(response.citations)
      ? response.citations.map((item) => item?.n).filter(Number.isSafeInteger)
      : [],
  );
  const cleanAnswer = stripCitationMarkers(response.answer, citationNums);
  const answer = document.createElement("div");
  answer.className = "answer-text";
  renderMarkdown(answer, cleanAnswer);
  content.appendChild(answer);
  renderCitations(content, response.citations);
  renderImages(content, response.images);

  const tools = document.createElement("div");
  tools.className = "answer-tools";
  const copyButton = document.createElement("button");
  copyButton.type = "button";
  copyButton.className = "text-button";
  appendText(copyButton, "复制答案");
  copyButton.addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(cleanAnswer);
      copyButton.textContent = "已复制";
      window.setTimeout(() => { copyButton.textContent = "复制答案"; }, 1400);
    } catch {
      setStatus("复制失败，请手动选择答案文本。", "error");
    }
  });
  tools.appendChild(copyButton);
  const usage = response.token_usage;
  if (usage && Number.isSafeInteger(usage.total_tokens) && usage.total_tokens >= 0) {
    const usageBadge = document.createElement("span");
    usageBadge.className = "token-usage-badge";
    const totalStr = usage.total_tokens.toLocaleString("zh-CN");
    const promptStr = Number.isSafeInteger(usage.prompt_tokens) ? usage.prompt_tokens.toLocaleString("zh-CN") : "0";
    const completionStr = Number.isSafeInteger(usage.completion_tokens) ? usage.completion_tokens.toLocaleString("zh-CN") : "0";
    appendText(usageBadge, `本轮 Token：${totalStr}（输入 ${promptStr} / 输出 ${completionStr}）`);
    tools.appendChild(usageBadge);
  }
  content.appendChild(tools);
}

function errorMessage(status, code) {
  if (status === 422) return "问题格式不正确，请检查输入内容。";
  if (status === 504) return "问答服务超时，请稍后重试。";
  if (status === 502 && code === "generation_authentication_failed") return "模型服务鉴权失败，请检查服务端模型 API Key。";
  if (status === 502 && code === "generation_model_not_found") return "模型服务未找到配置的模型或接口地址。";
  if (status === 502 && code === "generation_request_rejected") return "模型服务拒绝了请求参数或输出格式。";
  if (status === 502 && code === "invalid_answer_response") return "模型返回的回答格式异常，请稍后重试。";
  if (status === 502 && code === "invalid_answer_citations") return "模型返回的引用编号校验未通过，请重试。";
  if (status === 502) return "上游模型服务响应异常，请稍后重试。";
  if (status === 503 && code === "generation_unavailable") return "问答模型暂不可用，请检查服务端配置。";
  if (status === 503 && code === "evidence_unavailable") return "检索服务暂不可用，请稍后重试。";
  if (status === 503 && code === "generation_rate_limited") return "模型服务繁忙，请稍后重试。";
  if (status === 503 && code === "generation_failed") return "问答生成暂时失败，请稍后重试。";
  if (status === 503) return "问答服务暂不可用，请稍后重试。";
  return "请求失败，请稍后重试。";
}

function createProcessPanel(parent) {
  const details = document.createElement("details");
  details.className = "process-panel";
  details.open = true;
  details.dataset.state = "working";

  const summary = document.createElement("summary");
  summary.className = "process-summary";
  const summaryDot = document.createElement("span");
  summaryDot.className = "process-dot";
  summaryDot.setAttribute("aria-hidden", "true");
  const summaryText = document.createElement("span");
  summaryText.className = "process-summary-text";
  appendText(summaryText, "正在处理请求…");
  const summaryHint = document.createElement("span");
  summaryHint.className = "process-summary-hint";
  appendText(summaryHint, "过程");
  summary.append(summaryDot, summaryText, summaryHint);

  const body = document.createElement("div");
  body.className = "process-body";
  const steps = document.createElement("ul");
  steps.className = "process-steps";
  const sourcesBox = document.createElement("div");
  sourcesBox.className = "process-sources";
  sourcesBox.hidden = true;
  body.append(steps, sourcesBox);

  details.append(summary, body);
  parent.appendChild(details);

  const stepItems = new Map();
  let hitCount = null;

  function upsertStep(key, label, state = "active") {
    let item = stepItems.get(key);
    if (!item) {
      item = document.createElement("li");
      item.className = "process-step";
      const badge = document.createElement("span");
      badge.className = "process-step-badge";
      badge.setAttribute("aria-hidden", "true");
      const text = document.createElement("span");
      text.className = "process-step-text";
      item.append(badge, text);
      steps.appendChild(item);
      stepItems.set(key, item);
    }
    item.dataset.state = state;
    item.querySelector(".process-step-text").textContent = label;
    return item;
  }

  function renderSources(sources) {
    if (!Array.isArray(sources) || sources.length === 0) return;
    sourcesBox.textContent = "";
    const title = document.createElement("p");
    title.className = "process-sources-title";
    appendText(title, "命中资料预览");
    const list = document.createElement("ul");
    list.className = "process-sources-list";
    for (const source of sources) {
      if (!source || !Number.isSafeInteger(source.n)) continue;
      const row = document.createElement("li");
      const section = Array.isArray(source.section_path)
        ? source.section_path.filter((part) => typeof part === "string" && part.trim()).join(" › ")
        : "";
      const label = [
        `[${source.n}] ${displayFilename(source.source_pdf_name)}`,
        displayPageNumbers(source.page_numbers),
        section,
      ].filter(Boolean).join(" · ");
      appendText(row, label);
      list.appendChild(row);
    }
    if (list.childElementCount) {
      sourcesBox.append(title, list);
      sourcesBox.hidden = false;
    }
  }

  function handleProgress(payload) {
    if (!payload || typeof payload.step !== "string") return;
    const elapsed = Number.isFinite(payload.elapsed_ms) ? ` (${(payload.elapsed_ms / 1000).toFixed(2)}s)` : "";
    if (payload.step === "rewrite_start") {
      summaryText.textContent = payload.message || "正在结合上下文理解问题…";
      upsertStep("rewrite", payload.message || "正在结合上下文理解问题…", "active");
    } else if (payload.step === "rewrite_done") {
      const label = payload.rewritten_question
        ? `上下文改写：${payload.rewritten_question}${elapsed}`
        : `上下文理解完成（沿用原问题）${elapsed}`;
      upsertStep("rewrite", label, "done");
    } else if (payload.step === "retrieve_start") {
      summaryText.textContent = payload.message || "正在检索相关手册与图纸…";
      upsertStep("retrieve", payload.message || "正在检索相关手册与图纸…", "active");
    } else if (payload.step === "retrieve_done") {
      hitCount = Number.isSafeInteger(payload.hit_count) ? payload.hit_count : 0;
      const label = `检索完成：命中 ${hitCount} 条证据窗口${elapsed}`;
      summaryText.textContent = label;
      upsertStep("retrieve", label, "done");
      renderSources(payload.sources);
    } else if (payload.step === "generate_start") {
      summaryText.textContent = payload.message || "正在结合证据生成回答…";
      upsertStep("generate", payload.message || "正在结合证据生成回答…", "active");
    } else if (payload.step === "generate_done") {
      upsertStep("generate", `回答生成完成${elapsed}`, "done");
    }
  }

  function complete() {
    details.dataset.state = "done";
    summaryText.textContent = hitCount !== null
      ? `已检索 ${hitCount} 条资料并生成回答`
      : "已完成检索与回答生成";
    summaryHint.textContent = "查看过程";
    details.open = false;
  }

  function fail(message) {
    details.dataset.state = "error";
    summaryText.textContent = "处理中断";
    summaryHint.textContent = "查看详情";
    upsertStep("error", message || "请求失败", "error");
    details.open = false;
  }

  return { details, handleProgress, complete, fail };
}

async function consumeSseStream(response, onEvent) {
  if (!response.body) throw new Error("stream_unavailable");
  const reader = response.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let buffer = "";

  function processFrame(rawFrame) {
    const frame = rawFrame.trim();
    if (!frame) return;
    let eventName = "message";
    const dataLines = [];
    for (const line of frame.split(/\r?\n/)) {
      if (line.startsWith(":")) continue;
      if (line.startsWith("event:")) {
        eventName = line.slice(6).trim();
      } else if (line.startsWith("data:")) {
        dataLines.push(line.slice(5).trimStart());
      }
    }
    if (dataLines.length === 0) return;
    const payload = JSON.parse(dataLines.join("\n"));
    onEvent(eventName, payload);
  }

  while (true) {
    const { done, value } = await reader.read();
    if (value) buffer += decoder.decode(value, { stream: !done });
    const frames = buffer.split(/\r?\n\r?\n/);
    buffer = frames.pop() ?? "";
    for (const frame of frames) processFrame(frame);
    if (done) {
      if (buffer.trim()) processFrame(buffer);
      break;
    }
  }
}

async function submitQuestion(event) {
  event.preventDefault();
  const question = questionInput.value.trim();
  if (!question || requestInFlight) return;

  if (welcome.isConnected) welcome.remove();
  const userMessage = createMessage("user");
  appendText(userMessage.content, question);
  const assistantMessage = createMessage("assistant");
  const processPanel = createProcessPanel(assistantMessage.content);
  questionInput.value = "";
  questionInput.style.height = "auto";
  requestInFlight = true;
  sendButton.disabled = true;
  if (stopButton) stopButton.hidden = false;
  setStatus("正在检索资料并生成回答…", "working");
  const controller = new AbortController();
  activeAbortController = controller;
  abortedByUser = false;
  const timeoutId = window.setTimeout(() => controller.abort(), requestTimeoutMs);
  const historyPayload = conversationHistory.slice(-(MAX_HISTORY_TURNS * 2));

  try {
    const response = await fetch("/answer/stream", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
      },
      body: JSON.stringify(
        historyPayload.length ? { question, history: historyPayload } : { question }
      ),
      signal: controller.signal,
    });
    if (!response.ok) {
      let code = "";
      try {
        const payload = await response.json();
        code = payload?.detail?.error || "";
      } catch {
        code = "";
      }
      throw Object.assign(new Error("answer_request_failed"), { status: response.status, code });
    }
    let finalPayload = null;
    let streamError = null;
    let streamPreview = null;
    let rawStreamText = "";
    const sourceNumbers = new Set();
    await consumeSseStream(response, (eventName, payload) => {
      if (eventName === "progress") {
        processPanel.handleProgress(payload);
        if (payload?.step === "retrieve_start") setStatus("正在检索相关资料…", "working");
        else if (payload?.step === "retrieve_done" && Array.isArray(payload.sources)) {
          for (const src of payload.sources) {
            if (src && Number.isSafeInteger(src.n)) sourceNumbers.add(src.n);
          }
        } else if (payload?.step === "generate_start") setStatus("正在生成回答…", "working");
      } else if (eventName === "delta" && typeof payload?.delta === "string" && payload.delta) {
        if (!streamPreview) {
          streamPreview = document.createElement("div");
          streamPreview.className = "answer-text stream-preview";
          assistantMessage.content.appendChild(streamPreview);
        }
        rawStreamText += payload.delta;
        streamPreview.textContent = stripCitationMarkers(rawStreamText, sourceNumbers);
        messageList.lastElementChild?.scrollIntoView({ block: "end", behavior: "auto" });
      } else if (eventName === "result") {
        finalPayload = payload;
      } else if (eventName === "error") {
        streamError = payload;
      }
    });
    if (streamPreview) streamPreview.remove();
    if (streamError) {
      throw Object.assign(new Error("answer_request_failed"), {
        status: streamError.status || 500,
        code: streamError.error || "",
      });
    }
    if (!finalPayload) throw new Error("invalid_answer_response");
    processPanel.complete();
    renderResponse(assistantMessage.content, finalPayload);
    conversationHistory.push(
      { role: "user", content: question },
      { role: "assistant", content: String(finalPayload.answer || "").slice(0, 800) },
    );
    updateContextIndicator();
    setStatus("");
  } catch (error) {
    const message = error.name === "AbortError"
      ? (abortedByUser
        ? "已停止本次生成。"
        : `等待 ${Math.round(requestTimeoutMs / 1000)} 秒仍未收到结果，请稍后重试。`)
      : errorMessage(error.status, error.code);
    processPanel.fail(message);
    const errorNote = document.createElement("p");
    errorNote.className = "request-error";
    appendText(errorNote, message);
    assistantMessage.content.appendChild(errorNote);
    setStatus(message, abortedByUser ? "" : "error");
  } finally {
    window.clearTimeout(timeoutId);
    activeAbortController = null;
    abortedByUser = false;
    requestInFlight = false;
    sendButton.disabled = false;
    if (stopButton) stopButton.hidden = true;
    questionInput.focus();
    messageList.lastElementChild?.scrollIntoView({ block: "end", behavior: "smooth" });
  }
}

form.addEventListener("submit", submitQuestion);
questionInput.addEventListener("input", () => {
  questionInput.style.height = "auto";
  questionInput.style.height = `${Math.min(questionInput.scrollHeight, 160)}px`;
});
questionInput.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey) {
    event.preventDefault();
    form.requestSubmit();
  }
});
document.querySelectorAll("[data-close-dialog]").forEach((button) => {
  button.addEventListener("click", () => document.getElementById(button.dataset.closeDialog).close());
});
document.querySelector("#photo-dialog").addEventListener("close", () => {
  resetPhotoZoom();
  photoImage.removeAttribute("src");
  photoStatus.textContent = "";
  restoreChatScroll();
});
photoDialog?.addEventListener("click", (event) => {
  if (event.target === photoDialog) photoDialog.close();
});
photoZoomInButton?.addEventListener("click", () => setPhotoScale(photoScale + 0.25));
photoZoomOutButton?.addEventListener("click", () => setPhotoScale(photoScale - 0.25));
photoZoomResetButton?.addEventListener("click", resetPhotoZoom);
photoStage?.addEventListener("wheel", (event) => {
  event.preventDefault();
  const delta = event.deltaY < 0 ? 0.2 : -0.2;
  setPhotoScale(photoScale + delta);
}, { passive: false });
photoStage?.addEventListener("dblclick", () => {
  setPhotoScale(photoScale > 1.05 ? 1 : 2);
});
photoStage?.addEventListener("pointerdown", (event) => {
  if (photoScale <= 1.01) return;
  photoDragPointerId = event.pointerId;
  photoDragStartX = event.clientX - photoOffsetX;
  photoDragStartY = event.clientY - photoOffsetY;
  photoStage.setPointerCapture(event.pointerId);
  photoStage.classList.add("is-dragging");
});
photoStage?.addEventListener("pointermove", (event) => {
  if (photoDragPointerId !== event.pointerId) return;
  photoOffsetX = event.clientX - photoDragStartX;
  photoOffsetY = event.clientY - photoDragStartY;
  applyPhotoTransform();
});
const endPhotoDrag = (event) => {
  if (photoDragPointerId !== event.pointerId) return;
  photoDragPointerId = null;
  photoStage?.classList.remove("is-dragging");
};
photoStage?.addEventListener("pointerup", endPhotoDrag);
photoStage?.addEventListener("pointercancel", endPhotoDrag);
window.addEventListener("pagehide", () => {
  for (const url of objectUrls) URL.revokeObjectURL(url);
  objectUrls.clear();
});

if (stopButton) {
  stopButton.addEventListener("click", () => {
    if (!activeAbortController) return;
    abortedByUser = true;
    activeAbortController.abort();
  });
}

if (newChatButton) {
  newChatButton.addEventListener("click", () => {
    if (requestInFlight) return;
    for (const url of objectUrls) URL.revokeObjectURL(url);
    objectUrls.clear();
    conversationHistory.length = 0;
    updateContextIndicator();
    messageList.replaceChildren(welcome);
    setStatus("");
    questionInput.value = "";
    questionInput.style.height = "auto";
    questionInput.focus();
  });
}

document.querySelectorAll(".sample-chip").forEach((chip) => {
  chip.addEventListener("click", () => {
    if (requestInFlight) return;
    questionInput.value = chip.dataset.prompt || chip.textContent.trim();
    questionInput.focus();
    form.requestSubmit();
  });
});

syncClientConfig();
