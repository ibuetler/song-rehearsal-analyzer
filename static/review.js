"use strict";

const $ = id => document.getElementById(id);
const audio = $("audio");
const token = document.querySelector('meta[name="review-token"]').content;
const reviewUrl = document.querySelector('meta[name="review-url"]').content;
const overview = $("overview");
const waveform = $("waveform");
const palette = getComputedStyle(document.documentElement);
const color = name => palette.getPropertyValue(name).trim();
const waveformColors = {
  take: color("--take-region"),
  selected: color("--selected-region"),
  active: color("--active-region"),
  range: color("--range-region"),
  center: color("--waveform-center"),
  left: color("--accent"),
  right: color("--violet"),
  playhead: color("--playhead"),
};

let state, peaks, step, rate, total, viewStart, viewEnd;
let active = null;
let dirty = false;
let editVersion = 0;
let busy = false;
let stopAt = null;
let playingTakeId = null;
const playButtons = new Map();
let pointer = null;
let drawing = 0;
let detail = null;
let detailRequest = 0;

function status(message, error = false) {
  $("status").textContent = message;
  $("status").classList.toggle("error", error);
}

function timestamp(frame, digits = 3) {
  const units = 10 ** digits;
  const rounded = Math.round(frame / rate * units);
  const seconds = Math.floor(rounded / units);
  const parts = [Math.floor(seconds / 3600), Math.floor(seconds / 60) % 60, seconds % 60];
  const whole = parts.map(value => String(value).padStart(2, "0")).join(":");
  return digits ? whole + "." + String(rounded % units).padStart(digits, "0") : whole;
}

function precise(frame) {
  // Six decimal places retain a round trip to the original 48 kHz sample.
  return (frame / rate).toFixed(6);
}

function parseTime(text) {
  const value = text.trim();
  if (!/^\d+(?::\d+){0,2}(?:\.\d+)?$/.test(value)) return NaN;
  const parts = value.split(":").map(Number);
  if (parts.slice(1).some(part => part >= 60)) return NaN;
  return Math.round(parts.reduce((seconds, part) => seconds * 60 + part, 0) * rate);
}

function range() {
  return [parseTime($("range-start").value), parseTime($("range-end").value)];
}

function setRange(a, b) {
  $("range-start").value = precise(a);
  $("range-end").value = precise(b);
  draw();
}

function playhead() {
  return Math.min(total, Math.round(audio.currentTime * rate));
}

function seek(frame) {
  stopAt = null;
  playingTakeId = null;
  audio.volume = 1;
  audio.currentTime = Math.max(0, Math.min(total, frame)) / rate;
  updatePlayButtons();
  draw();
}

function updatePlayButtons() {
  for (const [id, control] of playButtons) {
    const playing = id === playingTakeId && !audio.paused && !audio.ended;
    const action = (playing ? "Pause " : "Play ") + control.dataset.take;
    control.textContent = playing ? "❚❚" : "▶";
    control.setAttribute("aria-label", action);
    control.title = action;
  }
}

function fitAround(frame, width) {
  width = Math.min(total, Math.max(rate * 2, width));
  viewStart = Math.round(Math.max(0, Math.min(total - width, frame - width / 2)));
  viewEnd = Math.min(total, viewStart + Math.round(width));
  $("view-start").textContent = timestamp(viewStart);
  $("view-end").textContent = timestamp(viewEnd);
  $("view-time").textContent = timestamp(viewEnd - viewStart, 0) + " visible";
  draw();
  loadDetail(viewStart, viewEnd);
}

async function loadDetail(start, end) {
  const id = ++detailRequest;
  if (end - start > 45 * rate) return;
  try {
    const loaded = await json("/waveform/detail?start=" + start + "&end=" + end);
    if (id === detailRequest) {
      detail = loaded;
      draw();
    }
  } catch {
    // The full-recording envelope remains available.
  }
}

