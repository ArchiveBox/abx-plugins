#!/usr/bin/env -S abxpkg run --script --deps-from=../chrome/config.json:required_binaries node
// /// script
// ///
const fs = require("fs");
const os = require("os");
const path = require("path");
const ICAL = require("./vendor/ical.cjs");
const {
  loadConfig,
  getEnvBool,
  getEnvInt,
  parseArgs,
  emitArchiveResultRecord,
  writeFileAtomic,
} = require("../base/utils.js");
const {
  connectToPage,
  downloadBrowserResource,
} = require("../chrome/chrome_utils.js");
const { saveDownloads } = require("../base/downloads.js");

function calendarUrls(value, explicit = false) {
  let url;
  const subscription = /^webcals?:/i.test(value);
  try {
    url = new URL(
      subscription ? value.replace(/^webcals?:/i, "https:") : value,
    );
  } catch {
    return [];
  }
  if (!["https:", "http:"].includes(url.protocol)) return [];
  url.hash = "";
  if (
    url.hostname === "calendar.google.com" &&
    url.pathname.startsWith("/calendar")
  ) {
    const ids = [
      ...url.searchParams.getAll("src"),
      ...url.searchParams.getAll("cid"),
    ];
    if (ids.length)
      return ids.flatMap((id) => {
        if (!id.includes("@")) {
          try {
            id = Buffer.from(id, "base64url").toString("utf8");
          } catch {
            return [];
          }
        }
        if (!/^[^\s/@]+@[^\s/]+$/.test(id)) return [];
        return [
          [
            `https://calendar.google.com/calendar/ical/${encodeURIComponent(id)}/public/basic.ics`,
            true,
          ],
        ];
      });
  }
  const format =
    url.searchParams.get("format") ||
    url.searchParams.get("outlook-ical") ||
    "";
  const required =
    explicit ||
    subscription ||
    /\.(ics|ical|ifb)$/i.test(url.pathname) ||
    /^(ics|ical|icalendar)$/i.test(format);
  // A directory named icalendar can be an ordinary article/category page.
  // Keep discovering feeds there, but HTML is not a failed declared calendar.
  if (required || /\/(?:ical|icalendar)\/?$/i.test(url.pathname))
    return [[url.href, required]];
  return [];
}

function result(status, message) {
  if (status !== "succeeded") console.error(message);
  return emitArchiveResultRecord(status, message);
}

