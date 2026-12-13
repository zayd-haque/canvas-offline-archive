// --- Module: 18_ollama_models.js ---
// Detects the models already downloaded in the local Ollama install (/api/tags via
// the app server) and renders the shared model picker used by Settings, Add Course
// and Rescan. Picking a model never changes the selected provider.

const ollamaModelState = {
  status: "unknown", // "unknown" | "loading" | "ready" | "offline" | "error"
  models: [],        // [{ name, size_bytes, parameter_size, family, quantization, embedding_only }]
  promise: null,
  fetchedAt: 0
};

const OLLAMA_MODEL_PREFERENCE = ["qwen2.5:7b", "qwen2.5:3b"];
const OLLAMA_MODEL_NAME_RE = /^[A-Za-z0-9][A-Za-z0-9._:/@+-]*$/;

function isValidOllamaModelName(name) {
  return typeof name === "string" && name.length > 0 && name.length <= 200 && OLLAMA_MODEL_NAME_RE.test(name);
}

// "llama3.2" and "llama3.2:latest" name the same Ollama model.
function sameOllamaModel(a, b) {
  const norm = n => {
    const s = String(n || "").trim().toLowerCase();
    return s && !s.slice(s.lastIndexOf("/") + 1).includes(":") ? `${s}:latest` : s;
  };
  return norm(a) !== "" && norm(a) === norm(b);
}

function usableOllamaModels() {
  return ollamaModelState.models.filter(m => !m.embedding_only);
}

function findInstalledOllamaModel(name) {
  return usableOllamaModels().find(m => sameOllamaModel(m.name, name)) || null;
}

// Fetches the installed models. Concurrent callers share one request; results are
// reused for 15 seconds unless force is set.
function refreshOllamaModels(force = false) {
  if (ollamaModelState.promise) return ollamaModelState.promise;
  if (!force && ollamaModelState.status === "ready" && Date.now() - ollamaModelState.fetchedAt < 15000) {
    return Promise.resolve(ollamaModelState);
  }
  ollamaModelState.status = "loading";
  ollamaModelState.promise = (async () => {
    try {
      const res = await fetch("/api/settings/ollama-status");
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      if (!data.running) {
        ollamaModelState.status = "offline";
        ollamaModelState.models = [];
      } else {
        const detailed = Array.isArray(data.models) ? data.models : [];
        const names = Array.isArray(data.installed_models) ? data.installed_models : [];
        ollamaModelState.models = (detailed.length ? detailed : names.map(name => ({ name })))
          .filter(m => m && isValidOllamaModelName(m.name));
        ollamaModelState.status = "ready";
      }
    } catch {
      ollamaModelState.status = "error";
      ollamaModelState.models = [];
    } finally {
      ollamaModelState.fetchedAt = Date.now();
      ollamaModelState.promise = null;
    }
    return ollamaModelState;
  })();
  return ollamaModelState.promise;
}

// The model to show as selected: the saved one if it is installed, otherwise a
// recommended Qwen model, otherwise the first installed model.
function chooseOllamaModel(current) {
  const usable = usableOllamaModels();
  if (!usable.length) return current;
  const saved = findInstalledOllamaModel(current);
  if (saved) return saved.name;
  const settingsModel = typeof state !== "undefined" ? state.settings?.ollamaModel : "";
  for (const preferred of [settingsModel, ...OLLAMA_MODEL_PREFERENCE].filter(Boolean)) {
    const hit = findInstalledOllamaModel(preferred);
    if (hit) return hit.name;
  }
  const qwen = usable.find(m => m.name.toLowerCase().startsWith("qwen"));
  return (qwen || usable[0]).name;
}

function formatOllamaModelLabel(model) {
  const bits = [];
  if (model.parameter_size) bits.push(model.parameter_size);
  if (typeof model.size_bytes === "number" && model.size_bytes > 0) {
    bits.push(`${(model.size_bytes / 1e9).toFixed(1)} GB`);
  }
  if (OLLAMA_MODEL_PREFERENCE.some(p => sameOllamaModel(p, model.name))) bits.push("tested");
  if (model.embedding_only) bits.push("embedding model, can't classify");
  return bits.length ? `${model.name} (${bits.join(" · ")})` : model.name;
}

