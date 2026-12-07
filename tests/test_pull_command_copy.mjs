// SPDX-FileCopyrightText: 2026 Observal Contributors
// SPDX-License-Identifier: Apache-2.0

import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { copyFileSync, mkdirSync, mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { test } from "node:test";

const root = new URL("../", import.meta.url);
const surfaces = [
	"web/src/pages/registry/home.tsx",
	"web/src/pages/registry/teamspace-detail.tsx",
	"web/src/pages/registry/teamspaces.tsx",
	"web/src/components/builder/preview-panel.tsx",
];

test("registry install instructions use the CLI agent pull subcommand", () => {
	for (const path of surfaces) {
		const content = readFileSync(new URL(path, root), "utf8");
		assert.match(content, /observal agent pull/, `${path}: missing valid CLI command`);
		assert.doesNotMatch(content, /observal pull/, `${path}: obsolete CLI command`);
	}
});

test("README skill invocation stays distinct from CLI usage", () => {
	const readme = readFileSync(new URL("README.md", root), "utf8");
	assert.match(readme, /\/observal pull security-auditor/);
});

test("copy regressions work with special-character checkout paths", {
	skip: process.env.OBSERVAL_PULL_COPY_FIXTURE === "1",
}, () => {
	const fixture = mkdtempSync(join(tmpdir(), "observal copy # %-"));
	try {
		for (const path of [...surfaces, "README.md", "tests/test_pull_command_copy.mjs"]) {
			const destination = join(fixture, path);
			mkdirSync(dirname(destination), { recursive: true });
			copyFileSync(new URL(path, root), destination);
		}
		const childEnv = { ...process.env, OBSERVAL_PULL_COPY_FIXTURE: "1" };
		delete childEnv.NODE_TEST_CONTEXT;
		const result = spawnSync(process.execPath, [
			"--test", "--test-reporter=tap", join(fixture, "tests/test_pull_command_copy.mjs"),
		], {
			encoding: "utf8",
			timeout: 30_000,
			env: childEnv,
		});
		assert.equal(result.status, 0, result.stdout + result.stderr);
		assert.match(result.stdout, /^ok \d+ - registry install instructions use the CLI agent pull subcommand$/m);
		assert.match(result.stdout, /^ok \d+ - README skill invocation stays distinct from CLI usage$/m);
	} finally {
		rmSync(fixture, { recursive: true, force: true });
	}
});
