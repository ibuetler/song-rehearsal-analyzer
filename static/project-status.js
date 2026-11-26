"use strict";

let recordings = document.getElementById("project-recordings");

async function refreshRecordings() {
  try {
    const response = await fetch(recordings.dataset.pollUrl, {redirect: "manual"});
    if (response.ok) {
      const documentFragment = new DOMParser().parseFromString(await response.text(), "text/html");
      const updated = documentFragment.getElementById("project-recordings");
      if (updated && !recordings.isEqualNode(updated)) {
        recordings.replaceWith(updated);
        recordings = updated;
      }
    } else if (response.type === "opaqueredirect" || response.status === 401) {
      return;
    }
  } catch {
    // A temporary network error can be retried on the next poll.
  }
  if (recordings.dataset.pollUrl) setTimeout(refreshRecordings, 10000);
}

if (recordings.dataset.pollUrl) setTimeout(refreshRecordings, 10000);
