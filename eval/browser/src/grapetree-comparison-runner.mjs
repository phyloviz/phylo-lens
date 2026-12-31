/* One fresh browser process/context/page. Python owns the 165 s watchdog. */
import { readFile, writeFile } from "node:fs/promises";
import { createServer } from "node:http";
import { resolve, extname, sep } from "node:path";
import { gzipSync } from "node:zlib";
import { chromium } from "@playwright/test";
import {
  captureTreeGeometry,
  analyzeTreePixels,
  installGrapeTreeDetector,
} from "./grapetree-visual.mjs";

const [controlPath, resultPath] = process.argv.slice(2);
const control = JSON.parse(await readFile(controlPath, "utf8"));
const memory = control.memory
  ? await import("./external-memory-window.mjs")
  : null;
const policy = control.policy;
const errors = [],
  consoleMessages = [],
  blocked = [],
  decorations = [],
  alerts = [],
  responses = [];
let server,
  browser,
  browserServer,
  context,
  page,
  result,
  stage = "setup";
try {
  const root = resolve(control.upstream);
  const mime = {
    ".html": "text/html",
    ".js": "text/javascript",
    ".css": "text/css",
    ".png": "image/png",
    ".svg": "image/svg+xml",
    ".gif": "image/gif",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
  };
  server = createServer(async (request, response) => {
    const pathname = decodeURIComponent(
      new URL(request.url, "http://localhost").pathname,
    );
    if (request.method !== "GET") {
      response.writeHead(501);
      response.end("Static viewer: no tree-calculation backend");
      return;
    }
    if (pathname === "/favicon.ico") {
      response.writeHead(204);
      response.end();
      return;
    }
    const file = resolve(root, "." + pathname);
    if (!file.startsWith(root + sep)) {
      response.writeHead(403);
      response.end();
      return;
    }
    try {
      const bytes = await readFile(file);
      response.writeHead(200, {
        "Content-Type": mime[extname(file)] || "application/octet-stream",
      });
      response.end(bytes);
    } catch {
      response.writeHead(404);
      response.end();
    }
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const origin = `http://127.0.0.1:${server.address().port}`;
  if (memory)
    ({ browser, server: browserServer } = await memory.launchExternalBrowser());
  else browser = await chromium.launch({ headless: false });
  if (browser.version() !== policy.chromium_version)
    throw new Error("Pinned Chromium version mismatch: " + browser.version());
  context = await browser.newContext({
    viewport: policy.viewport,
    deviceScaleFactor: policy.device_scale_factor,
    locale: policy.locale,
    timezoneId: policy.timezone,
  });
  page = await context.newPage();
  page.on("pageerror", (error) => errors.push({ stage, error: String(error) }));
  page.on("requestfailed", (request) =>
    errors.push({
      stage,
      url: request.url(),
      error: request.failure()?.errorText,
    }),
  );
  page.on("response", (response) =>
    responses.push({ stage, url: response.url(), status: response.status() }),
  );
  page.on("console", (message) => {
    if (message.type() !== "error") return;
    const expected =
      stage === "setup" &&
      message.location().url === origin + "/maketree" &&
      message.text().includes("501");
    const entry = {
      stage,
      text: message.text(),
      location: message.location(),
      expected_static_backend_probe: expected,
    };
    consoleMessages.push(entry);
    if (!expected) errors.push(entry);
  });
  page.on("dialog", async (dialog) => {
    const record = { type: dialog.type(), message: dialog.message(), stage };
    alerts.push(record);
    if (
      dialog.type() !== "alert" ||
      !/^Too many nodes\. Branches <= [\d.e+-]+ are collapsed in initial layout\./.test(
        dialog.message(),
      )
    )
      errors.push({ error: "Unexpected native dialog", ...record });
    await dialog.accept();
  });
  await page.route("**/*", (route) => {
    const url = route.request().url();
    if (
      url.startsWith(origin + "/") ||
      url.startsWith("blob:") ||
      url.startsWith("data:")
    )
      return route.continue();
    if (
      stage === "setup" &&
      url === "https://microreact.org/images/logos/microreact.svg"
    ) {
      decorations.push({
        url,
        substitution: "empty local decorative SVG; outside timing",
      });
      return route.fulfill({
        contentType: "image/svg+xml",
        body: '<svg xmlns="http://www.w3.org/2000/svg" width="100" height="20"/>',
      });
    }
    blocked.push({ stage, url });
    return route.abort();
  });
  await page.goto(origin + "/MSTree_holder.html", {
    waitUntil: "networkidle",
    timeout: 30000,
  });
  const gpu = await page.evaluate(() => {
    const gl = document.createElement("canvas").getContext("webgl");
    const ext = gl?.getExtension("WEBGL_debug_renderer_info");
    const renderer = ext && gl.getParameter(ext.UNMASKED_RENDERER_WEBGL);
    return {
      vendor: ext && gl.getParameter(ext.UNMASKED_VENDOR_WEBGL),
      renderer,
      hardware_accelerated:
        Boolean(renderer) && !/swiftshader|llvmpipe|software/i.test(renderer),
    };
  });
  if (!gpu.hardware_accelerated)
    throw new Error("Hardware-accelerated browser required");
  const runtime = await page.evaluate(() => ({
    viewport: { width: innerWidth, height: innerHeight },
    device_scale_factor: devicePixelRatio,
    locale: navigator.language,
    timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
  }));
  const newick = await readFile(control.dataset, "utf8");
  await page.getByRole("button", { name: "Load Files", exact: true }).click();
  await page.getByRole("textbox").fill(newick);
  await page.addScriptTag({
    content: `window.__captureGrapeTree = ${captureTreeGeometry.toString()}; window.__analyzeGrapeTree = ${analyzeTreePixels.toString()}; (${installGrapeTreeDetector.toString()})();`,
  });
  if (memory) {
    await page.exposeFunction("__sampleGrapeTreeMemory", () =>
      memory.observeExternalMemory(control.memory, browserServer),
    );
  }
  await page
    .getByRole("button", { name: "Confirm", exact: true })
    .evaluate(
      (button, policy) => window.__grapetreeEvaluation.arm(button, policy),
      policy,
    );
  stage = "loading";
  await page.getByRole("button", { name: "Confirm", exact: true }).click();
  const adapter = await page.evaluate(
    () => window.__grapetreeEvaluation.finished,
  );
  stage = "post_boundary";
  if (adapter.visual) {
    await writeFile(control.directory + "/timed-tree.svg", adapter.visual.xml);
    if (adapter.visual.png_base64)
      await writeFile(
        control.directory + "/timed-tree.png",
        Buffer.from(adapter.visual.png_base64, "base64"),
      );
    delete adapter.visual.xml;
    delete adapter.visual.png_base64;
  }
  result = {
    status: adapter.status,
    error: adapter.error,
    adapter,
    gpu,
    browser: {
      version: browser.version(),
      executable: chromium.executablePath(),
      headed: true,
      viewport: policy.viewport,
      process_policy: "fresh process, context and page for each observation",
      playwright: "1.55.0",
      runtime,
      runner_pid: process.pid,
    },
  };
  if (adapter.status === "success") {
    const representation = await page.evaluate(() => {
      const tree = window.the_tree;
      return {
        original_nodes: tree.original_nodes,
        original_links: tree.original_links,
        groups: tree.grouped_nodes,
        public_metadata_ids: tree.getAllIDs(),
        collapse_threshold: tree.node_collapsed_value,
        displayed_nodes: tree.force_nodes.length,
        displayed_edges: tree.force_links.length,
        dom_nodes: document.querySelectorAll("#mst-svg .node").length,
        dom_edges: document.querySelectorAll("#mst-svg .link").length,
      };
    });
    await writeFile(
      control.directory + "/representation.json.gz",
      gzipSync(JSON.stringify(representation)),
    );
    await page.screenshot({ path: control.directory + "/after.png" });
    if (!control.memory) result.elapsed_ms = adapter.t_visual - adapter.t0;
    if (
      !adapter.input_trusted ||
      errors.length ||
      blocked.length ||
      responses.some(
        (r) =>
          r.status >= 400 &&
          !(
            r.stage === "setup" &&
            r.url === origin + "/maketree" &&
            r.status === 501
          ),
      )
    )
      throw new Error("Invalid input or unexpected console/network evidence");
  }
} catch (error) {
  result = {
    ...result,
    status: "failure",
    error: String(error),
    elapsed_ms: null,
  };
  if (page) {
    try {
      await page.screenshot({
        path: control.directory + "/failure.png",
        timeout: 5000,
      });
    } catch {
      /* Parent watchdog also covers unresponsive browser. */
    }
  }
} finally {
  if (context) await context.close();
  if (browser) await browser.close();
  if (browserServer) await browserServer.close();
  if (server) await new Promise((resolve) => server.close(resolve));
}
Object.assign(result, {
  errors,
  console: consoleMessages,
  blocked,
  decorations,
  alerts,
  responses,
});
await writeFile(resultPath, JSON.stringify(result, null, 2));
