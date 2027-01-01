const path = require("node:path");
const { randomUUID } = require("node:crypto");

function getExtensionFromMimeType(mimeType) {
  const mimeMap = {
    "text/html": "html",
    "application/xhtml+xml": "xhtml",
    "text/css": "css",
    "text/javascript": "js",
    "application/javascript": "js",
    "application/x-javascript": "js",
    "application/json": "json",
    "application/pdf": "pdf",
    "application/xml": "xml",
    "text/xml": "xml",
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/gif": "gif",
    "image/svg+xml": "svg",
    "image/webp": "webp",
    "image/avif": "avif",
    "image/jxl": "jxl",
    "font/woff": "woff",
    "font/woff2": "woff2",
    "font/ttf": "ttf",
    "font/otf": "otf",
    "application/font-woff": "woff",
    "application/font-woff2": "woff2",
    "video/mp4": "mp4",
    "video/webm": "webm",
    "audio/mpeg": "mp3",
    "audio/ogg": "ogg",
  };

  const mimeBase = (mimeType || "").split(";")[0].trim().toLowerCase();
  return mimeMap[mimeBase] || "";
}

function getExtensionFromUrl(url) {
  try {
    const pathname = new URL(url).pathname;
    const match = pathname.match(/\.([a-z0-9]+)$/i);
    return match ? match[1].toLowerCase() : "";
  } catch (e) {
    return "";
  }
}

function sanitizeFilename(str, maxLen = 200) {
  return str.replace(/[^a-zA-Z0-9._-]/g, "_").slice(0, maxLen);
}

function appendExtensionIfMissing(filename, extension) {
  const normalizedExtension = (extension || "")
    .replace(/^\./, "")
    .toLowerCase();
  if (!normalizedExtension) {
    return filename;
  }

  const expectedSuffix = `.${normalizedExtension}`;
  if (filename.toLowerCase().endsWith(expectedSuffix)) {
    return filename;
  }

  return `${filename}${expectedSuffix}`;
}

function buildUniqueFilename({ timestamp, method, url, extension }) {
  const urlHash = sanitizeFilename(encodeURIComponent(url).slice(0, 64));
  return `${timestamp}__${method}__${randomUUID()}__${appendExtensionIfMissing(
    urlHash,
    extension
  )}`;
}

// Both hooks need exactly the same alias. A trailing slash makes the last
// component a directory, even for a PDF or JSON main document.
function getResponseAliasPath(url, extension) {
  const parsed = new URL(url);
  const { protocol } = parsed;
  // Windows, NTFS and SMB copies cannot store these. The URL parser already
  // escapes <, > and " in paths, and wget's windows mode writes %XX too.
  const [hostname, pathname] = [parsed.hostname, parsed.pathname].map((part) =>
    part.replace(/[:|*]/g, (c) => "%" + c.charCodeAt(0).toString(16).toUpperCase())
  );
  const alias = hostname + pathname;
  // Opaque and oversized URLs have only the canonical body and index entry.
  // Staticfile must never wait for an alias that responses cannot create.
  if (
    !["http:", "https:"].includes(protocol) ||
    Buffer.byteLength(alias, "utf8") > 600 ||
    alias.split("/").some(part => Buffer.byteLength(part, "utf8") > 200)
  ) return null;
  return path.posix.join(
    hostname,
    pathname,
    pathname.endsWith("/") ? "index" + (extension ? "." + extension : "") : ""
  );
}

module.exports = {
  getResponseAliasPath,
  appendExtensionIfMissing,
  buildUniqueFilename,
  getExtensionFromMimeType,
  getExtensionFromUrl,
  sanitizeFilename,
};
