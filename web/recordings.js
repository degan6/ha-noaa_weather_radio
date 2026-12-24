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