function drawCanvas(canvas, start, end, full) {
  const ratio = window.devicePixelRatio || 1;
  const width = Math.max(1, Math.round(canvas.clientWidth * ratio));
  const height = Math.max(1, Math.round(canvas.clientHeight * ratio));
  if (canvas.width !== width || canvas.height !== height) {
    canvas.width = width;
    canvas.height = height;
  }
  const ctx = canvas.getContext("2d");
  const x = frame => (frame - start) / (end - start) * width;
  ctx.clearRect(0, 0, width, height);
  for (const take of state.takes) {
    if (take.start >= end || take.end <= start) continue;
    ctx.fillStyle = take.id === active ? waveformColors.active : take.selected ? waveformColors.selected : waveformColors.take;
    ctx.fillRect(x(take.start), 0, Math.max(2 * ratio, x(take.end) - x(take.start)), height);
  }
  const [a, b] = range();
  if (!full && a < b) {
    ctx.fillStyle = waveformColors.range;
    ctx.fillRect(x(a), 0, x(b) - x(a), height);
  }

  // The envelope is kept separately for each channel and aggregated to screen pixels.
  const zoom = !full && detail?.start === start && detail.end === end ? detail : null;
  const envelope = zoom ? zoom.peaks : peaks;
  const spacing = zoom ? zoom.step : step;
  const origin = zoom ? zoom.start : 0;
  ctx.lineWidth = 1;
  for (let channel = 0; channel < 2; channel++) {
    const center = height * (channel ? .75 : .25);
    ctx.strokeStyle = waveformColors.center;
    ctx.beginPath();
    ctx.moveTo(0, center);
    ctx.lineTo(width, center);
    ctx.stroke();
    ctx.strokeStyle = channel ? waveformColors.right : waveformColors.left;
    ctx.beginPath();
    for (let pixel = 0; pixel < width; pixel++) {
      const first = Math.floor((start - origin + pixel / width * (end - start)) / spacing);
      const last = Math.min(envelope.length, Math.ceil((start - origin + (pixel + 1) / width * (end - start)) / spacing));
      let lo = 0, hi = 0;
      for (let index = first; index < last; index++) {
        lo = Math.min(lo, envelope[index][channel]);
        hi = Math.max(hi, envelope[index][channel + 2]);
      }
      const scale = value => Math.sign(value) * Math.sqrt(Math.min(1, Math.abs(value))) * height * .23;
      ctx.moveTo(pixel + .5, center - scale(hi));
      ctx.lineTo(pixel + .5, center - scale(lo));
    }
    ctx.stroke();
  }
  if (full) {
    ctx.strokeStyle = waveformColors.left;
    ctx.lineWidth = 2 * ratio;
    ctx.strokeRect(x(viewStart), 0, x(viewEnd) - x(viewStart), height);
  }
  const cursor = x(playhead());
  ctx.fillStyle = waveformColors.playhead;
  ctx.fillRect(cursor, 0, 2 * ratio, height);
}

function draw() {
  if (drawing || !state || !peaks) return;
  drawing = requestAnimationFrame(() => {
    drawing = 0;
    drawCanvas(overview, 0, total, true);
    drawCanvas(waveform, viewStart, viewEnd, false);
  });
}

function node(tag, text) {
  const element = document.createElement(tag);
  if (text !== undefined) element.textContent = text;
  return element;
}

function button(text, callback) {
  const element = node("button", text);
  element.type = "button";
  element.addEventListener("click", callback);
  return element;
}

function labeledInput(label, type, value, change) {
  const wrapper = node("label", label);
  const input = node("input");
  input.type = type;
  if (type === "checkbox") input.checked = value;
  else {
    input.value = value;
    input.maxLength = 2000;
  }
  input.addEventListener("change", () => change(input));
  wrapper.append(input);
  return wrapper;
}

function modified(message = "Unsaved changes") {
  dirty = true;
  editVersion++;
  status(message);
  draw();
}

function selectedTake() {
  return state.takes.find(take => take.id === active);
}

function selectTake(take, frame = take.start) {
  active = take.id;
  setRange(take.start, take.end);
  seek(frame);
  if (take.start < viewStart || take.end > viewEnd) {
    fitAround((take.start + take.end) / 2, Math.max(viewEnd - viewStart, (take.end - take.start) * 1.2));
  }
  render();
}

function validBounds(start, end, skip = null) {
  if (!(0 <= start && start < end && end <= total)) {
    status("Enter a start and end inside the recording, with start before end.", true);
    return false;
  }
  if (state.takes.some(take => take.id !== skip && start < take.end && take.start < end)) {
    status("This range overlaps another take. Trim it or use Merge with next.", true);
    return false;
  }
  return true;
}

