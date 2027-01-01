/**
 * Shared utilities for abx plugins (JavaScript).
 *
 * Provides common helpers used across multiple plugins:
 * - Environment variable parsing (getEnv, getEnvBool, getEnvInt, getEnvArray)
 * - CLI argument parsing (parseArgs)
 * - JSONL record emission (emitArchiveResultRecord, emitSnapshotRecord)
 * - Atomic file writing (writeFileAtomic)
 */

const fs = require("fs");
const os = require("os");
const path = require("path");
const { isDeepStrictEqual } = require("node:util");

const BASE_CONFIG_PATH = path.join(__dirname, "config.json");
const PROCESS_EXIT_SKIPPED = 10;
const configCache = new Map();

function writeFdFully(fd, text) {
  const buffer = Buffer.from(text, "utf8");
  let offset = 0;
  while (offset < buffer.length) {
    offset += fs.writeSync(fd, buffer, offset, buffer.length - offset);
  }
}

// ---------------------------------------------------------------------------
// Environment variable helpers
// ---------------------------------------------------------------------------

function getCallerFile(skipFn) {
  const original = Error.prepareStackTrace;
  try {
    Error.prepareStackTrace = (_, stack) => stack;
    const err = new Error();
    Error.captureStackTrace(err, skipFn);
    const stack = err.stack || [];
    for (const site of stack) {
      const fileName =
        site && typeof site.getFileName === "function"
          ? site.getFileName()
          : null;
      if (fileName && fileName !== __filename) {
        return fileName;
      }
    }
  } finally {
    Error.prepareStackTrace = original;
  }
  return null;
}

function normalizeSchemaType(prop = {}) {
  const rawType = prop.type || "string";
  if (Array.isArray(rawType)) {
    const nonNullTypes = rawType.filter((typeName) => typeName !== "null");
    return {
      schemaType: nonNullTypes[0] || "string",
      nullable: rawType.includes("null"),
    };
  }
  return {
    schemaType: rawType,
    nullable: false,
  };
}

function parseArrayValue(rawValue, defaultValue) {
  const trimmed = String(rawValue || "").trim();
  if (!trimmed) return defaultValue;
  if (trimmed.startsWith("[")) {
    try {
      const parsed = JSON.parse(trimmed);
      if (Array.isArray(parsed)) return parsed.map((item) => String(item));
    } catch (error) {}
  }
  return trimmed
    .split(",")
    .map((item) => item.trim())
    .filter(Boolean);
}

function parseConfigValue(rawValue, prop = {}) {
  const { schemaType, nullable } = normalizeSchemaType(prop);
  const defaultValue = Object.prototype.hasOwnProperty.call(prop, "default")
    ? prop.default
    : nullable
    ? null
    : undefined;

  if (rawValue === undefined) {
    return defaultValue;
  }

  const trimmed = String(rawValue).trim();
  if (nullable && trimmed === "") {
    return null;
  }

  if (schemaType === "boolean") {
    const lowered = trimmed.toLowerCase();
    if (["true", "1", "yes", "on"].includes(lowered)) return true;
    if (["false", "0", "no", "off"].includes(lowered)) return false;
    return defaultValue;
  }

  if (schemaType === "integer") {
    const parsed = parseInt(trimmed, 10);
    return Number.isNaN(parsed) ? defaultValue : parsed;
  }

  if (schemaType === "number") {
    const parsed = Number(trimmed);
    return Number.isNaN(parsed) ? defaultValue : parsed;
  }

  if (schemaType === "array") {
    return parseArrayValue(trimmed, defaultValue || []);
  }

  if (schemaType === "object") {
    // Environment values are strings; CDP options (e.g. persona geolocation and
    // client hints) must reach hooks as objects, just like Python config does.
    const parsed = JSON.parse(trimmed);
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
      throw new Error("Expected a JSON object for object config");
    }
    return parsed;
  }

  return trimmed;
}

