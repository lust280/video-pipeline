(() => {
  const $ = (id) => document.getElementById(id);
  const form = $("composer");
  const prompt = $("prompt");
  const modes = form.querySelector("fieldset");
  const generate = $("generate");
  const cancel = $("cancel");
  const stage = $("stage");
  const stageStatus = $("stage-status");
  const progress = $("progress");
  const status = $("status");
  const player = $("player");
  const download = $("download");
  const error = $("form-error");
  const hint = $("backend-hint");
  let backends;
  let busy = false;
  let jobId = null;

  async function api(path, options) {
    const response = await fetch(path, options);
    const body = await response.json().catch(() => null);
    if (!response.ok) {
      const error = new Error(body?.detail?.[0]?.msg || body?.detail || `HTTP ${response.status}`);
      error.status = response.status;
      throw error;
    }
    return body;
  }

  function post(path, body) {
    return api(path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
  }

  function updateMode() {
    const backend = form.elements.backend.value;
    const vast = backends?.vast;
    hint.textContent = backend === "preview"
      ? "Renders a storyboard on the server CPU."
      : vast?.available === false
        ? `GPU unavailable: ${vast.reason || "Choose Preview to continue."}`
        : "GPU time may be billed by Vast.ai.";
    generate.disabled = busy || backends?.[backend]?.available === false;
  }

  function setBusy(value) {
    busy = value;
    modes.disabled = value;
    stage.classList.toggle("is-busy", value);
    $("stage-icon").hidden = value;
    progress.hidden = !value;
    cancel.hidden = !value || !jobId;
    if (!value) cancel.disabled = false;
    updateMode();
  }

  function showError(message) {
    error.textContent = message;
    error.hidden = !message;
  }

  function showVideo(job) {
    player.muted = true;
    player.src = job.video_url;
    player.hidden = false;
    stageStatus.hidden = true;
    download.href = job.download_url || `${job.video_url}?download=1`;
    download.hidden = false;
  }

  function render(job) {
    const percent = Math.max(0, Math.min(100, Math.round((job.progress || 0) * 100)));
    progress.textContent = `${percent}%`;
    status.textContent = job.error || job.message || job.state;
    if (job.state === "done" && job.video_url) showVideo(job);
  }

  async function loadHistory() {
    const historyStatus = $("history-status");
    try {
      const jobs = await api("/api/jobs");
      const entries = jobs.map((job) => {
        const item = document.createElement("li");
        const playable = job.state === "done" && job.video_url;
        const entry = document.createElement(playable ? "a" : "div");
        entry.className = "history-entry";
        if (playable) {
          entry.href = job.video_url;
          const thumbnail = document.createElement("video");
          thumbnail.className = "history-thumb";
          thumbnail.src = `${job.video_url}#t=0.1`;
          thumbnail.preload = "metadata";
          thumbnail.muted = true;
          thumbnail.playsInline = true;
          thumbnail.setAttribute("aria-hidden", "true");
          entry.append(thumbnail);
          entry.addEventListener("click", (event) => {
            if (busy || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
            event.preventDefault();
            showVideo(job);
            player.focus({ preventScroll: true });
            stage.scrollIntoView({ block: "nearest" });
          });
        }
        const description = document.createElement("div");
        const title = document.createElement("span");
        title.className = "job-title";
        title.textContent = job.title || "Untitled";
        const meta = document.createElement("span");
        meta.className = "job-meta";
        meta.textContent = `${job.backend === "vast" ? "GPU" : "Preview"} · ${job.state === "done" ? "Complete" : job.state}`;
        description.append(title, meta);
        entry.append(description);
        item.append(entry);
        return item;
      });
      $("history").replaceChildren(...entries);
      historyStatus.textContent = "No generations yet.";
      historyStatus.hidden = entries.length > 0;
    } catch (err) {
      historyStatus.textContent = `Could not load generations. ${err.message}`;
      historyStatus.hidden = false;
    }
  }

  async function track(job) {
    render(job);
    while (!["done", "error", "cancelled"].includes(job.state)) {
      await new Promise((resolve) => setTimeout(resolve, 1500));
      try {
        job = await api(`/api/jobs/${job.id}`);
        render(job);
      } catch (err) {
        if (err.status === 404) throw err;
        status.textContent = `Reconnecting… ${err.message}`;
      }
    }
  }

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (generate.disabled) return;
    const manifest = prompt.value.trim();
    if (!manifest) {
      showError("Enter a prompt to generate a video.");
      prompt.focus();
      return;
    }
    const backend = form.elements.backend.value;
    showError("");
    player.hidden = true;
    player.removeAttribute("src");
    player.load();
    download.hidden = true;
    stageStatus.hidden = false;
    progress.textContent = "0%";
    status.textContent = "Preparing your prompt…";
    setBusy(true);
    try {
      // The director endpoint exports a different schema. Jobs accept the original prompt or web manifest.
      await post("/api/director-manifest", { manifest });
      const job = await post("/api/jobs", { manifest, backend });
      jobId = job.id;
      cancel.hidden = false;
      await track(job);
    } catch (err) {
      status.textContent = err.message;
    } finally {
      jobId = null;
      setBusy(false);
      loadHistory();
    }
  });

  cancel.addEventListener("click", async () => {
    if (!jobId || cancel.disabled) return;
    const id = jobId;
    cancel.disabled = true;
    try {
      await api(`/api/jobs/${id}/cancel`, { method: "POST" });
    } catch (err) {
      if (jobId === id) {
        showError(err.message);
        cancel.disabled = false;
      }
    }
  });

  player.addEventListener("error", () => {
    player.hidden = true;
    stageStatus.hidden = false;
    status.textContent = "Could not play this video. Try downloading the MP4.";
  });

  modes.addEventListener("change", updateMode);
  updateMode();
  api("/api/config").then((config) => {
    backends = config.backends;
    updateMode();
  }).catch(() => {});
  loadHistory();
})();
