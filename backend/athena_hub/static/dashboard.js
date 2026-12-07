// Household dashboard. Signed in by an HttpOnly session cookie; every state-changing request carries X-Athena: 1,
// which the hub requires for cookie auth (a cross-site page can't add it). User text only ever goes in via textContent.
"use strict";

const $ = (id) => document.getElementById(id);
const state = { me: null, tab: "photos" };

function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (v === undefined || v === null || v === false) continue;
    if (k === "class") node.className = v;
    else if (k === "text") node.textContent = v;
    else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else node.setAttribute(k, v === true ? "" : v);
  }
  for (const child of children) if (child) node.append(child);
  return node;
}

let toastTimer;
function toast(message, bad = false) {
  const t = $("toast");
  t.textContent = message;
  t.classList.toggle("bad", bad);
  clearTimeout(toastTimer);
  if (message) toastTimer = setTimeout(() => { t.textContent = ""; }, 5000);
}

const MESSAGES = {
  invalid_code: "That code didn't work. Check the frame for the current one.",
  rate_limited: "Too many tries. Wait a while and try again.",
  invalid_credential: "That passkey didn't work here.",
  already_registered: "That passkey is already saved.",
  daily_limit: "That's the limit for today. Try again tomorrow.",
  too_large: "That file is too big.",
  unsupported_type: "That isn't a photo the frame can show.",
  unreadable_image: "That image couldn't be read.",
  too_many_pixels: "That image is too large.",
  low_disk: "The hub is short of space. Tell Amber.",
  forbidden: "Only admins can do that.",
  invalid_request: "Something in that wasn't accepted. Check it and try again.",
  not_configured: "The hub isn't set up for that yet. Tell Amber.",
  no_person: "This browser isn't linked to a person.",
  invalid_key: "Immich didn't accept that key. Check you copied all of it.",
  album_not_shared: "That key works, but your account can't see the household album. Ask Amber to share it with you.",
  album_not_shared_as_editor: "Your account can see the household album but can't add to it. Ask Amber to make you an editor of it.",
  immich_unreachable: "Couldn't reach Immich. Try again in a bit.",
  not_found: "That photo is gone.",
  same_person: "That code is from one of your own devices. Enter it on the other device instead.",
  person_changed: "This browser joined another account meanwhile. Try again.",
};

// For codes made on another device rather than shown by the frame
const LINK_MESSAGES = { invalid_code: "That link code didn't work. Codes last 10 minutes and work once: show a new one on your other device." };

async function errorText(res, messages = MESSAGES) {
  try {
    const detail = (await res.json()).detail;
    if (messages[detail] || MESSAGES[detail]) return messages[detail] || MESSAGES[detail];
  } catch { /* not JSON */ }
  return `Something went wrong (${res.status}).`;
}

async function api(path, { method = "GET", json, body } = {}) {
  const headers = {};
  if (method !== "GET") headers["X-Athena"] = "1";
  if (json !== undefined) { headers["Content-Type"] = "application/json"; body = JSON.stringify(json); }
  const res = await fetch(path, { method, headers, body, credentials: "same-origin", cache: "no-store" });
  // The session ended (expired, logged out elsewhere, or this browser was revoked)
  if (res.status === 401 && state.me && !path.startsWith("/v1/web/")) signedOut("You've been signed out.");
  return res;
}

// ---- Views ----------------------------------------------------------------------------

function show(view) {
  for (const s of document.querySelectorAll("main > section")) s.classList.toggle("hidden", s.id !== `view-${view}`);
  window.scrollTo(0, 0);
}

function openTab(tab) {
  if (!state.me.isAdmin && ["devices", "frame", "aimor"].includes(tab)) tab = "photos";
  state.tab = tab;
  hideLinkCode();
  for (const b of document.querySelectorAll("#tabs button")) {
    if (b.dataset.tab === tab) b.setAttribute("aria-current", "page"); else b.removeAttribute("aria-current");
  }
  show(tab);
  ({ photos: loadPhotos, feedback: loadFeedback, devices: loadDevices, frame: loadFrame, aimor: loadAimor, account: showAccount })[tab]();
}

function signedIn(me) {
  state.me = me;
  $("top").classList.remove("hidden");
  for (const b of document.querySelectorAll(".admin-only")) b.classList.toggle("hidden", !me.isAdmin);
  openTab(state.tab);
}