function getPlatformUserConfigDir() {
  if (process.platform === "darwin") {
    return path.join(os.homedir(), "Library", "Application Support", "abx");
  }
  if (process.platform === "win32") {
    return path.join(
      process.env.APPDATA || path.join(os.homedir(), "AppData", "Roaming"),
      "abx"
    );
  }
  return path.join(
    process.env.XDG_CONFIG_HOME || path.join(os.homedir(), ".config"),
    "abx"
  );
}

function hydrateConfigValue(value, context) {
  if (typeof value === "string") {
    return value.replace(/\{([A-Za-z_][A-Za-z0-9_]*)\}/g, (match, key) => {
      const replacement = context[key];
      if (replacement === undefined || replacement === null) return match;
      return String(replacement);
    });
  }
  if (Array.isArray(value)) {
    return value.map((item) => hydrateConfigValue(item, context));
  }
  if (value && typeof value === "object") {
    return Object.fromEntries(
      Object.entries(value).map(([key, item]) => [
        key,
        hydrateConfigValue(item, context),
      ])
    );
  }
  return value;
}

function resolveConfigPath(configPath = null) {
  if (configPath) return path.resolve(configPath);
  const callerFile = getCallerFile(loadConfig);
  if (!callerFile) return BASE_CONFIG_PATH;
  return path.join(path.dirname(path.resolve(callerFile)), "config.json");
}

function argvUrl() {
  const argv = process.argv.slice(2);
  for (let idx = 0; idx < argv.length; idx++) {
    const arg = String(argv[idx] || "");
    if (arg === "--url" && idx + 1 < argv.length) {
      return String(argv[idx + 1] || "").trim();
    }
    if (arg.startsWith("--url=")) {
      return arg.slice("--url=".length).trim();
    }
  }
  return "";
}

/**
 * Return the URL in the normalized form browsers and Node report it in.
 *
 * Snapshot URLs arrive as typed (https://münchen.de/über, https://example.com),
 * while page.url(), request.url() and fetch report the WHATWG-serialized URI
 * (https://xn--mnchen-3ya.de/%C3%BCber, https://example.com/). Compare URLs
 * through this, never as raw strings. Input that does not parse is returned unchanged.
 */
function normalizeUrl(url) {
  try {
    return new URL(url).href;
  } catch (error) {
    return url;
  }
}

function maybeSkipUnsupportedSnapshotUrl() {
  const scriptName = path.basename(process.argv[1] || process.argv[0] || "");
  const url = argvUrl();
  if (!scriptName.startsWith("on_Snapshot__") || !url) return;
  if (url.startsWith("http://") || url.startsWith("https://") || url.startsWith("file://")) return;
  writeFdFully(
    1,
    `${JSON.stringify({
      type: "ArchiveResult",
      status: "noresults",
      output_str: `unsupported input URL: ${url}`,
    })}\n`
  );
  process.exit(0);
}

