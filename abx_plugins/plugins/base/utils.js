/**
 * Shared utilities for abx plugins (JavaScript).
 *
 * Provides common helpers used across multiple plugins:
 * - Environment variable parsing (getEnv, getEnvBool, getEnvInt, getEnvArray)
 * - CLI argument parsing (parseArgs)
 * - JSONL record emission (emitArchiveResultRecord, emitSnapshotRecord)
 * - Atomic file writing (writeFileAtomic)
 * - Sibling plugin output checking (hasStaticFileOutput)
 */

const fs = require("fs");
const os = require("os");
const path = require("path");
const crypto = require("crypto");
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
 * Return the URL in the normalized form Chrome and Node report it in.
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

const automaticUserAgents = new Set([
  "",
  "Mozilla/5.0 (compatible; ArchiveBox/1.0)",
  "Mozilla/5.0 (compatible; abx-dl/1.0; +https://github.com/ArchiveBox/abx-dl)",
]);

function isAutomaticUserAgent(value) {
  return automaticUserAgents.has(value || "") || /^Mozilla\/5\.0 \(Macintosh; Intel Mac OS X 10_15_7\) AppleWebKit\/537\.36 \(KHTML, like Gecko\) Chrome\/131\.0\.0\.0 Safari\/537\.36 ArchiveBox\/[0-9A-Za-z.+-]+ \(\+https:\/\/github\.com\/ArchiveBox\/ArchiveBox\/\)$/.test(value);
}

function parseChromiumUserAgentVersion(output) {
  const version = String(output || "").match(/(\d+)\.\d+\.\d+(?:\.\d+)?/);
  return version ? `${version[1]}.0.0.0` : "";
}

function replaceChromeUserAgentVersion(userAgent, browserVersionOutput) {
  const version = parseChromiumUserAgentVersion(browserVersionOutput);
  if (!version) return userAgent || "";
  return String(userAgent || "").replace(
    /(Chrome|HeadlessChrome)\/(?:\{)?\d+\.\d+\.\d+(?:\.\d+)?(?:\})?/g,
    `$1/${version}`
  );
}

function chromeRuntimeRoot(tmpDir = process.env.TMP_DIR, create = true) {
  tmpDir ||= os.tmpdir();
  // Match Path.expanduser() in the Python HTTP hooks for user-provided TMP_DIR.
  if (tmpDir === "~" || tmpDir.startsWith("~/")) {
    tmpDir = path.join(os.homedir(), tmpDir.slice(1));
  }
  const runtimeUser =
    typeof process.getuid === "function" ? process.getuid() : "user";
  const lockRoot = path.join(tmpDir, `abx-chrome-${runtimeUser}`);
  if (create) fs.mkdirSync(lockRoot, { mode: 0o700, recursive: true });
  const lockRootStat = fs.lstatSync(lockRoot);
  if (
    !lockRootStat.isDirectory() ||
    lockRootStat.isSymbolicLink() ||
    (typeof process.getuid === "function" &&
      lockRootStat.uid !== process.getuid())
  ) {
    throw new Error(`Unsafe Chrome runtime directory: ${lockRoot}`);
  }
  if (create) fs.chmodSync(lockRoot, 0o700);
  return lockRoot;
}

function getChromeUserAgentCachePath(config, tmpDir = config.TMP_DIR, create = false) {
  if (
    !path.isAbsolute(config.CHROME_BINARY || "") ||
    String(config.CHROME_CDP_URL || "").trim() ||
    config.CHROME_IS_LOCAL === false ||
    !Array.isArray(config.CHROME_ARGS) ||
    !Array.isArray(config.CHROME_ARGS_EXTRA)
  ) return null;
  let binary;
  try {
    binary = fs.realpathSync(config.CHROME_BINARY);
  } catch {
    return null;
  }
  // Keep this key in sync with base/utils.py. Don't store raw arguments or
  // include transient debug ports/profile paths generated by launchChromium.
  const key = crypto.createHash("sha256").update(JSON.stringify([
    binary, config.CHROME_HEADLESS, config.CHROME_ARGS, config.CHROME_ARGS_EXTRA,
  ])).digest("hex");
  try {
    // HTTP hooks may run before the browser or with a shared system TMPDIR.
    return path.join(chromeRuntimeRoot(tmpDir, create), `chrome-user-agent-${key}.json`);
  } catch (error) {
    if (!create && error.code === "ENOENT") return null;
    console.error(`Could not open Chrome user-agent cache: ${error.message}`);
    return null;
  }
}

function* userAgentMetadataPaths(config) {
  for (const key of ["SNAP_DIR", "CRAWL_DIR"]) {
    if (config[key]) yield path.join(config[key], "chrome", "browser.json");
  }
  // Most HTTP hooks don't declare Chrome's schema. Read its configured args
  // only if no snapshot/crawl metadata supplies the identity.
  if (!path.isAbsolute(process.env.CHROME_BINARY || "")) return;
  const { properties } = JSON.parse(fs.readFileSync(path.join(__dirname, "../chrome/config.json"), "utf8"));
  const chrome = {};
  for (const key of ["CHROME_BINARY", "CHROME_CDP_URL", "CHROME_IS_LOCAL", "CHROME_HEADLESS", "CHROME_ARGS", "CHROME_ARGS_EXTRA"]) {
    const prop = properties[key];
    const name = [key, ...(prop["x-aliases"] || [])].find(name => Object.hasOwn(process.env, name));
    chrome[key] = parseConfigValue(process.env[name], prop);
  }
  const cache = getChromeUserAgentCachePath(chrome, config.TMP_DIR);
  if (cache) yield cache;
}