function signedOut(message) {
  state.me = null;
  hideLinkCode();
  $("top").classList.add("hidden");
  show("welcome");
  if (message) toast(message);
}

// ---- Pairing and passkeys ---------------------------------------------------------------

function fromB64url(s) {
  s = s.replace(/-/g, "+").replace(/_/g, "/");
  return Uint8Array.from(atob(s + "===".slice((s.length + 3) % 4)), (c) => c.charCodeAt(0));
}

function toB64url(buf) {
  let bin = "";
  for (const b of new Uint8Array(buf)) bin += String.fromCharCode(b);
  return btoa(bin).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

// Done by hand: PublicKeyCredential.parseCreationOptionsFromJSON and toJSON() are still missing in older browsers
function creationOptions(o) {
  return { ...o, challenge: fromB64url(o.challenge), user: { ...o.user, id: fromB64url(o.user.id) },
           excludeCredentials: (o.excludeCredentials || []).map((c) => ({ ...c, id: fromB64url(c.id) })) };
}

function requestOptions(o) {
  return { ...o, challenge: fromB64url(o.challenge), allowCredentials: (o.allowCredentials || []).map((c) => ({ ...c, id: fromB64url(c.id) })) };
}

function credentialJSON(cred) {
  const r = cred.response;
  const response = { clientDataJSON: toB64url(r.clientDataJSON) };
  if (r.attestationObject) {
    response.attestationObject = toB64url(r.attestationObject);
    if (r.getTransports) response.transports = r.getTransports();
  } else {
    response.authenticatorData = toB64url(r.authenticatorData);
    response.signature = toB64url(r.signature);
    if (r.userHandle) response.userHandle = toB64url(r.userHandle);
  }
  return { id: cred.id, rawId: toB64url(cred.rawId), type: cred.type, response,
           authenticatorAttachment: cred.authenticatorAttachment || undefined,
           clientExtensionResults: cred.getClientExtensionResults ? cred.getClientExtensionResults() : {} };
}

const passkeysWork = () => Boolean(window.PublicKeyCredential && navigator.credentials);

async function pair(event) {
  event.preventDefault();
  const button = event.submitter || $("pair-form").querySelector("button");
  button.disabled = true;
  toast("Checking…");
  try {
    const res = await api("/v1/web/pair", { method: "POST", json: {
      code: $("pair-code").value, personName: $("pair-person").value.trim(), deviceName: $("pair-device").value.trim() } });
    if (!res.ok) { toast(await errorText(res), true); return; }
    toast("");
    paired(await res.json(), $("pair-device").value.trim());
    $("pair-form").reset();
  } finally {
    button.disabled = false;
  }
}

// A brand-new browser joining an account set up on another device, with a link code made there
async function linkBrowser(event) {
  event.preventDefault();
  const button = event.submitter || $("link-form").querySelector("button[type=submit]");
  button.disabled = true;
  toast("Checking…");
  try {
    const res = await api("/v1/web/link", { method: "POST", json: { code: $("link-code-input").value, deviceName: $("link-device").value.trim() } });
    if (!res.ok) { toast(await errorText(res, LINK_MESSAGES), true); return; }
    toast("");
    paired(await res.json(), $("link-device").value.trim());
    $("link-form").reset();
  } finally {
    button.disabled = false;
  }
}

// After pairing or linking: the session cookie is set, and a passkey is next
function paired(body, deviceName) {
  state.me = { clientId: body.clientId, person: body.person, isAdmin: body.isAdmin, deviceName };
  $("passkey-unsupported").classList.toggle("hidden", passkeysWork());
  $("passkey-save").classList.toggle("hidden", !passkeysWork());
  show("passkey");
}

function useLinkCode(yes) {
  $("pair-form").classList.toggle("hidden", yes);
  $("link-form").classList.toggle("hidden", !yes);
  $(yes ? "link-code-input" : "pair-code").focus();
}

async function registerPasskey() {
  if (!passkeysWork()) { toast("This browser can't save passkeys.", true); return false; }
  const res = await api("/v1/web/passkey/register/options", { method: "POST" });
  if (!res.ok) { toast(await errorText(res), true); return false; }
  let cred;
  try {
    cred = await navigator.credentials.create({ publicKey: creationOptions(await res.json()) });
  } catch (e) {
    toast(e.name === "InvalidStateError" ? MESSAGES.already_registered : "No passkey was saved.", e.name !== "InvalidStateError");
    return false;
  }
  const done = await api("/v1/web/passkey/register/verify", { method: "POST", json: { credential: credentialJSON(cred) } });
  if (!done.ok) { toast(await errorText(done), true); return false; }
  toast("Passkey saved.");
  return true;
}

async function login() {
  if (!passkeysWork()) { toast("This browser can't use passkeys. Pair it with a code from the frame instead.", true); return; }
  const res = await api("/v1/web/passkey/login/options", { method: "POST" });
  if (!res.ok) { toast(await errorText(res), true); return; }
  let cred;
  try {
    cred = await navigator.credentials.get({ publicKey: requestOptions(await res.json()) });
  } catch {
    toast("Login cancelled.");
    return;
  }
  const done = await api("/v1/web/passkey/login/verify", { method: "POST", json: { credential: credentialJSON(cred) } });
  if (!done.ok) { toast(await errorText(done), true); return; }
  toast("");
  await boot();
}

// ---- Photos -----------------------------------------------------------------------------

const IMMICH = { pending: ["Saving", "warn"], uploaded: ["Saved", "good"], failed: ["Not saved", "bad"] };

function when(iso) {
  const d = new Date(iso);
  const sameDay = d.toDateString() === new Date().toDateString();
  return sameDay ? d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })
                 : d.toLocaleDateString([], { day: "numeric", month: "short" });
}