let userAgentCommand;
let userAgentCache;
function hydrateUserAgent(config, properties) {
  // Empty overrides inherit the shared value even without a reader.
  const fallbacks = {};
  for (const [key, prop] of Object.entries(properties)) {
    if (prop["x-fallback"] === "USER_AGENT") {
      config[key] ||= config.USER_AGENT;
      fallbacks[key] = config[key];
    }
  }
  if (userAgentCommand === undefined) {
    const root = path.dirname(__dirname);
    const name = fs.readdirSync(root).sort().find(name => fs.existsSync(path.join(root, name, "commands/resolve-user-agent.py")));
    userAgentCommand = name ? {
      name,
      command: path.join(root, name, "commands/resolve-user-agent.py"),
      schema: JSON.parse(fs.readFileSync(path.join(root, name, "config.json"), "utf8")).properties,
    } : null;
  }
  if (!userAgentCommand) return config;
  const { name, command, schema } = userAgentCommand;
  const flag = name.toUpperCase() + "_ENABLED";
  const key = [flag, ...(schema[flag]["x-aliases"] || [])].find(k => Object.hasOwn(process.env, k));
  if (!parseConfigValue(process.env[key], schema[flag])) return config;
  if (!path.isAbsolute(process.env[name.toUpperCase() + "_BINARY"] || "") &&
      ![config.SNAP_DIR, config.CRAWL_DIR].some(dir => dir && fs.existsSync(path.join(dir, name)))) return config;
  const { SNAP_DIR, CRAWL_DIR, TMP_DIR, USER_AGENT } = config;
  const keys = [...Object.keys(schema), ...Object.values(schema).flatMap(prop => prop["x-aliases"] || []), "TMPDIR", "TMP", "TEMP", "HOME"];
  const input = JSON.stringify({
    config: { SNAP_DIR, CRAWL_DIR, TMP_DIR, USER_AGENT },
    environ: Object.fromEntries(keys.map(k => [k, process.env[k]])),
    fallbacks,
  });
  // Repeated reads may share an identity only until its source is replaced.
  if (userAgentCache?.input === input &&
      fs.statSync(userAgentCache.source, { throwIfNoEntry: false, bigint: true })?.mtimeNs?.toString() === userAgentCache.mtime) {
    return Object.assign(config, userAgentCache.values);
  }
  const { execFileSync } = require("node:child_process");
  // Reuse the host interpreter when the hook is already in its environment.
  // Otherwise let the executable's launcher select the installed runtime.
  const python = process.env.VIRTUAL_ENV && path.join(process.env.VIRTUAL_ENV, process.platform === "win32" ? "Scripts/python.exe" : "bin/python3");
  const output = python
    ? execFileSync(python, [command], { input, encoding: "utf8" })
    : execFileSync(command, { input, encoding: "utf8" });
  const result = JSON.parse(output);
  if (result.source) userAgentCache = { input, ...result };
  return Object.assign(config, result.values);
}

function loadConfig(configPath = null, { hydrateUserAgent: hydrateIdentity = true } = {}) {
  const pluginConfigPath = resolveConfigPath(configPath);
  const cached = configCache.get(pluginConfigPath);
  if (
    cached &&
    cached.manifests.every(([filename, mtime]) => fs.statSync(filename).mtimeMs === mtime) &&
    cached.environment.every(([key, value]) => process.env[key] === value)
  ) {
    return hydrateIdentity ? hydrateUserAgent({ ...cached.config }, cached.properties) : { ...cached.config };
  }

  // Match Python's dependency-first merge. A changed dependency can supply
  // new aliases and defaults even when the calling hook's manifest is unchanged.
  const manifests = new Map();
  const properties = {};
  function visit(filename) {
    if (manifests.has(filename)) return;
    manifests.set(filename, fs.statSync(filename).mtimeMs);
    const schema = JSON.parse(fs.readFileSync(filename, "utf8"));
    for (const name of schema.required_plugins || []) {
      const dependency = path.join(__dirname, "..", name, "config.json");
      if (fs.existsSync(dependency)) visit(dependency);
    }
    Object.assign(properties, schema.properties);
    return schema;
  }
  if (pluginConfigPath !== BASE_CONFIG_PATH) visit(BASE_CONFIG_PATH);
  const pluginSchema = visit(pluginConfigPath);
  maybeSkipUnsupportedSnapshotUrl();

  const config = {};
  const explicitConfigKeys = new Set();
  // A long-lived hook can change settings without changing persona or files.
  // Include absent keys too: adding one can override an alias or fallback.
  const envKeys = new Set(["HOME", "USERPROFILE", "APPDATA", "XDG_CONFIG_HOME"]);
  // Only templates and fallback chains depend on previous passes. Resolve
  // environment aliases and parse JSON (including ABX_INSTALL_CACHE) once.
  const inputs = Object.entries(properties).map(([name, prop]) => {
    const fallback = prop["x-fallback"];
    const choices = [name, ...(prop["x-aliases"] || [])];
    if (fallback) choices.push(fallback);
    for (const choice of choices) envKeys.add(choice);
    const key = choices.find((choice) => Object.hasOwn(process.env, choice));
    const raw = key === undefined ? undefined : process.env[key];
    if (raw === undefined && prop["x-default-if"]) {
      // Include each tested flag in the cache key even when it is absent.
      for (const [flag, value] of Object.entries(prop["x-default-if"])) {
        envKeys.add(flag);
        if (parseConfigValue(process.env[flag], { type: "boolean" })) {
          return [name, value, fallback];
        }
      }
    }
    if (raw !== undefined) explicitConfigKeys.add(name);
    return [name, parseConfigValue(raw, prop), raw === undefined && fallback];
  });

  for (let idx = 0; idx <= inputs.length; idx++) {
    let changed = false;
    for (const [name, input, fallback] of inputs) {
      // An explicit override can travel through multiple fallbacks even
      // when it equals an intermediate field's default.
      let value = input;
      if (fallback && explicitConfigKeys.has(fallback) && Object.hasOwn(config, fallback)) {
        value = config[fallback];
        if (!explicitConfigKeys.has(name)) {
          explicitConfigKeys.add(name);
          changed = true;
        }
      }
      value = hydrateConfigValue(value, config);
      // Hydration creates new arrays and objects. Comparing their identity
      // forced every hook to run the full schema-sized loop, even for {}.
      if (config[name] !== value && !isDeepStrictEqual(config[name], value)) {
        config[name] = value;
        changed = true;
      }
    }
    if (!changed) break;
  }

  if (!config.PERSONAS_DIR) {
    config.PERSONAS_DIR = path.join(getPlatformUserConfigDir(), "personas");
  }
  configCache.set(pluginConfigPath, {
    environment: Array.from(envKeys, key => [key, process.env[key]]),
    config,
    properties,
    pluginSchema,
    manifests: Array.from(manifests),
  });
  return hydrateIdentity ? hydrateUserAgent({ ...config }, properties) : { ...config };
}

