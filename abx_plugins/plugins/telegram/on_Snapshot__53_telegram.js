#!/usr/bin/env -S abxpkg run --script --deps-from=../chrome/config.json:required_binaries node
// /// script
// ///
const { loadConfig, emitArchiveResultRecord } = require("../base/utils.js");
const { capture } = require("../jsonld/social.js");

const postPath = /^\/(?:s\/)?([\w]{3,32})\/(?:\d+\/)?(\d+)\/?$/;
const matches = (url) =>
  [
    "t.me",
    "www.t.me",
    "telegram.me",
    "www.telegram.me",
    "telegram.dog",
  ].includes(url.hostname) && postPath.test(url.pathname);
async function extract(page, url, entries, seo) {
  const [, channel, number] = url.pathname.match(postPath);
  const id = channel + "/" + number;
  let post;
  const comments = [];
  // The full message lives in a cross-origin widget on ordinary links and
  // in the exact data-post row among neighbouring messages on /s/ pages.
  for (const frame of page.frames()) {
    if (frame !== page.mainFrame() && !frame.url().startsWith('https://t.me/'))
      continue;
    const result = await frame.evaluate((id) => {
      const row = document.querySelector(
        '.tgme_widget_message[data-post="' + id + '" i]',
      );
      const read = (el, selector) =>
        el.querySelector(selector)?.innerText.trim();
      const message = (el) => ({
        url: el.querySelector(".tgme_widget_message_date")?.href,
        author: read(el, ".tgme_widget_message_owner_name"),
        datePublished: el.querySelector("time")?.dateTime,
        articleBody: read(el, ".tgme_widget_message_text"),
      });
      if (!row) {
        // Discussion widgets can contain messages from other channels.
        const parent = location.pathname.split("/").filter(Boolean).join("/");
        if (parent.toLowerCase() !== id.toLowerCase()) return {};
        return {
          comments: [
            ...document.querySelectorAll(
              ".tgme_post_discussion .tgme_widget_message",
            ),
          ].map((el) => ({ "@type": "Comment", ...message(el) })),
        };
      }
      const item = { "@type": "SocialMediaPosting", ...message(row) };
      const views = read(row, ".tgme_widget_message_views");
      if (views)
        item.interactionStatistic = {
          "@type": "InteractionCounter",
          interactionType: "https://schema.org/ViewAction",
          description: views,
        };
      item.sharedContent = [
        ...row.querySelectorAll(
          ".tgme_widget_message_text a[href], .tgme_widget_message_link_preview[href]",
        ),
      ].map((link) => ({
        "@type": "WebPage",
        url: link.href,
        name: link.innerText.trim(),
      }));
      const photo = row.querySelector(".tgme_widget_message_photo_wrap")?.style
        .backgroundImage;
      if (photo) item.image = photo.slice(5, -2);
      const video = row.querySelector("video[src], video source[src]")?.src;
      if (video?.startsWith("https://"))
        item.video = { "@type": "VideoObject", contentUrl: video };
      return { item };
    }, id);
    if (result.item) post = result.item;
    if (result.comments) comments.push(...result.comments);
  }
  if (!post?.articleBody && !post?.image && !post?.video && !post?.sharedContent.length) {
    // Require an explicit post identifier as well as a message preview.
    // Login pages, private links and channel bios must not create cards.
    if (url.pathname.startsWith("/s/")) return null;
    const valid = await page.evaluate(
      (id) =>
        !!document.querySelector('[data-telegram-post="' + id + '" i]') &&
        !!document.querySelector('meta[property="og:description"]')?.content,
      id,
    );
    if (!valid || !seo?.["og:description"]) return null;
    post = { "@type": "SocialMediaPosting", isBasedOn: "../seo/seo.json" };
  }
  // Only use OG as the message when its text matches this exact row.
  // For /s/ links it usually describes the channel instead.
  if (post.articleBody && post.articleBody === seo?.["og:description"]) {
    post.isBasedOn = "../seo/seo.json";
    delete post.articleBody;
  }
  if (
    (post.articleBody || post.isBasedOn) &&
    post.author &&
    post.author === seo?.["og:title"]
  ) {
    post.isBasedOn = "../seo/seo.json";
    delete post.author;
  }
  if (comments.length) post.comment = comments;
  return post;
}

capture("telegram", loadConfig(), matches, extract).catch((error) => {
  emitArchiveResultRecord("failed", error.message);
  process.exitCode = 1;
});
