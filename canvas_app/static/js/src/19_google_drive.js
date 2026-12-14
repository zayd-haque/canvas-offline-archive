// Google Drive upload settings: sign-in, upload options and live job progress.
let drivePollTimer = null;

async function driveRequest(url, options = {}) {
  const init = { method: options.method || "GET", headers: {} };
  if (options.body !== undefined) {
    init.headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(options.body);
  }
  const response = await fetch(url, init);
  let data = {};
  try { data = await response.json(); } catch { data = {}; }
  if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : "Request failed");
  return data;
}

function formatDriveBytes(bytes) {
  if (!bytes) return "0 MB";
  return bytes >= 1e9 ? (bytes / 1e9).toFixed(2) + " GB" : (bytes / 1e6).toFixed(1) + " MB";
}

function renderDriveJob(job) {
  const line = document.getElementById("drive-job");
  const errors = document.getElementById("drive-errors");
  const running = !!job && job.status === "running";
  document.getElementById("drive-cancel").classList.toggle("hidden", !running);
  errors.replaceChildren();
  if (!job) { line.textContent = ""; return false; }
  const counts = `${job.uploaded} new, ${job.updated} updated, ${job.unchanged} unchanged` + (job.failed ? `, ${job.failed} failed` : "");
  if (running) {
    const course = job.courses_total > 1 ? `Course ${Math.min(job.courses_done + 1, job.courses_total)} of ${job.courses_total}: ` : "";
    line.textContent = `${course}${job.course || "Preparing"} · file ${job.files_done} of ${job.files_total} · ${formatDriveBytes(job.bytes_done)} of ${formatDriveBytes(job.bytes_total)} (${counts})`;
  } else if (job.status === "error") {
    line.textContent = `Upload stopped: ${job.message || "unknown error"} (${counts})`;
  } else if (job.status === "cancelled") {
    line.textContent = `Upload stopped (${counts}).`;
  } else {
    line.textContent = `Upload finished: ${counts}.`;
  }
  for (const message of job.errors || []) {
    const item = document.createElement("li");
    item.textContent = message;
    errors.appendChild(item);
  }
  return running;
}

function renderDriveStatus(data) {
  const status = document.getElementById("drive-status");
  const clientInput = document.getElementById("drive-client-id");
  if (document.activeElement !== clientInput) clientInput.value = data.client_id || "";
  const rootInput = document.getElementById("drive-root-name");
  if (document.activeElement !== rootInput) rootInput.value = data.root_folder_name || "Canvas Offline Archive";
  document.getElementById("drive-auto-upload").checked = !!data.auto_upload;
  document.getElementById("drive-secret-status").textContent = data.client_secret_source
    ? `Client secret found in: ${data.client_secret_source}.`
    : "No client secret found. On a Mac, add it to Keychain (service canvas-offline-archive-google-oauth, account client_secret), or set GOOGLE_OAUTH_CLIENT_SECRET.";
  const signIn = data.sign_in || {};
  if (data.connected) {
    status.textContent = data.account ? `Connected as ${data.account}.` : "Connected to Google Drive.";
  } else if (signIn.status === "waiting") {
    status.textContent = "Finish signing in to Google in the browser tab that opened…";
  } else if (signIn.status === "error") {
    status.textContent = signIn.message || "Sign-in failed. Try again.";
  } else {
    status.textContent = data.client_id_configured ? "Not connected." : "Add your OAuth client ID, then connect.";
  }
  const connect = document.getElementById("drive-connect");
  connect.classList.toggle("hidden", !!data.connected);
  connect.disabled = !data.client_id_configured;
  document.getElementById("drive-disconnect").classList.toggle("hidden", !data.connected);
  const running = renderDriveJob(data.job);
  document.getElementById("drive-upload").disabled = running || !data.connected;
  clearTimeout(drivePollTimer);
  const settingsOpen = els.settingsModal && !els.settingsModal.classList.contains("hidden");
  if ((running || signIn.status === "waiting") && settingsOpen) drivePollTimer = setTimeout(loadDriveSettings, 1500);
}

async function loadDriveCourses() {
  const select = document.getElementById("drive-course");
  try {
    const data = await driveRequest("/api/courses");
    const chosen = select.value;
    const options = [new Option("All courses", "")];
    for (const name of (data.courses || []).map(c => c.name).sort((a, b) => a.localeCompare(b))) options.push(new Option(name, name));
    select.replaceChildren(...options);
    select.value = options.some(o => o.value === chosen) ? chosen : "";
  } catch { /* keep the existing list */ }
}

async function loadDriveSettings() {
  try {
    renderDriveStatus(await driveRequest("/api/drive/status"));
  } catch {
    document.getElementById("drive-status").textContent = "Google Drive settings unavailable. Check that the updated local server is running.";
  }
}

async function saveDriveSetting(body, statusText) {
  const status = document.getElementById("drive-status");
  try {
    renderDriveStatus(await driveRequest("/api/drive/settings", { method: "PUT", body }));
    if (statusText) status.textContent = statusText;
  } catch (error) {
    status.textContent = error.message || "Could not save the setting.";
  }
}

function initDriveSettings() {
  document.querySelector('[data-settings-section="drive"]')?.addEventListener("click", () => { loadDriveSettings(); loadDriveCourses(); });
  document.getElementById("drive-client-save").addEventListener("click", () => {
    const value = document.getElementById("drive-client-id").value.trim();
    if (value && !/^[A-Za-z0-9._-]+$/.test(value)) { document.getElementById("drive-status").textContent = "That does not look like a client ID."; return; }
    saveDriveSetting({ client_id: value }, "Client ID saved.");
  });
  document.getElementById("drive-root-save").addEventListener("click", () => {
    const value = document.getElementById("drive-root-name").value.trim();
    if (!value) return;
    saveDriveSetting({ root_folder_name: value }, `Uploads will go to “${value}” in My Drive.`);
  });
  document.getElementById("drive-auto-upload").addEventListener("change", e => saveDriveSetting({ auto_upload: e.target.checked }));
  document.getElementById("drive-connect").addEventListener("click", async () => {
    // Open the tab synchronously so pop-up blockers allow it, then point it at Google.
    const tab = window.open("about:blank", "_blank");
    try {
      const data = await driveRequest("/api/drive/connect", { method: "POST" });
      if (tab) { tab.opener = null; tab.location.href = data.auth_url; } else window.location.assign(data.auth_url);
      loadDriveSettings();
    } catch (error) {
      if (tab) tab.close();
      document.getElementById("drive-status").textContent = error.message || "Could not start Google sign-in.";
    }
  });
  document.getElementById("drive-disconnect").addEventListener("click", async () => {
    try { renderDriveStatus(await driveRequest("/api/drive/disconnect", { method: "POST" })); }
    catch (error) { document.getElementById("drive-status").textContent = error.message || "Could not disconnect."; }
  });
  document.getElementById("drive-upload").addEventListener("click", async () => {
    const course = document.getElementById("drive-course").value;
    const body = course ? { course_names: [course] } : { all_courses: true };
    try {
      renderDriveJob(await driveRequest("/api/drive/upload", { method: "POST", body }));
      loadDriveSettings();
    } catch (error) {
      document.getElementById("drive-job").textContent = error.message || "Could not start the upload.";
    }
  });
  document.getElementById("drive-cancel").addEventListener("click", async () => {
    try { await driveRequest("/api/drive/cancel", { method: "POST" }); } catch { /* the status poll reports it */ }
    loadDriveSettings();
  });
}