function getConfig(configPath = null) {
  return loadConfig(configPath);
}

function resolveCallerConfigPath(skipFn) {
  const callerFile = getCallerFile(skipFn);
  if (!callerFile) return BASE_CONFIG_PATH;
  const callerConfigPath = path.join(
    path.dirname(path.resolve(callerFile)),
    "config.json"
  );
  return fs.existsSync(callerConfigPath) ? callerConfigPath : BASE_CONFIG_PATH;
}

function getConfigValue(name, defaultValue, skipFn) {
  try {
    // Resolving the browser identity reads files on the snapshot mount.
    // Flags, paths and timeouts need only the already parsed schema values.
    const configPath = resolveCallerConfigPath(skipFn);
    const config = loadConfig(configPath, { hydrateUserAgent: false });
    const { properties } = configCache.get(configPath);
    if (name === "USER_AGENT" || properties[name]?.["x-fallback"] === "USER_AGENT") {
      hydrateUserAgent(config, properties);
    }
    if (Object.prototype.hasOwnProperty.call(config, name)) {
      return config[name];
    }
  } catch (error) {}

  if (Object.prototype.hasOwnProperty.call(process.env, name)) {
    return process.env[name];
  }
  return defaultValue;
}

function getEnv(name, defaultValue = "") {
  const value = getConfigValue(name, defaultValue, getEnv);
  if (value === null || value === undefined) return "";
  return String(value).trim();
}

function getEnvBool(name, defaultValue = false) {
  const value = getConfigValue(name, defaultValue, getEnvBool);
  if (typeof value === "boolean") return value;
  const val = String(value ?? "")
    .trim()
    .toLowerCase();
  if (["true", "1", "yes", "on"].includes(val)) return true;
  if (["false", "0", "no", "off"].includes(val)) return false;
  return defaultValue;
}

