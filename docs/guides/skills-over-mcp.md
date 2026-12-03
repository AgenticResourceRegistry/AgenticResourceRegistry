---
# SPDX-FileCopyrightText: 2026 Hari Srinivasan <harisrini21@gmail.com>
# SPDX-License-Identifier: Apache-2.0
title: "Use registry skills over MCP"
description: "Let an MCP client discover and load approved registry skills through the MCP Skills extension."
---

The registry can publish its skills through the [MCP Skills extension](https://modelcontextprotocol.io/community/working-groups/skills-over-mcp) (`io.modelcontextprotocol/skills`). A client that supports the extension lists the skills you may use, loads one when a task calls for it, and reads its supporting files only when needed. You do not install each skill with the CLI first.

This complements `observal registry skill install` and `observal discover`. It does not replace them.

## What is served

A skill is served only when all of these hold:

| Rule | Why |
| --- | --- |
| The version is **approved** (the newest approved, non-prerelease *registry-direct* version; a newer Git-sourced release does not hide it) | Unreviewed text never reaches a model through this route |
| It is a **complete registry skill** (`registry_direct`) | The extension requires a manifest of every file with a digest. Git-sourced skills keep their files in a clone the server does not hold, so they are not served |
| `SKILL.md` passes the checks applied to newly authored folders: valid Agent Skills `name`, non-empty `description` of at most 1,024 characters, string-valued `metadata`, and so on | The extension requires the listed frontmatter to equal the file's |
| You may see the listing | Visibility is the registry's: public listings, plus private teamspace listings for members, and your own personal ones. A hidden skill is indistinguishable from a missing one |
| The version is not held for global review | Same rule as artifact downloads |
| The listing is not archived | A listing whose latest release is archived is hidden, even when an older approved registry-direct release exists. A newer archived Git-sourced release hides it too |
| Its stored files match the revision that was reviewed | Same check as install and artifact downloads. A release with a bound review revision is served only if its bytes still match it, and a resource-bearing or revision-tracked release with no bound revision is not served. Older resource-less releases that predate stored revisions keep their legacy behavior |

Skills that fail a rule are skipped without error. If a skill you expect is missing, check its status and delivery mode with `observal registry skill show`, and its `SKILL.md` frontmatter by exporting the reviewed version (`observal registry skill export`), since `show` does not print the file.

## Connect

### Through the CLI bridge (recommended)

The bridge sends every request with your CLI login, through the same authenticated HTTP helper as the other `observal` commands. An expired access token is refreshed once and the request retried, so the client never holds a token. It speaks stdio.

```bash
observal auth login
claude mcp add observal-skills -- observal-skills-mcp
```

Register `observal-skills-mcp` as a stdio MCP server in any client that can. `observal registry skill mcp` is the same server, but it starts only after the whole CLI has loaded, which takes about twice as long on a warm machine and more on a cold one; prefer the dedicated command when your client limits how long a server may take to start. The bridge forwards JSON-RPC to your server and adds only the headers the HTTP binding requires. Stdout carries protocol messages only.

The credential rules are the CLI's own. `OBSERVAL_SERVER_URL` selects the server. `OBSERVAL_ACCESS_TOKEN`, `OBSERVAL_API_KEY` or `OBSERVAL_TOKEN` (or the `_FILE` form of any of them) overrides the saved login's access token and is never refreshed, so after a refusal update or unset it. Run `observal auth login` to replace a saved login that has expired for good.

Requests are answered one at a time, in order. The bridge does not read ahead while a request is in flight, so a `notifications/cancelled` is read only after the request it names has been answered, and is dropped. The protocol allows this: a server may ignore the cancellation of a request that has already completed, and a client ignores a late reply. The HTTP transport could not abort the registry's work in any case.

### Directly over HTTP

The endpoint is `POST /api/v1/mcp-skills` on your server. Send `Authorization: Bearer <access token>`. Access tokens expire (60 minutes by default), and a static client configuration cannot refresh them, so prefer the bridge unless your client manages tokens itself. Unauthenticated requests are accepted only when the public registry is enabled, and then see public skills only.

The endpoint implements Streamable HTTP: one JSON-RPC message per `POST`, `application/json` responses, no sessions, `405` for `GET` and `DELETE`. A present `Origin` header must be the origin of the configured public URL (`deployment.public_url`) or one of `CORS_ALLOWED_ORIGINS`; the `Host` header is never trusted. A deployment that is itself local (no public URL configured, or a loopback one) also accepts `http` loopback origins (`localhost`, `127.0.0.1`, `[::1]`); a public deployment does not accept loopback origins automatically, only when they are listed in `CORS_ALLOWED_ORIGINS`. Requests are limited to 256 KiB and 600 per minute per user (per IP for guests).

## Protocol support

| Item | Behavior |
| --- | --- |
| Modern revision | `2026-07-28`: every request carries `_meta` and the `MCP-Protocol-Version`, `Mcp-Method` and (for `resources/read`) `Mcp-Name` headers. A missing or mismatched header is `400` with `-32020`; an unknown version is `400` with `-32022` listing the supported ones. Direct HTTP clients must put `io.modelcontextprotocol/clientCapabilities` (an object, `{}` is fine) in `_meta` next to the protocol version: a request without it is `400` with `-32602` |
| Earlier revisions | A client that opens with `initialize` is served statelessly (no session id). `skills/list`, `skills/get`, `resources/*` and `ping` work without request metadata |
| Declared capabilities | `resources`, and `extensions["io.modelcontextprotocol/skills"] = {"directoryRead": true}` |
| Methods | `server/discover`, `skills/list`, `skills/get`, `resources/list`, `resources/read`, `resources/directory/read`, and `ping` for earlier revisions only (removed in 2026-07-28) |
| Caching hints | `ttlMs` 60000 and `cacheScope: "private"` on results that depend on who is asking |
| Not implemented | Tools, prompts, subscriptions, and the deprecated `skill://index.json` catalogue |

## How skills appear

A skill's `SKILL.md` is `skill://<namespace>/<slug>/<name>/SKILL.md`, where `<name>` is the frontmatter `name`. Under the specification the final segment of the skill root (`skill://<namespace>/<slug>/<name>`) must equal that name, and `<namespace>/<slug>` is the registry identity, so two skills with the same frontmatter name never collide. Supporting files sit beneath the same root, with path segments percent-encoded; read a file with the URI exactly as listed. A raw `#` or `?`, a `%` that does not start a two-digit escape, an invalid UTF-8 escape such as `%FF`, and `%2F` inside a segment are refused with `-32602`, so a read can never be taken for a different file.

```text
skill://acme/security-review/security-review/SKILL.md
skill://acme/security-review/security-review/references/checklist.md
skill://acme/security-review/security-review/scripts/check-config.sh
```

Each listed entry carries the verbatim frontmatter, every file with its SHA-256 digest and size, and registry details under `_meta` (`io.observal/registryName`, `io.observal/version`). Files that are not valid UTF-8 are returned as base64 `blob` content.

## Integrity and updates

Every request reads the registry's current approved version, and the manifest is computed from the same bytes a read returns. When a skill is released again, the digests of the files whose bytes changed differ, and the URI stays the same as long as the registry identity (`<namespace>/<slug>`) and the frontmatter `name` do. If the `name` changes, the old URI returns `-32602` and the client must refresh `skills/list` to find the new one. A client holding an older entry sees a digest or size mismatch, or an error for a file the new release removed (`-32602`, or `-32002` on the earlier protocol revisions). Either way it calls `skills/get` to refresh. Approval is bound to the manifest's URIs and digests, not only its file paths, so if the refreshed manifest differs from the one the user approved, the client must ask for approval again, which is the flow the specification defines. A release whose file bytes are unchanged keeps the same digests. A release that only *adds* a file leaves every existing digest matching, so an old manifest still verifies and a directory read can show the new file: refresh with `skills/get` and obtain approval for the updated manifest before reading it. The server checks reads against the *current* manifest, not the one a client holds, so it is the client that must enforce its held manifest and refuse a file that manifest does not list. A file path not in the manifest is never served.

The frontmatter in an entry is the registry's parse of `SKILL.md`. The registry reads YAML 1.1 (PyYAML) while other hosts may read YAML 1.2, and the extension makes a host reject a skill whose frontmatter it reads differently from the manifest. So a skill is served only when both readings agree. An unquoted `on`, `off`, `yes`, `no`, `1_000`, `1:30`, `0755`, `1e3` or a timestamp with a time (`2026-01-02 10:00:00`) reads differently, as does a YAML merge key (`<<`), which YAML 1.2 does not define. In each case the skill is skipped until the value is quoted (or the merge is written out) (`"on"`). Ordinary booleans, numbers, dates, nulls, lists and mappings are unaffected.

Digests prove that a file matches its manifest. They do not prove the instructions are safe: the same server supplies both. Review skills before approving them, and rely on the client's approval prompts.

## Limits and non-goals

* **Delivering a skill does not run it.** Scripts in a skill execute only if the client's own tools run them, under the client's approval rules.
* **Reading is not activating.** The client decides whether and how to load a skill, and client support varies. Check the [extension client matrix](https://modelcontextprotocol.io/extensions/client-matrix) for your client and version.
* **Importing skills from other MCP servers into the registry is not part of this feature.**
* **Usage is not recorded.** Reads through this endpoint do not appear in the capability lock the way `observal discover use` does.
* **Cancellation is acknowledged, not acted on.** The bridge serves one request at a time and cannot stop one that is running; the registry's answers are quick, so a client that cancels simply receives the reply and ignores it.
* `resources/list` enumerates every readable file of each skill, `SKILL.md` first, and pages by 10 skills; `skills/list` pages by 50. Both return up to that many skills per page with an opaque `nextCursor`. A page can be empty and still carry a cursor when many listings are skipped.

## Related

* [`observal registry skill`](/cli/skill): publish and manage skills
* [Discover resources with ARD](/guides/discover-resources): search and load a single skill from the CLI
* [API endpoints](/reference/api-endpoints#skills-over-mcp)
