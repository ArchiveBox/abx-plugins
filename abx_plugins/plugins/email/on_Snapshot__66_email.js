#!/usr/bin/env -S abxpkg run --script --deps-from=./config.json:required_binaries node
// /// script
// ///
const fs = require("node:fs");
const path = require("node:path");
const { createInterface } = require("node:readline");
const {
  loadConfig,
  parseArgs,
  emitArchiveResultRecord,
  ensureNodeModuleResolution,
  writeFileAtomic,
} = require("../base/utils.js");
ensureNodeModuleResolution(module);

function bodyText(body) {
  // Extract text without a browser, network requests or active HTML.
  for (const node of body.querySelectorAll(
    'script,style,template,head,[hidden],[aria-hidden="true"]',
  ))
    node.remove();
  return body.structuredText.trim();
}

function addresses(recipients) {
  // PostalMime represents a named RFC 5322 group as a list of mailboxes.
  return recipients
    .flatMap((person) =>
      person.group ? addresses(person.group) : [person.address || person.name],
    )
    .filter(Boolean);
}

function documentURL(value) {
  if (!URL.canParse(value)) return "";
  const url = new URL(value);
  url.hash = "";
  // Encoded path separators and query delimiters still identify distinct
  // resources. Only decode percent-encoded unreserved characters.
  return url.href.replace(/%[\da-f]{2}/gi, (encoded) => {
    const char = String.fromCharCode(parseInt(encoded.slice(1), 16));
    return /^[\w.~-]$/.test(char) ? char : encoded.toUpperCase();
  });
}

function isEmail(type) {
  return /^(?:message\/(?:rfc822|global)|application\/eml)(?:;|$)/i.test(
    type || "",
  );
}

async function exportedMessage(root, filename) {
  // Response indexes and file names can come from imported archives.
  if (!filename || typeof filename !== "string") return;
  const file = path.resolve(root, filename);
  if (
    !fs.existsSync(file) ||
    !fs.realpathSync(file).startsWith(root + path.sep)
  )
    return;
  const info = fs.statSync(file);
  if (!info.isFile() || info.size > 32 * 1024 * 1024) return;
  const PostalMime = require("postal-mime");
  const mail = await PostalMime.parse(fs.readFileSync(file));
  if (!mail.from?.address || !(mail.text || mail.html)) return;
  const text =
    mail.text?.trim() ||
    (mail.html && bodyText(require("node-html-parser").parse(mail.html)));
  if (!text) return;
  return {
    subject: mail.subject || "",
    messages: [
      {
        sender: mail.from.name || mail.from.address,
        address: mail.from.address,
        to: addresses(mail.to || []).join(", "),
        date: mail.date,
        text,
        attachments: mail.attachments
          .map((item) => item.filename)
          .filter(Boolean),
      },
    ],
  };
}

