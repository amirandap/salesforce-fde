const $ = (selector) => document.querySelector(selector);
const form = $("form");
const fields = [...form.elements].filter((element) => element.name);
const page = `${location.origin}/settings`;
let config, loaded;

const capital = (word) => word[0].toUpperCase() + word.slice(1);
for (const day of ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"])
  form.summary_day.add(new Option(capital(day), day));
const hours = form.querySelectorAll("select[name$=_hour]");
for (const list of hours)
  for (let hour = 0; hour < 24; hour++) list.add(new Option(`${String(hour).padStart(2, "0")}:00`, hour));
$("#timezones").append(...Intl.supportedValuesOf("timeZone").map((zone) => new Option(zone, zone)));

// Sign in with Cognito, authorization code with PKCE.

const base64url = (bytes) =>
  btoa(String.fromCharCode(...bytes)).replaceAll("+", "-").replaceAll("/", "_").replaceAll("=", "");
const random = () => base64url(crypto.getRandomValues(new Uint8Array(32)));

async function signIn() {
  const verifier = random();
  const state = random();
  sessionStorage.setItem("sign-in", JSON.stringify({ verifier, state }));
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(verifier));
  location.assign(`${config.sign_in}/oauth2/authorize?` + new URLSearchParams({
    response_type: "code",
    client_id: config.client,
    redirect_uri: page,
    scope: "openid crm/settings",
    state,
    code_challenge: base64url(new Uint8Array(digest)),
    code_challenge_method: "S256",
  }));
}

async function finishSignIn() {
  const answer = new URLSearchParams(location.search);
  if (!answer.has("code") && !answer.has("error")) return;
  history.replaceState(null, "", "/settings");
  const started = JSON.parse(sessionStorage.getItem("sign-in") ?? "{}");
  sessionStorage.removeItem("sign-in");
  if (!answer.has("code") || answer.get("state") !== started.state)
    return say("Sign in did not finish. Try again.", true);
  const response = await fetch(`${config.sign_in}/oauth2/token`, {
    method: "POST",
    body: new URLSearchParams({
      grant_type: "authorization_code",
      client_id: config.client,
      redirect_uri: page,
      code: answer.get("code"),
      code_verifier: started.verifier,
    }),
  });
  if (!response.ok) return say("Sign in did not finish. Try again.", true);
  sessionStorage.setItem("token", (await response.json()).access_token);
}

function signOut() {
  sessionStorage.removeItem("token");
  location.assign(`${config.sign_in}/logout?` +
    new URLSearchParams({ client_id: config.client, logout_uri: page }));
}

// The form.

function say(text, bad = false) {
  $("#notice").textContent = text;
  $("#notice").classList.toggle("bad", bad);
}

function show(signedIn) {
  $("#signed-in").hidden = $("#sign-out").hidden = !signedIn;
  $("#signed-out").hidden = signedIn;
}

async function call(method, body) {
  const response = await fetch("/api/settings", {
    method,
    headers: { Authorization: `Bearer ${sessionStorage.getItem("token")}`, "Content-Type": "application/json" },
    body: body && JSON.stringify(body),
  });
  if (response.status === 401) {
    sessionStorage.removeItem("token");
    show(false);
    throw new Error("Your session ended. Sign in again.");
  }
  const answer = await response.json();
  if (response.ok || response.status === 422) return answer;
  throw new Error(answer.error ?? answer.message ?? "Something went wrong. Try again.");
}

function read() {
  return Object.fromEntries(fields.map((field) => {
    if (field.type === "checkbox") return [field.name, field.checked];
    if (field.tagName === "TEXTAREA") return [field.name, field.value.split("lines" in field.dataset ? "\n" : /[\s,]+/).map((one) => one.trim()).filter(Boolean)];
    if (field.type === "number" || field.name.endsWith("_hour") || "number" in field.dataset)
      return [field.name, field.value === "" ? null : Number(field.value)];
    return [field.name, field.value.trim() || null];
  }));
}

function fill(answer) {
  loaded = answer;
  for (const field of fields) {
    const value = answer.values[field.name];
    if (field.type === "checkbox") field.checked = value;
    else field.value = Array.isArray(value) ? value.join("\n") : (value ?? "");
  }
  mark({});
  changed();
  $("#history").replaceChildren(...answer.history.map((entry, index) =>
    version(entry, answer.history[index + 1]?.values ?? answer.defaults)));
  if (!answer.history.length) $("#history").textContent = "Nobody has changed anything yet.";
}

function changed() {
  const same = JSON.stringify(read()) === JSON.stringify(
    Object.fromEntries(fields.map((field) => [field.name, loaded.values[field.name]])));
  $("#save").disabled = $("#undo").disabled = same;
}

function mark(problems) {
  for (const old of form.querySelectorAll(".problem")) old.remove();
  for (const field of fields) {
    const problem = problems[field.name];
    field.toggleAttribute("aria-invalid", false);
    if (!problem) continue;
    field.setAttribute("aria-invalid", "true");
    const text = document.createElement("span");
    text.className = "problem";
    text.textContent = problem;
    field.after(text);
  }
  form.querySelector("[aria-invalid=true]")?.focus();
}

const name = (key) => capital(key.replaceAll("_", " "));
const value = (item) =>
  item === true ? "on" : item === false ? "off" : item?.length === 0 || item == null ? "empty" : String(item);

function version(entry, before) {
  const line = document.createElement("li");
  const who = document.createElement("small");
  who.textContent = `${new Date(entry.saved_at).toLocaleString()} · ${entry.saved_by}`;
  const list = document.createElement("ul");
  for (const [key, now] of Object.entries(entry.values)) {
    if (JSON.stringify(before[key]) === JSON.stringify(now)) continue;
    const change = document.createElement("li");
    change.textContent = `${name(key)}: ${value(before[key])} → ${value(now)}`;
    list.append(change);
  }
  line.append(who, list);
  return line;
}

async function save(event) {
  event.preventDefault();
  $("#save").disabled = true;
  try {
    const answer = await call("PUT", { version: loaded.version, values: read() });
    if (answer.fields) {
      mark(answer.fields);
      say("Nothing was saved. Fix the marked fields.", true);
      changed();
    } else {
      fill(answer);
      say("Saved. It applies from the next run.");
    }
  } catch (error) {
    say(error.message, true);
    changed();
  }
}

form.addEventListener("input", changed);
form.addEventListener("submit", save);
$("#undo").addEventListener("click", () => { fill(loaded); say(""); });
$("#sign-in").addEventListener("click", signIn);
$("#sign-out").addEventListener("click", signOut);

try {
  config = await (await fetch("/settings/config.json")).json();
  await finishSignIn();
  if (sessionStorage.getItem("token")) {
    fill(await call("GET"));
    show(true);
  } else show(false);
} catch (error) {
  say(error.message, true);
  $("#sign-out").hidden = !sessionStorage.getItem("token");
}