async function main() {
  const config = loadConfig();
  const { url } = parseArgs();
  if (!url) throw Error("Missing --url");
  if (!getEnvBool("CALENDAR_ENABLED", true))
    return { status: "skipped", output: "CALENDAR_ENABLED=False" };
  const timeoutMs = getEnvInt("CALENDAR_TIMEOUT", 60) * 1000;
  const deadline = Date.now() + timeoutMs;
  const remaining = () => {
    if (Date.now() >= deadline)
      throw Error("Calendar download deadline exceeded");
    return deadline - Date.now();
  };
  const snapshot = path.resolve(config.SNAP_DIR || ".");
  const chrome = path.join(snapshot, "chrome");
  const navigation = JSON.parse(
    fs.readFileSync(path.join(chrome, "navigation.json"), "utf8"),
  );
  // Attachment downloads abort navigation normally. Other navigation errors
  // mean there was no source page to inspect, not that it had no calendars.
  if (navigation.error && !/\bnet::ERR_ABORTED\b/.test(navigation.error))
    throw Error(navigation.error);
  const { browser, page, cdpSession } = await connectToPage({
    chromeSessionDir: chrome,
    timeoutMs,
  });
  let temporary;
  try {
    const isCalendarMime =
      /^\s*(?:text\/(?:calendar|x-vcalendar)|application\/(?:ics|icalendar))(?:;|$)/i.test(
        navigation.content_type || "",
      );
    const candidates = new Map();
    function addCandidates(value, explicit = false, textHint = false) {
      for (const [candidate, required] of calendarUrls(value, explicit))
        candidates.set(
          candidate,
          required || candidates.get(candidate) || false,
        );
      if (textHint)
        for (const [candidate] of calendarUrls(value, true))
          if (!candidates.has(candidate)) candidates.set(candidate, false);
    }
    addCandidates(url, isCalendarMime);
    addCandidates(page.url(), isCalendarMime);
    const discovered = await page.evaluate(() => {
      const plain = /^(text\/plain|text\/calendar)/.test(document.contentType);
      return {
        calendarText:
          plain &&
          /^\s*BEGIN:VCALENDAR\b/.test(
            document.body?.innerText.slice(0, 100) || "",
          ),
        title: document.title,
        links: [
          ...document.querySelectorAll("a[href],link[href],iframe[src]"),
        ].map((el) => ({
          url: el.href || el.src,
          explicit:
            /^text\/calendar(?:;|$)/i.test(el.getAttribute("type") || "") ||
            /\.ics$/i.test(el.getAttribute("download") || ""),
          // ICS is also Industrial Control Systems (e.g. "ICS Advisory").
          // Only dedicated ICS export labels are calendar evidence; explicit
          // URL/MIME/download hints above remain authoritative.
          textHint:
            /\biCalendar\b/i.test(el.textContent || "") ||
            /^(?:(?:download|export|subscribe)(?:\s+(?:as|to))?\s+)?ICS(?:\s+(?:file|feed|calendar|format))?$/i.test(
              (el.textContent || "").trim(),
            ),
        })),
      };
    });
    if (discovered.calendarText) addCandidates(page.url(), true);
    for (const link of discovered.links)
      addCandidates(link.url, link.explicit, link.textHint);
    if (!candidates.size)
      return { status: "noresults", output: "No calendar feed or ICS invitation" };
    temporary = await fs.promises.mkdtemp(
      path.join(os.tmpdir(), "abx-calendar-"),
    );
    let restricted = false;
    const downloads = [],
      events = [],
      names = [];
    for (const [index, [candidate, explicit]] of [...candidates].entries()) {
      const filePath = path.join(temporary, `${index}.ics`);
      let response;
      try {
        response = await downloadBrowserResource({
          cdpSession,
          url: candidate,
          outputPath: filePath,
          timeoutMs: remaining(),
        });
      } catch (error) {
        // A private feed can appear alongside public invitations.
        if (/HTTP (401|403)\b/.test(error.message)) {
          restricted = true;
          continue;
        }
        throw error;
      }
      const data = await fs.promises.readFile(filePath, "utf8");
      if (!/^\s*BEGIN:VCALENDAR\b/.test(data)) {
        const contentType = Object.entries(response.headers).find(
          ([name]) => name.toLowerCase() === "content-type",
        )?.[1];
        // Link text alone is ambiguous (e.g. Industrial Control Systems).
        // Still download real text-only calendar links, but ignore HTML pages.
        if (
          !explicit &&
          /^(?:text\/html|application\/xhtml\+xml)(?:;|$)/i.test(
            contentType || "",
          )
        )
          continue;
        throw Error("Calendar URL did not return an ICS calendar");
      }
      const component = new ICAL.Component(
        ICAL.parse(data.replace(/^\uFEFF/, "")),
      );
      if (component.name !== "vcalendar")
        throw Error("Downloaded file is not a calendar");
      const components = component.getAllSubcomponents("vevent");
      const basename = new URL(candidate).pathname.split("/").at(-1);
      const feedName = /\.(?:ics|ical|ifb)$/i.test(basename || "")
        ? decodeURIComponent(basename)
            .replace(/\.(?:ics|ical|ifb)$/i, "")
            .replace(/[-_]+/g, " ")
        : "";
      const name =
        component.getFirstPropertyValue("x-wr-calname") ||
        component.getFirstPropertyValue("name") ||
        (components.length === 1 &&
          components[0].getFirstPropertyValue("summary")) ||
        feedName ||
        `Calendar ${index + 1}`;
      names.push(String(name));
      for (const event of components) {
        const start = event.getFirstPropertyValue("dtstart");
        const end = event.getFirstPropertyValue("dtend");
        events.push({
          summary: String(
            event.getFirstPropertyValue("summary") || "Untitled event",
          ),
          start: start?.toString() || "",
          end: end?.toString() || "",
          all_day: Boolean(start?.isDate),
          timezone: start?.zone?.tzid || "",
          location: String(event.getFirstPropertyValue("location") || ""),
          status: String(event.getFirstPropertyValue("status") || ""),
        });
      }
      downloads.push({
        filePath,
        suggestedFilename:
          String(name)
            // oxlint-disable-next-line no-control-regex -- Strip control bytes from filenames.
            .replace(/[\\/\x00-\x1f]/g, "_")
            .slice(0, 120) + ".ics",
      });
    }
    if (!downloads.length)
      return {
        status: "noresults",
        output: restricted
          ? "Calendar access requires an authorized persona"
          : "No calendar feed or ICS invitation",
      };
    const output = path.join(snapshot, "calendar");
    const title =
      names.length === 1 ? names[0] : discovered.title || "Saved calendars";
    const manifest = await saveDownloads(output, title, downloads, {
      timeoutMs: remaining(),
    });
    manifest.event_count = events.length;
    manifest.events = events.sort((a, b) => a.start.localeCompare(b.start));
    // Copy the viewer bytes without libuv's ownership-preserving fchown.
    for (const [source, target] of [["ical.cjs", "ical.js"], ["LICENSE", "ICAL-LICENSE.txt"]]) {
      writeFileAtomic(path.join(output, target), await fs.promises.readFile(path.join(__dirname, "vendor", source)));
    }
    writeFileAtomic(
      path.join(output, "downloads.json"),
      JSON.stringify(manifest, null, 2),
    );
  } finally {
    try {
      if (temporary)
        await fs.promises.rm(temporary, { recursive: true, force: true });
    } finally {
      await browser.disconnect();
    }
  }
  return { status: "succeeded", output: "calendar/downloads.json" };
}
// Cleanup can fail even on a page without a calendar. Report only its final result.
main().then(({ status, output }) => result(status, output)).catch((error) => {
  result("failed", error.message);
  process.exitCode = 1;
});