function assignSong(take, songId) {
  take.song_id = songId;
  if (songId !== null) take.selected = true;
}

function songPicker(label, value, change) {
  const select = node("select");
  select.setAttribute("aria-label", label);
  select.add(new Option("Unknown", ""));
  for (const song of state.songs) {
    select.add(new Option((song.in_setlist ? "Setlist · " : "") + song.title + " · " + song.artist, song.id));
  }
  select.value = value ?? "";
  select.onchange = () => change(select.value ? Number(select.value) : null);
  return select;
}

function isShortTake(take) {
  return take.end - take.start < 120 * rate;
}

function render() {
  state.takes.sort((a, b) => a.start - b.start);
  const rows = [];
  const shortRows = [];
  const fullList = $("full-take-list").checked;
  playButtons.clear();
  for (const [index, take] of state.takes.entries()) {
    const short = isShortTake(take);
    const row = node("tr");
    row.classList.toggle("current", take.id === active);
    row.tabIndex = 0;
    if (take.id === active) row.setAttribute("aria-current", "true");
    row.addEventListener("click", event => {
      if (!event.target.closest("button, input, select, textarea, label, a")) selectTake(take);
    });
    row.addEventListener("keydown", event => {
      if (event.target !== row || !["Enter", " "].includes(event.key)) return;
      event.preventDefault();
      selectTake(take);
      document.querySelector('#takes tr[aria-current], #short-takes tr[aria-current]')?.focus({preventScroll: true});
    });
    const title = "Take " + (index + 1);
    const name = node("th");
    name.scope = "row";
    const play = button("Play", () => {
      if (playingTakeId === take.id && !audio.paused && !audio.ended) {
        audio.pause();
        updatePlayButtons();
        return;
      }
      if (playingTakeId !== take.id || playhead() < take.start || playhead() >= take.end) {
        selectTake(take);
      }
      playingTakeId = take.id;
      stopAt = take.end;
      audio.play().catch(error => status(error.message, true));
      updatePlayButtons();
    });
    play.className = "take-play";
    play.dataset.take = title;
    playButtons.set(take.id, play);
    const takeHeading = node("div");
    takeHeading.className = "take-heading";
    takeHeading.append(node("span", title), play);
    name.append(takeHeading);

    const boundaries = node("td");
    const duration = node("td");
    duration.className = "take-duration";
    const updateDuration = () => {
      duration.textContent = ((take.end - take.start) / rate).toFixed(3) + " s";
    };
    updateDuration();
    for (const key of ["start", "end"]) {
      const label = key === "start" ? "Start" : "End";
      const controls = node("div");
      controls.className = "boundary-controls";
      const field = labeledInput(label, "text", precise(take[key]), input => {
        updateBoundary(parseTime(input.value));
      });
      const input = field.querySelector("input");
      function updateBoundary(frame, stepped = false) {
        const start = key === "start" ? frame : take.start;
        const end = key === "end" ? frame : take.end;
        if (!validBounds(start, end, take.id)) {
          input.value = precise(take[key]);
          return;
        }
        Object.assign(take, {start, end});
        updateDuration();
        if (active === take.id) setRange(start, end);
        input.value = precise(frame);
        modified();
        if (!fullList && short !== isShortTake(take)) {
          if (stepped && !short) $("short-takes-section").open = true;
          render();
        }
      }
      controls.append(field);
      for (const [arrow, direction, step] of [["↑", "Increase", 1], ["↓", "Decrease", -1]]) {
        const adjust = button(arrow, () => {
          updateBoundary(take[key] + step * Math.round(rate / 2), true);
        });
        const description = direction + " take " + (index + 1) + " " + key + " by 0.5 seconds";
        adjust.setAttribute("aria-label", description);
        adjust.title = description;
        controls.append(adjust);
      }
      boundaries.append(controls);
    }

    const songCell = node("td");
    const songs = songPicker("Song for take " + (index + 1), take.song_id, value => {
      assignSong(take, value);
      modified();
      render();
    });
    songCell.append(songs);
    const exportCell = node("td");
    exportCell.className = "take-export";
    exportCell.append(labeledInput("Select", "checkbox", take.selected, input => {
      take.selected = input.checked; modified(); count();
    }));
    const actions = node("td");
    const remove = button("Delete", () => {
      if (!confirm("Delete " + title + " from this review?")) return;
      if (playingTakeId === take.id) {
        audio.pause();
        seek(playhead());
      }
      state.takes = state.takes.filter(item => item.id !== take.id);
      if (active === take.id) active = null;
      modified();
      render();
    });
    remove.className = "take-delete";
    remove.setAttribute("aria-label", "Delete " + title);
    actions.append(remove);
    row.append(name, boundaries, duration, songCell, exportCell, actions);
    (short && !fullList ? shortRows : rows).push(row);
  }
  $("takes").replaceChildren(...rows);
  $("short-takes").replaceChildren(...shortRows);
  updatePlayButtons();
  $("takes-table").hidden = rows.length === 0;
  $("no-long-takes").hidden = fullList || rows.length > 0;
  $("short-takes-section").hidden = shortRows.length === 0;
  $("short-takes-summary").textContent = "Takes under 120 seconds (" + shortRows.length + ")";
  const index = state.takes.findIndex(take => take.id === active);
  $("active").textContent = index < 0 ? "Select a take to edit it." : "Editing take " + (index + 1);
  for (const id of ["trim", "split"]) $(id).disabled = index < 0;
  $("merge").disabled = index < 0 || index === state.takes.length - 1;
  count();
  draw();
}

