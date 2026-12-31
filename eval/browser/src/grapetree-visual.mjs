/* All geometry/styles are copied synchronously in the timestamped callback.
 * Rasterization subsequently validates this immutable tree-only SVG, never a
 * later live frame. Backgrounds, legends, labels and controls are excluded.
 */
export function captureTreeGeometry(svg) {
  if (!svg) throw new Error("Missing primary tree SVG");
  const bounds = svg.getBoundingClientRect();
  if (bounds.width <= 0 || bounds.height <= 0)
    throw new Error("Empty primary tree surface");
  const ns = "http://www.w3.org/2000/svg";
  const copy = document.createElementNS(ns, "svg");
  copy.setAttribute("xmlns", ns);
  copy.setAttribute("width", bounds.width);
  copy.setAttribute("height", bounds.height);
  copy.setAttribute("viewBox", `0 0 ${bounds.width} ${bounds.height}`);
  const counts = { nodes: 0, edges: 0 };
  for (const element of svg.querySelectorAll(
    ".node path, .node circle, .link line",
  )) {
    let opacity = 1;
    let hidden = false;
    for (let ancestor = element; ancestor; ancestor = ancestor.parentElement) {
      const style = getComputedStyle(ancestor);
      opacity *= Number(style.opacity);
      if (style.display === "none" || style.visibility !== "visible")
        hidden = true;
      if (ancestor === svg) break;
    }
    if (hidden || opacity <= 0) continue;
    const matrix = element.getScreenCTM();
    const rect = element.getBoundingClientRect();
    if (
      !matrix ||
      ![
        matrix.a,
        matrix.b,
        matrix.c,
        matrix.d,
        matrix.e,
        matrix.f,
        rect.x,
        rect.y,
        rect.width,
        rect.height,
      ].every(Number.isFinite)
    )
      throw new Error("Nonfinite tree geometry");
    if (
      rect.width + rect.height <= 0 ||
      rect.right < bounds.left ||
      rect.left > bounds.right ||
      rect.bottom < bounds.top ||
      rect.top > bounds.bottom
    )
      continue;
    const style = getComputedStyle(element);
    const hasFill = style.fill !== "none" && Number(style.fillOpacity) > 0;
    const hasStroke =
      style.stroke !== "none" &&
      Number(style.strokeOpacity) > 0 &&
      parseFloat(style.strokeWidth) > 0;
    if (
      (!hasFill && !hasStroke) ||
      (element.localName === "line" && !hasStroke)
    )
      continue;
    const mark = document.createElementNS(ns, element.localName);
    const attributes =
      element.localName === "path"
        ? ["d"]
        : element.localName === "circle"
          ? ["cx", "cy", "r"]
          : ["x1", "y1", "x2", "y2"];
    for (const attribute of attributes) {
      const value = element.getAttribute(attribute);
      if (value !== null) mark.setAttribute(attribute, value);
    }
    for (const property of [
      "fill",
      "fill-opacity",
      "stroke",
      "stroke-opacity",
      "stroke-width",
      "stroke-linecap",
      "stroke-linejoin",
      "fill-rule",
      "vector-effect",
    ])
      mark.setAttribute(property, style.getPropertyValue(property));
    mark.setAttribute("opacity", opacity);
    mark.setAttribute(
      "transform",
      `matrix(${matrix.a} ${matrix.b} ${matrix.c} ${matrix.d} ${matrix.e - bounds.left} ${matrix.f - bounds.top})`,
    );
    copy.append(mark);
    counts[element.closest(".link") ? "edges" : "nodes"]++;
  }
  if (!counts.nodes || !counts.edges)
    throw new Error("No visible node and branch geometry in timed frame");
  return {
    xml: new XMLSerializer().serializeToString(copy),
    counts,
    surface: {
      x: bounds.x,
      y: bounds.y,
      width: bounds.width,
      height: bounds.height,
    },
  };
}

