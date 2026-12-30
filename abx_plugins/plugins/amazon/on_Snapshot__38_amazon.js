#!/usr/bin/env -S abxpkg run --script --deps-from=../chrome/config.json:required_binaries node
// /// script
// ///
const fs = require("fs");
const path = require("path");
const {
  loadConfig,
  parseArgs,
  emitArchiveResultRecord,
  writeFileAtomic,
} = require("../base/utils.js");
const {
  connectToPage,
  readNavigatedUrls,
} = require("../chrome/chrome_utils.js");
const { urls } = require("./config.json");

function matches(value) {
  if (!URL.canParse(value)) return false;
  const { protocol, hostname } = new URL(value);
  return (
    protocol === "https:" &&
    urls.some((pattern) => ("." + hostname).endsWith(new URL(pattern).hostname.slice(1)))
  );
}

// Run alongside the other metadata readers, before subsequent hooks can
// change the tab and discard the loaded search results.
function extract() {
  const text = (selector, root = document) =>
    root.querySelector(selector)?.textContent?.trim() || undefined;
  const number = (value) =>
    Number(value?.match(/\d+(?:[.,]\d+)?/)?.[0]?.replace(",", ".")) ||
    undefined;
  // Amazon can display a buyer's currency on any storefront. Prefer an
  // explicit code and use the host only to disambiguate a bare dollar sign.
  function money(label) {
    const cleaned = label
      ?.normalize("NFKC")
      .replace(/[\s\u200e\u200f\u061c]/g, "")
      .replace(/[٠-٩]/g, (c) => String(c.charCodeAt(0) - 1632))
      .replace(/٫/g, ".")
      .replace(/٬/g, ",");
    const parts = cleaned?.match(/^([^\d]*)(\d+(?:[.,]\d+)*)([^\d]*)$/);
    if (!parts) return {};
    const symbol = parts[1] || parts[3];
    const region = location.hostname.split("amazon.").pop();
    const dollars = {
      com: "USD",
      ca: "CAD",
      "com.mx": "MXN",
      "com.au": "AUD",
      sg: "SGD",
    };
    const priceCurrency = /^[A-Z]{3}$/.test(symbol)
      ? symbol
      : {
          "£": "GBP",
          "€": "EUR",
          "₹": "INR",
          "¥": "JPY",
          "￥": "JPY",
          $: dollars[region],
          R$: "BRL",
          US$: "USD",
          CA$: "CAD",
          CDN$: "CAD",
          A$: "AUD",
          MX$: "MXN",
          S$: "SGD",
          kr: "SEK",
          zł: "PLN",
          TL: "TRY",
          "₺": "TRY",
          R: "ZAR",
          "د.إ.": "AED",
          "ر.س.": "SAR",
          "ج.م.": "EGP",
        }[symbol];
    if (typeof priceCurrency !== "string") return {};
    // A final separator followed by three digits is a grouping mark in
    // these currencies. Preserve cents and handle Indian digit grouping.
    const decimal = parts[2].match(/[.,](\d{1,2})$/);
    const whole = decimal ? parts[2].slice(0, decimal.index) : parts[2];
    if (!/^(?:\d+|\d{1,3}(?:[.,]\d{3})+|\d{1,2}(?:,\d{2})*,\d{3})$/.test(whole))
      return {};
    return {
      price: whole.replace(/[.,]/g, "") + (decimal ? "." + decimal[1] : ""),
      priceCurrency,
    };
  }
  const canonical =
    document.querySelector("link[rel=canonical]")?.href || location.href;
  const asin =
    location.pathname.match(
      /\/(?:dp|gp\/product|product-reviews)\/([A-Z0-9]{10})(?:\/|$)/i
    )?.[1] || document.querySelector("input#ASIN")?.value;
  const url = asin ? location.origin + "/dp/" + asin : canonical;
  const name = text(
    "#productTitle, #ebooksProductTitle, #item_name, [data-hook=product-link]"
  );
  const product =
    name && asin && /^[A-Z0-9]{10}$/.test(asin)
      ? {
          "@type": "Product",
          "@id": url,
          url,
          name,
          asin,
          sku: asin,
          description: text(
            "#bookDescription_feature_div span, #productDescription, #feature-bullets ul"
          ),
          image: document.querySelector(
            "#landingImage, #ebooksImgBlkFront, #imgBlkFront"
          )?.src,
        }
      : null;
  if (product) {
    const attributes = new Map();
    for (const item of document.querySelectorAll(
      "#detailBullets_feature_div li"
    )) {
      const [key, value] = item.textContent
        .replace(/[\u200e\u200f]/g, "")
        .split(/\s*:\s*/, 2);
      if (key && value) attributes.set(key.trim(), value.trim());
    }
    const isbn = attributes.get("ISBN-13") || attributes.get("ISBN-10");
    if (isbn) {
      product["@type"] = ["Product", "Book"];
      product.isbn = isbn.replace(/[-\s]/g, "");
      product.inLanguage = attributes.get("Language");
      const publisher = attributes.get("Publisher");
      if (publisher)
        product.publisher = { "@type": "Organization", name: publisher };
      for (const byline of document.querySelectorAll("#bylineInfo .author")) {
        const person = text("a", byline);
        if (!person) continue;
        const role = /illustrator/i.test(byline.textContent)
          ? "illustrator"
          : /author/i.test(byline.textContent)
          ? "author"
          : "contributor";
        (product[role] ??= []).push({ "@type": "Person", name: person });
      }
    }
    const brand = text(
      ".po-brand td:last-child, #bylineInfo_feature_div a#bylineInfo"
    );
    if (!isbn && brand)
      product.brand = {
        "@type": "Brand",
        name: brand.replace(/^Visit the |^Brand:\s*| Store$/gi, ""),
      };
    const rating = number(
      text("#acrPopover .a-icon-alt, [data-hook=rating-out-of-text]")
    );
    const count = Number(
      text("#acrCustomerReviewText, [data-hook=total-review-count]")?.replace(
        /\D/g,
        ""
      )
    );
    if (rating && rating <= 5 && count > 0)
      product.aggregateRating = {
        "@type": "AggregateRating",
        ratingValue: rating,
        bestRating: 5,
        ratingCount: count,
      };
    // Prefer machine-readable prices. Currency symbols alone can be ambiguous.
    const price = document.querySelector(
      'input[name="priceValue"], #twister-plus-price-data-price'
    )?.value;
    const currency = document.querySelector(
      'input[name="currencyCode"], #twister-plus-price-data-price-unit'
    )?.value;
    const label = text(
      "#corePrice_feature_div .a-price .a-offscreen, #corePriceDisplay_desktop_feature_div .a-price .a-offscreen, #priceblock_ourprice"
    );
    if (label || price) {
      const offer = { "@type": "Offer", url, name: label || price };
      if (/^\d+(\.\d+)?$/.test(price) && /^[A-Z]{3}$/.test(currency))
        Object.assign(offer, { price, priceCurrency: currency });
      else Object.assign(offer, money(label));
      if (document.querySelector("#add-to-cart-button:not(:disabled)"))
        offer.availability = "https://schema.org/InStock";
      product.offers = offer;
    }
    const details = [
      ...document.querySelectorAll(
        "#productDetails_techSpec_section_1 tr, #productDetails_detailBullets_sections1 tr, #productOverview_feature_div tr"
      ),
    ]
      .map((row) => ({
        "@type": "PropertyValue",
        name: text("th,td:first-child", row),
        value: text("td:last-child", row),
      }))
      .filter(
        (field) => field.name && field.value && field.name !== field.value
      );
    if (details.length) product.additionalProperty = details;
  }
  const reviews = [];
  const seen = new Set();
  for (const row of document.querySelectorAll(
    '[data-hook="review"], .review[id^="customer_review-"]'
  )) {
    const body = text(
      '[data-hook="review-body"],[data-hook="reviewRichContentContainer"],.review-text',
      row
    );
    if (!body || seen.has(row.id || body)) continue;
    seen.add(row.id || body);
    const author = text(".a-profile-name", row);
    const rating = number(
      text(
        '[data-hook="review-star-rating"] .a-icon-alt,[data-hook="cmps-review-star-rating"] .a-icon-alt',
        row
      )
    );
    const id = row.id?.match(/(?:^|_)(R[A-Z0-9]{8,})$/)?.[1];
    const date = text('[data-hook="review-date"]', row)?.match(
      /\b(?:\d{1,2} [A-Za-z]+ \d{4}|[A-Za-z]+ \d{1,2}, \d{4})$/
    )?.[0];
    const link =
      row
        .querySelector('a[href*="/customer-reviews/"]')
        ?.href?.split(/[?#]/)[0] ||
      (id ? location.origin + "/gp/customer-reviews/" + id : undefined);
    reviews.push({
      "@type": "Review",
      "@id": link || (row.id ? url + "#" + row.id : undefined),
      url: link,
      datePublished:
        date && Number.isFinite(Date.parse(date + " UTC"))
          ? new Date(date + " UTC").toISOString().slice(0, 10)
          : undefined,
      headline: text(
        '[data-hook="review-title"] span:last-child,[data-hook="reviewTitle"]',
        row
      ),
      reviewBody: body,
      itemReviewed: asin ? { "@type": "Product", "@id": url, name } : undefined,
      author: author ? { "@type": "Person", name: author } : undefined,
      reviewRating:
        rating && rating <= 5
          ? { "@type": "Rating", ratingValue: rating, bestRating: 5 }
          : undefined,
    });
  }
  if (product && reviews.length)
    product.review = reviews
      .filter((r) => r["@id"])
      .map((r) => ({ "@id": r["@id"] }));
  const breadcrumbs = [
    ...document.querySelectorAll("#wayfinding-breadcrumbs_feature_div a"),
  ].map((a, i) => ({
    "@type": "ListItem",
    position: i + 1,
    name: a.textContent.trim(),
    item: a.href,
  }));
  const items = [];
  // Use only the list itself. Recommendation carousels elsewhere on Amazon
  // also have ASINs and would silently add unrelated products.
  const wishlist = /\/(?:hz\/|gp\/registry\/)?wishlist(?:\/|$)/i.test(
    location.pathname
  );
  const cards = wishlist
    ? '#g-items li[data-itemid], #g-items li[id^="item_"], [data-itemid][data-asin], [data-testid="wishlist-item"]'
    : '[data-component-type="s-search-result"][data-asin]';
  const visited = new Set();
  for (const card of document.querySelectorAll(cards)) {
    const anchor = card.querySelector(
      'a[id^="itemName_"],a[href*="/dp/"],a[href*="/gp/product/"]'
    );
    const title =
      text('h2, [id^="itemName_"], [data-testid="item-title"]', card) ||
      anchor?.title ||
      anchor?.textContent.trim();
    const id =
      card.dataset.asin ||
      anchor?.href.match(
        /\/(?:dp|gp\/product)\/([A-Z0-9]{10})(?:\/|[?#]|$)/i
      )?.[1];
    if (!title || !/^[A-Z0-9]{10}$/.test(id) || visited.has(id)) continue;
    visited.add(id);
    const href = location.origin + "/dp/" + id;
    const item = {
      "@type": "Product",
      "@id": href,
      name: title,
      asin: id,
      sku: id,
      url: href,
      image: card.querySelector(
        '.s-image,[id^="itemImage_"] img,img[src*="images/I/"]'
      )?.src,
    };
    // The parent also contains a second, visually formatted copy of the same price.
    const label =
      text(".a-price:not(.a-text-price) .a-offscreen", card) ||
      text('[id^="itemPrice_"], .a-color-price', card);
    if (label) {
      item.offers = {
        "@type": "Offer",
        url: href,
        name: label,
        ...money(label),
      };
    }
    const rating = number(
      text(
        ".a-icon-star-mini .a-icon-alt,.a-icon-star-small .a-icon-alt,.a-icon-star .a-icon-alt",
        card
      )
    );
    if (rating && rating <= 5)
      item.aggregateRating = {
        "@type": "AggregateRating",
        ratingValue: rating,
        bestRating: 5,
      };
    items.push({ "@type": "ListItem", position: items.length + 1, item });
  }
  // Report what Chrome actually received. A verification page is never
  // evidence that the requested search or list is empty.
  const blocked = document.querySelector(
    'form[action*="/checkpoint/validate"],form[action*="validateCaptcha"]'
  )
    ? "Amazon requires human verification"
    : /^503\b/.test(document.title) || document.querySelector('a[href*="ref=cs_503_"]')
    ? "Amazon returned a service unavailable page"
    : undefined;
  return { product, reviews, breadcrumbs, items, blocked };
}

async function main() {
  const config = loadConfig(null, { hydrateUserAgent: false });
  if (!config.AMAZON_ENABLED)
    return emitArchiveResultRecord("skipped", "AMAZON_ENABLED=False");
  const root = path.resolve(config.SNAP_DIR || ".");
  const chromeSessionDir = path.join(root, "chrome");
  const targets = readNavigatedUrls(chromeSessionDir) || [parseArgs().url];
  if (!targets.some(matches))
    return emitArchiveResultRecord("skipped", "No matching amazon URL");
  const { browser, page } = await connectToPage({
    chromeSessionDir,
    timeoutMs: config.TIMEOUT * 1000,
    waitForNavigationComplete: true,
    networkEnabled: false,
  });
  try {
    if (!matches(page.url()))
      return emitArchiveResultRecord("noresults", "No Amazon page");
    const {
      product,
      reviews,
      breadcrumbs,
      items,
      blocked,
    } = await page.evaluate(extract);
    const dir = path.join(root, "amazon");
    fs.mkdirSync(dir, { recursive: true });
    // Only the loaded page contributes records. Never follow links to more
    // reviews, shopping carts or personalized recommendation endpoints.
    const outputs = {
      Product: product,
      // Keep reviews discoverable by type even on a page with an ordered product list.
      Review: reviews.length && { "@graph": reviews },
      ItemList: items.length && {
        "@type": "ItemList",
        numberOfItems: items.length,
        itemListElement: items,
      },
      BreadcrumbList: breadcrumbs.length && {
        "@type": "BreadcrumbList",
        itemListElement: breadcrumbs,
      },
    };
    let primary;
    for (const [name, node] of Object.entries(outputs)) {
      const filename = name + ".jsonld";
      if (!node) continue;
      writeFileAtomic(
        path.join(dir, filename),
        JSON.stringify({ "@context": "https://schema.org", ...node })
      );
      primary ??= "amazon/" + filename;
    }
    if (blocked && !primary) {
      emitArchiveResultRecord("failed", blocked);
      process.exitCode = 1;
      return;
    }
    if (!primary)
      return emitArchiveResultRecord("noresults", "No products or reviews");
    // A blocked or interrupted capture must leave the previous files available.
    for (const [name, node] of Object.entries(outputs)) {
      if (!node) fs.rmSync(path.join(dir, name + ".jsonld"), { force: true });
    }
    return emitArchiveResultRecord("succeeded", primary);
  } finally {
    await browser.disconnect();
  }
}

main().catch((error) => {
  emitArchiveResultRecord("failed", error.message);
  process.exitCode = 1;
});