function count() {
  const selected = state.takes.filter(take => take.selected).length;
  $("count").textContent = state.takes.length + " total · " + selected + " selected";
  if ($("export")) $("export").disabled = busy || !selected;
}

function newTake(start, end) {
  return {id: crypto.randomUUID(), start, end, song_id: null, group: "",
    incomplete: false, notes: "", selected: false, match_group: "", match_reviewed: false};
}

async function json(url, body) {
  const response = await fetch(reviewUrl + url.slice(1), body === undefined ? {} : {
    method: "POST", headers: {"Content-Type": "application/json", "X-Review-Token": token},
    body: JSON.stringify(body),
  });
  if (!response.ok) {
    const details = await response.json().catch(() => ({}));
    throw new Error(details.error || "Request failed (" + response.status + ").");
  }
  return response.json();
}

async function persist() {
  const version = editVersion;
  const saved = await json("/session", {revision: state.revision, takes: state.takes});
  state.revision = saved.revision;
  if (editVersion !== version) return false;
  dirty = false;
  return true;
}

async function runAction(exporting) {
  if (!state || busy) return;
  busy = true;
  $("save").disabled = true;
  count();
  try {
    status(exporting ? "Preparing export…" : "Saving review…");
    if (dirty && !(await persist())) {
      status("More edits were made while saving. Save again before exporting.");
      return;
    }
    if (exporting) {
      const result = await json("/export", {revision: state.revision});
      const format = result.mp3_only ? "MP3s" : result.mp3 ? "WAVs and MP3s" : "WAVs";
      const message = "Exported selected " + format + " to " + result.directory;
      if (result.playlist_url && $("export-result")) {
        $("export-location").textContent = message;
        $("export-playlist").href = result.playlist_url;
        $("export-download").href = result.download_url;
        $("export-jibs").hidden = !result.jibs_url;
        if (result.jibs_url) $("export-jibs").href = result.jibs_url;
        $("export-result").hidden = false;
        status(dirty ? "Unsaved changes" : "");
      } else {
        status(message + (dirty ? " · Unsaved changes" : ""));
      }
    } else {
      status("Review saved.");
    }
  } catch (error) {
    status(error.message, true);
  } finally {
    busy = false;
    $("save").disabled = false;
    count();
  }
}

