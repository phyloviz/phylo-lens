import assert from "node:assert/strict";
import test from "node:test";
import { chromium } from "@playwright/test";
import {
  analyzeTreePixels,
  captureTreeGeometry,
  installGrapeTreeDetector,
} from "../src/grapetree-visual.mjs";

const rasterPolicy = { minimum_ink_pixels: 12, minimum_spatial_bins: 3 };

test("uniform, transparent and isolated raster content cannot establish tree output", () => {
  const white = new Uint8ClampedArray(32 * 24 * 4).fill(255);
  assert.equal(analyzeTreePixels(white, 32, 24, rasterPolicy).valid, false);
  assert.equal(
    analyzeTreePixels(new Uint8ClampedArray(white.length), 32, 24, rasterPolicy)
      .valid,
    false,
  );
  white.set([0, 0, 0, 255], 4 * (10 * 32 + 10));
  assert.equal(analyzeTreePixels(white, 32, 24, rasterPolicy).valid, false);
  for (let i = 0; i < 24; i++) white.set([0, 0, 0, 255], 4 * (i * 32 + i));
  assert.equal(analyzeTreePixels(white, 32, 24, rasterPolicy).valid, true);
});

test(
  "actual SVG capture rejects decoration/hidden geometry and freezes the candidate",
  {
    skip: process.env.GRAPETREE_BROWSER_SMOKE !== "1",
  },
  async () => {
    const browser = await chromium.launch({ headless: true });
    try {
      const page = await browser.newPage();
      await page.setContent(`<svg id="mst-svg" width="400" height="300">
      <rect width="400" height="300" fill="white"/><text x="10" y="20">legend</text></svg>`);
      await assert.rejects(
        page.evaluate(captureTreeGeometry, await page.$("#mst-svg")),
        /No visible node and branch/,
      );
      await page.evaluate(() => {
        document.querySelector("#mst-svg").innerHTML +=
          `<g class="node"><circle cx="60" cy="60" r="10"/></g><g class="link"><line x1="60" y1="60" x2="300" y2="230" stroke="black"/></g>`;
      });
      const captured = await page.evaluate(
        captureTreeGeometry,
        await page.$("#mst-svg"),
      );
      assert.deepEqual(captured.counts, { nodes: 1, edges: 1 });
      assert.doesNotMatch(captured.xml, /<rect|<text|legend/);
      await page.evaluate(
        () => (document.querySelector("#mst-svg").style.display = "none"),
      );
      await assert.rejects(
        page.evaluate(captureTreeGeometry, await page.$("#mst-svg")),
        /Empty primary/,
      );
      // The string captured before mutation remains unchanged.
      assert.match(captured.xml, /x2="300"/);
      assert.match(captured.xml, /cy="60"/);
    } finally {
      await browser.close();
    }
  },
);

test(
  "a later valid tree cannot rescue an invalid timed candidate",
  {
    skip: process.env.GRAPETREE_BROWSER_SMOKE !== "1",
  },
  async () => {
    const browser = await chromium.launch({ headless: true });
    try {
      const page = await browser.newPage();
      await page.setContent(
        '<button>Confirm</button><div id="waiting-information"></div>',
      );
      await page.addScriptTag({
        content: `window.__captureGrapeTree=${captureTreeGeometry.toString()};window.__analyzeGrapeTree=${analyzeTreePixels.toString()};(${installGrapeTreeDetector.toString()})();`,
      });
      await page.getByRole("button").evaluate((button, raster) => {
        window.__grapetreeEvaluation.arm(button, {
          visual_timeout_ms: 1000,
          raster: { ...raster, width: 32, height: 24 },
        });
        button.addEventListener("click", () => {
          document.querySelector("#waiting-information").textContent =
            "Complete.";
          document.body.insertAdjacentHTML(
            "beforeend",
            '<svg id="mst-svg" width="400" height="300"><rect width="400" height="300"/></svg>',
          );
        });
      }, rasterPolicy);
      await page.getByRole("button").click();
      const result = await page.evaluate(
        () => window.__grapetreeEvaluation.finished,
      );
      assert.equal(result.status, "invalid_visual_output");
      assert.ok(result.t_visual > result.t0);
      await page.evaluate(() => {
        document.querySelector("#mst-svg").innerHTML =
          '<g class="node"><circle cx="50" cy="50" r="10"/></g><g class="link"><line x1="50" y1="50" x2="300" y2="230" stroke="black"/></g>';
      });
      const after = await page.evaluate(
        () => window.__grapetreeEvaluation.finished,
      );
      assert.equal(after.status, "invalid_visual_output");
      assert.equal(after.t_visual, result.t_visual);
    } finally {
      await browser.close();
    }
  },
);
