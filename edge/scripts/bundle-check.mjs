/**
 * Bundle both functions the way `telnyx-edge ship` does (esbuild, one file
 * rooted at `main`) and assert the property the shared-actor setup depends on:
 *
 *   telemetry-ingest  exports the Device class        (it owns the actor type)
 *   fleet-api         contains no Device class at all (it is a reference binding)
 *
 * If fleet-api ever imports the class by accident it would ship a second copy
 * and stop sharing state with ingest. This check fails CI before that ships.
 */
import { build } from "esbuild";

async function bundle(entry) {
  const result = await build({
    entryPoints: [entry],
    bundle: true,
    write: false,
    platform: "node",
    format: "esm",
    target: "node20",
    // Provided by the platform runtime; excluded here only to keep the check fast.
    external: ["@telnyx/edge-runtime"],
    metafile: true,
    logLevel: "silent",
  });
  const text = result.outputFiles[0].text;
  const exports = Object.values(result.metafile.outputs)[0].exports;
  return { text, exports, bytes: text.length };
}

const failures = [];
const ingest = await bundle("ingest/src/index.ts");
const api = await bundle("api/src/index.ts");

if (!ingest.exports.includes("Device")) failures.push("telemetry-ingest must export the Device class");
if (!ingest.exports.includes("default")) failures.push("telemetry-ingest must have a default export");
if (!api.exports.includes("default")) failures.push("fleet-api must have a default export");
if (api.exports.includes("Device") || /class Device\b/.test(api.text)) {
  failures.push("fleet-api must not bundle the Device class (it is a reference binding)");
}

console.log(`telemetry-ingest  ${(ingest.bytes / 1024).toFixed(1)} KB  exports: ${ingest.exports.join(", ")}`);
console.log(`fleet-api         ${(api.bytes / 1024).toFixed(1)} KB  exports: ${api.exports.join(", ")}`);

if (failures.length > 0) {
  for (const f of failures) console.error(`FAIL: ${f}`);
  process.exit(1);
}
console.log("bundle check passed");
