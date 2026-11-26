"use strict";

const form = document.getElementById("jibs-upload");
const submit = form.querySelector('button[type="submit"]');
const status = document.getElementById("jibs-upload-status");
const batchProgress = document.getElementById("jibs-upload-progress");
const rows = [...form.querySelectorAll("[data-filename]")];
submit.disabled = false;

function setTrackStatus(row, state, message) {
  const indicator = row.querySelector(".jibs-track-status");
  const progress = indicator.querySelector("progress");
  indicator.dataset.state = state;
  if (state === "uploading") progress.removeAttribute("value");
  else progress.value = state === "uploaded" ? 1 : 0;
  indicator.querySelector("[data-result]").textContent = message;
}

function updateBatchProgress() {
  const uploaded = rows.filter(row => row.dataset.done === "true").length;
  batchProgress.value = uploaded;
  status.textContent = uploaded + " of " + rows.length + " tracks uploaded.";
}

form.addEventListener("submit", async event => {
  event.preventDefault();
  submit.disabled = true;
  batchProgress.parentElement.hidden = false;
  updateBatchProgress();
  const pending = rows.filter(row => row.dataset.done !== "true");
  for (const row of pending) {
    row.querySelector("select").disabled = true;
    setTrackStatus(row, "queued", "Queued");
  }
  for (const row of pending) {
    const song = row.querySelector("select");
    const payload = new FormData();
    payload.set("csrf", form.elements.csrf.value);
    payload.set("filename", row.dataset.filename);
    payload.set("song_id", song.value);
    setTrackStatus(row, "uploading", "Uploading…");
    try {
      const response = await fetch(form.action, {method: "POST", body: payload, redirect: "error"});
      if (response.status !== 204) {
        const detail = await response.json().catch(() => ({}));
        throw new Error(detail.error || "Upload failed.");
      }
      row.dataset.done = "true";
      setTrackStatus(row, "uploaded", "Uploaded");
      updateBatchProgress();
    } catch (error) {
      setTrackStatus(row, "failed", error.message);
    }
  }
  const remaining = rows.filter(row => row.dataset.done !== "true");
  for (const row of remaining) row.querySelector("select").disabled = false;
  submit.disabled = remaining.length === 0;
  if (remaining.length) submit.textContent = "Retry failed uploads";
});
