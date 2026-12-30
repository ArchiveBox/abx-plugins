const fs = require("fs");
const path = require("path");

// Older captures only recorded completion in stdout. Prefer the portable
// result whenever present so a stale log cannot mark a failed retry as done.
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

module.exports = { hasStaticFileOutput };
