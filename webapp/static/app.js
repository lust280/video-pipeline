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
  const useReferences = $("use-references");
  const referenceFields = $("reference-fields");
  const frameInputs = [...referenceFields.querySelectorAll('input[type="file"]')];
  const fixedCamera = $("fixed-camera");
  const fixedFields = $("fixed-camera-fields");
  const fixedInputs = [...fixedFields.querySelectorAll('input[type="file"]')];
  let backends;
  let seedvrAvailable = false;
  let displayedJob = null;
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
    const supportsReferences = backend === "vast";
    const fixed = supportsReferences && fixedCamera.checked;
    $("fixed-camera-options").hidden = !supportsReferences;
    fixedCamera.disabled = busy;
    fixedFields.hidden = !fixed;
    $("fixed-finish").disabled = busy || !seedvrAvailable;
    $("fixed-actions").required = fixed;
    for (const input of fixedInputs) {
      input.required = fixed;
      input.disabled = busy || !fixed;
    }
    useReferences.disabled = busy || !supportsReferences || fixed;
    referenceFields.hidden = !supportsReferences || !useReferences.checked || fixed;
    for (const input of frameInputs) {
      input.required = !referenceFields.hidden;
    }
    $("renovation").disabled = busy;
    hint.textContent = backend === "preview"
      ? "Renders a storyboard on the server CPU."
      : vast?.available === false
        ? `GPU unavailable: ${vast.reason || "Choose Preview to continue."}`
        : "GPU time may be billed by Vast.ai.";
    generate.textContent = "Generate video";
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
    $("seedvr-options").disabled = value;
    updateMode();
  }

  function showError(message) {
    error.textContent = message;
    error.hidden = !message;
  }

  function showVideo(job) {
    displayedJob = job;
    $("seedvr-options").hidden = !seedvrAvailable;
    $("seedvr-error").hidden = true;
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
        meta.textContent = `${job.backend === "seedvr" ? "SeedVR2" : job.backend === "vast" ? "GPU" : "Preview"} · ${job.state === "done" ? "Complete" : job.state}`;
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

  useReferences.addEventListener("change", updateMode);
  fixedCamera.addEventListener("change", updateMode);

  function encodeFrame(file) {
    if (!file || file.size > 1_000_000) {
      throw new Error("Choose reference images up to 1 MB each.");
    }
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(reader.result.split(",")[1]);
      reader.onerror = () => reject(new Error("Could not read a reference image."));
      reader.readAsDataURL(file);
    });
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
    const fixed = backend === "vast" && fixedCamera.checked;
    const guided = backend === "vast" && useReferences.checked;
    showError("");
    player.hidden = true;
    player.removeAttribute("src");
    player.load();
    download.hidden = true;
    displayedJob = null;
    $("seedvr-options").hidden = true;
    stageStatus.hidden = false;
    progress.textContent = "0%";
    status.textContent = "Preparing your prompt…";
    setBusy(true);
    try {
      let job;
      if (fixed) {
        const frames = await Promise.all(fixedInputs.map((input) => encodeFrame(input.files[0])));
        const actions = $("fixed-actions").value.split(/\r?\n/).map((line) => line.trim()).filter(Boolean);
        const width = seedvrAvailable && $("fixed-finish").checked ? Number($("fixed-resolution").value) : null;
        job = await post("/api/fixed-camera-jobs", { brief: manifest, actions, frames, width });
      } else if (guided) {
        status.textContent = "Preparing reference frames…";
        const frames = await Promise.all(frameInputs.map((input) => encodeFrame(input.files[0])));
        job = await post("/api/renovation-jobs", { brief: manifest, duration: Number($("duration").value), frames });
      } else {
        job = await post("/api/jobs", { manifest, backend, automatic: backend === "vast" });
      }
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

  $("seedvr-start").addEventListener("click", async () => {
    if (busy || !displayedJob || !seedvrAvailable) return;
    const source = displayedJob;
    const seedError = $("seedvr-error");
    seedError.hidden = true;
    setBusy(true);
    try {
      const job = await post(`/api/jobs/${source.id}/upscale`, {
        width: Number($("seedvr-size").value), fps: Number($("seedvr-fps").value),
      });
      player.pause();
      player.hidden = true;
      stageStatus.hidden = false;
      jobId = job.id;
      cancel.hidden = false;
      await track(job);
    } catch (error) {
      seedError.textContent = error.message;
      seedError.hidden = false;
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
    seedvrAvailable = config.seedvr === true;
    for (const select of [$("fixed-resolution"), $("seedvr-size")]) {
      select.querySelector('[value="2160"]').disabled = config.fixed_seedvr_max_width === 1080;
      if (select.selectedOptions[0].disabled) select.value = "1080";
    }
    $("seedvr-options").hidden = !seedvrAvailable || !displayedJob;
    updateMode();
  }).catch(() => {});
  loadHistory();
})();
