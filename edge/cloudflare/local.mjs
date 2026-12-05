// SPDX-License-Identifier: GPL-3.0-only
// Local verification using the real Workerd runtime without Wrangler's HTTP proxy.
import { spawn } from "node:child_process";
import { createRequire } from "node:module";
import { parseArgs } from "node:util";

const { values } = parseArgs({
  options: {
    ip: { type: "string", default: "127.0.0.1" },
    port: { type: "string", default: "8787" },
    config: { type: "string", default: "local.capnp" },
    cwd: { type: "string", default: process.cwd() },
  },
});

const require = createRequire(`${values.cwd}/package.json`);
const workerd = require("workerd").default;
const child = spawn(workerd, [
  "serve",
  values.config,
  `--socket-addr=http=${values.ip}:${values.port}`,
], { cwd: values.cwd, stdio: "inherit" });

for (const signal of ["SIGINT", "SIGTERM"]) {
  process.on(signal, () => child.kill(signal));
}
child.on("error", error => {
  console.error(error.message);
  process.exitCode = 1;
});
child.on("exit", (code, signal) => {
  process.exitCode = code ?? (signal ? 1 : 0);
});
