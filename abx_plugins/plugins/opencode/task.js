// Run one bounded OpenCode task with an explicit completion tool. No host imports.
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { execFile, spawn } = require("node:child_process");
const { promisify } = require("node:util");

async function runTask({
  prompt,
  model,
  timeoutMs,
  env = process.env,
  cwd,
  outputDir,
  signal,
}) {
  signal?.throwIfAborted();
  if (!model || !model.includes("/"))
    throw new Error("An agent model in provider/model format is required");
  const config = JSON.parse(env.OPENCODE_CONFIG_CONTENT || "{}");
  const url = env.OPENAI_COMPATIBLE_BASE_URL;
  const compatible = url && model.startsWith("openai-compatible/");
  if (compatible) {
    // As in runtime.py, isolate the local endpoint from OpenAI credentials.
    const id = model.slice("openai-compatible/".length);
    // Keep session titles on the same server as the prompt.
    config.small_model = model;
    const options = { baseURL: url.replace(/\/+$/, "") };
    if (env.OPENAI_COMPATIBLE_API_KEY)
      options.apiKey = "{env:OPENAI_COMPATIBLE_API_KEY}";
    config.provider ??= {};
    config.provider["openai-compatible"] = {
      npm: "@ai-sdk/openai-compatible",
      options,
      models: { [id]: { name: id } },
    };
  }
  const workspace = fs.mkdtempSync(path.join(os.tmpdir(), "abx-opencode-"));
  const toolsDir = path.join(workspace, ".opencode", "tools");
  fs.mkdirSync(toolsDir, { recursive: true });
  // Only the tool source is needed. Node's copyFileSync also calls fchown.
  fs.writeFileSync(
    path.join(toolsDir, "done.js"),
    fs.readFileSync(path.join(__dirname, "done.js")),
  );
  Object.assign(config, {
    snapshot: false,
    instructions: [],
    permission: { skill: "deny", bash: "allow", done: "allow" },
  });
  if (outputDir)
    config.permission.external_directory = {
      [outputDir]: "allow",
      [path.join(outputDir, "**")]: "allow",
    };
  // These short-lived, network-bound tasks do not amortize JSC's JIT compilation.
  // Native CLI profiling showed >1 GiB startup peaks with JIT, versus <700 MiB
  // without it. Keep the shared web server's execution settings unchanged.
  const childEnv = {
    ...env,
    // Loading the compatible provider in interpreter-only mode can exhaust
    // the whole task deadline before the first tool call.
    ...(compatible ? {} : { BUN_JSC_useJIT: "false" }),
    BUN_OPTIONS: [env.BUN_OPTIONS, "--smol"].filter(Boolean).join(" "),
    OPENCODE_CONFIG_CONTENT: JSON.stringify(config),
  };
  let child,
    timer,
    forceTimer,
    stopping = false;
  const signalGroup = (group, name) => {
    try {
      process.kill(-group, name);
    } catch (error) {
      if (error.code !== "ESRCH") throw error;
    }
  };
  const stop = () => {
    if (
      child &&
      !stopping &&
      child.exitCode === null &&
      child.signalCode === null
    ) {
      stopping = true;
      const group = child.pid;
      signalGroup(group, "SIGTERM");
      forceTimer = setTimeout(() => signalGroup(group, "SIGKILL"), 5000);
    }
  };
  process.once("SIGTERM", stop);
  signal?.addEventListener("abort", stop, { once: true });
  const deadline = Date.now() + timeoutMs;
  const messages = [];
  let sessionId;
  let turns = 0;
  try {
    if (!childEnv.OPENCODE_BINARY || childEnv.OPENCODE_BINARY === "opencode") {
      // Standalone prompt hooks use the same manifest as ArchiveBox. Resolve
      // it before spawning so tool descendants stay in the task's group.
      const { stdout } = await promisify(execFile)(
        "abxpkg",
        ["env", "--install", "--json", `--deps-from=${path.join(__dirname, "config.json")}:required_binaries`],
        { env: childEnv, signal, timeout: Math.max(1, deadline - Date.now()) },
      );
      Object.assign(childEnv, JSON.parse(stdout));
      if (!path.isAbsolute(childEnv.OPENCODE_BINARY || ""))
        throw new Error("OpenCode did not resolve through its dependency manifest");
    }
    // Standalone tasks bypass runtime.py and also auto-detect Bedrock.
    if (childEnv.GITHUB_ACTIONS === "true") {
      delete childEnv.AWS_ACCESS_KEY_ID;
      delete childEnv.AWS_SECRET_ACCESS_KEY;
    }
    while (Date.now() < deadline) {
      signal?.throwIfAborted();
      stopping = false;
      turns += 1;
      const finished = await new Promise((resolve, reject) => {
        child = spawn(
          childEnv.OPENCODE_BINARY,
          [
            "run",
            "--pure",
            "--format=json",
            `--model=${model}`,
            ...(sessionId ? ["--session", sessionId] : []),
          ],
          {
            cwd: cwd || workspace,
            env: {
              // OpenCode installs @opencode-ai/plugin in its global config
              // and our temporary tools directory. A cold npm audit in
              // either can block the first turn until the task times out.
              npm_config_audit: "false",
              ...childEnv,
              OPENCODE_CONFIG_DIR: path.join(workspace, ".opencode"),
            },
            detached: true,
            stdio: ["pipe", "pipe", "pipe"],
          },
        );
        let buffer = "",
          stderr = "",
          finished = false,
          failure = null;
        child.stdout.setEncoding("utf8");
        child.stderr.setEncoding("utf8");
        // Hook supervisors may terminate us at the shared deadline. Keep
        // progress in stderr without exposing prompts, tool inputs, or pages.
        console.error(`OpenCode started: ${model}, turn ${turns}`);
        child.stderr.on("data", (data) => {
          stderr = (stderr + data).slice(-4000);
        });
        child.stdout.on("data", (data) => {
          buffer += data;
          let newline;
          while ((newline = buffer.indexOf("\n")) !== -1) {
            const line = buffer.slice(0, newline);
            buffer = buffer.slice(newline + 1);
            if (!line.trim()) continue;
            try {
              const event = JSON.parse(line);
              if (event.sessionID) sessionId = event.sessionID;
              if (outputDir)
                fs.appendFileSync(
                  path.join(outputDir, "agent.log"),
                  line + "\n",
                  { mode: 0o600 },
                );
              if (event.type === "text") messages.push(event.part?.text || "");
              if (event.type === "tool_use")
                console.error(`OpenCode tool: ${event.part?.tool} ${event.part?.state?.status}`);
              if (event.type === "error") {
                failure = new Error(
                  "OpenCode provider error: " +
                    (event.error?.data?.message ||
                      event.error?.name ||
                      "unknown"),
                );
                stop();
              }
              if (
                event.type === "tool_use" &&
                event.part?.tool === "done" &&
                event.part.state?.status === "completed"
              ) {
                // A completed tool call only tells us the tool ran. The agent
                // can also finish a task by explaining why it could not proceed.
                if (event.part.state.input?.status === "succeeded") {
                  finished = true;
                } else {
                  failure = new Error(messages.at(-1) || "OpenCode task failed");
                }
                stop();
              }
            } catch (error) {
              failure = error;
              stop();
            }
          }
        });
        child.on("error", reject);
        child.on("close", (code) => {
          if (signal?.aborted) {
            // The leader can exit on TERM without its detached group's children.
            // Do not clear the force timer while leaving an owned descendant.
            if (child.pid) signalGroup(child.pid, "SIGKILL");
            reject(signal.reason);
          } else if (failure) reject(failure);
          else if (finished) resolve(true);
          else if (code === 0 && sessionId) resolve(false);
          else
            reject(
              new Error(
                `OpenCode exited (${code}) without calling done. ${stderr}`,
              ),
            );
        });
        timer = setTimeout(
          () => {
            failure = new Error("OpenCode task timed out before done");
            stop();
          },
          Math.max(1, deadline - Date.now()),
        );
        child.stdin.end(
          prompt +
            "\n\nWhen the requested task is complete, summarize the result and call the done tool with status succeeded. If you are unable to complete it, explain why and call done with status failed. Do not end without calling done.",
        );
      });
      clearTimeout(timer);
      clearTimeout(forceTimer);
      if (finished) return { done: true, summary: messages.join("\n"), turns };
      // A model turn ending is not task completion. Continue this same session
      // until its done tool fires, within the original task deadline.
      prompt =
        "Continue the same task from the current page state. If your work is complete, call the done tool now. Otherwise finish the remaining work. Do not repeat completed actions or reload the page.";
    }
    throw new Error("OpenCode task timed out before done");
  } finally {
    clearTimeout(timer);
    clearTimeout(forceTimer);
    process.removeListener("SIGTERM", stop);
    signal?.removeEventListener("abort", stop);
    stop();
    clearTimeout(forceTimer);
    fs.rmSync(workspace, { recursive: true, force: true });
  }
}
module.exports = { runTask };
if (require.main === module) {
  runTask(JSON.parse(fs.readFileSync(0, "utf8")))
    .then((result) => {
      console.log(JSON.stringify(result));
    })
    .catch((error) => {
      console.error(error.message);
      process.exitCode = 1;
    });
}
