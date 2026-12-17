#!/usr/bin/env -S abxpkg run --script --deps-from=../chrome/config.json:required_binaries,./config.json:required_binaries node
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
  // Keep received HTML inert, including tracking images and hidden previews.
  body.find("script,style,template,[hidden]").remove();
  body.find("br").replaceWith("\n");
  body.find("div,p,li,tr").append("\n");
  return body.text().trim();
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
    mail.text?.trim() || bodyText(require("cheerio").load(mail.html)("body"));
  if (!text) return;
  return {
    subject: mail.subject || "",
    messages: [
      {
        sender: mail.from.name || mail.from.address,
        address: mail.from.address,
        to: (mail.to || [])
          .map((person) => person.address || person.name)
          .join(", "),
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
  const responses = path.join(root, "responses");
  const index = path.join(responses, "index.jsonl");
  if (fs.existsSync(index)) {
    // Accept only the navigation document, never incidental attachments.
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
        if (
          item?.url !== url ||
          item.method !== "GET" ||
          item.resourceType !== "document" ||
          item.status !== 200
        )
          continue;
        const mail = await exportedMessage(responses, item.path);
        if (mail) return mail;
      }
    } finally {
      stream.destroy();
    }
  }
  const folder = path.join(root, "staticfile");
  if (!fs.existsSync(folder)) return;
  const files = fs.readdirSync(folder).filter((name) => /\.eml$/i.test(name));
  if (files.length === 1) return exportedMessage(folder, files[0]);
}

function conversation(root) {
  const file = path.join(root, "dom", "output.html");
  if (!fs.existsSync(file)) return;
  const $ = require("cheerio").load(fs.readFileSync(file, "utf8"));
  const subject = $('[role="main"] h2.hP').first();
  if (!subject.length) return;
  const messages = [];
  // Inbox rows, collapsed replies and drafts can belong to other threads.
  for (const row of $('[role="main"] [data-message-id]')) {
    const current = $(row);
    const sender = current.find(".gD[email]").first();
    const body = current.find(".a3s").first();
    if (
      !sender.length ||
      !body.length ||
      current.closest('[aria-hidden="true"],[hidden]').length
    )
      continue;
    const date = current.find(".g3").first();
    messages.push({
      sender: sender.attr("name") || sender.attr("email"),
      address: sender.attr("email"),
      date: date.attr("title") || date.text(),
      to: current
        .find(".g2[email]")
        .map((i, node) => $(node).attr("email"))
        .get()
        .join(", "),
      text: bodyText(body),
      attachments: current
        .find(".aV3")
        .map((i, node) => $(node).text().trim())
        .get(),
    });
  }
  if (messages.length) return { subject: subject.text().trim(), messages };
}

async function main() {
  const config = loadConfig();
  if (!config.GMAIL_ENABLED)
    return emitArchiveResultRecord("skipped", "GMAIL_ENABLED=False");
  const { url } = parseArgs();
  const target = new URL(url);
  const root = path.resolve(config.SNAP_DIR || ".");
  let data;
  if (/\.eml$/i.test(target.pathname)) data = await savedEmail(root, url);
  else if (
    target.hostname === "mail.google.com" &&
    /\/[a-zA-Z0-9_-]{14,}$/.test(target.hash)
  )
    data = conversation(root);
  if (!data)
    return emitArchiveResultRecord(
      "noresults",
      "No open Gmail message or saved email",
    );
  const folder = path.join(root, "gmail");
  fs.mkdirSync(folder, { recursive: true });
  writeFileAtomic(
    path.join(folder, "gmail.json"),
    JSON.stringify(data, null, 2),
  );
  emitArchiveResultRecord("succeeded", "gmail.json");
}
main().catch((error) => {
  emitArchiveResultRecord("failed", error.message);
  process.exitCode = 1;
});