async function loadPhotos() {
  const res = await api("/v1/me/photos?limit=60");
  if (!res.ok) return;
  const { items } = await res.json();
  $("photos-empty").classList.toggle("hidden", items.length > 0);
  $("photo-grid").replaceChildren(...items.map(photoTile));
}

function photoTile(p) {
  const [label, tone] = p.hidden ? ["Hidden", ""] : (IMMICH[p.immich] || [p.immich, ""]);
  const img = el("img", { src: p.thumbUrl, alt: "", loading: "lazy", decoding: "async" });
  const thumb = el("div", { class: "thumb" }, img);
  img.addEventListener("error", () => thumb.replaceChildren("No preview"));
  const hide = p.hidden ? null : el("button", { type: "button", class: "small secondary", text: "Hide", onclick: () => hidePhoto(p) });
  return el("figure", { class: "tile" + (p.hidden ? " is-hidden" : "") }, thumb,
            el("figcaption", {}, el("div", { class: "meta" }, el("span", { class: `chip ${tone}`, text: label }),
                                    el("time", { datetime: p.receivedAt, text: when(p.receivedAt) })), hide));
}

async function hidePhoto(p) {
  if (!confirm("Hide this photo from the frame? It stays in the shared album.")) return;
  const res = await api(`/v1/me/photos/${encodeURIComponent(p.id)}/hide`, { method: "POST" });
  if (!res.ok) { toast(await errorText(res), true); return; }
  toast("Hidden from the frame.");
  loadPhotos();
}