// <option> markup for a select bound to `current`. Returns the value that ended up
// selected so callers can store it.
function ollamaModelOptionsHtml(current) {
  const status = ollamaModelState.status;
  if (status === "unknown" || status === "loading") {
    return { html: `<option value="${escapeHtml(current || "")}" selected>Detecting installed models…</option>`, value: current, usable: false };
  }
  const usable = usableOllamaModels();
  if (!usable.length) {
    const label = status === "offline" ? "Ollama isn't running"
      : status === "error" ? "Couldn't check Ollama"
      : "No models downloaded yet";
    return { html: `<option value="${escapeHtml(current || "")}" selected>${label}</option>`, value: current, usable: false };
  }
  const value = chooseOllamaModel(current);
  const html = ollamaModelState.models.map(m => {
    const selected = m.name === value ? " selected" : "";
    const disabled = m.embedding_only ? " disabled" : "";
    return `<option value="${escapeHtml(m.name)}"${selected}${disabled}>${escapeHtml(formatOllamaModelLabel(m))}</option>`;
  }).join("");
  return { html, value, usable: true };
}

function ollamaModelHintHtml() {
  const count = usableOllamaModels().length;
  const retry = `<button type="button" class="btn-text-link" data-ollama-refresh style="font-size:12px; color:var(--canvas-active-accent, #60A5FA); background:none; border:none; cursor:pointer; text-decoration:underline; padding:0;">Check again</button>`;
  switch (ollamaModelState.status) {
    case "unknown":
    case "loading":
      return "Looking for models downloaded in Ollama…";
    case "offline":
      return `Ollama isn't running on this computer. Open the Ollama app (or run <code>ollama serve</code>), then ${retry}. <a href="https://ollama.com/download" target="_blank" rel="noopener noreferrer">Get Ollama</a>.`;
    case "error":
      return `The app couldn't check Ollama. ${retry}`;
    default:
      if (!count) {
        return `Ollama is running but has no models that can classify files. Run <code>ollama pull qwen2.5:7b</code> in Terminal (or pull any chat model), then ${retry}.`;
      }
      return `${count} model${count === 1 ? "" : "s"} found in Ollama. Only models you have already downloaded are listed; nothing is downloaded automatically. ${retry}`;
  }
}

// Fills a <select> (and an optional hint element) in place, keeping the custom
// dropdown wrapper in sync. onValue receives the model that is now selected.
function fillOllamaModelSelect(select, hintEl, current, onValue) {
  if (!select) return;
  const { html, value, usable } = ollamaModelOptionsHtml(current);
  select.innerHTML = html;
  select.disabled = !usable;
  if (hintEl) hintEl.innerHTML = ollamaModelHintHtml();
  if (typeof upgradeSelectToCustomDropdown === "function" && select.dataset.customDropdownEnhanced === "true") {
    upgradeSelectToCustomDropdown(select);
  }
  if (usable && value && typeof onValue === "function") onValue(value);
}

// Wires "Check again" links inside root to re-probe Ollama and call rerender.
function bindOllamaRefreshButtons(root, rerender) {
  if (!root) return;
  root.querySelectorAll("[data-ollama-refresh]").forEach(btn => {
    btn.addEventListener("click", async e => {
      e.preventDefault();
      await refreshOllamaModels(true);
      rerender();
    });
  });
}

// Checks Ollama right before a job starts. Returns an error message, or "" when the
// chosen model is installed. Never picks another provider.
async function ollamaStartProblem(model) {
  await refreshOllamaModels(true);
  if (ollamaModelState.status === "offline") {
    return "Ollama isn't running. Open Ollama and try again, or choose another organization method.";
  }
  if (ollamaModelState.status !== "ready") return "";
  if (!usableOllamaModels().length) {
    return "Ollama has no downloaded models. Run 'ollama pull qwen2.5:7b' (or pull any chat model) and try again.";
  }
  if (!findInstalledOllamaModel(model)) {
    return `The Ollama model '${model}' isn't downloaded. Pick one of your installed models and try again.`;
  }
  return "";
}

// Select + hint markup for the Add Course and Rescan wizards. Stores the shown
// model in viewState.ollamaModel so the job starts with what the user sees.
function ollamaModelPickerHtml(prefix, viewState) {
  const { html, value, usable } = ollamaModelOptionsHtml(viewState.ollamaModel);
  if (usable && value) viewState.ollamaModel = value;
  return `<select id="${prefix}-ollama-model" class="launcher-form-input"${usable ? "" : " disabled"}>${html}</select>
    <div class="launcher-input-hint" id="${prefix}-ollama-hint"><span>${ollamaModelHintHtml()}</span></div>`;
}

// Called after a wizard renders: wires the refresh links, and on first view of the
// Ollama option starts detection and re-renders once it finishes.
function attachOllamaModelPicker(root, viewState, rerender) {
  if (viewState.aiProvider !== "ollama") return;
  bindOllamaRefreshButtons(root, rerender);
  if (ollamaModelState.status === "unknown") {
    refreshOllamaModels().then(() => {
      if (viewState.aiProvider === "ollama" && !viewState.isIngesting) rerender();
    });
  }
}