async function savedEmail(root, url) {
  let navigation;
  try {
    navigation = JSON.parse(
      fs.readFileSync(path.join(root, "chrome/navigation.json"), "utf8"),
    );
  } catch (error) {
    if (error.code !== "ENOENT" && !(error instanceof SyntaxError)) throw error;
  }
  // Account for a redirect only when it belongs to this snapshot's navigation.
  const source = documentURL(url);
  if (documentURL(navigation?.url) !== source) navigation = null;
  const final =
    documentURL(navigation?.finalUrl || navigation?.pageUrl) || source;
  const exported = [source, final].some((value) =>
    /\.eml$/i.test(new URL(value).pathname),
  );
  const mailType = isEmail(navigation?.content_type);
  const folder = path.join(root, "staticfile");
  if (exported || mailType) {
    // Prefer the current download record. Standalone exports without a
    // record must match the document name, even if there is just one .eml.
    let name;
    try {
      const result = JSON.parse(fs.readFileSync(path.join(folder, "result.json"), "utf8"));
      if (result?.status === "succeeded" && typeof result.output_str === "string"
          && result.output_str.startsWith("staticfile/")) {
        name = result.output_str.slice("staticfile/".length);
      }
    } catch (error) {
      if (error.code !== "ENOENT" && !(error instanceof SyntaxError)) throw error;
    }
    if (!name && exported) name = path.basename(decodeURIComponent(new URL(final).pathname));
    if (name && (mailType || /\.eml$/i.test(name))) {
      const mail = await exportedMessage(folder, name);
      if (mail) return mail;
    }
  }
  // Avoid walking large response indexes for ordinary HTML snapshots.
  if (!exported && !mailType && navigation?.content_type) return;
  const responses = path.join(root, "responses");
  const index = path.join(responses, "index.jsonl");
  if (
    !fs.existsSync(index) ||
    !fs.realpathSync(index).startsWith(responses + path.sep)
  )
    return;
  const stream = fs.createReadStream(index);
  try {
    for await (const line of createInterface({
      input: stream,
      crlfDelay: Infinity,
    })) {
      let item;
      try {
        item = JSON.parse(line);
      } catch {
        continue;
      }
      // A subresource or an attachment in another message is not the page.
      if (
        item?.method !== "GET" ||
        item.resourceType !== "document" ||
        item.status !== 200
      )
        continue;
      if (documentURL(item.url) !== final) continue;
      if (!exported && !mailType && !isEmail(item.mimeType)) continue;
      const mail = await exportedMessage(responses, item.path);
      if (mail) return mail;
    }
  } finally {
    stream.destroy();
  }
}

function conversation(root) {
  const file = path.join(root, "dom", "output.html");
  if (
    !fs.existsSync(file) ||
    !fs.realpathSync(file).startsWith(path.join(root, "dom") + path.sep)
  )
    return;
  const doc = require("node-html-parser").parse(fs.readFileSync(file, "utf8"));
  const subject = doc.querySelector('[role="main"] h2.hP');
  if (!subject) return;
  const messages = [];
  // Restrict Gmail extraction to expanded messages in the active thread.
  for (const row of doc.querySelectorAll('[role="main"] [data-message-id]')) {
    const sender = row.querySelector(".gD[email]");
    const body = row.querySelector(".a3s");
    if (!sender || !body || body.closest('[aria-hidden="true"],[hidden]'))
      continue;
    const date = row.querySelector(".g3");
    const address = sender.getAttribute("email");
    messages.push({
      sender: sender.getAttribute("name") || address,
      address,
      date: date?.getAttribute("title") || date?.text.trim() || "",
      to: row
        .querySelectorAll(".g2[email]")
        .map((e) => e.getAttribute("email"))
        .join(", "),
      text: bodyText(body),
      attachments: row
        .querySelectorAll(".aV3")
        .map((e) => e.text.trim())
        .filter(Boolean),
    });
  }
  if (messages.length) return { subject: subject.text.trim(), messages };
}

async function main() {
  const config = loadConfig();
  if (!config.EMAIL_ENABLED)
    return emitArchiveResultRecord("skipped", "EMAIL_ENABLED=False");
  const { url } = parseArgs();
  const target = new URL(url);
  const root = fs.realpathSync(config.SNAP_DIR || ".");
  const thread =
    target.hostname === "mail.google.com" &&
    /\/[a-zA-Z0-9_-]{14,}$/.test(target.hash);
  const data = thread ? conversation(root) : await savedEmail(root, url);
  if (!data)
    return emitArchiveResultRecord(
      "noresults",
      "No saved email or open conversation",
    );
  const folder = path.join(root, "email");
  fs.mkdirSync(folder, { recursive: true });
  writeFileAtomic(
    path.join(folder, "email.json"),
    JSON.stringify(data, null, 2),
  );
  emitArchiveResultRecord("succeeded", "email/email.json");
}
main().catch((error) => {
  emitArchiveResultRecord("failed", error.message);
  process.exitCode = 1;
});