function getEnvInt(name, defaultValue = 0) {
  const value = getConfigValue(name, defaultValue, getEnvInt);
  if (typeof value === "number" && Number.isFinite(value)) return value;
  const val = parseInt(String(value ?? defaultValue), 10);
  return isNaN(val) ? defaultValue : val;
}

/**
 * Get array environment variable (JSON array or comma-separated string).
 *
 * If value starts with '[', parse as JSON array.
 * Otherwise, parse as comma-separated values.
 */
function getEnvArray(name, defaultValue = []) {
  const value = getConfigValue(name, defaultValue, getEnvArray);
  if (Array.isArray(value)) return value.map((item) => String(item));
  const val = String(value ?? "").trim();
  if (!val) return defaultValue;

  if (val.startsWith("[")) {
    try {
      const parsed = JSON.parse(val);
      if (Array.isArray(parsed)) return parsed;
    } catch (e) {
      // Warn when a value looks like JSON but fails to parse, then
      // fall through to comma-separated parsing below.
      writeFdFully(
        2,
        `[base/utils.js] Warning: ${name} looks like JSON but failed to parse: ${e.message}\n`
      );
    }
  }

  return val
    .split(",")
    .map((s) => s.trim())
    .filter(Boolean);
}

function getSnapDir() {
  const snapDir = getEnv("SNAP_DIR");
  if (snapDir) return path.resolve(snapDir);
  return path.resolve(process.cwd());
}

function getCrawlDir() {
  const crawlDir = getEnv("CRAWL_DIR");
  if (crawlDir) return path.resolve(crawlDir);
  return path.resolve(process.cwd());
}

function getLibDir() {
  const configured = (loadConfig(BASE_CONFIG_PATH, { hydrateUserAgent: false }).ABXPKG_LIB_DIR || "").trim();
  if (configured) return path.resolve(configured);
  return path.resolve(path.join(getPlatformUserConfigDir(), "lib"));
}

function getPersonasDir() {
  const configured = (loadConfig(BASE_CONFIG_PATH, { hydrateUserAgent: false }).PERSONAS_DIR || "").trim();
  if (configured) return path.resolve(configured);
  return path.resolve(path.join(getPlatformUserConfigDir(), "personas"));
}

function getNodeModulesDir() {
  const configured = getEnv("NODE_MODULES_DIR") || getEnv("NODE_MODULE_DIR");
  if (configured) return path.resolve(configured);

  const providerNodeModules = getProviderNodeModulePaths();
  if (providerNodeModules.length > 0) {
    return providerNodeModules[0];
  }
  throw new Error(
    "NODE_MODULES_DIR is required; run hooks through abxpkg/abx-dl/archivebox so provider env is resolved once and passed to the hook"
  );
}

function getProviderNodeModulePaths() {
  const paths = [];
  const addNodeModulesPath = (candidate) => {
    if (!candidate) return;
    const resolved = path.resolve(candidate);
    if (!paths.includes(resolved)) paths.push(resolved);
  };

  for (const entry of (process.env.NODE_PATH || "").split(path.delimiter)) {
    if (entry) addNodeModulesPath(entry);
  }
  for (const entry of [
    process.env.NODE_MODULES_DIR,
    process.env.NODE_MODULE_DIR,
  ]) {
    if (entry) addNodeModulesPath(entry);
  }

  const pnpmHome = process.env.PNPM_HOME;
  if (pnpmHome && path.basename(pnpmHome) === ".bin") {
    const nodeModulesDir = path.dirname(pnpmHome);
    if (path.basename(nodeModulesDir) === "node_modules") {
      addNodeModulesPath(nodeModulesDir);
    }
  }

  for (const entry of (process.env.PATH || "").split(path.delimiter)) {
    if (!entry || path.basename(entry) !== ".bin") continue;
    const nodeModulesDir = path.dirname(entry);
    if (path.basename(nodeModulesDir) === "node_modules") {
      addNodeModulesPath(nodeModulesDir);
    }
  }
  return paths;
}

