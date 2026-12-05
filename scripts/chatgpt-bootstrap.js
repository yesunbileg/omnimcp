// Run only during explicit browser-based authentication setup:
// playwriter -s SESSION -e 'state.chatgptBootstrap={project_id:"g-p-PROJECT_ID"}'
// playwriter -s SESSION --timeout 600000 -f scripts/chatgpt-bootstrap.js
// Runtime chatgpt_agent calls never execute this script or open a browser.
const fs = require("node:fs");
const path = require("node:path");
const os = require("node:os");
const config = state.chatgptBootstrap;
if (!config || !/^g-p-[a-zA-Z0-9]+$/.test(config.project_id || "")) {
  throw new Error("Set state.chatgptBootstrap.project_id to the intended Project ID first.");
}
if (config.setup_conversation_id &&
    !/^[0-9a-f-]{36}$/i.test(config.setup_conversation_id)) {
  throw new Error("setup_conversation_id must be a valid chat ID.");
}
const setupUrl = config.setup_conversation_id
  ? `https://chatgpt.com/g/${config.project_id}/c/${config.setup_conversation_id}`
  : `https://chatgpt.com/g/${config.project_id}/project`;
let page;
const ticketCount = config.ticket_count ?? 4;
if (!Number.isInteger(ticketCount) || ticketCount < 1 || ticketCount > 4) {
  throw new Error("ticket_count must be between 1 and 4.");
}
async function capture() {
 page = await context.newPage();
 state.chatgptSetupPage = page;
 let timer;
 let listener;
 const ready = new Promise((resolve, reject) => {
  timer = setTimeout(() => reject(new Error(
    "Browser authentication did not finish. Complete any sign-in or verification in the setup tab."
  )), 120000);
  listener = async response => {
    if (response.url() !== "https://chatgpt.com/backend-api/sentinel/chat-requirements/finalize"
        || response.status() !== 200) return;
    try {
      const result = await response.json();
      const actualUrl = new URL(page.url());
      const actualProject = actualUrl.pathname.split("/")[2] || "";
      if (actualUrl.origin !== "https://chatgpt.com"
          || !actualUrl.pathname.startsWith("/g/")
          || (actualProject !== config.project_id
              && !actualProject.startsWith(config.project_id + "-"))) {
        return; // Never prepare authentication in a restored Codex/Cloud chat.
      }
      const request = response.request();
      const submitted = request.postDataJSON();
      const sourceHeaders = await request.allHeaders();
      if (typeof result.token !== "string" || typeof result.expire_at !== "number"
          || result.expire_at <= Date.now() / 1000 + 15
          || typeof sourceHeaders.authorization !== "string"
          || typeof sourceHeaders.cookie !== "string") return;
      const allowed = new Set([
        "authorization", "cookie", "chatgpt-account-id", "oai-device-id", "oai-did",
        "oai-language", "origin", "originator", "referer", "user-agent", "content-type",
        "accept", "x-openai-web-frontend", "x-oai-mcp-form-version",
      ]);
      const headers = Object.fromEntries(Object.entries(sourceHeaders)
        .filter(([key]) => allowed.has(key)));
      headers["chatgpt-project-id"] = config.project_id;
      headers["accept"] = "text/event-stream";
      headers["content-type"] = "application/json";
      headers["openai-sentinel-chat-requirements-token"] = result.token;
      if (typeof submitted.proofofwork === "string") {
        headers["openai-sentinel-proof-token"] = submitted.proofofwork;
      }
      if (typeof submitted.turnstile === "string") {
        headers["openai-sentinel-turnstile-token"] = submitted.turnstile;
      }
      resolve({
        version: 1,
        expires_at: result.expire_at - 10,
        project_id: config.project_id,
        headers,
        template: {
          action: "next",
          model: config.model || "gpt-6-2-thinking",
          timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
          timezone_offset_min: new Date().getTimezoneOffset(),
          model_response_contracts: [{id: "web.mica.v1"}],
          is_do_not_remember: false,
          thinking_effort: "extended",
          conversation_mode: {kind: "gizmo_interaction", gizmo_id: config.project_id},
          gizmo_id: config.project_id,
          local_function_names: [],
          supported_encodings: ["v1"],
          genui_state_snapshots: [],
          client_prepare_state: "sent",
        },
      });
    } catch {
      // Never expose response bodies, headers, challenge material or credentials.
    }
  };
  page.on("response", listener);
 });
 try {
   if (page.url() === setupUrl || (config.setup_conversation_id &&
       page.url().endsWith(`/c/${config.setup_conversation_id}`))) {
     await page.reload({waitUntil: "commit", timeout: 30000});
   } else {
     await page.goto(setupUrl, {waitUntil: "commit", timeout: 30000});
   }
   await page.getByRole("link", {name: config.project_name || "Agents", exact: true})
     .waitFor({state: "visible", timeout: 30000});
   const projectName = config.project_name || "Agents";
   const heading = page.getByRole("heading").filter({hasText: projectName});
   const projectLink = page.getByRole("link", {name: projectName, exact: true});
   await heading.or(projectLink).first().waitFor({state: "visible", timeout: 45000});
   return await ready;
 } finally {
   clearTimeout(timer);
   page.off("response", listener);
   if (!page.isClosed()) await page.close();
 }
}
const snapshots = [];
for (let index = 0; index < ticketCount; index++) {
  snapshots.push(await capture());
  console.log(JSON.stringify({status: "preparing", prepared: index + 1, requested: ticketCount}));
}
const session = snapshots[snapshots.length - 1];
session.tickets = snapshots.map(snapshot => ({
  expires_at: snapshot.expires_at,
  headers: Object.fromEntries(Object.entries(snapshot.headers)
    .filter(([key]) => key.startsWith("openai-sentinel-"))),
}));
session.headers = Object.fromEntries(Object.entries(session.headers)
  .filter(([key]) => !key.startsWith("openai-sentinel-")));
session.expires_at = Math.min(...session.tickets.map(ticket => ticket.expires_at));
{
  const directory = path.join(os.homedir(), ".local/state/omnimcp/chatgpt");
  fs.mkdirSync(directory, {recursive: true, mode: 0o700});
  const info = fs.lstatSync(directory);
  if (info.isSymbolicLink() || !info.isDirectory() || info.uid !== process.getuid()) {
    throw new Error("Authentication directory must be a directory owned by this user.");
  }
  fs.chmodSync(directory, 0o700);
  const temporary = path.join(directory, `.session-${require("node:crypto").randomUUID()}`);
  try {
    fs.writeFileSync(temporary, JSON.stringify(session), {mode: 0o600, flag: "wx"});
    fs.renameSync(temporary, path.join(directory, "session.json"));
  } finally {
    if (fs.existsSync(temporary)) fs.unlinkSync(temporary);
  }
  console.log(JSON.stringify({status: "ready", project_id: config.project_id,
    remaining_tickets: session.tickets.length,
    expires_in_seconds: Math.max(0, Math.floor(session.expires_at - Date.now()/1000))}));
}