export function analyzeTreePixels(pixels, width, height, policy) {
  let ink = 0,
    minX = width,
    minY = height,
    maxX = -1,
    maxY = -1;
  const bins = new Set();
  for (let y = 0; y < height; y++)
    for (let x = 0; x < width; x++) {
      const offset = (y * width + x) * 4;
      if (
        pixels[offset + 3] < 8 ||
        Math.min(pixels[offset], pixels[offset + 1], pixels[offset + 2]) > 247
      )
        continue;
      ink++;
      minX = Math.min(minX, x);
      maxX = Math.max(maxX, x);
      minY = Math.min(minY, y);
      maxY = Math.max(maxY, y);
      bins.add(
        `${Math.floor((4 * x) / width)},${Math.floor((4 * y) / height)}`,
      );
    }
  return {
    valid:
      ink >= policy.minimum_ink_pixels &&
      bins.size >= policy.minimum_spatial_bins &&
      maxX - minX >= width * 0.05 &&
      maxY - minY >= height * 0.05,
    ink_pixels: ink,
    spatial_bins: bins.size,
    width,
    height,
    ink_bounds: { minX, minY, maxX, maxY },
  };
}

export function installGrapeTreeDetector() {
  window.__grapetreeEvaluation = {
    arm(button, policy) {
      if (document.querySelector("#mst-svg"))
        throw new Error("Detector requires empty tree surface");
      let done;
      const state = {
        t0: null,
        t_visual: null,
        input_trusted: false,
        status: "armed",
      };
      const finished = new Promise((resolve) => {
        done = resolve;
      });
      this.state = state;
      this.finished = finished;
      button.addEventListener(
        "click",
        (event) => {
          state.t0 = performance.now();
          state.input_trusted = event.isTrusted;
          state.status = "loading";
          const timer = setTimeout(
            () => finish("timeout", "Native first-visual deadline"),
            policy.visual_timeout_ms,
          );
          function finish(status, error) {
            if (state.status !== "loading") return;
            clearTimeout(timer);
            Object.assign(state, {
              status,
              error,
              finished_at: performance.now(),
            });
            done(state);
          }
          async function check() {
            if (state.status !== "loading") return;
            const candidate = performance.now();
            if (candidate - state.t0 > policy.visual_timeout_ms) {
              finish("timeout", "Native first-visual deadline");
              return;
            }
            const modal = document.querySelector("#information-div");
            const unobscured =
              (!modal || getComputedStyle(modal).display === "none") &&
              !document.querySelector(".modal-backdrop, .ui-widget-overlay");
            const complete = document
              .querySelector("#waiting-information")
              ?.textContent?.startsWith("Complete.");
            if (!complete || !unobscured) {
              requestAnimationFrame(check);
              return;
            }
            // A single candidate: invalid evidence never advances/retries t_visual.
            state.t_visual = candidate;
            clearTimeout(timer);
            try {
              // Memory-only observations validate geometry after the sample
              // window so the SVG copy and raster do not inflate browser RSS.
              if (window.__sampleGrapeTreeMemory) {
                await window.__sampleGrapeTreeMemory();
                await new Promise((resolve) => requestAnimationFrame(resolve));
              }
              state.geometry_capture_started = performance.now();
              const geometry = window.__captureGrapeTree(
                document.querySelector("#mst-svg"),
              );
              state.geometry_capture_finished = performance.now();
              state.visual = geometry;
              const url = URL.createObjectURL(
                new Blob([geometry.xml], { type: "image/svg+xml" }),
              );
              try {
                const image = new Image();
                image.src = url;
                await image.decode();
                const canvas = document.createElement("canvas");
                canvas.width = policy.raster.width;
                canvas.height = policy.raster.height;
                const context = canvas.getContext("2d", {
                  willReadFrequently: true,
                });
                context.fillStyle = "white";
                context.fillRect(0, 0, canvas.width, canvas.height);
                context.drawImage(image, 0, 0, canvas.width, canvas.height);
                const pixels = context.getImageData(
                  0,
                  0,
                  canvas.width,
                  canvas.height,
                ).data;
                geometry.pixels = window.__analyzeGrapeTree(
                  pixels,
                  canvas.width,
                  canvas.height,
                  policy.raster,
                );
                geometry.png_base64 = canvas
                  .toDataURL("image/png")
                  .split(",")[1];
                if (!geometry.pixels.valid)
                  throw new Error(
                    "Timed tree-only raster lacks distributed geometry",
                  );
              } finally {
                URL.revokeObjectURL(url);
              }
              finish("success", null);
            } catch (error) {
              finish("invalid_visual_output", String(error));
            }
          }
          requestAnimationFrame(check);
        },
        { capture: true, once: true },
      );
    },
  };
}
