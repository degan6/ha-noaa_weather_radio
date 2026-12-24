const clips = document.querySelector("#clips");
const archive = document.querySelector("#archive");

async function refresh() {
  try {
    const response = await fetch("/recordings/index.json", {cache: "no-store"});
    if (!response.ok) throw new Error();
    const slots = await response.json();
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

clips.onchange = () => {
  archive.pause();
  if (clips.value) archive.src = `/recordings/${clips.value}.mp3`;
  else archive.removeAttribute("src");
};
archive.onended = () => {
  if (clips.selectedIndex > 1) {
    clips.selectedIndex--;
    clips.onchange();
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
