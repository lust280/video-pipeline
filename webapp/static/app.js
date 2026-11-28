(() => {
  const $ = (id) => document.getElementById(id);
  const ta = $("manifest"), backend = $("backend"), gen = $("generate"), cancelBtn = $("cancel");
  const bar = $("bar"), statusEl = $("status"), player = $("player"), dl = $("download"), logEl = $("log"), formErr = $("form-error"), hint = $("backend-hint");
  let timer = null, jobId = null, cfg = null;

  async function api(path, opts) {
    const r = await fetch(path, opts);
    let body = null;
    try { body = await r.json(); } catch (_) {}
    if (!r.ok) throw new Error((body && (body.detail?.[0]?.msg || body.detail)) || `HTTP ${r.status}`);
    return body;
  }

  async function loadDefault() {
    const m = await api("/api/default-manifest");
    ta.value = JSON.stringify(m, null, 2);
  }

  async function loadConfig() {
    cfg = await api("/api/config");
    const v = cfg.backends.vast;
    const upd = () => {
      hint.textContent = backend.value === "vast"
        ? (v.available ? `Vast backend ready (${v.mode}). GPU time is billed by Vast.ai.` : `Vast backend not configured: ${v.reason}`)
        : "Preview renders a storyboard video on the server CPU, no API keys.";
    };
    backend.addEventListener("change", upd); upd();
  }

  function setBusy(busy) { gen.disabled = busy; cancelBtn.hidden = !busy; }

  function render(job) {
    bar.style.width = `${Math.round(job.progress * 100)}%`;
    statusEl.className = "status" + (job.state === "done" ? " ok" : job.state === "error" ? " err" : "");
    statusEl.textContent = `[${job.state}] ${Math.round(job.progress * 100)}% - ${job.error || job.message}`;
    logEl.textContent = (job.log || []).join("\n");
    if (job.state === "done" && job.video_url) {
      player.src = job.video_url + "?t=" + Date.now(); player.hidden = false;
      dl.href = job.download_url; dl.hidden = false; dl.setAttribute("download", "");
    }
  }

  async function poll() {
    try {
      const job = await api(`/api/jobs/${jobId}`);
      render(job);
      if (["done", "error", "cancelled"].includes(job.state)) { clearInterval(timer); timer = null; setBusy(false); }
    } catch (e) { statusEl.textContent = "Lost contact with the server: " + e.message; }
  }

  gen.addEventListener("click", async () => {
    formErr.hidden = true; player.hidden = true; dl.hidden = true; player.removeAttribute("src");
    setBusy(true); bar.style.width = "0%";
    try {
      const job = await api("/api/jobs", { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ manifest: ta.value, backend: backend.value }) });
      jobId = job.id; render(job);
      timer = setInterval(poll, 1500);
    } catch (e) { formErr.textContent = e.message; formErr.hidden = false; setBusy(false); statusEl.textContent = "Idle."; }
  });

  cancelBtn.addEventListener("click", async () => {
    try { await api(`/api/jobs/${jobId}/cancel`, { method: "POST" }); } catch (e) { formErr.textContent = e.message; formErr.hidden = false; }
  });
  $("reset").addEventListener("click", loadDefault);

  loadDefault(); loadConfig();
})();
