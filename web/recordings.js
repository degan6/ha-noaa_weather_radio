const clips = document.querySelector("#clips");
const archive = document.querySelector("#archive");

const jump = document.querySelector("#jump");
const day = document.querySelector("#day");
const time = document.querySelector("#time");
const status = document.querySelector("#jump-status");
const play = jump.querySelector("button");
const portland = new Intl.DateTimeFormat("sv-SE", {
  timeZone: "America/Los_Angeles", year: "numeric", month: "2-digit", day: "2-digit"
});
let slots = [];

function updateDays() {
  const selected = day.value;
  const today = portland.format(new Date());
  const yesterday = portland.format(Date.now() - 86400000);
  day.replaceChildren();
  for (const date of new Set(slots.map(slot => slot.slice(0, 10)))) {
    const label = date === today ? "Today" : date === yesterday ? "Yesterday" : date;
    day.add(new Option(label, date));
  }
  if (selected && slots.some(slot => slot.startsWith(selected))) day.value = selected;
  play.disabled = !slots.length;
}

async function refresh() {
  try {
    const response = await fetch("/recordings/index.json", {cache: "no-store"});
    if (!response.ok) throw new Error();
    slots = await response.json();
    updateDays();
    const selected = clips.value;
    clips.replaceChildren(new Option("Choose a five-minute interval", ""));
    for (const slot of slots) {
      const [date, time] = slot.split("T");
      const zone = time.endsWith("-0700") ? "PDT" : "PST";
      clips.add(new Option(`${date} · ${time.slice(0, 5).replace("-", ":")} ${zone}`, slot));
    }
    clips.disabled = !slots.length;
    if (!slots.length) clips.options[0].text = "Waiting for recordings";
    if (slots.includes(selected)) clips.value = selected;
  } catch {
    if (clips.disabled) clips.replaceChildren(new Option("Recordings unavailable", ""));
  }
}

function loadClip() {
  selectTranscript();
  archive.onloadedmetadata = null;
  status.textContent = "";
  archive.pause();
  if (clips.value) archive.src = `/recordings/${clips.value}.mp3`;
  else archive.removeAttribute("src");
}

clips.onchange = loadClip;
jump.onsubmit = event => {
  event.preventDefault();
  const [, minute] = time.value.split(":").map(Number);
  const prefix = day.value + "T" + time.value.slice(0, 2) + "-" +
    String(Math.floor(minute / 5) * 5).padStart(2, "0");
  const matches = slots.filter(slot => slot.startsWith(prefix));
  if (!matches.length) {
    status.textContent = "No recording at this time. Choose another time or a clip below.";
    return;
  }
  if (matches.length > 1) {
    status.textContent = "This hour occurred twice. Choose the PDT or PST clip below.";
    return;
  }
  clips.value = matches[0];
  loadClip();
  const offset = (minute % 5) * 60;
  archive.onloadedmetadata = () => {
    // A partial first clip may have started after the slot boundary.
    const start = Math.max(0, 300 - archive.duration);
    if (offset + 1 < start) {
      archive.pause();
      status.textContent = "Recording started later. Press play to hear the start of this clip.";
      return;
    }
    archive.currentTime = Math.max(0, offset - start);
    status.textContent = day.selectedOptions[0].text + " · " + time.value + " Portland time";
  };
  archive.play().catch(error => {
    if (error.name !== "AbortError") status.textContent = "Press play on the recording below.";
  });
};
archive.onended = () => {
  if (clips.selectedIndex > 1) {
    clips.selectedIndex--;
    loadClip();
    archive.play();
  }
};
for (const player of document.querySelectorAll("audio")) {
  player.onplay = () => {
    for (const other of document.querySelectorAll("audio")) {
      if (other !== player) other.pause();
    }
  };
}
refresh();
setInterval(refresh, 60000);