function getMachineType() {
  if (process.env.MACHINE_TYPE) {
    return process.env.MACHINE_TYPE;
  }

  let machine = process.arch;
  const system = process.platform;

  if (machine === "arm64" || machine === "aarch64") {
    machine = "arm64";
  } else if (machine === "x64" || machine === "x86_64" || machine === "amd64") {
    machine = "x86_64";
  } else if (machine === "ia32" || machine === "x86") {
    machine = "x86";
  }

  return `${machine}-${system}`;
}

function getTestEnv() {
  const config = loadConfig(BASE_CONFIG_PATH, { hydrateUserAgent: false });
  const libDir = getLibDir();
  const nodeModulesDir = getNodeModulesDir();
  const nodePath = getEnv("NODE_PATH") || nodeModulesDir;
  const pnpmBinDir = getEnv("PNPM_HOME");
  if (!pnpmBinDir) {
    throw new Error(
      "PNPM_HOME is required; run tests through fixtures that use abxpkg provider env"
    );
  }

  return {
    SNAP_DIR: getSnapDir(),
    CRAWL_DIR: getCrawlDir(),
    PERSONAS_DIR: getPersonasDir(),
    ACTIVE_PERSONA: config.ACTIVE_PERSONA || "Default",
    MACHINE_TYPE: getMachineType(),
    ABXPKG_LIB_DIR: libDir,
    NODE_MODULES_DIR: nodeModulesDir,
    NODE_PATH: nodePath,
    PNPM_BIN_DIR: pnpmBinDir,
    NPM_BIN_DIR: pnpmBinDir,
  };
}

function ensureNodeModuleResolution(moduleRef = module) {
  const Module = require("module");
  const nodePaths = getProviderNodeModulePaths();
  // Disabled hooks only need the interpreter to report their skip. There
  // are no provider paths to project until dependencies have been loaded.
  if (!nodePaths.length) return;
  const nodeModulesDir = getNodeModulesDir();
  if (!nodePaths.includes(nodeModulesDir)) {
    nodePaths.unshift(nodeModulesDir);
  }

  if (!process.env.NODE_MODULES_DIR && process.env.NODE_MODULE_DIR) {
    process.env.NODE_MODULES_DIR = process.env.NODE_MODULE_DIR;
  }
  if (!process.env.NODE_MODULE_DIR && process.env.NODE_MODULES_DIR) {
    process.env.NODE_MODULE_DIR = process.env.NODE_MODULES_DIR;
  }
  process.env.NODE_MODULES_DIR = process.env.NODE_MODULES_DIR || nodeModulesDir;
  process.env.NODE_MODULE_DIR = process.env.NODE_MODULE_DIR || nodeModulesDir;
  process.env.NODE_PATH = nodePaths.join(path.delimiter);
  Module._initPaths();

  for (const nodePath of nodePaths.reverse()) {
    if (!moduleRef.paths.includes(nodePath)) {
      moduleRef.paths.unshift(nodePath);
    }
  }

  return nodeModulesDir;
}

// ---------------------------------------------------------------------------
// CLI argument parsing
// ---------------------------------------------------------------------------

/**
 * Parse --key=value arguments from process.argv.
 * Returns an object with keys (dashes converted to underscores).
 */
function parseArgs() {
  const args = {};
  process.argv.slice(2).forEach((arg) => {
    if (arg.startsWith("--")) {
      const [key, ...valueParts] = arg.slice(2).split("=");
      args[key.replace(/-/g, "_")] = valueParts.join("=") || true;
    }
  });
  return args;
}

// ---------------------------------------------------------------------------
// JSONL record emission
// ---------------------------------------------------------------------------

function parseExtraContext(raw, source) {
  try {
    const parsed = JSON.parse(raw);
    if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
      return parsed;
    }
    writeFdFully(
      2,
      `[base/utils.js] Warning: ignoring non-object extra context from ${source}\n`
    );
  } catch (error) {
    writeFdFully(
      2,
      `[base/utils.js] Warning: ignoring invalid extra context from ${source}: ${error.message}\n`
    );
  }
  return {};
}

