// SPDX-FileCopyrightText: 2026 Naraen Rammoorthi <naraen13@gmail.com>
// SPDX-License-Identifier: Apache-2.0

import { expect, test } from "@playwright/test";
import type { Page } from "@playwright/test";

async function mockReviewNotice(page: Page, withSecondNotice = false) {
  const id = "e2d6c522-969d-4725-81ab-ed87c17af09c";
  await page.addInitScript(() => {
    sessionStorage.setItem("observal_access_token", "inbox-ui-test");
    localStorage.setItem("observal_user_role", "user");
  });
  await page.route("**/api/v1/config/public", (route) =>
    route.fulfill({ json: { public_registry_enabled: false } }),
  );
  await page.route("**/api/v1/config/version", (route) =>
    route.fulfill({ json: { server_version: "dev" } }),
  );
  const item = {
    id,
    kind: "review_ready",
    state: "open" as "open" | "done",
    read: false,
    read_at: null as string | null,
    action_required: true,
    title: "Ready to publish: Test skill v1.0.0",
    body: null,
    subject_type: "skill",
    subject_id: id,
    subject_namespace: "tests",
    subject_slug: "test-skill",
    action_url: "/review/42",
    action_command: null,
    actor_id: null,
    team_id: null,
    payload: { review_number: 42 },
    created_at: new Date().toISOString(),
    resolved_at: null,
  };
  const second = {
    ...item,
    id: "fdb0f4c2-240b-42db-82aa-93215f064805",
    title: "Ready to publish: Another skill v1.0.0",
  };
  const items = withSecondNotice ? [item, second] : [item];
  await page.route("**/api/v1/inbox**", async (route) => {
    const { pathname, searchParams } = new URL(route.request().url());
    const [, itemId, action] = pathname.slice("/api/v1/".length).split("/");
    const method = route.request().method();
    const target = items.find(({ id }) => id === itemId);
    if (target) {
      if (method === "POST" && action === "read") {
        target.read = true;
        target.read_at = new Date().toISOString();
        return route.fulfill({ json: target });
      }
      if (method === "POST" && action === "done") {
        target.state = "done";
        return route.fulfill({ json: target });
      }
      if (method === "GET" && !action) {
        return route.fulfill({ json: { ...target, history: [] } });
      }
    }
    if (method !== "GET" || (itemId && itemId !== "count")) return route.fulfill({ status: 404 });

    const unread = items.filter((item) => !item.read).length;
    const state = searchParams.get("state") ?? searchParams.get("facet_state");
    const matchingItems = items.filter((item) =>
      (!state || state === "all" || item.state === state)
      && (searchParams.get("unread") !== "true" || !item.read)
      && item.title.includes(searchParams.get("q") ?? ""),
    );
    const total = matchingItems.length;
    const scopeUnread = matchingItems.filter((item) => !item.read).length;
    const body = pathname.endsWith("/count")
      ? {
          unread,
          action_required: items.filter((item) => item.state === "open").length,
          open: items.filter((item) => item.state === "open").length,
          done: items.filter((item) => item.state === "done").length,
          dismissed: 0,
          unread_by_state: { open: unread, done: 0, dismissed: 0 },
          scope_total: total,
          scope_unread: scopeUnread,
          scope_action_required: total,
          by_kind: { review_ready: total },
          by_subject_type: { skill: total },
        }
      : { items: matchingItems, total, unread: scopeUnread, page: 1, page_size: 25 };
    await route.fulfill({ json: body });
  });
  await page.route("**/api/v1/auth/whoami", (route) =>
    route.fulfill({ json: { id, username: "tester", name: "Test User", role: "user" } }),
  );
  return { item, second };
}

async function showUnread(page: Page) {
  await page.goto("/inbox");
  await page.getByRole("button", { name: "Search and filter inbox" }).click();
  await page.getByTestId("inbox-rail").getByRole("button", { name: /^Unread\b/ }).click();
  await page.keyboard.press("Escape");
}

