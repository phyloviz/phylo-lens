import { access, rename, writeFile } from "node:fs/promises";
import { setTimeout as delay } from "node:timers/promises";
import { chromium } from "@playwright/test";

export async function launchExternalBrowser() {
  const server = await chromium.launchServer({ headless: false });
  try {
    const browser = await chromium.connect(server.wsEndpoint());
    if (browser.version() !== "140.0.7339.16")
      throw new Error("Unexpected Chromium version: " + browser.version());
    return { browser, server };
  } catch (error) {
    await server.close();
    throw error;
  }
}

export async function observeExternalMemory(directory, server) {
  const ready = directory + "/memory-ready.json";
  await writeFile(
    ready + ".tmp",
    JSON.stringify({ browser_pid: server.process().pid }),
  );
  await rename(ready + ".tmp", ready);
  const end = Date.now() + 20000;
  while (Date.now() < end) {
    try {
      await access(directory + "/memory-done");
      return;
    } catch (error) {
      if (error.code !== "ENOENT") throw error;
    }
    await delay(50);
  }
  throw new Error("Memory sampler did not complete");
}