function getExtraContext() {
  // Shutdown reaches every child in the hook process group. Flushing a record
  // must not start an identity lookup that SIGTERM can interrupt.
  const context = {};
  const envRaw = (loadConfig(BASE_CONFIG_PATH, { hydrateUserAgent: false }).EXTRA_CONTEXT || "").trim();
  if (envRaw) {
    Object.assign(context, parseExtraContext(envRaw, "EXTRA_CONTEXT"));
  }

  const argv = process.argv.slice(2);
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg === "--extra-context") {
      const value = argv[i + 1];
      if (value === undefined) {
        writeFdFully(
          2,
          "[base/utils.js] Warning: ignoring missing value for --extra-context\n"
        );
        return context;
      }
      Object.assign(context, parseExtraContext(value, "--extra-context"));
      return context;
    }
    if (arg.startsWith("--extra-context=")) {
      Object.assign(
        context,
        parseExtraContext(
          arg.slice("--extra-context=".length),
          "--extra-context"
        )
      );
      return context;
    }
  }

  return context;
}

function mergeExtraContext(record) {
  const extraContext = getExtraContext();
  if (!Object.keys(extraContext).length) {
    return record;
  }
  return { ...extraContext, ...record };
}

function emitProcessReady(outputStr = "") {
  const record = { type: "Process", status: "ready" };
  if (outputStr) record.output_str = outputStr;
  writeFdFully(1, `${JSON.stringify(record)}\n`);
}

function emitArchiveResultRecord(status, outputStr, extra = {}) {
  // Use the emitting hook's own schema. Dependency settings and JSON-LD
  // embedded by the archived site must never register local outputs.
  const script = process.argv[1] || "";
  if (status === "succeeded" && path.basename(script).startsWith("on_Snapshot__") && !extra.output_json) {
    const dir = path.dirname(path.resolve(script));
    const configPath = path.join(dir, "config.json");
    const schema = configCache.get(configPath)?.pluginSchema ??
      (fs.existsSync(configPath) ? JSON.parse(fs.readFileSync(configPath, "utf8")) : null);
    if (schema?.canonical_outputs) {
      const prefix = path.basename(dir) + "/";
      const file = schema.output_str_type === "text" ? schema.default_output_path :
        outputStr.startsWith(prefix) ? outputStr.slice(prefix.length) : outputStr;
      const graph = [];
      for (const node of schema.canonical_outputs) {
        const contentUrl = node.contentUrl || file;
        if (!contentUrl || (node.encodingFormat === "text/html" && !/\.(html?|xhtml)$/i.test(contentUrl))) continue;
        // A successful hook may report a count instead of a saved file.
        if (!fs.existsSync(contentUrl)) continue;
        graph.push({...node, contentUrl});
      }
      if (graph.length) extra = {...extra, output_json: {"@context": "https://schema.org", "@graph": graph}};
    }
  }
  writeFdFully(
    1,
    `${JSON.stringify(
      mergeExtraContext({
        type: "ArchiveResult",
        status,
        output_str: outputStr,
        ...extra,
      })
    )}\n`
  );
}

function emitSnapshotRecord(record) {
  const snapshotRecord = mergeExtraContext({
    type: "Snapshot",
    ...record,
  });
  snapshotRecord.id = snapshotRecord.id ? String(snapshotRecord.id) : "";
  writeFdFully(1, `${JSON.stringify(snapshotRecord)}\n`);
}

// ---------------------------------------------------------------------------
// Atomic file writing
// ---------------------------------------------------------------------------

function writeFileAtomic(filePath, contents) {
  const dir = path.dirname(filePath);
  const base = path.basename(filePath);
  const tmpPath = path.join(dir, `.${base}.${process.pid}.tmp`);
  fs.writeFileSync(tmpPath, contents, "utf8");
  fs.renameSync(tmpPath, filePath);
}

