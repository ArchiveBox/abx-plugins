#!/usr/bin/env -S abxpkg run --script --deps-from=../chrome/config.json:required_binaries node
// /// script
// ///
const { loadConfig, emitArchiveResultRecord } = require("../base/utils.js");
const { capture } = require("../jsonld/social.js");

// Disqus renders only part of the initial page. Its bootstrap data includes
// the rest of that page and the parent IDs even when a reply is collapsed.
function disqus(article) {
  const data = JSON.parse(
    document.getElementById("disqus-threadData").textContent,
  )?.response;
  const posts = new Map();
  for (const post of data?.posts || []) {
    if (
      !post.id ||
      post.isDeleted ||
      post.isSpam ||
      post.isDeletedByAuthor ||
      post.isApproved === false ||
      !post.raw_message?.trim()
    )
      continue;
    const url = article.split("#")[0] + "#comment-" + post.id;
    posts.set(String(post.id), {
      "@type": "Comment",
      "@id": url,
      url,
      author: post.author?.name,
      datePublished: post.createdAt,
      text: post.raw_message,
      upvoteCount: post.likes || undefined,
      downvoteCount: post.dislikes || undefined,
    });
  }
  const comment = [];
  // Resolve out-of-order replies without dropping orphans, or linking a
  // malformed thread back to itself.
  const depths = new Map(
    (data?.posts || []).map((p) => [String(p.id), p.depth]),
  );
  const seen = new Set();
  for (const post of data?.posts || []) {
    const item = posts.get(String(post.id));
    if (!item || seen.has(item)) continue;
    seen.add(item);
    const parent = posts.get(String(post.parent));
    if (parent && depths.get(String(post.parent)) < post.depth)
      (parent.comment ??= []).push(item);
    else comment.push(item);
  }
  return { comment, count: data?.thread?.posts };
}

function visibleComments(provider, article) {
  const selector =
    provider === "giscus"
      ? ".gsc-comment, .gsc-reply"
      : provider === "utterances"
        ? ".comment"
        : "li.comment[id], .wpd-comment[id], li.wp-block-comment[id]";
  const comment = [];
  const parents = new Map();
  for (const row of document.querySelectorAll(selector)) {
    // Restrict each field to its own comment. Deleted parents sometimes
    // contain only the next level of replies.
    const field = (css) => {
      const el = row.querySelector(css);
      return el?.closest(selector) === row ? el : null;
    };
    const body = field(
      provider === "utterances"
        ? ".markdown-body"
        : provider === "giscus"
          ? ".gsc-comment-content, .gsc-reply-content"
          : ".comment-content, .wpd-comment-text, .wp-block-comment-content",
    );
    const text = body?.textContent.trim();
    if (!text) continue;
    const author =
      field(
        ".comment-meta strong, .comment-author .fn, .wpd-comment-author, .wp-block-comment-author-name, .gsc-comment-author-avatar, a[href^='https://github.com/'].min-w-0",
      ) || field(".comment-author");
    const time = field("time");
    const link =
      field('a[href*="#issuecomment-"], a[href*="#discussioncomment-"]') ||
      time?.closest("a");
    // Utterances renders the empty Markdown editor as another comment.
    // Only published replies have an issue-comment permalink.
    if (provider === "utterances" && !link?.hash.startsWith("#issuecomment-"))
      continue;
    const url =
      link?.href || article.split("#")[0] + "#" + row.id.replace(/^li-/, "");
    const item = {
      "@type": "Comment",
      "@id": url,
      author: author?.textContent.trim(),
      url,
      datePublished: time?.dateTime,
      text,
    };
    const votes = Number(field(".gsc-upvote-button")?.textContent);
    if (votes) item.upvoteCount = votes;
    for (const button of row.querySelectorAll("button[reaction-count]")) {
      if (button.closest(selector) !== row) continue;
      const count = Number(button.getAttribute("reaction-count"));
      if (count)
        (item.interactionStatistic ??= []).push({
          "@type": "InteractionCounter",
          interactionType: "https://schema.org/ReactAction",
          name: button.textContent.trim(),
          userInteractionCount: count,
        });
    }
    if (link?.textContent && provider === "utterances") {
      const date = Date.parse(link.textContent.replace(/^on /, ""));
      if (Number.isFinite(date))
        item.datePublished = new Date(date).toISOString().slice(0, 10);
    }
    const parent = parents.get(row.parentElement.closest(selector));
    if (parent) (parent.comment ??= []).push(item);
    else comment.push(item);
    parents.set(row, item);
  }
  return { comment, count: parents.size };
}

