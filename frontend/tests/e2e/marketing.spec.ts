/**
 * G2.20: the public landing page in a real browser. Runs against the dev server and against the
 * production web server (tests/e2e/target.ts); under the production server it also proves the
 * page works with the unchanged Content-Security-Policy.
 */
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";
import { login, signupOwner } from "./fixtures";
import { BASE, EXTERNAL } from "./target";

const SHOTS = process.env.NEXUS_E2E_SCREENSHOTS;
const TITLE = "Orbyte — Your Private AI Knowledge Workspace";
const QUESTION = "What are the depot's weekday opening hours?";

async function shot(page: Page, name: string, fullPage = false) {
  if (SHOTS) await page.screenshot({ path: `${SHOTS}/${name}.png`, fullPage });
}

async function open(page: Page, path = "/") {
  await page.goto(path);
  await expect(page.getByRole("heading", { level: 1 })).toContainText("Answers grounded");
}

async function serious(page: Page) {
  const result = await new AxeBuilder({ page })
    .withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"])
    .analyze();
  return result.violations
    .filter((v) => v.impact === "serious" || v.impact === "critical")
    .map((v) => ({ id: v.id, nodes: v.nodes.map((n) => n.target.join(" ")) }));
}

const overflow = (page: Page) =>
  page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);

