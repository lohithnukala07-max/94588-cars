// Real Chrome page fetch over CDP for a single URL.
// Usage: bun browser_fetch.mjs <url> [waitMs]
const CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome";
const url = process.argv[2];
const waitMs = Number(process.argv[3] || 7000);
if (!url) {
  console.log(JSON.stringify({ error: "missing url" }));
  process.exit(0);
}
const port = 9400 + Math.floor(Math.random() * 400);
const prof = `/tmp/cars-chrome-prof-${process.pid}-${Date.now()}`;
const args = [
  `--remote-debugging-port=${port}`,
  `--user-data-dir=${prof}`,
  "--headless=new",
  "--disable-gpu",
  "--no-sandbox",
  "--disable-dev-shm-usage",
  "--disable-blink-features=AutomationControlled",
  "--disable-extensions",
  "--no-first-run",
  "--disable-default-apps",
  "--mute-audio",
  "--hide-scrollbars",
  "--window-size=1366,900",
  "--user-agent=Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
  "--lang=en-US,en",
  "about:blank",
];
const proc = Bun.spawn([CHROME, ...args], { stdout: "ignore", stderr: "ignore" });
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const cleanup = async () => {
  try { proc.kill("SIGKILL"); } catch {}
  try { await Bun.spawn(["rm", "-rf", prof]).exited; } catch {}
};
try {
  let ok = false;
  for (let i = 0; i < 80; i++) {
    try {
      const r = await fetch(`http://127.0.0.1:${port}/json/version`);
      if (r.ok) { ok = true; break; }
    } catch {}
    await sleep(120);
  }
  if (!ok) throw new Error("chrome did not start");
  const t = await (await fetch(`http://127.0.0.1:${port}/json/new?about:blank`, { method: "PUT" })).json();
  const ws = new WebSocket(t.webSocketDebuggerUrl);
  let id = 0;
  const pending = new Map();
  ws.onmessage = (ev) => {
    try {
      const m = JSON.parse(ev.data);
      if (m.id && pending.has(m.id)) { pending.get(m.id)(m); pending.delete(m.id); }
    } catch {}
  };
  await new Promise((res, rej) => { ws.onopen = res; ws.onerror = rej; });
  const send = (method, params = {}) => new Promise((res) => {
    const i = ++id;
    pending.set(i, res);
    ws.send(JSON.stringify({ id: i, method, params }));
  });
  await send("Page.enable");
  await send("Runtime.enable");
  // A realistic viewport and language reduce simple headless checks.
  await send("Emulation.setDeviceMetricsOverride", { width: 1366, height: 900, deviceScaleFactor: 1, mobile: false });
  await send("Page.navigate", { url });
  const start = Date.now();
  let title = "", html = "", state = "", finalUrl = url;
  while (Date.now() - start < waitMs) {
    await sleep(800);
    const r = await send("Runtime.evaluate", {
      expression: "JSON.stringify({title:document.title,html:document.documentElement.outerHTML,ready:document.readyState,url:location.href})",
      returnByValue: true,
    });
    try {
      const v = JSON.parse(r.result.result.value);
      title = v.title || "";
      html = v.html || "";
      state = v.ready || "";
      finalUrl = v.url || url;
    } catch {}
    const low = (title + " " + html.slice(0, 600)).toLowerCase();
    const challenged = low.includes("just a moment") || low.includes("attention required") || low.includes("oops!")
      || low.includes("access denied") || low.includes("verifying you are human")
      || low.includes("verify you are human") || low.includes("request blocked");
    if (state === "complete" && !challenged && html.length > 1500) break;
  }
  console.log(JSON.stringify({ url: finalUrl, title, state, len: html.length, html }));
  try { ws.close(); } catch {}
} catch (e) {
  console.log(JSON.stringify({ error: String(e) }));
} finally {
  await cleanup();
}
