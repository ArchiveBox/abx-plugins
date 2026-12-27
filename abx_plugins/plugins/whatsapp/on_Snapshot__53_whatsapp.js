#!/usr/bin/env -S abxpkg run --script --deps-from=../chrome/config.json:required_binaries node
// /// script
// ///
const { loadConfig, emitArchiveResultRecord } = require("../base/utils.js");
const { capture } = require("../jsonld/social.js");

const matches = (url) =>
  ["www.whatsapp.com", "whatsapp.com"].includes(url.hostname) &&
  /^\/channel\/[\w-]+\/\d+\/?$/.test(url.pathname);
async function extract(page, url, entries) {
  const post = entries.find(
    ({ node }) =>
      node["@type"] === "SocialMediaPosting" &&
      node.articleBody &&
      node.url === url.href,
  );
  if (post) return { "@type": "SocialMediaPosting", isBasedOn: post.pointer };
  return page.evaluate(() => {
    // The public preview can show the latest channel posts for an older
    // permalink. Never assign the requested ID to an unrelated update.
    const rows = [
      ...document.querySelectorAll(
        '[data-testid="wa_channel_invite_page"] ._aruu',
      ),
    ];
    const posts = [];
    for (const row of rows) {
      const articleBody = row.querySelector("._aruz")?.innerText.trim();
      if (!articleBody) continue;
      const reactions = row.querySelector("._artc");
      const interactionStatistic = reactions && {
        "@type": "InteractionCounter",
        interactionType: "https://schema.org/ReactAction",
        description: [...reactions.children]
          .map((e) => e.textContent)
          .join(" "),
      };
      posts.push({
        "@type": "SocialMediaPosting",
        articleBody,
        datePublished: row.querySelector("._artb")?.textContent,
        interactionStatistic,
      });
    }
    if (!posts.length) return null;
    return { "@type": "ItemList", itemListElement: posts };
  });
}

capture("whatsapp", loadConfig(), matches, extract).catch((error) => {
  emitArchiveResultRecord("failed", error.message);
  process.exitCode = 1;
});