test.describe("landing page", () => {
  test("is public, makes no API call, and carries its title and metadata", async ({ page }) => {
    const api: string[] = [];
    const origins = new Set<string>();
    page.on("request", (request) => {
      const url = new URL(request.url());
      origins.add(url.origin);
      if (url.pathname.startsWith("/v1/") || url.pathname === "/readyz") api.push(url.pathname);
    });
    await open(page);
    await expect(page).toHaveTitle(TITLE);
    await expect(page.getByRole("heading", { level: 1 })).toContainText("in your knowledge.");
    expect(await page.getByRole("heading", { level: 1 }).count()).toBe(1);
    const meta = await page.evaluate(() => ({
      description: document.querySelector('meta[name="description"]')?.getAttribute("content"),
      ogTitle: document.querySelector('meta[property="og:title"]')?.getAttribute("content"),
      ogImage: document.querySelector('meta[property="og:image"]')?.getAttribute("content"),
      lang: document.documentElement.lang,
      scripts: Array.from(document.scripts).filter((s) => !s.src).length,
    }));
    expect(meta.description).toContain("private AI workspace");
    expect(meta.ogTitle).toBe(TITLE);
    expect(meta.ogImage).toBe("/og-image.png");
    expect(meta.lang).toBe("en");
    // The dev server injects its own inline client script; the production build has none.
    if (EXTERNAL) expect(meta.scripts).toBe(0);
    for (const path of ["/og-image.png", "/robots.txt", "/favicon.svg"]) {
      expect((await page.request.get(path)).status(), path).toBe(200);
    }
    await page.waitForLoadState("networkidle");
    expect(api).toEqual([]); // an anonymous visitor asks the backend for nothing
    expect([...origins]).toEqual([BASE]); // and nothing is loaded from anywhere else
    await shot(page, "landing-01-desktop-hero");
  });

  test("navigation links move to their sections; calls to action reach sign-up and sign-in", async ({
    page,
  }) => {
    await open(page);
    const nav = page.getByRole("navigation", { name: "Main" });
    for (const [label, id, heading] of [
      ["Features", "features", null],
      ["How it works", "how-it-works", "From your documents to answers you can check."],
      ["Security", "security", "Built so your knowledge stays yours."],
      ["Product", "product", "Every document accounted for."],
    ] as const) {
      await nav.getByRole("link", { name: label }).click();
      await expect(page).toHaveURL(new RegExp(`#${id}$`));
      await expect(page.locator(`#${id}`)).toBeInViewport();
      if (heading) await expect(page.getByRole("heading", { name: heading })).toBeInViewport();
    }
    await page.evaluate(() => window.scrollTo(0, 0));
    await page.getByRole("link", { name: "Explore the product" }).click();
    await expect(page.locator("#product")).toBeInViewport();

    await page.getByRole("banner").getByRole("link", { name: "Get started" }).click();
    await expect(page).toHaveURL(/\/signup$/);
    await expect(page.getByRole("button", { name: "Create workspace" })).toBeVisible();
    await page.goBack();
    await expect(page.getByRole("heading", { level: 1 })).toContainText("Answers grounded");
    await page.getByRole("banner").getByRole("link", { name: "Sign in" }).click();
    await expect(page).toHaveURL(/\/login$/);
    await expect(page.getByRole("button", { name: "Sign in" })).toBeVisible();
    await page.goBack();
    // The final section and the footer lead to the same two places.
    const final = page.getByRole("region", { name: "Experience Orbyte today." });
    await expect(final.getByRole("link", { name: "Get started" })).toHaveAttribute(
      "href",
      "/signup",
    );
    await expect(final.getByRole("link", { name: "Sign in" })).toHaveAttribute("href", "/login");
    const footer = page.getByRole("contentinfo");
    await expect(footer.getByRole("link", { name: "Get started" })).toHaveAttribute(
      "href",
      "/signup",
    );
    await expect(footer.getByRole("link", { name: "Sign in" })).toHaveAttribute("href", "/login");
  });

  test("keyboard: skip link first, visible focus, every control reachable", async ({ page }) => {
    await open(page);
    await page.keyboard.press("Tab");
    await expect(page.getByRole("link", { name: "Skip to main content" })).toBeFocused();
    await page.keyboard.press("Tab");
    await expect(page.getByRole("link", { name: "Orbyte home" })).toBeFocused();
    await page.keyboard.press("Tab");
    const product = page
      .getByRole("navigation", { name: "Main" })
      .getByRole("link", { name: "Product" });
    await expect(product).toBeFocused();
    const outline = await product.evaluate((el) => getComputedStyle(el).outlineStyle);
    expect(outline).not.toBe("none");
    // Walk the whole page: focus never gets stuck, and ends in the footer.
    const seen = new Set<string>();
    for (let i = 0; i < 40; i += 1) {
      await page.keyboard.press("Tab");
      const label = await page.evaluate(
        () =>
          `${document.activeElement?.tagName}:${document.activeElement?.textContent?.trim()}:${document.activeElement?.closest("footer") ? "f" : document.activeElement?.closest("main") ? "m" : "h"}`,
      );
      seen.add(label);
      if (label.startsWith("BODY")) break;
    }
    expect([...seen].some((s) => s.endsWith(":f"))).toBe(true);
    expect([...seen].some((s) => s.startsWith("BUTTON:Replay"))).toBe(true);
  });

  test("mobile: menu is a dialog with trapped focus, Escape closes it, links work", async ({
    page,
  }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await open(page);
    await expect(page.getByRole("navigation", { name: "Main" })).toBeHidden(); // desktop links
    const trigger = page.getByRole("button", { name: "Open menu" });
    await trigger.click();
    const dialog = page.getByRole("dialog");
    await expect(dialog).toBeVisible();
    await shot(page, "landing-05-mobile-menu");
    await expect(dialog.getByRole("link")).toHaveText([
      "Product",
      "Features",
      "How it works",
      "Security",
      "Get started",
      "Sign in",
    ]);
    for (let i = 0; i < 12; i += 1) {
      await page.keyboard.press("Tab");
      expect(
        await page.evaluate(() => document.activeElement?.closest('[role="dialog"]') !== null),
      ).toBe(true);
    }
    await page.keyboard.press("Escape");
    await expect(dialog).toBeHidden();
    await expect(trigger).toBeFocused();

    await trigger.click();
    await dialog.getByRole("link", { name: "Security" }).click();
    await expect(dialog).toBeHidden();
    await expect(page.locator("#security")).toBeInViewport();

    await trigger.click();
    await dialog.getByRole("link", { name: "Get started" }).click();
    await expect(page).toHaveURL(/\/signup$/);
  });

  test("responsive: no horizontal overflow and the essentials visible at four sizes", async ({
    page,
  }) => {
    await page.emulateMedia({ reducedMotion: "reduce" });
    for (const [name, width, height] of [
      ["desktop", 1440, 900],
      ["laptop", 1280, 720],
      ["tablet", 820, 1180],
      ["mobile", 390, 844],
    ] as const) {
      await page.setViewportSize({ width, height });
      await open(page);
      expect(await overflow(page), `${name} overflow`).toBeLessThanOrEqual(0);
      await expect(page.getByRole("heading", { level: 1 }), name).toBeInViewport();
      await expect(
        page.getByRole("main").getByRole("link", { name: "Get started" }).first(),
        name,
      ).toBeInViewport();
      const hero = (await page.getByTestId("hero-window").boundingBox())!;
      expect(hero.x, `${name} hero window left`).toBeGreaterThanOrEqual(0);
      expect(hero.x + hero.width, `${name} hero window right`).toBeLessThanOrEqual(width);
      const preview = page.locator("#product figure").first();
      await preview.scrollIntoViewIfNeeded();
      const box = (await preview.boundingBox())!;
      expect(box.x, `${name} preview left`).toBeGreaterThanOrEqual(0);
      expect(box.x + box.width, `${name} preview right`).toBeLessThanOrEqual(width);
      // Text is readable: body copy is at least 15 px everywhere.
      const size = await page
        .getByText(/Bring your team's documents into one private workspace/)
        .evaluate((el) => parseFloat(getComputedStyle(el).fontSize));
      expect(size, name).toBeGreaterThanOrEqual(15);
      // Every section fits the width, all the way down the page.
      await page.evaluate(() => window.scrollTo(0, document.body.scrollHeight));
      expect(await overflow(page), `${name} overflow at bottom`).toBeLessThanOrEqual(0);
      await page.evaluate(() => window.scrollTo(0, 0));
      await shot(page, `landing-02-${name}-full`, true);
    }
  });

  test("scroll reveal: sections below the fold appear as they enter the viewport", async ({
    page,
  }) => {
    await open(page);
    const card = page.getByRole("listitem").filter({ hasText: "Evidence-backed answers" });
    await expect(card).toHaveAttribute("data-reveal", "pending");
    expect(await card.evaluate((el) => getComputedStyle(el).opacity)).toBe("0");
    // Hidden only visually: its text is in the page the whole time.
    await expect(card).toContainText("from those passages alone.");
    await card.scrollIntoViewIfNeeded();
    await expect(card).toHaveAttribute("data-reveal", "shown");
    await expect.poll(() => card.evaluate((el) => getComputedStyle(el).opacity)).toBe("1");
    await expect
      .poll(() => card.evaluate((el) => getComputedStyle(el).transform))
      .toMatch(/none|matrix\(1, 0, 0, 1, 0, 0\)/);
    // It stays shown after scrolling away and back.
    await page.evaluate(() => window.scrollTo(0, 0));
    await expect(card).toHaveAttribute("data-reveal", "shown");
    // The hero entered on load; its headline is never hidden at all.
    await expect(
      page.getByText(/Bring your team's documents into one private workspace/),
    ).toHaveAttribute("data-reveal", "shown");
    expect(await page.getByRole("heading", { level: 1 }).getAttribute("data-reveal")).toBeNull();
    // No layout shift from revealing: only opacity and transform change.
    const shift = await page.evaluate(
      () =>
        new Promise<number>((resolve) => {
          let total = 0;
          new PerformanceObserver((list) => {
            for (const entry of list.getEntries() as Array<
              PerformanceEntry & { value: number; hadRecentInput: boolean }
            >)
              if (!entry.hadRecentInput) total += entry.value;
          }).observe({ type: "layout-shift", buffered: true });
          setTimeout(() => resolve(total), 600);
        }),
    );
    expect(shift).toBeLessThan(0.05);
  });

  test("product specimen: the answer is there at once; a short sequence marks its evidence, then rests", async ({
    page,
  }) => {
    await open(page);
    // The sequence lives in the hero window (G3.6): it starts on load. Replay restarts it, so the
    // starting state below is checked deterministically.
    const preview = page.getByTestId("hero-window");
    await expect(preview).toHaveAttribute("data-play", "true");
    await page.getByRole("button", { name: "Replay" }).click();
    const opacity = (selector: string) =>
      preview
        .locator(selector)
        .first()
        .evaluate((el) => Number(getComputedStyle(el).opacity));
    // Nothing is typed or "generated": the question and the whole answer are visible from the
    // first frame of the sequence. Only the evidence (citations, sources) is brought in.
    await expect(preview.locator(".mk-turn")).toHaveText(QUESTION);
    await expect(preview.locator(".mk-answer")).toContainText("opens at 07:30 on weekdays");
    expect(await opacity(".mk-turn")).toBe(1);
    expect(await opacity(".mk-answer")).toBe(1);
    expect(await opacity(".mk-source")).toBe(0);
    expect(await preview.locator(".mk-typed, .mk-caret").count()).toBe(0); // no typing effect
    // In order: citation marks, then the passages they point to.
    await expect.poll(() => opacity(".mk-cite"), { timeout: 6000 }).toBe(1);
    await expect.poll(() => opacity(".mk-source"), { timeout: 6000 }).toBe(1);
    await expect(preview.locator(".mk-cite")).toHaveText(["S1", "S2"]);
    // Then it rests: nothing on the page is still animating (no loops).
    await expect
      .poll(
        () =>
          page.evaluate(
            () => document.getAnimations().filter((a) => a.playState === "running").length,
          ),
        { timeout: 8000 },
      )
      .toBe(0);
    const cited = await preview
      .locator(".mk-source-cited")
      .first()
      .evaluate((el) => getComputedStyle(el).borderLeftColor);
    const evidence = await preview
      .locator(".mk-cite")
      .first()
      .evaluate((el) => getComputedStyle(el).color);
    expect(cited).toBe(evidence); // the cited passage ends marked in the evidence colour
    await shot(page, "landing-03-preview");

    await page.getByRole("button", { name: "Replay" }).click();
    expect(await opacity(".mk-source")).toBe(0);
    await expect.poll(() => opacity(".mk-source"), { timeout: 6000 }).toBe(1);
  });

  test("hero and diagrams: composed for each width, inside the page, drawn once, still without motion", async ({
    page,
  }) => {
    const inside = (width: number) =>
      page.evaluate(
        (w) =>
          // The rim light (.mk-rim) bleeds past the frame on purpose and is clipped by the
          // hero (overflow-x: clip, asserted below), so it is measured separately. The aerial
          // terrain (.mk-aerial-svg) is a tilted plane wider than the page on purpose, clipped by
          // its own overflow:hidden layer; the page-level overflow check below still covers it.
          Array.from(
            document.querySelectorAll(
              "main svg:not(.mk-rim):not(.mk-aerial-svg), .mk-file, .mk-window",
            ),
          )
            .map((el) => el.getBoundingClientRect())
            .filter((r) => r.width > 0 && (r.left < -0.5 || r.right > w + 0.5)).length,
        width,
      );
    const tilt = () =>
      page.getByTestId("hero-window").evaluate((el) => getComputedStyle(el).transform);
    const flowLines = page.locator(".mk-flow-lines");

    // G3.6 rim light: right of the copy, clear of the header, and below the window's top edge only
    // where the window hides it. Sampled along the path in screen coordinates.
    const rimProblems = () =>
      page.evaluate(() => {
        const path = document.querySelector<SVGPathElement>(".mk-rim .mk-rim-line");
        if (!path || getComputedStyle(path.ownerSVGElement!).display === "none") return ["no rim"];
        const matrix = path.getScreenCTM()!;
        const length = path.getTotalLength();
        const win = document.querySelector('[data-testid="hero-window"]')!.getBoundingClientRect();
        const copy = document.querySelector("#hero-title")!.parentElement!.getBoundingClientRect();
        const header = Array.from(document.querySelectorAll("header a, header button")).map((el) =>
          el.getBoundingClientRect(),
        );
        const problems: string[] = [];
        for (let i = 0; i <= 200; i += 1) {
          const point = new DOMPoint(
            path.getPointAtLength((length * i) / 200).x,
            path.getPointAtLength((length * i) / 200).y,
          ).matrixTransform(matrix);
          if (point.x > window.innerWidth || point.y < 0) continue; // clipped off-screen
          if (point.x < copy.right + 48) problems.push(`left of copy+48 at ${i}`);
          const behindWindow =
            point.x >= win.left &&
            point.x <= win.right &&
            point.y >= win.top &&
            point.y <= win.bottom;
          if (point.y > win.top + 40 && !behindWindow) problems.push(`below window top at ${i}`);
          for (const r of header)
            if (point.x >= r.left && point.x <= r.right && point.y >= r.top && point.y <= r.bottom)
              problems.push(`header at ${i}`);
        }
        return problems;
      });
    // File cards: their text ends at least 6 px above the window (hit-tested on the real quad).
    const cardClearance = () =>
      page.evaluate(() => {
        const win = document.querySelector('[data-testid="hero-window"]')!;
        const problems: string[] = [];
        for (const meta of Array.from(document.querySelectorAll(".mk-file .label"))) {
          const r = meta.getBoundingClientRect();
          for (const x of [r.left + 4, (r.left + r.right) / 2, r.right - 4]) {
            if (document.elementsFromPoint(x, r.bottom + 6).some((el) => win.contains(el)))
              problems.push(`${meta.textContent} at x=${Math.round(x)}`);
          }
        }
        return problems;
      });

    // Wide desktop: copy beside an angled product window, documents behind it.
    await page.emulateMedia({ reducedMotion: "reduce" });
    for (const width of [1440, 1280]) {
      await page.setViewportSize({ width, height: 900 });
      await open(page);
      const h1 = (await page.getByRole("heading", { level: 1 }).boundingBox())!;
      const stage = (await page.getByTestId("hero-window").boundingBox())!;
      expect(h1.x + h1.width, `${width} side by side`).toBeLessThanOrEqual(stage.x + 40);
      expect(stage.y, `${width} window in first view`).toBeLessThan(320);
      expect(stage.width, `${width} window size`).toBeGreaterThan(560);
      expect(await tilt()).not.toBe("none");
      await expect(page.locator(".mk-file-a")).toBeVisible();
      await expect(page.locator(".mk-file-a")).toContainText("depot-handbook.md");
      await expect(flowLines).toBeVisible();
      expect(await inside(width), `${width} inside`).toBe(0);
      expect(await overflow(page)).toBeLessThanOrEqual(0);
      expect(await rimProblems(), `${width} rim`).toEqual([]);
      expect(await cardClearance(), `${width} cards`).toEqual([]);
      expect(
        await page
          .locator("section[aria-labelledby='hero-title']")
          .evaluate((el) => getComputedStyle(el).overflowX),
      ).toBe("clip");
    }
    // Without motion every connector is fully drawn.
    expect(
      await page.evaluate(
        () =>
          Array.from(document.querySelectorAll(".mk-draw")).filter(
            (el) => parseFloat(getComputedStyle(el).strokeDashoffset) > 0,
          ).length,
      ),
    ).toBe(0);

    // Tablet: the window lies flat under the copy, still with its sidebar.
    await page.setViewportSize({ width: 820, height: 1180 });
    await open(page);
    const title = (await page.getByRole("heading", { level: 1 }).boundingBox())!;
    const flat = (await page.getByTestId("hero-window").boundingBox())!;
    expect(flat.y).toBeGreaterThan(title.y + title.height);
    expect(await tilt()).toBe("none");
    await expect(page.locator(".mk-win-nav")).toBeVisible();
    // G3.6: the documents behind the window are hidden on tablets, never clipped; no rim.
    await expect(page.locator(".mk-file-a")).toBeHidden();
    await expect(page.locator(".mk-file-b")).toBeHidden();
    await expect(page.locator(".mk-ghost")).toBeHidden();
    await expect(page.locator(".mk-rim")).toBeHidden();
    expect(flat.y + flat.height, "whole window in view").toBeLessThanOrEqual(1180);
    await expect(flowLines).toBeVisible();
    expect(await inside(820)).toBe(0);

    // Phone: the screen alone; the flow reads top to bottom.
    await page.setViewportSize({ width: 390, height: 844 });
    await open(page);
    await expect(page.locator(".mk-win-nav")).toBeHidden();
    await expect(page.locator(".mk-file-a")).toBeHidden();
    await expect(page.getByTestId("hero-window")).toContainText("What are the depot");
    // G3.6: the question and the first line of the cited answer are in the first screen.
    const firstScreen = await page.evaluate(() => {
      const question = document.querySelector(".mk-window .mk-turn")!.getBoundingClientRect();
      const range = document.createRange();
      range.selectNodeContents(document.querySelector(".mk-window .mk-answer")!);
      const rects = Array.from(range.getClientRects());
      const top = Math.round(rects[0].top);
      const firstLine = Math.max(
        ...rects.filter((r) => Math.round(r.top) === top).map((r) => r.bottom),
      );
      return { question: question.bottom, firstLine };
    });
    expect(firstScreen.question).toBeLessThanOrEqual(820);
    expect(firstScreen.firstLine).toBeLessThanOrEqual(820);
    await expect(page.locator(".mk-rim")).toBeHidden();
    await expect(flowLines).toBeHidden();
    const docs = (await page.locator(".mk-flow-docs").boundingBox())!;
    const core = (await page.locator(".mk-flow-core").boundingBox())!;
    expect(core.y).toBeGreaterThan(docs.y + docs.height);
    expect(await inside(390)).toBe(0);
    expect(await overflow(page)).toBeLessThanOrEqual(0);

    // With motion: connectors start undrawn below the fold, draw once, and then rest.
    await page.emulateMedia({ reducedMotion: "no-preference" });
    await page.setViewportSize({ width: 1440, height: 900 });
    await open(page);
    const line = page.locator(".mk-flow .mk-draw").first();
    expect(await line.evaluate((el) => parseFloat(getComputedStyle(el).strokeDashoffset))).toBe(1);
    await line.scrollIntoViewIfNeeded();
    await expect
      .poll(() => line.evaluate((el) => parseFloat(getComputedStyle(el).strokeDashoffset)), {
        timeout: 6000,
      })
      .toBe(0);
    await expect
      .poll(
        () =>
          page.evaluate(
            () => document.getAnimations().filter((a) => a.playState === "running").length,
          ),
        { timeout: 8000 },
      )
      .toBe(0);
  });

  test("reduced motion: everything is visible at once and nothing moves", async ({ page }) => {
    await page.emulateMedia({ reducedMotion: "reduce" });
    await open(page);
    expect(await page.locator("[data-reveal]").count()).toBe(0);
    const preview = page.getByTestId("hero-window");
    await expect(preview).not.toHaveAttribute("data-play", "true");
    // The final state is there immediately, without scrolling.
    for (const selector of [".mk-answer", ".mk-cite", ".mk-source", ".mk-meta", ".mk-turn"]) {
      expect(
        await preview
          .locator(selector)
          .first()
          .evaluate((el) => getComputedStyle(el).opacity),
        selector,
      ).toBe("1");
    }
    await expect(page.getByRole("button", { name: "Replay" })).toBeHidden();
    const hidden = await page.evaluate(
      () =>
        Array.from(document.querySelectorAll("main h2, main h3, main p, main li")).filter(
          (el) => getComputedStyle(el).opacity !== "1" && !el.closest(".mk-wordmark"),
        ).length,
    );
    expect(hidden).toBe(0);
    expect(
      await page.evaluate(
        () => document.getAnimations().filter((a) => a.playState === "running").length,
      ),
    ).toBe(0);
    expect(
      await page.evaluate(() => getComputedStyle(document.documentElement).scrollBehavior),
    ).toBe("auto");
    // Hover moves nothing either.
    const button = page.getByRole("main").getByRole("link", { name: "Get started" }).first();
    await button.scrollIntoViewIfNeeded();
    await button.hover();
    expect(await button.evaluate((el) => getComputedStyle(el).transform)).toBe("none");
    await shot(page, "landing-04-reduced-motion");
  });

  test("accessibility: no serious or critical violation in either theme, desktop and phone", async ({
    page,
  }) => {
    // Scan the settled page: reduced motion removes the fade-in frames.
    await page.emulateMedia({ reducedMotion: "reduce" });
    await open(page);
    expect(await page.locator("html").getAttribute("data-theme")).toBe("dark");
    expect(await serious(page), "dark desktop").toEqual([]);
    await page.evaluate(() => window.localStorage.setItem("nexus.theme", "light"));
    await page.reload();
    await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
    await expect(page.getByRole("heading", { level: 1 })).toBeVisible();
    expect(await serious(page), "light desktop").toEqual([]);
    await shot(page, "landing-06-light-full", true);
    await page.setViewportSize({ width: 390, height: 844 });
    expect(await serious(page), "light phone").toEqual([]);
    await page.getByRole("button", { name: "Open menu" }).click();
    await expect(page.getByRole("dialog")).toBeVisible();
    expect(await serious(page), "light phone menu").toEqual([]);
    await page.keyboard.press("Escape");
    await page.evaluate(() => window.localStorage.setItem("nexus.theme", "dark"));
    await page.reload();
    await expect(page.getByRole("heading", { level: 1 })).toBeVisible();
    expect(await serious(page), "dark phone").toEqual([]);
    // Landmarks: one banner, one main, one footer.
    for (const role of ["banner", "main", "contentinfo"] as const) {
      expect(await page.getByRole(role).count(), role).toBe(1);
    }
  });

  test("signed-in visitors: / opens the workspace, /home offers it, reloads keep working", async ({
    page,
  }) => {
    const owner = await signupOwner();
    await login(page, owner);
    await page.goto("/");
    await expect(page).toHaveURL(new RegExp(`/w/${owner.workspace.slug}$`));
    await expect(page.getByRole("heading", { level: 1, name: "Overview" })).toBeVisible();

    await page.goto("/home");
    await expect(page.getByRole("heading", { level: 1 })).toContainText("Answers grounded");
    const header = page.getByRole("banner");
    await expect(header.getByRole("link", { name: "Open workspace" })).toBeVisible();
    await expect(page.getByRole("link", { name: "Sign in" })).toHaveCount(0);
    await expect(page.getByRole("link", { name: "Get started" })).toHaveCount(0);
    await page.reload(); // a nested public route, served by the web server's fallback
    await expect(header.getByRole("link", { name: "Open workspace" })).toBeVisible();
    await header.getByRole("link", { name: "Open workspace" }).click();
    await expect(page).toHaveURL(new RegExp(`/w/${owner.workspace.slug}$`));
    await expect(page.getByRole("heading", { level: 1, name: "Overview" })).toBeVisible();

    // Signing out returns to the sign-in page; / is then the public page again.
    await page.getByRole("button", { name: /Account menu/ }).click();
    await page.getByRole("menuitem", { name: "Log out" }).click();
    await expect(page).toHaveURL(/\/login$/);
    await page.goto("/");
    await expect(page.getByRole("banner").getByRole("link", { name: "Get started" })).toBeVisible();
    // Protected routes stay protected.
    await page.goto(`/w/${owner.workspace.slug}/settings/members`);
    await expect(page).toHaveURL(/\/login\?next=/);
  });

  test("the landing page's code stays out of the application, and the app's out of the landing page", async ({
    page,
  }) => {
    test.skip(!EXTERNAL, "chunk names exist only in a production build");
    const scripts: string[] = [];
    page.on("response", (response) => {
      const path = new URL(response.url()).pathname;
      if (path.startsWith("/assets/") && /\.(js|css)$/.test(path)) scripts.push(path);
    });
    await open(page);
    await page.waitForLoadState("networkidle");
    expect(scripts.some((s) => /\/assets\/LandingPage-.*\.js$/.test(s))).toBe(true);
    expect(scripts.some((s) => /\/assets\/LandingPage-.*\.css$/.test(s))).toBe(true);
    expect(scripts.filter((s) => /(AskPage|MembersSection|ApiKeysSection|forms)-/.test(s))).toEqual(
      [],
    );

    const owner = await signupOwner();
    scripts.length = 0;
    await login(page, owner);
    await page.goto(`/w/${owner.workspace.slug}/ask`);
    await expect(page.getByRole("heading", { name: "Ask your documents" })).toBeVisible();
    await page.waitForLoadState("networkidle");
    expect(scripts.filter((s) => /LandingPage-/.test(s))).toEqual([]);
  });

  test("works under the production Content-Security-Policy with no violation", async ({ page }) => {
    test.skip(!EXTERNAL, "the security policy is set by the production web server");
    const problems: string[] = [];
    await page.exposeFunction("__reportCsp", (text: string) => problems.push(text));
    await page.addInitScript(() => {
      document.addEventListener("securitypolicyviolation", (event) => {
        (window as unknown as { __reportCsp: (text: string) => void }).__reportCsp(
          `${event.violatedDirective} blocked ${event.blockedURI}`,
        );
      });
    });
    page.on("console", (m) => {
      if (m.type() === "error") problems.push(`console: ${m.text()}`);
    });
    page.on("pageerror", (e) => problems.push(`pageerror: ${e.message}`));
    page.on("response", (r) => {
      if (r.status() >= 400) problems.push(`http ${r.status()}: ${new URL(r.url()).pathname}`);
    });
    const response = await page.goto("/");
    const csp = response!.headers()["content-security-policy"] ?? "";
    expect(csp).toContain("script-src 'self'");
    expect(csp).toMatch(/style-src 'self' 'nonce-[0-9a-f]{32}'/);
    expect(csp).toContain("img-src 'self'");
    expect(csp).not.toMatch(/unsafe-inline|unsafe-eval|\*|data:/);
    await expect(page.getByRole("heading", { level: 1 })).toContainText("Answers grounded");
    // Exercise everything that animates or sets styles: reveal every section, play and replay
    // the preview, hover cards, open the menu on a phone, switch theme.
    await expect(page.getByTestId("hero-window")).toHaveAttribute("data-play", "true");
    // Scroll through the whole page the way a reader does, so every section reveals.
    const height = await page.evaluate(() => document.body.scrollHeight);
    // At each stop the page must have arrived, and everything inside the reveal zone must have
    // revealed, before moving on. (The page scrolls smoothly, so a fixed 60 ms pause per stop
    // only worked where the browser finished the animation in time: in Firefox the stops were
    // overtaken and the sections in between were never on screen. Milestone 6.)
    for (let y = 0; y <= height; y += 500) {
      await page.evaluate((top) => window.scrollTo(0, top), y);
      await expect
        .poll(() =>
          page.evaluate(
            (top) =>
              Math.abs(
                window.scrollY -
                  Math.min(top, document.documentElement.scrollHeight - window.innerHeight),
              ),
            y,
          ),
        )
        .toBeLessThan(2);
      await expect
        .poll(
          () =>
            page.evaluate(
              () =>
                Array.from(
                  document.querySelectorAll<HTMLElement>('[data-reveal="pending"]'),
                ).filter((element) => {
                  // Reveal.tsx: 5 % of the element inside the viewport less its bottom 6 %.
                  const box = element.getBoundingClientRect();
                  const inside = Math.min(box.bottom, innerHeight * 0.94) - Math.max(box.top, 0);
                  return inside > box.height * 0.05;
                }).length,
            ),
          { message: `hidden content on screen at scroll ${y}` },
        )
        .toBe(0);
    }
    await expect(page.locator('[data-reveal="pending"]')).toHaveCount(0);
    await page.getByRole("button", { name: "Replay" }).click();
    await page.getByRole("main").getByRole("link", { name: "Get started" }).first().hover();
    // Fonts really loaded from this origin (the policy allows no other source).
    expect(await page.evaluate(() => document.fonts.check('16px "Inter Variable"'))).toBe(true);
    await page.setViewportSize({ width: 390, height: 844 });
    await page.getByRole("button", { name: "Open menu" }).click();
    await expect(page.getByRole("dialog")).toBeVisible();
    await page.keyboard.press("Escape");
    await page.evaluate(() => window.localStorage.setItem("nexus.theme", "light"));
    await page.reload();
    await expect(page.getByRole("heading", { level: 1 })).toBeVisible();
    await page.goto("/home");
    await expect(page.getByRole("heading", { level: 1 })).toBeVisible();
    expect(problems).toEqual([]);
  });
});