async function extract(page, url, entries, seo) {
  // DOMContentLoaded only covers the main document. Widget scripts can
  // still be creating their iframe or navigating it away from about:blank.
  const widgets = await page.evaluate(() => ({
    disqus: !!document.querySelector(
      '#disqus_thread, script[src*=".disqus.com/embed.js"]',
    ),
    giscus: !!document.querySelector(
      'script[src^="https://giscus.app/client.js"]',
    ),
    // Utterances removes its script as soon as it inserts the iframe,
    // while the frame URL can still be about:blank.
    utterances: !!document.querySelector(
      'script[src^="https://utteranc.es/client.js"], iframe[src^="https://utteranc.es/utterances.html?"]',
    ),
  }));
  const frames = {
    disqus: /^https:\/\/disqus\.com\/embed\/comments\//,
    giscus: /^https:\/\/giscus\.app\/(?:[^/]+\/)?widget[?]/,
    utterances: /^https:\/\/utteranc\.es\/utterances\.html[?]/,
  };
  // Share the widget's existing budget between navigation and rendering.
  const deadline = performance.now() + 3000;
  const remaining = () => Math.max(1, deadline - performance.now());
  await Promise.all(
    Object.entries(frames).map(async ([provider, pattern]) => {
      if (!widgets[provider]) return;
      try {
        await page.waitForFrame((frame) => pattern.test(frame.url()), {
          timeout: remaining(),
        });
      } catch (error) {
        console.error(provider, error.message);
      }
    }),
  );
  const threads = await Promise.all(
    page.frames().map(async (frame) => {
      if (frame === page.mainFrame())
        return frame.evaluate(visibleComments, "wordpress", url.href);
      const provider = Object.keys(frames).find((key) =>
        frames[key].test(frame.url()),
      );
      if (!provider) return;
      const selector = {
        disqus: "#disqus-threadData",
        giscus: ".gsc-comment-content",
        utterances: '.comment-meta a[href*="#issuecomment-"]',
      }[provider];
      try {
        await frame.waitForSelector(selector, { timeout: remaining() });
        if (provider === "disqus")
          return await frame.evaluate(disqus, url.href);
        return await frame.evaluate(visibleComments, provider, url.href);
      } catch (error) {
        console.error(provider, error.message);
      }
    }),
  );
  const saved = threads.filter((t) => t?.comment.length);
  if (!saved.length) return;
  return {
    "@type": "SocialMediaPosting",
    "@id": url.href,
    url: url.href,
    headline: seo?.name || (await page.title()),
    author: seo?.author,
    articleBody:
      seo?.description ||
      (await page.evaluate(() => {
        // Some articles expose neither Open Graph nor a meta description.
        // Exclude discussion text even when the theme nests it in <article>.
        for (const p of document.querySelectorAll(
          ".entry-content p, .post-content p, article p, main p",
        )) {
          if (p.closest("#comments, .comment, .wpd-comment, .wp-block-comment"))
            continue;
          const text = p.textContent.trim();
          if (text.length > 40) return text.slice(0, 500);
        }
      })),
    datePublished: seo?.datePublished,
    commentCount: saved.reduce(
      (n, t) => n + (Number(t.count) || t.comment.length),
      0,
    ),
    comment: saved.flatMap((t) => t.comment),
  };
}

capture("comments", loadConfig(), () => true, extract).catch((error) => {
  emitArchiveResultRecord("failed", error.message);
  process.exitCode = 1;
});