function wire() {
  window.addEventListener("resize", draw);
  window.addEventListener("beforeunload", event => {
    if (dirty) { event.preventDefault(); event.returnValue = ""; }
  });
  const frameAt = (event, canvas, a, b) => {
    const rect = canvas.getBoundingClientRect();
    return Math.round(a + (b - a) * Math.min(1, Math.max(0, (event.clientX - rect.left) / rect.width)));
  };
  overview.addEventListener("click", event => {
    const frame = frameAt(event, overview, 0, total);
    seek(frame);
    fitAround(frame, viewEnd - viewStart);
  });
  waveform.addEventListener("pointerdown", event => {
    if (event.button !== 0 || pointer) return;
    pointer = {id: event.pointerId, frame: frameAt(event, waveform, viewStart, viewEnd), x: event.clientX};
    waveform.setPointerCapture(event.pointerId);
  });
  waveform.addEventListener("pointermove", event => {
    if (!pointer || pointer.id !== event.pointerId || Math.abs(event.clientX - pointer.x) < 4) return;
    const frame = frameAt(event, waveform, viewStart, viewEnd);
    setRange(Math.min(pointer.frame, frame), Math.max(pointer.frame, frame));
  });
  waveform.addEventListener("pointerup", event => {
    if (!pointer || pointer.id !== event.pointerId) return;
    const frame = frameAt(event, waveform, viewStart, viewEnd);
    if (Math.abs(event.clientX - pointer.x) < 4) seek(frame);
    else setRange(Math.min(pointer.frame, frame), Math.max(pointer.frame, frame));
    pointer = null;
  });
  waveform.addEventListener("pointercancel", () => { pointer = null; });

  for (const event of ["play", "pause", "ended"]) {
    audio.addEventListener(event, updatePlayButtons);
  }
  audio.addEventListener("timeupdate", () => {
    if (stopAt !== null && playhead() >= stopAt) {
      const end = stopAt;
      audio.pause();
      seek(end);
    }
    draw();
  });
  $("zoom-in").onclick = () => fitAround(playhead(), (viewEnd - viewStart) / 2);
  $("zoom-out").onclick = () => fitAround(playhead(), (viewEnd - viewStart) * 2);
  $("fit").onclick = () => fitAround(total / 2, total);
  $("start-here").onclick = () => { $("range-start").value = precise(playhead()); draw(); };
  $("end-here").onclick = () => { $("range-end").value = precise(playhead()); draw(); };
  for (const id of ["range-start", "range-end"]) $(id).addEventListener("input", draw);
  $("add").onclick = () => {
    const [start, end] = range();
    if (!validBounds(start, end)) return;
    const take = newTake(start, end);
    state.takes.push(take);
    modified();
    selectTake(take);
  };
  $("trim").onclick = () => {
    const take = selectedTake();
    const [start, end] = range();
    if (!take || !validBounds(start, end, take.id)) return;
    Object.assign(take, {start, end});
    modified();
    render();
  };
  $("split").onclick = () => {
    const take = selectedTake();
    const frame = playhead();
    if (!take || !(take.start < frame && frame < take.end)) {
      status("Move the playhead inside the active take to split it.", true);
      return;
    }
    const later = {...take, id: crypto.randomUUID(), start: frame};
    take.end = frame;
    state.takes.push(later);
    modified();
    selectTake(later);
  };
  $("merge").onclick = () => {
    const take = selectedTake();
    const next = state.takes[state.takes.indexOf(take) + 1];
    if (!take || !next) return;
    const conflict = take.song_id !== next.song_id;
    if (conflict && !confirm("The next take has a different song. Merge and keep the active assignment?")) return;
    take.end = next.end;
    take.selected ||= next.selected;
    take.incomplete ||= next.incomplete;
    take.notes = [...new Set([take.notes, next.notes].filter(Boolean))].join(" · ").slice(0, 2000);
    state.takes = state.takes.filter(item => item.id !== next.id);
    setRange(take.start, take.end);
    modified();
    render();
  };
  $("save").onclick = () => runAction(false);
  $("full-take-list").onchange = render;
  if ($("export")) $("export").onclick = () => runAction(true);
}

async function start() {
  try {
    const [loaded, envelope] = await Promise.all([json("/session"), json("/waveform")]);
    state = loaded;
    peaks = envelope.peaks;
    step = envelope.step;
    rate = state.sample_rate;
    total = state.frames;
    $("source").textContent = state.source.path.split("/").pop() + " · 48 kHz stereo";
    $("source-end").textContent = timestamp(total);
    fitAround(total / 2, total);
    wire();
    render();
    status("Drag on the waveform or enter a range to add a take.");
  } catch (error) {
    status(error.message, true);
  }
}

start();
