"use strict";

const form = document.getElementById("wav-upload");
const input = form.elements.wav;
const submit = form.querySelector('button[type="submit"]');
const indicator = form.querySelector(".wav-upload-progress");
const progress = indicator.querySelector("progress");
const status = indicator.querySelector('[role="status"]');
const chunkSize = Number(form.dataset.chunkSize);
const limit = Number(form.dataset.limit);

function sendChunk(url, blob, onProgress) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("POST", url);
    xhr.setRequestHeader("X-Upload-Token", form.elements.csrf.value);
    xhr.upload.onprogress = event => onProgress(event.loaded);
    xhr.onload = () => {
      if (xhr.status === 204) {
        resolve(null);
        return;
      }
      let result;
      try {
        result = JSON.parse(xhr.responseText);
      } catch {
        reject(new Error(xhr.status === 413
          ? "The server rejected the upload chunk because it was too large."
          : "Upload could not continue (HTTP " + xhr.status + ")."));
        return;
      }
      if (xhr.status === 201 && result.url) resolve(result.url);
      else reject(new Error(result.error || "Upload failed."));
    };
    xhr.onerror = () => reject(new Error("The connection was interrupted. Try uploading again."));
    xhr.send(blob);
  });
}

form.addEventListener("submit", async event => {
  if (!window.crypto?.randomUUID) return;
  event.preventDefault();
  if (submit.disabled) return;
  const file = input.files[0];
  if (!file) return;
  indicator.hidden = false;
  indicator.removeAttribute("data-error");
  progress.value = 0;
  if (file.size === 0 || file.size > limit) {
    status.textContent = file.size === 0 ? "Choose a non-empty WAV." : "Choose a WAV up to " + (limit / 1e9) + " GB.";
    indicator.setAttribute("data-error", "");
    return;
  }
  submit.disabled = true;
  input.disabled = true;
  const url = new URL(form.dataset.chunkUrl.replace("00000000-0000-0000-0000-000000000000", crypto.randomUUID()), location.href);
  url.searchParams.set("total", file.size);
  url.searchParams.set("filename", file.name);
  function showProgress(bytes) {
    progress.value = Math.min(100, bytes / file.size * 100);
    const text = bytes >= file.size ? "Upload sent. Validating WAV…" : "Uploading WAV… " + Math.floor(progress.value) + "%";
    if (status.textContent !== text) status.textContent = text;
  }
  try {
    showProgress(0);
    for (let offset = 0; offset < file.size; offset += chunkSize) {
      url.searchParams.set("offset", offset);
      const blob = file.slice(offset, offset + chunkSize);
      const redirect = await sendChunk(url, blob, loaded => showProgress(offset + loaded));
      if (redirect) {
        location.assign(redirect);
        return;
      }
      showProgress(offset + blob.size);
    }
    throw new Error("The upload did not finish.");
  } catch (error) {
    indicator.setAttribute("data-error", "");
    status.textContent = error.message;
    submit.disabled = false;
    input.disabled = false;
  }
});