function resolveUserAgent(config) {
  const configured = config.USER_AGENT || "";
  const automatic = isAutomaticUserAgent(configured);
  if (!automatic && !/(?:Headless)?Chrome\//.test(configured)) return configured;
  for (const filename of userAgentMetadataPaths(config)) {
    try {
      const metadata = JSON.parse(fs.readFileSync(filename, "utf8"));
      const value = (metadata?.userAgentOverride || metadata)?.userAgent;
      if (typeof value === "string" && value.trim() && !/[\r\n]/.test(value)) {
        if (automatic) return value;
        const version = value.match(/(?:Headless)?Chrome\/\d+\.\d+\.\d+(?:\.\d+)?/);
        if (version) return replaceChromeUserAgentVersion(configured, version[0]);
      }
    } catch { /* Optional metadata may be absent or malformed. */ }
  }
  return automatic ? "" : configured;
}

function hydrateUserAgent(config, properties) {
  const original = config.USER_AGENT;
  config.USER_AGENT = resolveUserAgent(config);
  for (const [name, prop] of Object.entries(properties)) {
    if (prop["x-fallback"] === "USER_AGENT" && (config[name] === original || isAutomaticUserAgent(config[name]))) {
      config[name] = config.USER_AGENT;
    }
  }
  return config;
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
  // Chrome and the default personas path also depend on non-schema inputs.
  const envKeys = new Set(["IN_DOCKER", "HOME", "USERPROFILE", "APPDATA", "XDG_CONFIG_HOME"]);
  // Only templates and fallback chains depend on previous passes. Resolve
  // environment aliases and parse JSON (including ABX_INSTALL_CACHE) once.
  const inputs = Object.entries(properties).map(([name, prop]) => {
    const fallback = prop["x-fallback"];
    const choices = [name, ...(prop["x-aliases"] || [])];
    if (fallback) choices.push(fallback);
    for (const choice of choices) envKeys.add(choice);
    const key = choices.find((choice) => Object.hasOwn(process.env, choice));
    const raw = key === undefined ? undefined : process.env[key];
    // The static schema default would otherwise look like an explicit true
    // to direct Chrome hooks. A headless host can still use the sandbox.
    if (name === "CHROME_SANDBOX" && raw === undefined) {
      return [name, !parseConfigValue(process.env.IN_DOCKER, { type: "boolean" }), false];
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
  const configured = (loadConfig(BASE_CONFIG_PATH).ABXPKG_LIB_DIR || "").trim();
  if (configured) return path.resolve(configured);
  return path.resolve(path.join(getPlatformUserConfigDir(), "lib"));
}

function getPersonasDir() {
  const configured = (loadConfig(BASE_CONFIG_PATH).PERSONAS_DIR || "").trim();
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
  const config = loadConfig(BASE_CONFIG_PATH);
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
  const context = {};
  const envRaw = (loadConfig(BASE_CONFIG_PATH).EXTRA_CONTEXT || "").trim();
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

function hasStaticFileOutput(staticfileDir = "../staticfile") {
  if (!fs.existsSync(staticfileDir)) return false;
  const resultPath = path.join(staticfileDir, "result.json");
  if (fs.existsSync(resultPath)) {
    try {
      const result = JSON.parse(fs.readFileSync(resultPath, "utf8"));
      if (result?.type !== "ArchiveResult" || result.status !== "succeeded" ||
          typeof result.output_str !== "string" || path.isAbsolute(result.output_str)) return false;
      const snapshot = fs.realpathSync(path.resolve(staticfileDir, ".."));
      const output = fs.realpathSync(path.resolve(snapshot, result.output_str));
      const relative = path.relative(snapshot, output);
      if (relative === ".." || relative.startsWith(`..${path.sep}`) || path.isAbsolute(relative)) return false;
      const stat = fs.statSync(output);
      return stat.isFile() && stat.size > 0;
    } catch (_) {
      return false;
    }
  }
  const stdoutPath = path.join(staticfileDir, "stdout.log");
  if (!fs.existsSync(stdoutPath)) return false;
  const stdout = fs.readFileSync(stdoutPath, "utf8");
  for (const line of stdout.split("\n")) {
    const trimmed = line.trim();
    if (!trimmed.startsWith("{")) continue;
    try {
      const record = JSON.parse(trimmed);
      if (record.type === "ArchiveResult" && record.status === "succeeded") {
        return true;
      }
    } catch (e) {}
  }
  return false;
}

module.exports = {
  PROCESS_EXIT_SKIPPED,
  isAutomaticUserAgent,
  chromeRuntimeRoot,
  getChromeUserAgentCachePath,
  parseChromiumUserAgentVersion,
  replaceChromeUserAgentVersion,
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
  hasStaticFileOutput,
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
