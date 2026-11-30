// ADAAAA-9588: `CONFIRM_PREDIVE_COLLAPSE` (the ADAAAA-7853 pre-dive overlap
// collapse lever) is only effective on the box when docker/docker-compose.yml
// forwards it. The `server:` service's `environment:` list is explicit and that
// service has no `env_file:`, so a `docker/.env` value never reaches the
// container unless it is named on the list — config.ts has parsed the knob since
// ADAAAA-7853, yet master `cf7432c5` had ZERO hits in the compose file.
//
// The forward existed only as an uncommitted commit in the box checkout, and
// `docker/deploy.sh` builds from that checkout's HEAD, so every reconcile to
// master silently dropped it: the container booted fine with the flag OFF
// (measured 2026-11-28T00:29:22Z, while ADAAAA-9457's AC7.2 leg was parked on
// it). This file is the test that would have caught it. It fails on
// `cf7432c5` and guards the tracked forward from here on.
//
// No container, no network, no box: it reads the tracked compose file and the
// pure config parse only.
import { describe, it, expect } from "vitest";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { loadConfig } from "../src/config";

const repoFile = (rel: string) => fileURLToPath(new URL(`../../../${rel}`, import.meta.url));

/**
 * The `KEY=value` entries of one service's `environment:` block, read by
 * indentation (this repo has no YAML dependency in the server workspace, and
 * the compose files are uniformly indented: services at 2 spaces, keys at 4,
 * list entries at 6). Throws instead of returning [] so a renamed service or a
 * re-indented block fails loudly rather than passing vacuously.
 */
function serviceEnvEntries(source: string, service: string): string[] {
  const lines = source.split("\n");
  const serviceAt = lines.findIndex((line) => new RegExp(`^ {2}${service}:\\s*$`).test(line));
  if (serviceAt < 0) throw new Error(`compose: service \`${service}\` not found`);

  // The block ends at the next line indented exactly two spaces.
  let blockEnd = lines.length;
  for (let i = serviceAt + 1; i < lines.length; i += 1) {
    if (/^ {2}\S/.test(lines[i])) {
      blockEnd = i;
      break;
    }
  }

  let envAt = -1;
  for (let i = serviceAt + 1; i < blockEnd; i += 1) {
    if (/^ {4}environment:\s*$/.test(lines[i])) {
      envAt = i;
      break;
    }
  }
  if (envAt < 0) throw new Error(`compose: service \`${service}\` has no environment: block`);

  const entries: string[] = [];
  for (let i = envAt + 1; i < blockEnd; i += 1) {
    const line = lines[i];
    if (!line.trim() || /^\s*#/.test(line)) continue;
    const entry = line.match(/^ {6}- (?<value>.+?)\s*$/);
    if (!entry) break; // first non-entry line (volumes:, ports:, ...) ends the list
    entries.push(entry.groups!.value);
  }
  return entries;
}

/** Compose-style `${NAME:-default}` expansion for the `:-` form this file uses. */
function expandComposeDefault(value: string, env: Record<string, string | undefined>): string {
  return value.replace(/\$\{([A-Z0-9_]+)(?::-([^}]*))?\}/g, (_match, name: string, fallback?: string) =>
    env[name] ? env[name]! : (fallback ?? ""),
  );
}

const KEY = "CONFIRM_PREDIVE_COLLAPSE";

describe("compose forwards CONFIRM_PREDIVE_COLLAPSE to the server (ADAAAA-9588)", () => {
  const compose = readFileSync(repoFile("docker/docker-compose.yml"), "utf8");
  const serverEnv = serviceEnvEntries(compose, "server");
  const forwarded = serverEnv.find((entry) => entry.startsWith(`${KEY}=`));

  it("names the knob on the server environment list, which is the only path into the container", () => {
    expect(forwarded, `server env list must forward ${KEY} (docker/.env cannot reach the container otherwise)`).toBeDefined();
    expect(forwarded).toBe(`${KEY}=\${${KEY}:-1}`);
  });

  it("defaults to the served posture (1) so a reconcile cannot flip the flag OFF", () => {
    const resolved = expandComposeDefault(forwarded!.slice(`${KEY}=`.length), {});
    expect(resolved).toBe("1");
    expect(loadConfig({ [KEY]: resolved }).confirmPrediveCollapse).toBe(true);
  });

  it("still lets docker/.env turn it OFF, and an empty value resolves to the default", () => {
    const template = forwarded!.slice(`${KEY}=`.length);
    expect(expandComposeDefault(template, { [KEY]: "0" })).toBe("0");
    expect(loadConfig({ [KEY]: "0" }).confirmPrediveCollapse).toBe(false);
    expect(expandComposeDefault(template, { [KEY]: "" })).toBe("1");
  });

  it("is listed exactly once (a duplicate key would shadow this default)", () => {
    expect(serverEnv.filter((entry) => entry.startsWith(`${KEY}=`))).toHaveLength(1);
  });
});

describe("loadConfig maps CONFIRM_PREDIVE_COLLAPSE (ADAAAA-7853)", () => {
  it("arms on an explicit 1 or true", () => {
    expect(loadConfig({ [KEY]: "1" }).confirmPrediveCollapse).toBe(true);
    expect(loadConfig({ [KEY]: "true" }).confirmPrediveCollapse).toBe(true);
  });

  it("is OFF when unset or 0", () => {
    expect(loadConfig({}).confirmPrediveCollapse).toBe(false);
    expect(loadConfig({ [KEY]: "0" }).confirmPrediveCollapse).toBe(false);
  });
});
