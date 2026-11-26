"use strict";

const player = document.getElementById("playlist-audio");
const nowPlaying = document.getElementById("playlist-track");
const previousButton = document.getElementById("playlist-previous");
const nextButton = document.getElementById("playlist-next");
let current = null;

function adjacentTrack(direction) {
  const item = current?.closest("li");
  const adjacent = direction === "previous" ? item?.previousElementSibling : item?.nextElementSibling;
  return adjacent?.querySelector("[data-track-url]");
}

function setTrackControl(track, playing) {
  track.querySelector(".playlist-icon").textContent = playing ? "❚❚" : "▶";
  track.setAttribute("aria-label", (playing ? "Pause " : "Play ") + track.dataset.trackTitle);
}

function selectTrack(track) {
  if (current !== track) {
    if (current) setTrackControl(current, false);
    current?.removeAttribute("aria-current");
    current = track;
    current.setAttribute("aria-current", "true");
    player.src = track.dataset.trackUrl;
    nowPlaying.textContent = track.dataset.trackTitle;
    previousButton.disabled = !adjacentTrack("previous");
    nextButton.disabled = !adjacentTrack("next");
  }
}

function skipTrack(direction) {
  const track = adjacentTrack(direction);
  if (!track) return;
  if (player.paused || player.ended) selectTrack(track);
  else playTrack(track);
}

function playTrack(track) {
  selectTrack(track);
  player.play().catch(error => {
    if (current === track && error.name !== "AbortError") {
      nowPlaying.textContent = error.name === "NotAllowedError"
        ? "Press Play to start the playlist."
        : "Could not play " + track.dataset.trackTitle + ".";
    }
  });
}

for (const track of document.querySelectorAll("[data-track-url]")) {
  setTrackControl(track, false);
  track.addEventListener("click", () => {
    if (current === track && !player.paused) player.pause();
    else playTrack(track);
  });
}
player.addEventListener("play", () => {
  if (current) {
    setTrackControl(current, true);
    nowPlaying.textContent = current.dataset.trackTitle;
  }
});

player.addEventListener("pause", () => {
  if (current) setTrackControl(current, false);
});

player.addEventListener("ended", () => {
  if (current) setTrackControl(current, false);
  const next = adjacentTrack("next");
  if (next) playTrack(next);
});
previousButton.addEventListener("click", () => skipTrack("previous"));
nextButton.addEventListener("click", () => skipTrack("next"));

const firstTrack = document.querySelector(".playlist-batch[open] [data-track-url]");
if (firstTrack) selectTrack(firstTrack);
