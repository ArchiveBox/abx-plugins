#!/usr/bin/env -S abxpkg run --script --deps-from=../chrome/config.json:required_binaries node
// /// script
// ///
const { loadConfig, emitArchiveResultRecord } = require("../base/utils.js");
const { capture } = require("../jsonld/social.js");

const matches = (url) =>
  /^(?:[\w-]+\.)*pinterest\.(com|ca|fr|de|es|it|ch|jp|pt|se|at|co\.uk|com\.au|com\.mx|com\.br)$/.test(
    url.hostname,
  ) && /^\/pin\/(?:[^/]+--)?\d+\/?$/.test(url.pathname);
async function extract(page, url, entries, seo) {
  const pin = entries.find(
    ({ node }) =>
      node["@type"] === "SocialMediaPosting" &&
      (node.headline || node.articleBody),
  );
  const supplement = await page.evaluate(() => {
    const meta = (key) =>
      document.querySelector('meta[property="og:' + key + '"]')?.content;
    const comment = [
      ...document.querySelectorAll(
        '[data-test-id="comment"],[data-test-id="comment-item"]',
      ),
    ]
      .map((el) => ({ "@type": "Comment", text: el.innerText.trim() }))
      .filter((item) => item.text);
    return {
      comment,
      valid:
        meta("type") === "pinterestapp:pin" &&
        !!meta("image") &&
        !!meta("title"),
    };
  });
  if (!pin && !(supplement.valid && seo?.name && seo.image))
    return null;
  // The Pin can be a Recipe or Product with a social preview. Keep that
  // original schema intact and use the saved Open Graph fields in this case.
  const result = {
    "@type": "SocialMediaPosting",
    ...(pin ? {isBasedOn:pin.pointer} : {
      headline:seo.name, articleBody:seo.description,
      image:seo.image?.url || seo.image,
      sharedContent:seo.relatedLink ? {url:seo.relatedLink} : undefined,
    }),
  };
  if (!pin?.node.comment && supplement.comment.length)
    result.comment = supplement.comment;
  return result;
}

capture("pinterest", loadConfig(), matches, extract).catch((error) => {
  emitArchiveResultRecord("failed", error.message);
  process.exitCode = 1;
});