// XHR, not fetch: fetch can't report upload progress
function sendPhoto(file, onProgress) {
  return new Promise((resolve) => {
    const xhr = new XMLHttpRequest();
    xhr.open("POST", "/v1/photos");
    xhr.setRequestHeader("X-Athena", "1");
    xhr.setRequestHeader("Idempotency-Key", crypto.randomUUID ? crypto.randomUUID() : toB64url(crypto.getRandomValues(new Uint8Array(16))));
    xhr.upload.onprogress = (e) => { if (e.lengthComputable) onProgress(e.loaded / e.total); };
    xhr.onload = () => resolve(new Response(xhr.responseText || null, { status: xhr.status, headers: { "Content-Type": "application/json" } }));
    xhr.onerror = () => resolve(null);
    xhr.send(file);
  });
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function uploadAll(files) {
  const list = $("upload-list");
  const rows = files.map((file) => {
    const bar = el("progress", { max: "1", value: "0" });
    const status = el("small", { text: "Waiting" });
    list.prepend(el("li", {}, el("span", { class: "name", text: file.name || "Photo" }), status, bar));
    return { file, bar, status };
  });
  let sent = 0;
  // One at a time: the hub takes one upload per device at once
  for (const row of rows) {
    row.status.textContent = "Sending";
    let res;
    for (let attempt = 0; attempt < 5; attempt++) {
      res = await sendPhoto(row.file, (f) => { row.bar.value = f; });
      if (!res || res.status !== 429 || (await res.clone().json().catch(() => ({}))).detail !== "one_at_a_time") break;
      await sleep(2000);
    }
    if (res && res.status === 401) { signedOut("You've been signed out."); return; }
    if (res && res.ok) { sent++; row.bar.value = 1; row.status.textContent = "Sent"; continue; }
    row.bar.value = 0;
    row.status.textContent = res ? await errorText(res) : "Couldn't reach the hub.";
  }
  toast(sent === files.length ? `Sent ${sent} photo${sent === 1 ? "" : "s"} to the frame.` : `Sent ${sent} of ${files.length}.`, sent < files.length);
  loadPhotos();
}

// ---- Feedback ---------------------------------------------------------------------------

const STATUS = { received: ["Received", ""], triaged: ["Looked at", "accent"], building: ["Being built", "warn"],
                 shipped: ["Done", "good"], declined: ["Not planned", "bad"] };
const CATEGORY = { idea: "Idea", bug: "Bug", other: "Other" };

async function loadFeedback() {
  const res = await api("/v1/me/feedback");
  if (!res.ok) return;
  const { items } = await res.json();
  $("feedback-empty").classList.toggle("hidden", items.length > 0);
  $("feedback-list").replaceChildren(...items.map((f) => {
    const [label, tone] = STATUS[f.status] || [f.status, ""];
    return el("li", {},
      el("div", { class: "head" }, el("span", { class: "title", text: CATEGORY[f.category] || f.category }), el("span", { class: `chip ${tone}`, text: label })),
      el("div", { class: "sub", text: `Sent ${when(f.receivedAt)}` + (f.statusUpdatedAt ? ` · updated ${when(f.statusUpdatedAt)}` : "") }),
      f.text ? el("p", { class: "body", text: f.text }) : el("p", { class: "body muted", text: "(Text removed after 30 days.)" }),
      f.statusNote ? el("p", { class: "note", text: f.statusNote }) : null);
  }));
}

async function sendFeedback(event) {
  event.preventDefault();
  const form = $("feedback-form");
  const data = new FormData();
  data.append("text", $("feedback-text").value.trim());
  data.append("category", form.querySelector("input[name=category]:checked").value);
  const shot = $("feedback-shot").files[0];
  if (shot) {
    if (shot.size > 5 * 1024 * 1024) { toast("That screenshot is over 5 MB.", true); return; }
    data.append("screenshot", shot);
  }
  const button = form.querySelector("button[type=submit]");
  button.disabled = true;
  try {
    const res = await api("/v1/feedback", { method: "POST", body: data });
    if (!res.ok) { toast(await errorText(res), true); return; }
    form.reset();
    toast("Thanks! You'll see its status here.");
    loadFeedback();
  } finally {
    button.disabled = false;
  }
}

// ---- Devices (admin) --------------------------------------------------------------------

const KINDS = { phone: "Phone app", browser: "Browser", web: "Visitor (24 h)", frame: "Frame", receiver: "Quick Share receiver", agent: "Feedback agent" };

async function loadDevices() {
  const res = await api("/v1/admin/clients");
  if (!res.ok) { toast(await errorText(res), true); return; }
  const { items } = await res.json();
  $("device-list").replaceChildren(...items.map((d) => {
    const mine = d.id === state.me.clientId;
    const who = d.person ? el("span", {}, el("span", { class: "dot" }), d.person.name) : null;
    if (who && /^#[0-9a-fA-F]{6}$/.test(d.person.colour)) who.firstChild.style.background = d.person.colour;
    const bits = [KINDS[d.kind] || d.kind, d.kind === "phone" ? d.platform : null,d.lastSeenAt ? `last seen ${when(d.lastSeenAt)}` : "never seen", `added ${when(d.createdAt)}`];
    const revoke = d.revoked ? el("span", { class: "chip bad", text: "Revoked" })
      : el("button", { type: "button", class: "small danger", text: mine ? "Revoke (this browser)" : "Revoke", onclick: () => revokeDevice(d, mine) });
    return el("li", { class: d.revoked ? "revoked" : "" },
      el("div", { class: "head" }, el("span", { class: "title", text: d.name }), revoke),
      who ? el("div", { class: "sub" }, who) : null,
      el("div", { class: "sub", text: bits.filter(Boolean).join(" · ") }));
  }));
}

async function revokeDevice(d, mine) {
  const warning = mine ? "This is the browser you're using: you'll be signed out here." : "It will need a new code from the frame to come back.";
  if (!confirm(`Revoke ${d.name}? ${warning}`)) return;
  const res = await api(`/v1/admin/clients/${encodeURIComponent(d.id)}/revoke`, { method: "POST" });
  if (!res.ok) { toast(await errorText(res), true); return; }
  if (mine) { signedOut("This browser was revoked."); return; }
  toast(`${d.name} revoked.`);
  loadDevices();
}

// ---- Frame settings (admin) -------------------------------------------------------------

const NUMBERS = ["slideSeconds", "dashboardSeconds"];
const TEXTS = ["nightStart", "nightEnd", "zone", "zoneLabel", "roomTemperature", "roomHumidity", "weather"];

async function loadFrame() {
  $("frame-error").classList.add("hidden");
  // Locked until loaded, so nothing typed meanwhile gets overwritten by the saved values
  const fields = $("frame-fields");
  fields.disabled = true;
  try {
    const res = await api("/v1/admin/frame-settings");
    if (!res.ok) { toast(await errorText(res), true); return; }
    const s = await res.json();
    const f = $("frame-form").elements;
    for (const k of [...NUMBERS, ...TEXTS]) f[k].value = s[k] ?? "";
    f.mixAimor.value = s.mixAimor === undefined ? "" : String(s.mixAimor);
    f.calendars.value = (s.calendars || []).join("\n");
  } finally {
    fields.disabled = false;
  }
}

function frameProblems(f) {
  const problems = [];
  for (const k of NUMBERS) {
    const v = f[k].value.trim();
    if (v && !(/^\d+$/.test(v) && +v >= 10 && +v <= 600)) problems.push(`${f[k].labels[0].firstChild.textContent.trim()}: a whole number from 10 to 600`);
  }
  for (const k of TEXTS) if (f[k].value.trim() && !f[k].checkValidity()) problems.push(`${f[k].labels[0].firstChild.textContent.trim()}: check the format`);
  const cals = f.calendars.value.split(/[\s,]+/).filter(Boolean);
  if (cals.length > 10) problems.push("At most 10 calendars");
  if (cals.some((c) => !/^calendar\.[a-z0-9_]+$/.test(c))) problems.push("Calendars look like calendar.family");
  return problems;
}

async function saveFrame(event) {
  event.preventDefault();
  const f = $("frame-form").elements;
  const problems = frameProblems(f);
  const error = $("frame-error");
  error.textContent = problems.join(". ");
  error.classList.toggle("hidden", problems.length === 0);
  if (problems.length) return;
  const body = {};
  for (const k of NUMBERS) if (f[k].value.trim()) body[k] = parseInt(f[k].value, 10);
  for (const k of TEXTS) if (f[k].value.trim()) body[k] = f[k].value.trim();
  if (f.mixAimor.value) body.mixAimor = f.mixAimor.value === "true";
  const cals = f.calendars.value.split(/[\s,]+/).filter(Boolean);
  if (cals.length) body.calendars = cals;
  const res = await api("/v1/admin/frame-settings", { method: "PUT", json: body });
  if (!res.ok) {
    // The hub doesn't say which field (it never echoes input); the likeliest is the time zone
    error.textContent = res.status === 422 ? "The hub didn't accept that. Check the time zone is a real one, like Europe/London." : await errorText(res);
    error.classList.remove("hidden");
    return;
  }
  toast("Saved. The frame picks it up within a few minutes.");
  loadFrame();
}

// ---- AiMOR photos (admin) ---------------------------------------------------------------

async function loadAimor() {
  const res = await api("/v1/admin/aimor");
  if (!res.ok) { toast(await errorText(res), true); return; }
  const { items } = await res.json();
  $("aimor-empty").classList.toggle("hidden", items.length > 0);
  $("aimor-grid").replaceChildren(...items.map(aimorTile));
}

// The button on an AiMOR photo, or null when there's nothing to do
function aimorAction(status) {
  if (!status) return "Add to Immich";
  return status === "failed" ? "Try again" : null;
}

function aimorTile(p) {
  const img = el("img", { src: p.thumbUrl, alt: p.name, loading: "lazy", decoding: "async" });
  const thumb = el("div", { class: "thumb" }, img);
  img.addEventListener("error", () => thumb.replaceChildren("No preview"));
  const [label, tone] = p.immich ? (IMMICH[p.immich] || [p.immich, ""]) : ["Not in Immich", ""];
  const action = aimorAction(p.immich);
  const add = action && el("button", { type: "button", class: "small", text: action, onclick: (e) => addToImmich(p, e.currentTarget) });
  return el("figure", { class: "tile" }, thumb,
            el("figcaption", {}, el("div", { class: "meta" }, el("span", { class: `chip ${tone}`, text: label }),
                                    el("span", { class: "name", text: p.name })), add));
}

async function addToImmich(p, button) {
  button.disabled = true;
  try {
    const res = await api(`/v1/admin/aimor/${encodeURIComponent(p.sha1)}/immich`, { method: "POST" });
    if (!res.ok) { toast(await errorText(res), true); return; }
    toast("Added. It's on its way to Immich.");
    loadAimor();
  } finally {
    button.disabled = false;
  }
}

// ---- Account ----------------------------------------------------------------------------

function showAccount() {
  $("account-name").textContent = state.me.person ? state.me.person.name : "You";
  // The person id is what ATHENA_ADMIN_PERSONS takes
  const person = state.me.person ? ` · person ${state.me.person.id}` : "";
  $("account-device").textContent = `This browser: ${state.me.deviceName}${person}` + (state.me.isAdmin ? " · admin" : "");
  showImmichKey(state.me.immichKey);
}

// ---- Linking devices --------------------------------------------------------------------

// "ABCD2345" → "ABCD 2345", easier to read out. The hub ignores the space.
function spacedCode(code) {
  return code.length === 8 ? `${code.slice(0, 4)} ${code.slice(4)}` : code;
}

// Seconds left → "9:05"
function countdown(seconds) {
  const s = Math.max(0, Math.ceil(seconds));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
}

let linkTimer;
function hideLinkCode() {
  clearInterval(linkTimer);
  $("link-shown").classList.add("hidden");
  $("link-code").textContent = "";
  $("link-show").textContent = "Show a link code";
}

async function showLinkCode() {
  const button = $("link-show");
  button.disabled = true;
  try {
    const res = await api("/v1/me/link-code", { method: "POST" });
    if (!res.ok) { toast(await errorText(res), true); return; }
    const { code, expiresInS } = await res.json();
    hideLinkCode();
    const ends = Date.now() + expiresInS * 1000;
    $("link-code").textContent = spacedCode(code);
    $("link-shown").classList.remove("hidden");
    // A new code voids this one, so the button says so
    button.textContent = "Show a new code";
    const tick = () => {
      const left = (ends - Date.now()) / 1000;
      if (left <= 0) { hideLinkCode(); toast("That link code ran out. Show a new one when you're ready."); return; }
      $("link-countdown").textContent = `Works once, for ${countdown(left)} more.`;
    };
    tick();
    linkTimer = setInterval(tick, 1000);
  } finally {
    button.disabled = false;
  }
}

async function joinOtherDevice(event) {
  event.preventDefault();
  if (!confirm("Join the account on your other device? This browser becomes part of it, and its passkey keeps working. "
               + "If it's your only device here, the photos and feedback you sent move across too. This can't be undone.")) return;
  const button = $("join-form").querySelector("button[type=submit]");
  button.disabled = true;
  try {
    const res = await api("/v1/me/join", { method: "POST", json: { code: $("join-code").value } });
    if (!res.ok) { toast(await errorText(res, LINK_MESSAGES), true); return; }
    const { person } = await res.json();
    $("join-form").reset();
    toast(person && person.name ? `Joined. This browser is now ${person.name}'s.` : "Joined.");
    // Everything shown (name, admin tabs, photos) belongs to the other person now
    await boot();
  } finally {
    button.disabled = false;
  }
}

// What to show for GET /v1/me's immichKey. The key itself never comes back. A saved key can always be removed, even
// when the hub can't take new ones.
function immichKeyView(key) {
  const { available = false, set = false, status = "ok" } = key || {};
  const problem = set && (status !== "ok" || !available);
  let text = "No key set: photos you send are saved with the household's account.";
  if (problem) text = available ? "Your Immich key stopped working: set a new one or remove it." : "Your Immich key stopped working: remove it.";
  else if (set) text = "Your key is set: photos you send go to your Immich account.";
  return { show: available || set, canSet: available, canRemove: set, problem, text };
}

function showImmichKey(key) {
  state.me.immichKey = key;
  const v = immichKeyView(key);
  $("immich-form").classList.toggle("hidden", !v.show);
  $("immich-intro").classList.toggle("hidden", !v.canSet);
  $("immich-scopes").classList.toggle("hidden", !v.canSet);
  $("immich-set").classList.toggle("hidden", !v.canSet);
  $("immich-remove").classList.toggle("hidden", !v.canRemove);
  $("immich-state").textContent = v.text;
  $("immich-state").classList.toggle("error", v.problem);
  $("immich-state").classList.toggle("muted", !v.problem);
}

async function saveImmichKey(event) {
  event.preventDefault();
  const input = $("immich-key");
  const button = $("immich-form").querySelector("button[type=submit]");
  button.disabled = true;
  toast("Checking the key with Immich…");
  try {
    const res = await api("/v1/me/immich-key", { method: "PUT", json: { key: input.value.trim() } });
    if (!res.ok) { toast(await errorText(res), true); return; }
    input.value = "";
    showImmichKey((await res.json()).immichKey);
    toast("Saved. Photos you send now go to your Immich account.");
  } finally {
    button.disabled = false;
  }
}

async function removeImmichKey() {
  if (!confirm("Remove your Immich key? Photos you send are then saved with the household's account.")) return;
  const res = await api("/v1/me/immich-key", { method: "DELETE" });
  if (!res.ok) { toast(await errorText(res), true); return; }
  showImmichKey({ ...state.me.immichKey, set: false, status: "ok" });
  toast("Key removed.");
}

async function logout() {
  await api("/v1/web/logout", { method: "POST" });
  signedOut("Logged out.");
}

function unpairWarning(key) {
  const text = "Remove this browser? Its passkey stops working too, and you'd need a new code from the frame.";
  return key && key.set ? `${text} If it's your only device, your Immich key is removed too, and photos still waiting for your own Immich account go to the household's instead.` : text;
}

async function unpair() {
  if (!confirm(unpairWarning(state.me.immichKey))) return;
  const res = await api("/v1/me", { method: "DELETE" });
  if (!res.ok && res.status !== 401) { toast(await errorText(res), true); return; }
  signedOut("This browser was removed.");
}

// ---- Start ------------------------------------------------------------------------------

async function boot() {
  let res;
  try {
    res = await api("/v1/me");
  } catch {
    show("welcome");
    toast("Couldn't reach the hub.", true);
    return;
  }
  if (res.ok) signedIn(await res.json());
  else signedOut();
}

// The URL fragment, decoded. A malformed escape (say #%E0) reads as no code rather than stopping the page.
function readFragment() {
  try {
    return decodeURIComponent(location.hash.slice(1));
  } catch {
    return "";
  }
}

function arrivedWithCode() {
  // From the frame's QR link via /p: /dashboard#CODE. Read once, then dropped from the URL and history.
  const code = readFragment().replace(/^pair=/, "");
  if (location.hash) history.replaceState(null, "", location.pathname);
  if (!code) return;
  $("pair-code").value = code;
  $("pair-hint").textContent = "You've got a code from the frame. Pairing adds you to the household, so you can see what you've sent and log back in later.";
  const send = $("send-instead");
  send.href = `/p#send=${encodeURIComponent(code)}`;
  send.classList.remove("hidden");
  setTimeout(() => $("pair-person").focus(), 0);
}

$("pair-form").addEventListener("submit", pair);
$("link-form").addEventListener("submit", linkBrowser);
$("use-link-code").addEventListener("click", () => useLinkCode(true));
$("use-frame-code").addEventListener("click", () => useLinkCode(false));
$("link-show").addEventListener("click", showLinkCode);
$("join-form").addEventListener("submit", joinOtherDevice);
$("login").addEventListener("click", login);
$("passkey-save").addEventListener("click", async () => { if (await registerPasskey()) boot(); });
$("passkey-skip").addEventListener("click", boot);
$("photo-files").addEventListener("change", (e) => { const files = [...e.target.files]; e.target.value = ""; if (files.length) uploadAll(files); });
$("feedback-form").addEventListener("submit", sendFeedback);
$("frame-form").addEventListener("submit", saveFrame);
$("account-passkey").addEventListener("click", registerPasskey);
$("immich-form").addEventListener("submit", saveImmichKey);
$("immich-remove").addEventListener("click", removeImmichKey);
$("account-logout").addEventListener("click", logout);
$("account-unpair").addEventListener("click", unpair);
for (const b of document.querySelectorAll("#tabs button")) b.addEventListener("click", () => openTab(b.dataset.tab));
arrivedWithCode();
boot();