/** Review activity remains visible in the existing inbox after the cutover. */
test("new review notices render in the existing inbox", async ({ page }, testInfo) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await mockReviewNotice(page);
  await page.goto("/inbox");
  await page.getByRole("button", { name: "Search and filter inbox" }).click();
  await expect(page.getByTestId("inbox-rail").getByText("Ready to publish")).toBeVisible();
  await expect(page.getByTestId("inbox-detail").getByText("Ready to publish: Test skill v1.0.0")).toBeVisible();
  await page.waitForTimeout(350); // Let the filter drawer finish its transition for the screenshot.
  await page.screenshot({ path: testInfo.outputPath("review-inbox-phase2.png"), fullPage: true });
});

test("opening the last unread review notice keeps its detail visible", async ({ page }, testInfo) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  const { item } = await mockReviewNotice(page);
  const feed = page.getByTestId("inbox-feed");
  const detail = page.getByTestId("inbox-detail");
  const filter = page.getByRole("button", { name: "Search and filter inbox" });
  const badge = page.getByText("unread inbox items", { exact: true });

  await showUnread(page);
  await expect(badge).toBeAttached();
  await expect(detail.getByText(item.title, { exact: true })).toBeVisible();

  const markedRead = page.waitForResponse((response) =>
    response.request().method() === "POST" && response.url().endsWith(`/inbox/${item.id}/read`),
  );
  await feed.getByText(item.title, { exact: true }).click();
  expect((await markedRead).ok()).toBe(true);
  await expect(feed.getByText("No matching notifications", { exact: true })).toBeVisible();
  await expect(badge).toHaveCount(0);
  await expect(detail.getByText(item.title, { exact: true })).toBeVisible();
  await expect(detail.getByRole("link", { name: "Open", exact: true })).toBeVisible();
  await page.screenshot({ path: testInfo.outputPath("last-unread-review-notice.png"), fullPage: true });

  await filter.click();
  await page.getByTestId("inbox-rail").getByRole("button", { name: "Inbox", exact: true }).click();
  await page.keyboard.press("Escape");
  await expect(detail.getByText(item.title, { exact: true })).toBeVisible();

  await filter.click();
  await page.getByRole("textbox", { name: "Search notifications" }).fill("another review");
  await page.keyboard.press("Escape");
  await expect(detail.getByText(item.title, { exact: true })).toHaveCount(0);
});

test("an opened unread notice stays visible until Done moves it out of Inbox", async ({ page }) => {
  const { item, second } = await mockReviewNotice(page, true);
  await page.setViewportSize({ width: 800, height: 720 });
  const feed = page.getByTestId("inbox-feed");
  const detail = page.getByTestId("inbox-detail");

  await showUnread(page);
  await feed.getByText(item.title, { exact: true }).click();
  await expect(feed.getByText(item.title, { exact: true })).toHaveCount(0);
  await expect(feed.getByText(second.title, { exact: true })).toBeVisible();
  await expect(detail.getByText(item.title, { exact: true })).toBeInViewport();

  await page.route(`**/api/v1/inbox/${item.id}`, (route) => route.fulfill({ status: 503 }));
  await detail.getByRole("button", { name: "Done", exact: true }).click();
  await expect(detail.getByText(second.title, { exact: true })).toBeVisible();
});

test("retains a newly opened unread notice after a temporary detail failure", async ({ page }) => {
  const { second } = await mockReviewNotice(page, true);
  const feed = page.getByTestId("inbox-feed");
  const detail = page.getByTestId("inbox-detail");
  let status = 503;
  await page.route(`**/api/v1/inbox/${second.id}`, (route) =>
    status === 200
      ? route.fulfill({ json: { ...second, body: "Fresh notification detail", history: [] } })
      : route.fulfill({ status }),
  );

  await showUnread(page);
  await feed.getByText(second.title, { exact: true }).click();
  await expect(feed.getByText(second.title, { exact: true })).toHaveCount(0);
  const retry = detail.getByRole("button", { name: "Try again" });
  await expect(retry).toBeVisible();
  await expect(detail.getByText(second.title, { exact: true })).toBeVisible();

  status = 404;
  await retry.click();
  await expect(detail.getByText("Could not load this item", { exact: true })).toBeVisible();
  await expect(detail.getByText(second.title, { exact: true })).toHaveCount(0);

  status = 200;
  await retry.click();
  await expect(detail.getByText("Fresh notification detail", { exact: true })).toBeVisible();
  await expect(retry).toHaveCount(0);
});
