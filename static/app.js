(() => {
  "use strict";

  const SESSION_KEY = "resize_service_tab_token";
  const PREVIEW_BATCH_SIZE = 24;

  let sessionToken = sessionStorage.getItem(SESSION_KEY) || null;
  let sessionFiles = [];
  let mergeOrder = [];
  let presets = [];
  let lastResultUrl = null;
  // 원본 파일명은 서버에 전송·저장하지 않고 브라우저 메모리에만 매핑
  const localNames = new Map();

  // PDF 분할 페이지 미리보기 상태
  const splitPreview = {
    fileId: null,
    totalPages: 0,
    loadedEnd: 0,
    loading: false,
    pages: [],
    selected: new Set(),
    lastClickedPage: null,
  };

  const $ = (id) => document.getElementById(id);

  function fmtBytes(bytes) {
    if (!Number.isFinite(bytes)) return "-";
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
    return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
  }

  function setStatus(msg, type = "") {
    const el = $("upload-status");
    el.textContent = msg;
    el.className = "status-msg" + (type ? ` ${type}` : "");
  }

  function clearSessionBeacon() {
    if (!sessionToken) return;
    const token = sessionToken;
    sessionToken = null;
    sessionStorage.removeItem(SESSION_KEY);
    const payload = JSON.stringify({ token });
    try {
      navigator.sendBeacon("/api/sessions/cleanup", new Blob([payload], { type: "application/json" }));
    } catch (_) {
      fetch("/api/sessions/cleanup", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: payload,
        keepalive: true,
      }).catch(() => {});
    }
  }

  window.addEventListener("pagehide", clearSessionBeacon);

  // --- 선택 페이지 Set <-> 범위 문자열("1-3, 5") 양방향 변환 ---
  function pagesSetToRanges(pageSet) {
    const sorted = Array.from(pageSet).filter((n) => Number.isInteger(n) && n >= 1).sort((a, b) => a - b);
    if (!sorted.length) return "";
    const parts = [];
    let start = sorted[0];
    let prev = sorted[0];
    for (let i = 1; i < sorted.length; i += 1) {
      const cur = sorted[i];
      if (cur === prev + 1) {
        prev = cur;
      } else {
        parts.push(start === prev ? `${start}` : `${start}-${prev}`);
        start = cur;
        prev = cur;
      }
    }
    parts.push(start === prev ? `${start}` : `${start}-${prev}`);
    return parts.join(", ");
  }

  function rangesToPagesSet(expr, maxPages) {
    const result = new Set();
    if (!expr || !expr.trim()) return result;
    const limit = maxPages > 0 ? maxPages : 1000;
    for (const raw of expr.split(",")) {
      const part = raw.trim();
      if (!part) continue;
      if (part.includes("-")) {
        const [a, b] = part.split("-", 2).map((s) => s.trim());
        if (/^\d+$/.test(a) && /^\d+$/.test(b)) {
          const s = Number(a);
          const e = Number(b);
          if (s >= 1 && e >= s && s <= limit) {
            const clampedEnd = Math.min(e, limit);
            for (let p = s; p <= clampedEnd; p += 1) result.add(p);
          }
        }
      } else if (/^\d+$/.test(part)) {
        const p = Number(part);
        if (p >= 1 && p <= limit) result.add(p);
      }
    }
    return result;
  }

  // --- 세션 파일 목록 렌더링 ---
  function renderFiles() {
    const wrap = $("file-list-wrap");
    const list = $("file-list");
    const badge = $("session-badge");
    const clearBtn = $("btn-clear-session");

    if (!sessionFiles.length) {
      wrap.classList.add("hidden");
      badge.textContent = "0 FILES";
      clearBtn.disabled = true;
    } else {
      wrap.classList.remove("hidden");
      const totalBytes = sessionFiles.reduce((acc, f) => acc + f.size_bytes, 0);
      badge.textContent = `${sessionFiles.length} FILES · ${fmtBytes(totalBytes)}`;
      $("quota-info").textContent = `USED ${fmtBytes(totalBytes)}`;
      clearBtn.disabled = false;
    }

    list.innerHTML = "";
    sessionFiles.forEach((f) => {
      const li = document.createElement("li");
      li.className = "file-item";

      const main = document.createElement("div");
      main.className = "file-item-main";

      const tag = document.createElement("span");
      tag.className = "ext-tag" + (f.kind === "pdf" ? " is-pdf" : "");
      tag.textContent = f.ext.toUpperCase();

      const name = document.createElement("span");
      name.className = "file-name";
      name.textContent = localNames.get(f.file_id) || `${f.file_id.slice(0, 8)}.${f.ext}`;

      const meta = document.createElement("span");
      meta.className = "file-meta";
      meta.textContent = f.kind === "image"
        ? `${f.width}×${f.height}px · ${fmtBytes(f.size_bytes)}`
        : `${f.page_count}p · ${fmtBytes(f.size_bytes)}`;

      main.append(tag, name, meta);

      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "btn btn-subtle btn-xs";
      delBtn.textContent = "제거";
      delBtn.addEventListener("click", () => deleteSingleFile(f.file_id));

      li.append(main, delBtn);
      list.appendChild(li);
    });

    populateSelectors();
  }

  function populateSelectors() {
    const images = sessionFiles.filter((f) => f.kind === "image");
    const pdfs = sessionFiles.filter((f) => f.kind === "pdf");

    const fillSelect = (el, items, emptyLabel) => {
      const prev = el.value;
      el.innerHTML = "";
      if (!items.length) {
        const opt = document.createElement("option");
        opt.value = "";
        opt.textContent = emptyLabel;
        el.appendChild(opt);
        return;
      }
      items.forEach((f) => {
        const opt = document.createElement("option");
        opt.value = f.file_id;
        const label = localNames.get(f.file_id) || `${f.file_id.slice(0, 8)}.${f.ext}`;
        opt.textContent = f.kind === "pdf" ? `${label} (${f.page_count}p)` : label;
        el.appendChild(opt);
      });
      if (items.some((f) => f.file_id === prev)) el.value = prev;
    };

    fillSelect($("img-file-select"), images, "이미지 파일을 먼저 업로드하세요");
    fillSelect($("split-file-select"), pdfs, "PDF 파일을 먼저 업로드하세요");
    fillSelect($("compress-file-select"), pdfs, "PDF 파일을 먼저 업로드하세요");

    // PDF 병합 순서 동기화
    const pdfIds = new Set(pdfs.map((p) => p.file_id));
    mergeOrder = mergeOrder.filter((id) => pdfIds.has(id));
    pdfs.forEach((p) => {
      if (!mergeOrder.includes(p.file_id)) mergeOrder.push(p.file_id);
    });
    renderMergeOrder(pdfs);

    // PDF 분할 미리보기 동기화
    const activeSplitId = $("split-file-select").value || null;
    if (activeSplitId !== splitPreview.fileId) {
      resetAndLoadSplitPreviews(activeSplitId);
    } else if (!activeSplitId) {
      renderSplitPreviewBoard();
    }
  }

  function renderMergeOrder(pdfs) {
    const ul = $("merge-order-list");
    ul.innerHTML = "";
    if (!mergeOrder.length) {
      const li = document.createElement("li");
      li.className = "muted";
      li.textContent = "병합할 PDF 파일 2개 이상을 업로드해 주세요.";
      ul.appendChild(li);
      return;
    }
    const byId = new Map(pdfs.map((p) => [p.file_id, p]));
    mergeOrder.forEach((id, idx) => {
      const f = byId.get(id);
      if (!f) return;
      const li = document.createElement("li");
      li.className = "file-item";

      const main = document.createElement("div");
      main.className = "file-item-main";
      const num = document.createElement("span");
      num.className = "ext-tag is-pdf";
      num.textContent = `#${idx + 1}`;
      const title = document.createElement("span");
      title.className = "file-name";
      title.textContent = localNames.get(id) || `${id.slice(0, 8)}.pdf`;
      const meta = document.createElement("span");
      meta.className = "file-meta";
      meta.textContent = `${f.page_count}p`;
      main.append(num, title, meta);

      const btns = document.createElement("div");
      btns.className = "item-actions";

      const up = document.createElement("button");
      up.type = "button";
      up.className = "btn btn-subtle btn-xs";
      up.textContent = "위로";
      up.disabled = idx === 0;
      up.addEventListener("click", () => {
        [mergeOrder[idx - 1], mergeOrder[idx]] = [mergeOrder[idx], mergeOrder[idx - 1]];
        renderMergeOrder(pdfs);
      });

      const down = document.createElement("button");
      down.type = "button";
      down.className = "btn btn-subtle btn-xs";
      down.textContent = "아래로";
      down.disabled = idx === mergeOrder.length - 1;
      down.addEventListener("click", () => {
        [mergeOrder[idx], mergeOrder[idx + 1]] = [mergeOrder[idx + 1], mergeOrder[idx]];
        renderMergeOrder(pdfs);
      });

      btns.append(up, down);
      li.append(main, btns);
      ul.appendChild(li);
    });
  }

  // --- PDF 분할 페이지 미리보기 & 인터랙티브 선택 ---
  function resetAndLoadSplitPreviews(fileId) {
    splitPreview.fileId = fileId;
    splitPreview.totalPages = 0;
    splitPreview.loadedEnd = 0;
    splitPreview.loading = false;
    splitPreview.pages = [];
    splitPreview.selected.clear();
    splitPreview.lastClickedPage = null;
    $("split-ranges").value = "";
    renderSplitPreviewBoard();
    if (fileId && sessionToken) {
      loadMoreSplitPreviews();
    }
  }

  async function loadMoreSplitPreviews() {
    if (!splitPreview.fileId || !sessionToken || splitPreview.loading) return;
    const targetId = splitPreview.fileId;
    const nextStart = splitPreview.loadedEnd + 1;
    if (splitPreview.totalPages > 0 && nextStart > splitPreview.totalPages) return;

    splitPreview.loading = true;
    updateSplitSummaryText();
    $("btn-load-more-previews").disabled = true;

    const nextEnd = nextStart + PREVIEW_BATCH_SIZE - 1;
    try {
      const res = await fetch(`/api/pdfs/${targetId}/previews?start=${nextStart}&end=${nextEnd}`, {
        headers: { "X-Session-Token": sessionToken },
      });
      if (targetId !== splitPreview.fileId) return;
      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        splitPreview.loading = false;
        $("split-selection-summary").textContent = err.detail || "미리보기를 불러오지 못했습니다.";
        return;
      }
      const data = await res.json();
      if (targetId !== splitPreview.fileId) return;

      splitPreview.totalPages = data.total_pages;
      splitPreview.loadedEnd = data.end_page;
      const existing = new Set(splitPreview.pages.map((p) => p.page));
      (data.pages || []).forEach((item) => {
        if (!existing.has(item.page)) splitPreview.pages.push(item);
      });
    } catch (_) {
      if (targetId === splitPreview.fileId) {
        $("split-selection-summary").textContent = "네트워크 오류로 미리보기를 불러오지 못했습니다.";
      }
    } finally {
      if (targetId === splitPreview.fileId) {
        splitPreview.loading = false;
        $("btn-load-more-previews").disabled = false;
        renderSplitPreviewBoard();
      }
    }
  }

  function updateSplitSummaryText() {
    const summaryEl = $("split-selection-summary");
    const mode = $("split-mode").value;

    if (!splitPreview.fileId) {
      summaryEl.textContent = "PDF 파일을 업로드하면 페이지별 미리보기가 표시됩니다.";
      return;
    }
    if (splitPreview.loading && splitPreview.pages.length === 0) {
      summaryEl.textContent = "페이지 미리보기를 렌더링하는 중...";
      return;
    }
    if (mode === "every_page") {
      summaryEl.textContent = `전체 ${splitPreview.totalPages}페이지를 1장씩 개별 PDF로 분할합니다.`;
      return;
    }
    if (mode === "every_n") {
      const step = Number($("split-every-n").value) || 1;
      summaryEl.textContent = `전체 ${splitPreview.totalPages}페이지를 ${step}페이지 단위로 분할합니다.`;
      return;
    }

    const count = splitPreview.selected.size;
    if (count === 0) {
      summaryEl.textContent = `총 ${splitPreview.totalPages}p · 카드를 클릭해 추출/분할할 페이지를 선택하세요`;
    } else {
      const expr = pagesSetToRanges(splitPreview.selected);
      summaryEl.textContent = `총 ${splitPreview.totalPages}p 중 ${count}p 선택됨 (${expr})`;
    }
  }

  function syncRangesInputFromSelection() {
    $("split-ranges").value = pagesSetToRanges(splitPreview.selected);
    refreshPageCardSelectionClasses();
    updateSplitSummaryText();
  }

  function refreshPageCardSelectionClasses() {
    const grid = $("pdf-preview-grid");
    grid.querySelectorAll(".pdf-page-card").forEach((card) => {
      const p = Number(card.dataset.page);
      const isSel = splitPreview.selected.has(p);
      card.classList.toggle("is-selected", isSel);
      card.setAttribute("aria-pressed", isSel ? "true" : "false");
      const stateEl = card.querySelector(".pdf-page-state");
      if (stateEl) stateEl.textContent = isSel ? "선택됨" : "클릭 선택";
    });
  }

  function handlePageCardClick(pageNum, shiftKey) {
    const mode = $("split-mode").value;
    if (mode === "every_page" || mode === "every_n") {
      $("split-mode").value = "extract";
      syncSplitModeUI();
    }

    if (shiftKey && splitPreview.lastClickedPage !== null) {
      const from = Math.min(splitPreview.lastClickedPage, pageNum);
      const to = Math.max(splitPreview.lastClickedPage, pageNum);
      const shouldSelect = !splitPreview.selected.has(pageNum) || splitPreview.selected.has(splitPreview.lastClickedPage);
      for (let p = from; p <= to; p += 1) {
        if (shouldSelect) splitPreview.selected.add(p);
        else splitPreview.selected.delete(p);
      }
    } else if (splitPreview.selected.has(pageNum)) {
      splitPreview.selected.delete(pageNum);
    } else {
      splitPreview.selected.add(pageNum);
    }

    splitPreview.lastClickedPage = pageNum;
    syncRangesInputFromSelection();
  }

  function renderSplitPreviewBoard() {
    const grid = $("pdf-preview-grid");
    const moreWrap = $("preview-more-wrap");
    const moreBtn = $("btn-load-more-previews");

    grid.innerHTML = "";

    if (!splitPreview.fileId) {
      const empty = document.createElement("div");
      empty.className = "preview-empty";
      empty.textContent = "업로드된 PDF가 없습니다. 상단 영역에 PDF 파일을 드롭해 주세요.";
      grid.appendChild(empty);
      moreWrap.classList.add("hidden");
      updateSplitSummaryText();
      return;
    }

    if (splitPreview.loading && !splitPreview.pages.length) {
      const loading = document.createElement("div");
      loading.className = "preview-empty";
      loading.textContent = "PDF 페이지 미리보기를 생성하고 있습니다...";
      grid.appendChild(loading);
      moreWrap.classList.add("hidden");
      updateSplitSummaryText();
      return;
    }

    splitPreview.pages.forEach((item) => {
      const isSel = splitPreview.selected.has(item.page);
      const card = document.createElement("button");
      card.type = "button";
      card.className = "pdf-page-card" + (isSel ? " is-selected" : "");
      card.dataset.page = String(item.page);
      card.setAttribute("aria-pressed", isSel ? "true" : "false");
      card.setAttribute("aria-label", `${item.page}페이지 선택`);

      const frame = document.createElement("div");
      frame.className = "pdf-thumb-frame";

      const img = document.createElement("img");
      img.src = item.image;
      img.alt = `PDF ${item.page}페이지 미리보기`;
      img.loading = "lazy";

      const check = document.createElement("span");
      check.className = "pdf-page-check";
      check.setAttribute("aria-hidden", "true");
      check.textContent = "✓";

      frame.append(img, check);

      const foot = document.createElement("div");
      foot.className = "pdf-page-foot";

      const num = document.createElement("span");
      num.className = "pdf-page-num";
      num.textContent = `P.${String(item.page).padStart(2, "0")}`;

      const state = document.createElement("span");
      state.className = "pdf-page-state";
      state.textContent = isSel ? "선택됨" : "클릭 선택";

      foot.append(num, state);
      card.append(frame, foot);

      card.addEventListener("click", (ev) => handlePageCardClick(item.page, ev.shiftKey));
      grid.appendChild(card);
    });

    if (splitPreview.loadedEnd < splitPreview.totalPages) {
      const remaining = splitPreview.totalPages - splitPreview.loadedEnd;
      const nextCount = Math.min(PREVIEW_BATCH_SIZE, remaining);
      moreBtn.textContent = `다음 페이지 미리보기 불러오기 (+${nextCount}p / 남은 ${remaining}p)`;
      moreWrap.classList.remove("hidden");
    } else {
      moreWrap.classList.add("hidden");
    }

    updateSplitSummaryText();
  }

  function syncSplitModeUI() {
    const mode = $("split-mode").value;
    const usesRanges = mode === "extract" || mode === "ranges";
    $("split-ranges-wrap").classList.toggle("hidden", !usesRanges);
    $("split-every-n-wrap").classList.toggle("hidden", mode !== "every_n");
    updateSplitSummaryText();
  }

  // --- 업로드 / 삭제 / 변환 API ---
  async function uploadFileList(fileList) {
    if (!fileList || !fileList.length) return;
    const form = new FormData();
    const names = [];
    for (const file of fileList) {
      form.append("files", file);
      names.push(file.name);
    }

    setStatus("파일 검증 및 RAM 워크스페이스 업로드 중...");
    const headers = sessionToken ? { "X-Session-Token": sessionToken } : {};
    try {
      const res = await fetch("/api/sessions/upload", { method: "POST", headers, body: form });
      const data = await res.json();
      if (!res.ok) {
        setStatus(data.detail || "업로드에 실패했습니다.", "err");
        return;
      }
      sessionToken = data.session_token;
      sessionStorage.setItem(SESSION_KEY, sessionToken);
      data.files.forEach((f, idx) => {
        if (names[idx]) localNames.set(f.file_id, names[idx]);
      });
      await refreshSessionFiles();
      setStatus(`${data.files.length}개 파일이 준비되었습니다. 변환 시 메타데이터가 자동 제거됩니다.`, "ok");
    } catch (_) {
      setStatus("네트워크 오류로 업로드에 실패했습니다.", "err");
    }
  }

  async function refreshSessionFiles() {
    if (!sessionToken) {
      sessionFiles = [];
      renderFiles();
      return;
    }
    const res = await fetch("/api/sessions/files", {
      headers: { "X-Session-Token": sessionToken },
    });
    if (!res.ok) {
      sessionToken = null;
      sessionStorage.removeItem(SESSION_KEY);
      sessionFiles = [];
      renderFiles();
      return;
    }
    const data = await res.json();
    sessionFiles = data.files || [];
    renderFiles();
  }

  async function deleteSingleFile(fileId) {
    if (!sessionToken) return;
    const res = await fetch(`/api/sessions/files/${fileId}`, {
      method: "DELETE",
      headers: { "X-Session-Token": sessionToken },
    });
    if (res.ok) {
      localNames.delete(fileId);
      await refreshSessionFiles();
      setStatus("선택한 파일을 워크스페이스에서 제거했습니다.", "ok");
    }
  }

  async function clearAllNow() {
    if (!sessionToken) return;
    const token = sessionToken;
    sessionToken = null;
    sessionStorage.removeItem(SESSION_KEY);
    await fetch("/api/sessions/cleanup", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ token }),
    });
    sessionFiles = [];
    mergeOrder = [];
    localNames.clear();
    resetAndLoadSplitPreviews(null);
    renderFiles();
    $("result-card").classList.add("hidden");
    setStatus("서버 임시 파일과 세션 데이터를 즉시 완전 파기했습니다.", "ok");
  }

  async function loadPresets() {
    try {
      const res = await fetch("/api/presets");
      if (!res.ok) return;
      const data = await res.json();
      presets = data.presets || [];
      const select = $("preset-select");
      presets.forEach((p) => {
        const opt = document.createElement("option");
        opt.value = p.code;
        const kb = p.max_size_kb ? ` · ≤${p.max_size_kb}KB` : "";
        opt.textContent = `${p.name} (${p.width}×${p.height}${kb})`;
        select.appendChild(opt);
      });
    } catch (_) {}
  }

  function applyPresetToForm() {
    const code = $("preset-select").value;
    const p = presets.find((item) => item.code === code);
    if (!p) {
      $("preset-desc").textContent = "";
      return;
    }
    $("img-width").value = p.width;
    $("img-height").value = p.height;
    $("img-max-kb").value = p.max_size_kb || "";
    $("img-fit-mode").value = p.fit_mode;
    $("img-format").value = p.output_format;
    $("preset-desc").textContent = p.description || "";
  }

  async function runBinaryEndpoint(url, payload, defaultFilename) {
    if (!sessionToken) {
      setStatus("먼저 파일을 업로드해 주세요.", "err");
      return;
    }
    setStatus("변환 작업을 처리하고 있습니다...");
    try {
      const res = await fetch(url, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Session-Token": sessionToken,
        },
        body: JSON.stringify(payload),
      });
      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        setStatus(err.detail || "변환에 실패했습니다.", "err");
        return;
      }

      const blob = await res.blob();
      if (lastResultUrl) URL.revokeObjectURL(lastResultUrl);
      lastResultUrl = URL.createObjectURL(blob);

      const disp = res.headers.get("Content-Disposition") || "";
      const match = disp.match(/filename="([^"]+)"/);
      const filename = match ? match[1] : defaultFilename;

      const origBytes = Number(res.headers.get("X-Original-Bytes"));
      const outBytes = Number(res.headers.get("X-Output-Bytes")) || blob.size;
      const outW = res.headers.get("X-Output-Width");
      const outH = res.headers.get("X-Output-Height");
      const quality = res.headers.get("X-Quality-Used");
      const engine = res.headers.get("X-Compress-Engine");
      const elapsed = res.headers.get("X-Processing-Ms");

      const parts = [
        `IN ${fmtBytes(origBytes)}`,
        `OUT ${fmtBytes(outBytes)}`,
      ];
      if (origBytes > 0) {
        const ratio = (((outBytes - origBytes) / origBytes) * 100).toFixed(1);
        const sign = Number(ratio) > 0 ? "+" : "";
        parts.push(`DELTA ${sign}${ratio}%`);
      }
      if (outW && outH) parts.push(`${outW}×${outH}px`);
      if (quality) parts.push(`Q ${quality}`);
      if (engine) parts.push(engine.toUpperCase());
      if (elapsed) parts.push(`${elapsed}ms`);

      $("result-meta").textContent = parts.join("   ·   ");
      const dl = $("result-download");
      dl.href = lastResultUrl;
      dl.download = filename;

      const previewWrap = $("result-preview-wrap");
      if (blob.type.startsWith("image/")) {
        $("result-preview").src = lastResultUrl;
        previewWrap.classList.remove("hidden");
      } else {
        previewWrap.classList.add("hidden");
      }

      $("result-card").classList.remove("hidden");
      $("result-card").scrollIntoView({ behavior: "smooth", block: "nearest" });
      setStatus("처리가 완료되었습니다. 아래 결과 파일을 다운로드하세요.", "ok");
    } catch (_) {
      setStatus("처리 중 네트워크 오류가 발생했습니다.", "err");
    }
  }

  // --- 초기화 및 이벤트 바인딩 ---
  document.addEventListener("DOMContentLoaded", () => {
    const dropzone = $("dropzone");
    const fileInput = $("file-input");

    dropzone.addEventListener("click", () => fileInput.click());
    dropzone.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        fileInput.click();
      }
    });
    fileInput.addEventListener("change", () => {
      uploadFileList(fileInput.files);
      fileInput.value = "";
    });
    dropzone.addEventListener("dragover", (e) => {
      e.preventDefault();
      dropzone.classList.add("dragover");
    });
    dropzone.addEventListener("dragleave", () => dropzone.classList.remove("dragover"));
    dropzone.addEventListener("drop", (e) => {
      e.preventDefault();
      dropzone.classList.remove("dragover");
      uploadFileList(e.dataTransfer.files);
    });

    $("btn-clear-session").addEventListener("click", clearAllNow);
    $("preset-select").addEventListener("change", applyPresetToForm);

    document.querySelectorAll(".tab").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll(".tab").forEach((t) => {
          t.classList.remove("active");
          t.setAttribute("aria-selected", "false");
        });
        document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
        btn.classList.add("active");
        btn.setAttribute("aria-selected", "true");
        $(`panel-${btn.dataset.tab}`).classList.add("active");
      });
    });

    // PDF 분할 관련 컨트롤 이벤트
    $("split-file-select").addEventListener("change", () => {
      resetAndLoadSplitPreviews($("split-file-select").value || null);
    });

    $("split-mode").addEventListener("change", syncSplitModeUI);
    $("split-every-n").addEventListener("input", updateSplitSummaryText);

    $("split-ranges").addEventListener("input", () => {
      splitPreview.selected = rangesToPagesSet($("split-ranges").value, splitPreview.totalPages);
      refreshPageCardSelectionClasses();
      updateSplitSummaryText();
    });

    $("btn-load-more-previews").addEventListener("click", loadMoreSplitPreviews);

    $("btn-select-all-pages").addEventListener("click", () => {
      if (!splitPreview.totalPages) return;
      for (let p = 1; p <= splitPreview.totalPages; p += 1) splitPreview.selected.add(p);
      syncRangesInputFromSelection();
    });

    $("btn-select-odd-pages").addEventListener("click", () => {
      if (!splitPreview.totalPages) return;
      splitPreview.selected.clear();
      for (let p = 1; p <= splitPreview.totalPages; p += 2) splitPreview.selected.add(p);
      syncRangesInputFromSelection();
    });

    $("btn-select-even-pages").addEventListener("click", () => {
      if (!splitPreview.totalPages) return;
      splitPreview.selected.clear();
      for (let p = 2; p <= splitPreview.totalPages; p += 2) splitPreview.selected.add(p);
      syncRangesInputFromSelection();
    });

    $("btn-clear-selected-pages").addEventListener("click", () => {
      splitPreview.selected.clear();
      splitPreview.lastClickedPage = null;
      syncRangesInputFromSelection();
    });

    $("btn-resize-image").addEventListener("click", () => {
      const fileId = $("img-file-select").value;
      if (!fileId) return setStatus("리사이징할 이미지 파일을 선택해 주세요.", "err");
      const maxKbRaw = $("img-max-kb").value.trim();
      runBinaryEndpoint(
        "/api/images/resize",
        {
          file_id: fileId,
          preset_code: $("preset-select").value || null,
          width: Number($("img-width").value) || null,
          height: Number($("img-height").value) || null,
          max_size_kb: maxKbRaw ? Number(maxKbRaw) : null,
          fit_mode: $("img-fit-mode").value,
          output_format: $("img-format").value,
        },
        "resized.jpg"
      );
    });

    $("btn-merge-pdf").addEventListener("click", () => {
      if (mergeOrder.length < 2) return setStatus("병합할 PDF 파일 2개 이상이 필요합니다.", "err");
      runBinaryEndpoint("/api/pdfs/merge", { file_ids: mergeOrder }, "merged.pdf");
    });

    $("btn-split-pdf").addEventListener("click", () => {
      const fileId = $("split-file-select").value;
      if (!fileId) return setStatus("분할할 PDF 파일을 선택해 주세요.", "err");
      const mode = $("split-mode").value;
      const usesRanges = mode === "extract" || mode === "ranges";
      const rangesVal = $("split-ranges").value.trim();
      if (usesRanges && !rangesVal) {
        return setStatus("미리보기 카드를 클릭해 페이지를 선택하거나 범위를 입력해 주세요.", "err");
      }
      runBinaryEndpoint(
        "/api/pdfs/split",
        {
          file_id: fileId,
          mode,
          ranges: usesRanges ? rangesVal : null,
          every_n: mode === "every_n" ? Number($("split-every-n").value) : null,
        },
        mode === "extract" ? "selected_pages.pdf" : "split_result.zip"
      );
    });

    $("btn-compress-pdf").addEventListener("click", () => {
      const fileId = $("compress-file-select").value;
      if (!fileId) return setStatus("압축할 PDF 파일을 선택해 주세요.", "err");
      runBinaryEndpoint(
        "/api/pdfs/compress",
        { file_id: fileId, level: $("compress-level").value },
        "compressed.pdf"
      );
    });

    syncSplitModeUI();
    loadPresets();
    refreshSessionFiles();
  });
})();
