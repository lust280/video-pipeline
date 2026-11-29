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
  const autoReferences = $("auto-references");
  const frameInputs = [...referenceFields.querySelectorAll('input[type="file"]')];
  const review = $("plan-review");
  const sceneList = $("plan-scenes");
  let plan;
  let planning = false;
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
    const supportsReferences = backend === "vast";
    useReferences.disabled = planning || busy || !supportsReferences;
    referenceFields.hidden = !supportsReferences || !useReferences.checked;
    const automatic = Boolean(vast?.automatic_references) && autoReferences.checked;
    autoReferences.disabled = !vast?.automatic_references || busy;
    $("manual-reference-grid").hidden = automatic;
    $("manual-reference-hint").hidden = automatic;
    $("auto-reference-hint").textContent = !backends ? "Checking image generation availability…"
      : !vast?.automatic_references ? "Automatic image generation is not configured."
      : automatic ? "Generates seven billable reference images before starting GPU rendering." : "";
    for (const input of frameInputs) {
      input.required = !referenceFields.hidden && !automatic;
    }
    $("renovation").disabled = busy;
    hint.textContent = backend === "preview"
      ? "Renders a storyboard on the server CPU."
      : vast?.available === false
        ? `GPU unavailable: ${vast.reason || "Choose Preview to continue."}`
        : "GPU time may be billed by Vast.ai.";
    const guided = supportsReferences && useReferences.checked;
    review.hidden = guided || !plan;
    review.disabled = busy || guided;
    generate.textContent = planning ? "Planning…" : guided || plan ? "Generate video" : "Plan video";
    generate.disabled = planning || busy || ((guided || plan) && backends?.[backend]?.available === false);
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

  useReferences.addEventListener("change", updateMode);
  autoReferences.addEventListener("change", updateMode);

  function clearPlan() {
    plan = null;
    updateMode();
  }

  prompt.addEventListener("input", clearPlan);
  $("replan").addEventListener("click", clearPlan);

  function showPlan(result) {
    plan = result.plan;
    const { length_s, aspect } = plan.brief;
    const source = result.method === "model" ? "" : result.method === "supplied"
      ? " Using your supplied scene plan." : " Drafted locally. Review the prompts before rendering.";
    $("plan-summary").textContent = `${length_s} seconds · ${aspect} · ${plan.scenes.length} scenes.${source}`;
    sceneList.replaceChildren(...plan.scenes.map((scene, index) => {
      const section = document.createElement("div");
      const label = document.createElement("label");
      label.textContent = `${index + 1}. ${scene.title} · ${scene.duration_s}s`;
      const edit = document.createElement("textarea");
      edit.rows = 3;
      edit.required = true;
      edit.value = scene.prompt;
      edit.addEventListener("input", () => { scene.prompt = edit.value; });
      label.append(edit);
      section.append(label);
      if (index > 0) {
        const continuity = document.createElement("label");
        const checkbox = document.createElement("input");
        checkbox.type = "checkbox";
        checkbox.checked = scene.continue_previous;
        checkbox.addEventListener("change", () => { scene.continue_previous = checkbox.checked; });
        continuity.append(checkbox, " Continue from the previous frame");
        section.append(continuity);
      }
      return section;
    }));
  }

  function encodeFrame(file) {
    if (!file || file.size > 1_000_000) {
      throw new Error("Choose seven reference images up to 1 MB each.");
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
    const guided = backend === "vast" && useReferences.checked;
    showError("");
    if (!guided && !plan) {
      planning = true;
      prompt.disabled = true;
      updateMode();
      try {
        showPlan(await post("/api/video-plan", { manifest }));
      } catch (err) {
        showError(err.message);
      } finally {
        planning = false;
        prompt.disabled = false;
        updateMode();
      }
      return;
    }
    player.hidden = true;
    player.removeAttribute("src");
    player.load();
    download.hidden = true;
    stageStatus.hidden = false;
    progress.textContent = "0%";
    status.textContent = "Preparing your prompt…";
    setBusy(true);
    try {
      let job;
      if (guided) {
        status.textContent = "Preparing reference frames…";
        const automatic = Boolean(backends?.vast?.automatic_references) && autoReferences.checked;
        const frames = automatic ? null : await Promise.all(frameInputs.map((input) => encodeFrame(input.files[0])));
        job = await post("/api/renovation-jobs", { brief: manifest, duration: Number($("duration").value), frames });
      } else {
        job = await post("/api/jobs", { manifest: JSON.stringify(plan), backend });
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
