// Visitor upload page: exchange the frame's code for a 24 h upload-only token, then upload photos one at a time.
const $ = (id) => document.getElementById(id);
const status = (msg) => { $("status").textContent = msg; };
let token = sessionStorage.getItem("athena-token");

function showUpload() {
  $("code-step").classList.add("hidden");
  $("upload-step").classList.remove("hidden");
}

async function start() {
  status("Checking…");
  const res = await fetch("/v1/web/session", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ code: $("code").value }),
  });
  if (!res.ok) { status(res.status === 429 ? "Too many tries. Wait a while and try again." : "That code didn't work. Check the frame for the current one."); return; }
  token = (await res.json()).token;
  sessionStorage.setItem("athena-token", token);
  status("");
  showUpload();
}

async function upload(files) {
  let sent = 0;
  for (const file of files) {
    status(`Sending ${sent + 1} of ${files.length}…`);
    const res = await fetch("/v1/photos", {
      method: "POST", body: file,
      headers: { Authorization: `Bearer ${token}`, "Idempotency-Key": crypto.randomUUID() },
    });
    if (res.status === 401) { sessionStorage.removeItem("athena-token"); status("Your session ended. Reload and enter a new code."); return; }
    if (!res.ok) { status(`Couldn't send ${file.name} (${res.status}).`); continue; }
    sent++;
  }
  status(sent === files.length ? `Sent ${sent} photo${sent === 1 ? "" : "s"} to the frame.` : `Sent ${sent} of ${files.length}.`);
}

// The frame's QR link lands here with the code in the fragment. A code is single use, so the visitor chooses first:
// a one-day upload session here, or joining the household on the dashboard. #send=CODE (from the dashboard) skips the choice.
// The URL fragment, decoded. A malformed escape (say #%E0) reads as no code rather than stopping the page.
function readFragment() {
  try {
    return decodeURIComponent(location.hash.slice(1));
  } catch {
    return "";
  }
}
const fragment = readFragment();
const sendNow = fragment.startsWith("send=");
$("code").value = fragment.replace(/^send=/, "");
// Keep the code out of history and anything the URL gets shared to
history.replaceState(null, "", location.pathname);
$("start").addEventListener("click", start);
$("join").addEventListener("click", () => {
  const code = $("code").value.trim();
  location.href = code ? `/dashboard#${encodeURIComponent(code)}` : "/dashboard";
});
$("files").addEventListener("change", (e) => upload([...e.target.files]));
if (token) showUpload();
else if ($("code").value && sendNow) start();
else if ($("code").value) $("code-hint").textContent = "You've scanned the frame's code. Do you live here, or are you just sending photos?";