const liveText = document.querySelector("#live-text");
const captionState = document.querySelector("#caption-state");
const clipText = document.querySelector("#clip-text");
const panel = document.querySelector("#clip-panel");
const clock = new Intl.DateTimeFormat("en-US", {
  timeZone: "America/Los_Angeles", hour: "numeric", minute: "2-digit", second: "2-digit"
});
let socket, retry, stale;
let lines = [];
let activeLine;

function requestTranscript() {
  if (clips.value && socket?.readyState === WebSocket.OPEN) socket.send(clips.value);
}

function selectTranscript() {
  clearTimeout(retry);
  panel.hidden = !clips.value;
  lines = [];
  activeLine = null;
  clipText.textContent = "Waiting for transcript…";
  requestTranscript();
}

function showTranscript(segments) {
  clearTimeout(retry);
  if (!segments) {
    clipText.textContent = "Transcript pending. This page will update automatically.";
    retry = setTimeout(requestTranscript, 20000);
    return;
  }
  if (!segments.length) {
    clipText.textContent = "No speech detected.";
    return;
  }
  lines = segments.map(({start, text}) => {
    const button = document.createElement("button");
    const seconds = Math.floor(start);
    button.className = "btn btn-sm text-start w-100 py-2";
    const stamp = document.createElement("span");
    stamp.className = "font-monospace text-primary me-2";
    stamp.textContent = Math.floor(seconds / 60) + ":" + String(seconds % 60).padStart(2, "0");
    button.append(stamp, text);
    button.onclick = () => {
      archive.currentTime = start;
      archive.play().catch(() => { status.textContent = "Press play to hear this recording."; });
    };
    return {start, button};
  });
  clipText.replaceChildren(...lines.map(line => line.button));
  highlight();
}

function highlight() {
  const next = lines.findLast(line => line.start <= archive.currentTime);
  if (next === activeLine) return;
  activeLine?.button.classList.remove("bg-primary-subtle");
  activeLine = next;
  if (!next) return;
  next.button.classList.add("bg-primary-subtle");
  if (!clipText.matches(":hover, :focus-within")) {
    clipText.scrollTop += next.button.getBoundingClientRect().top -
      clipText.getBoundingClientRect().top - 60;
  }
}
archive.addEventListener("timeupdate", highlight);

function showLive(rows) {
  if (!rows.length) {
    captionState.textContent = "Waiting for speech…";
    liveText.replaceChildren();
    return;
  }
  const follow = liveText.scrollHeight - liveText.scrollTop - liveText.clientHeight < 24;
  const current = new Set(rows.map(row => String(row.at)));
  for (const node of [...liveText.children]) {
    if (!current.has(node.dataset.at)) node.remove();
  }
  for (const row of rows) {
    if (liveText.querySelector('[data-at="' + row.at + '"]')) continue;
    const line = document.createElement("p");
    line.className = "mb-1";
    line.dataset.at = row.at;
    const stamp = document.createElement("small");
    stamp.className = "text-body-secondary me-2";
    stamp.textContent = clock.format(row.at * 1000);
    line.append(stamp, row.text);
    liveText.append(line);
  }
  if (follow) liveText.scrollTop = liveText.scrollHeight;
  captionState.textContent = "Live · Portland time";
  clearTimeout(stale);
  stale = setTimeout(() => { captionState.textContent = "Captions delayed"; }, 20000);
}

function connectCaptions() {
  const address = location.protocol === "https:" ? "wss://" + location.host : "ws://" + location.hostname + ":8891";
  socket = new WebSocket(address + "/captions");
  socket.onopen = requestTranscript;
  socket.onmessage = event => {
    const data = JSON.parse(event.data);
    if (data.live) showLive(data.live);
    else if (data.slot === clips.value) showTranscript(data.segments);
  };
  socket.onclose = () => {
    clearTimeout(stale);
    captionState.textContent = "Reconnecting…";
    setTimeout(connectCaptions, 5000);
  };
}
connectCaptions();
