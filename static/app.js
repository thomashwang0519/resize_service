(() => {
  "use strict";

  const SESSION_KEY = "resize_service_tab_token";
  let sessionToken = sessionStorage.getItem(SESSION_KEY) || null;
  let sessionFiles = [];
  let mergeOrder = [];
  let presets = [];
  let lastResultUrl = null;
  // 원본 파일명은 서버에 저장하지 않고 브라우저 메모리에만 매핑
  const localNames = new Map();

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

  // 페이지 이탈 시 즉시 서버 임시 파일·DB 세션 삭제
  window.addEventListener("pagehide", clearSessionBeacon);

  function renderFiles() {
    const wrap = $("file-list-wrap");
    const list = $("file-list");
    const badge = $("session-badge");
    const clearBtn = $("btn-clear-session");

    if (!sessionFiles.length) {
      wrap.classList.add("hidden");
      badge.textContent = "활성 파일 없음";
      clearBtn.disabled = true;
    } else {
      wrap.classList.remove("hidden");
      const totalBytes = sessionFiles.reduce((acc, f) => acc + f.size_bytes, 0);
      badge.textContent = `${sessionFiles.length}개 파일 · ${fmtBytes(totalBytes)}`;
      $("quota-info").textContent = `누적 ${fmtBytes(totalBytes)}`;
      clearBtn.disabled = false;
    }

    list.innerHTML = "";
    sessionFiles.forEach((f) => {
      const li = document.createElement("li");
      li.className = "file-item";

      const info = document.createElement("div");
      const name = document.createElement("strong");
      name.textContent = localNames.get(f.file_id) || `${f.file_id.slice(0, 8)}.${f.ext}`;
      const meta = document.createElement("span");
      meta.className = "file-meta";
      const detail = f.kind === "image"
        ? `${f.width}×${f.height}px · ${fmtBytes(f.size_bytes)}`
        : `${f.page_count}p · ${fmtBytes(f.size_bytes)}`;
      meta.textContent = `[${f.ext.toUpperCase()}] ${detail}`;
      info.append(name, meta);

      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "btn btn-ghost btn-sm";
      delBtn.textContent = "삭제";
      delBtn.addEventListener("click", () => deleteSingleFile(f.file_id));

      li.append(info, delBtn);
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
        opt.textContent = localNames.get(f.file_id) || `${f.file_id.slice(0, 8)}.${f.ext}`;
        el.appendChild(opt);
      });
      if (items.some((f) => f.file_id === prev)) el.value = prev;
    };

    fillSelect($("img-file-select"), images, "이미지 파일을 먼저 업로드하세요");
    fillSelect($("split-file-select"), pdfs, "PDF 파일을 먼저 업로드하세요");
    fillSelect($("compress-file-select"), pdfs, "PDF 파일을 먼저 업로드하세요");

    // PDF 병합 순서 리스트 동기화
    const pdfIds = new Set(pdfs.map((p) => p.file_id));
    mergeOrder = mergeOrder.filter((id) => pdfIds.has(id));
    pdfs.forEach((p) => {
      if (!mergeOrder.includes(p.file_id)) mergeOrder.push(p.file_id);
    });
    renderMergeOrder(pdfs);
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

      const title = document.createElement("span");
      title.textContent = `${idx + 1}. ${localNames.get(id) || id.slice(0, 8)} (${f.page_count}p)`;

      const btns = document.createElement("div");
      btns.style.display = "flex";
      btns.style.gap = "6px";

      const up = document.createElement("button");
      up.type = "button";
      up.className = "btn btn-ghost btn-sm";
      up.textContent = "▲";
      up.disabled = idx === 0;
      up.addEventListener("click", () => {
        [mergeOrder[idx - 1], mergeOrder[idx]] = [mergeOrder[idx], mergeOrder[idx - 1]];
        renderMergeOrder(pdfs);
      });

      const down = document.createElement("button");
      down.type = "button";
      down.className = "btn btn-ghost btn-sm";
      down.textContent = "▼";
      down.disabled = idx === mergeOrder.length - 1;
      down.addEventListener("click", () => {
        [mergeOrder[idx], mergeOrder[idx + 1]] = [mergeOrder[idx + 1], mergeOrder[idx]];
        renderMergeOrder(pdfs);
      });

      btns.append(up, down);
      li.append(title, btns);
      ul.appendChild(li);
    });
  }

  async function uploadFileList(fileList) {
    if (!fileList || !fileList.length) return;
    const form = new FormData();
    const names = [];
    for (const file of fileList) {
      form.append("files", file);
      names.push(file.name);
    }

    setStatus("파일 검증 및 임시 업로드 중...");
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
      setStatus(`${data.files.length}개 파일 업로드 완료 (메타데이터는 변환 시 자동 제거됩니다).`, "ok");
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
      setStatus("선택한 파일을 즉시 삭제했습니다.", "ok");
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
    renderFiles();
    $("result-card").classList.add("hidden");
    setStatus("서버 임시 파일과 세션 정보를 즉시 완전 삭제했습니다.", "ok");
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
    setStatus("변환 처리 중...");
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
        `원본: ${fmtBytes(origBytes)}`,
        `결과: ${fmtBytes(outBytes)}`,
      ];
      if (origBytes > 0) {
        const ratio = (((outBytes - origBytes) / origBytes) * 100).toFixed(1);
        parts.push(`변화율: ${ratio}%`);
      }
      if (outW && outH) parts.push(`해상도: ${outW}×${outH}px`);
      if (quality) parts.push(`품질: ${quality}`);
      if (engine) parts.push(`엔진: ${engine}`);
      if (elapsed) parts.push(`소요: ${elapsed}ms`);

      $("result-meta").textContent = parts.join("  |  ");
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
      setStatus("변환이 완료되었습니다. 결과 파일을 다운로드하세요.", "ok");
    } catch (_) {
      setStatus("처리 중 네트워크 오류가 발생했습니다.", "err");
    }
  }

  // 이벤트 바인딩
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

    $("split-mode").addEventListener("change", () => {
      const mode = $("split-mode").value;
      $("split-ranges-wrap").classList.toggle("hidden", mode !== "ranges");
      $("split-every-n-wrap").classList.toggle("hidden", mode !== "every_n");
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
      runBinaryEndpoint(
        "/api/pdfs/split",
        {
          file_id: fileId,
          mode,
          ranges: mode === "ranges" ? $("split-ranges").value.trim() : null,
          every_n: mode === "every_n" ? Number($("split-every-n").value) : null,
        },
        "split_result.zip"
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

    loadPresets();
    refreshSessionFiles();
  });
})();
