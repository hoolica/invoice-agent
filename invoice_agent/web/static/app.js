// The pages work without this file: it adds drag and drop, live updates and highlights.
const drop = document.getElementById("drop");
if (drop) {
  const input = document.getElementById("files");
  const send = () => { if (input.files.length) { drop.classList.add("busy"); drop.submit(); } };
  drop.classList.add("auto");
  input.addEventListener("change", send);
  for (const type of ["dragenter", "dragover", "dragleave", "drop"]) {
    document.addEventListener(type, (e) => {
      e.preventDefault(); // a file dropped beside the box must not replace the page
      drop.classList.toggle("over", type === "dragenter" || type === "dragover");
      if (type === "drop" && e.dataTransfer.files.length) { input.files = e.dataTransfer.files; send(); }
    });
  }
}

const page = document.querySelector("[data-state]");
if (page) {
  const before = JSON.stringify(JSON.parse(page.dataset.state));
  setInterval(async () => {
    if (document.hidden || drop.classList.contains("busy")) return;
    try {
      const answer = await fetch("/state");
      if (answer.ok && JSON.stringify(await answer.json()) !== before) location.replace(location.pathname + location.search);
    } catch { /* server restarting: try again next time */ }
  }, 2500);
}

const fields = document.getElementById("fields");
if (fields) {
  const save = document.getElementById("save");
  const learn = document.getElementById("learn");
  const refresh = () => {
    let changed = fields.querySelectorAll("input[type=radio]:checked").length;
    for (const input of fields.querySelectorAll("[data-read]")) {
      const different = input.value.trim() !== input.dataset.read;
      input.classList.toggle("changed", different);
      changed += different;
    }
    if (save) { save.disabled = !changed; learn.hidden = !changed; }
  };
  fields.addEventListener("input", refresh);
  for (const other of fields.querySelectorAll(".choice input:not([type])")) {
    other.addEventListener("focus", () => { other.closest(".choice").querySelector("[type=radio]").checked = true; refresh(); });
  }
  refresh();
}