// ---------------------------------------------------------------------------
// Sibling plugin output checking
// ---------------------------------------------------------------------------

function navigationOutputPath(snapshotDir) {
  // Match Python's producer lookup. Only inspect outputs present in this
  // snapshot, giving configured plugin directories precedence over bundled ones.
  const roots = (process.env.ABX_PLUGINS_DIR || "").split(path.delimiter).filter(Boolean).reverse()
    .map(root => root.replace(/^~(?=\/|$)/, os.homedir()));
  roots.push(path.dirname(__dirname));
  const candidates = [];
  for (const directory of fs.readdirSync(snapshotDir).sort()) {
    const name = directory.replace(/^\d+_/, "");
    const config = roots.map(root => path.join(root, name, "config.json")).find(file => fs.existsSync(file));
    if (!config) continue;
    const schema = configCache.get(config)?.pluginSchema ?? JSON.parse(fs.readFileSync(config, "utf8"));
    for (const node of schema.canonical_outputs || []) {
      if (node.name === "navigation" && node.contentUrl) {
        candidates.push({position: node.position, file: path.join(snapshotDir, directory, node.contentUrl)});
      }
    }
  }
  return candidates.sort((a, b) => a.position - b.position).find(({file}) => fs.existsSync(file))?.file;
}

// Match Python's has_failed_source_navigation for optional sibling metadata.
function hasFailedSourceNavigation(url, snapshotDir) {
  try {
    const file = navigationOutputPath(snapshotDir);
    if (!file) return false;
    const navigation = JSON.parse(fs.readFileSync(file, "utf8"));
    if (!navigation || navigation.url !== url) return false;
    return (Number.isInteger(navigation.status) && navigation.status >= 400 && navigation.status < 600) ||
      (navigation.status == null && /net::ERR_|Navigation timeout of /.test(navigation.error || ""));
  } catch {
    return false;
  }
}

// Match Python's is_non_html_document, including 2xx attachment navigations.
function isNonHtmlDocument(navigationPath) {
  try {
    navigationPath ??= navigationOutputPath("..");
    if (!navigationPath) return false;
    const navigation = JSON.parse(fs.readFileSync(navigationPath, "utf8"));
    if (!navigation || typeof navigation.content_type !== "string") return false;
    if (
      navigation.error &&
      !(
        String(navigation.error).includes("ERR_ABORTED") &&
        Number.isInteger(navigation.status) &&
        navigation.status >= 200 &&
        navigation.status < 300
      )
    ) return false;
    const mimetype = navigation.content_type.split(";", 1)[0].trim().toLowerCase();
    return mimetype.includes("/") && !["text/html", "application/xhtml+xml"].includes(mimetype);
  } catch (error) {
    return false;
  }
}

module.exports = {
  PROCESS_EXIT_SKIPPED,
  getConfig,
  loadConfig,
  getEnv,
  getEnvBool,
  getEnvInt,
  getEnvArray,
  getSnapDir,
  getCrawlDir,
  getLibDir,
  getPersonasDir,
  getNodeModulesDir,
  getMachineType,
  getTestEnv,
  ensureNodeModuleResolution,
  parseArgs,
  normalizeUrl,
  emitProcessReady,
  emitArchiveResultRecord,
  emitSnapshotRecord,
  writeFileAtomic,
  isNonHtmlDocument,
  hasFailedSourceNavigation,
};

if (require.main === module) {
  const [command] = process.argv.slice(2);
  switch (command) {
    case "getMachineType":
      console.log(getMachineType());
      break;
    case "getLibDir":
      console.log(getLibDir());
      break;
    case "getNodeModulesDir":
      console.log(getNodeModulesDir());
      break;
    case "getTestEnv":
      console.log(JSON.stringify(getTestEnv(), null, 2));
      break;
    default:
      console.error(
        "Usage: utils.js <getMachineType|getLibDir|getNodeModulesDir|getTestEnv>"
      );
      process.exit(1);
  }
}
