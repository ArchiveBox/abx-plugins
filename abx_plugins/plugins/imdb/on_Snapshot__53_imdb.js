#!/usr/bin/env -S abxpkg run --script --deps-from=../chrome/config.json:required_binaries node
// /// script
// ///
const { loadConfig, emitArchiveResultRecord } = require("../base/utils.js");
const { capture } = require("../jsonld/social.js");

const routes = new Map([
  ["imdb.com", /^\/title\/tt\d+\/?$/],
  ["rottentomatoes.com", /^\/(?:m|tv)\/[^/]+(?:\/s\d+(?:\/e\d+)?)?\/?$/],
  ["thetvdb.com", /^\/(?:series|movies)\/[^/]+(?:\/episodes\/\d+)?\/?$/],
  ["episodecalendar.com", /^\/(?:[a-z-]+\/)?show\/[^/]+(?:\/season\/\d+)?\/?$/],
]);
const host = (url) => url.hostname.replace(/^(www|m)\./, "");
const matches = (url) => routes.get(host(url))?.test(url.pathname);

async function extract(page, url, entries) {
  const types = ["Movie", "TVSeries", "TVEpisode", "TVSeason"];
  const entry = entries.find(
    ({ node }) =>
      [node["@type"]].flat().some((type) => types.includes(type)) && node.name,
  );
  const site = host(url);
  if (entry) {
    const record = { "@type": entry.node["@type"], isBasedOn: entry.pointer };
    // Search teasers in structured data can omit the visible synopsis.
    if (site === "rottentomatoes.com" || site === "imdb.com") {
      const synopsis = await page.evaluate((site) => {
        const selectors =
          site === "imdb.com"
            ? ['[data-testid="plot-xl"]', '[data-testid="plot-l"]']
            : ['[data-qa="synopsis-value"]'];
        for (const selector of selectors) {
          const text = document.querySelector(selector)?.textContent.trim();
          if (text) return text;
        }
      }, site);
      if (synopsis && synopsis !== entry.node.description)
        record.description = synopsis;
    }
    return record;
  }
  return page.evaluate((site) => {
    const text = (selector, root = document) =>
      root.querySelector(selector)?.textContent.trim().replace(/\s+/g, " ");
    if (site === "episodecalendar.com") {
      const name = text(".show_banner h1");
      const episode = [...document.querySelectorAll(".epic-list-episode")]
        .map((row) => ({
          "@type": "TVEpisode",
          name: text(".name", row),
          datePublished: text(".date strong", row),
          description:
            text(".overview .full", row) || text(".overview .short", row),
        }))
        .filter((item) => item.name);
      if (name && episode.length)
        return {
          "@type": "TVSeries",
          name,
          episode,
          genre: [
            ...document.querySelectorAll(".note-wrapper .col-24 strong"),
          ].map((x) => x.textContent.trim()),
        };
    }
    if (site === "thetvdb.com") {
      const name = text("h1.translated_title, #movie_title, #series_title");
      const description =
        text('.change_translation_text[data-language="eng"] p') ||
        text(".change_translation_text p");
      if (!name || !description) return null;
      const genre = [
        ...document.querySelectorAll('li a[href^="/genres/"]'),
      ].map((x) => x.textContent.trim());
      const entity = {
        "@type": location.pathname.startsWith("/movies/")
          ? "Movie"
          : location.pathname.includes("/episodes/")
            ? "TVEpisode"
            : "TVSeries",
        name,
        description,
        genre,
      };
      for (const label of document.querySelectorAll("li > strong")) {
        const value = text("span", label.parentElement);
        if (!value) continue;
        if (label.textContent.trim() === "Network")
          entity.productionCompany = value;
        if (label.textContent.trim() === "First Aired")
          entity.datePublished = value;
      }
      return entity;
    }
    return null;
  }, site);
}

capture("imdb", loadConfig(), matches, extract, {TVSeries:"tv-series.jsonld", TVEpisode:"tv-episode.jsonld", TVSeason:"tv-season.jsonld"}).catch((error) => {
  emitArchiveResultRecord("failed", error.message);
  process.exitCode = 1;
});
