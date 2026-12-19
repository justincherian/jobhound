// Resume dropzone: drag-and-drop or file picker -> POST /resumes/upload, then follow the redirect.
(function () {
  const dz = document.getElementById("dropzone");
  if (!dz) return;
  const status = document.getElementById("dz-status");
  const input = dz.querySelector("input[type=file]");
  function send(file) {
    if (!file) return;
    if (file.size > 10 * 1024 * 1024) { status.textContent = "File is larger than 10 MB."; return; }
    if (!/\.(pdf|docx)$/i.test(file.name)) { status.textContent = "Only PDF or DOCX files."; return; }
    const fd = new FormData();
    fd.append("file", file);
    status.textContent = "Uploading and parsing (may wake the GPU PC, ~30 s)…";
    dz.classList.add("busy");
    fetch(dz.action, { method: "POST", body: fd, redirect: "follow" })
      .then((r) => { window.location = r.url; })
      .catch(() => { status.textContent = "Upload failed."; dz.classList.remove("busy"); });
  }
  ["dragenter", "dragover"].forEach((e) => dz.addEventListener(e, (ev) => { ev.preventDefault(); dz.classList.add("over"); }));
  ["dragleave", "drop"].forEach((e) => dz.addEventListener(e, (ev) => { ev.preventDefault(); dz.classList.remove("over"); }));
  dz.addEventListener("drop", (ev) => send(ev.dataTransfer.files[0]));
  input.addEventListener("change", () => send(input.files[0]));
})();
