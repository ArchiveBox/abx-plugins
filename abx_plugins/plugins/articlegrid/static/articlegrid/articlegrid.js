async function metadata(url) {
    if (!url) return null;
    try {
        const response = await fetch(url, {mode: 'same-origin'});
        return response.ok ? await response.json() : null;
    } catch {
        // Missing or malformed optional metadata leaves the capture date intact.
        return null;
    }
}

function byline(value) {
    // Repeated article:author tags can be profile links rather than names.
    return [value].flat().map(author => author?.name ?? author)
        .filter(name => typeof name === 'string' && !/^https?:\/\//i.test(name.trim()))
        .map(name => name.trim()).filter(Boolean).join(', ');
}

function publicationDate(...values) {
    // Keep the publisher's calendar date even across time zone boundaries.
    for (const value of values.flat()) {
        if (typeof value !== 'string') continue;
        const date = value.trim().match(/^\d{4}-\d{2}-\d{2}(?=$|T|\s)/)?.[0];
        if (date && Number.isFinite(Date.parse(date)) && new Date(date).toISOString().startsWith(date)) return date;
    }
}

function showPreview(card, seo) {
    const image = card.querySelector('.article-cover');
    const frame = card.querySelector('.card-thumbnail iframe');
    if (!frame || !seo) return;
    const description = [seo.description, seo['og:description'], seo['twitter:description']]
        .flat().find(text => typeof text === 'string' && text.trim());
    const preview = frame.parentElement;
    if (description) preview.dataset.description = description.trim();
    // Follow the SEO extractor's image preference. Resolve relative paths
    // against the original page, never against the admin origin.
    const sources = [seo['og:image:secure_url'], seo['og:image'], seo['og:image:url'],
        seo['twitter:image'], seo['twitter:image:src'], seo.image].flat();
    const articleCover = [];
    for (const src of sources) {
        if (typeof src !== 'string' || !src.trim()) continue;
        try { articleCover.push(new URL(src, card.querySelector('.card-url').href).href); }
        catch { /* Ignore invalid optional metadata. */ }
    }
    if (!description && !(image && articleCover.length)) return;
    const compare = () => {
        if (!frame.contentWindow) return;
        // A private reply port ties the result to this particular thumbnail.
        const {port1, port2} = new MessageChannel();
        port1.onmessage = event => {
            delete preview.dataset.description;
            if (image && event.data === true) image.hidden = true;
            if (event.data !== 'ready') port1.close();
        };
        frame.contentWindow.postMessage({articleCover}, new URL(frame.src).origin, [port2]);
    };
    // Lazy cards and SEO metadata can finish in either order.
    frame.addEventListener('load', compare, {once: true});
    compare();
}

async function showMetadata(element) {
    const seo = await metadata(element.dataset.seo);
    const card = element.closest('.card');
    if (!card) return;
    showPreview(card, seo);
    let author = byline(seo?.author) || byline(seo?.['article:author']);
    let published = publicationDate(seo?.['article:published_time'], seo?.datePublished, seo?.pubdate, seo?.citation_publication_date);
    if ((!author || !published) && element.dataset.jsonld) {
        const entries = await metadata(element.dataset.jsonld);
        // A page and its article can share a graph. Prefer the actual
        // byline and publication time over the enclosing page's metadata.
        const nodes = [entries].flat().flatMap(entry => entry?.['@graph'] ?? entry);
        const article = nodes.find(entry => /Article|BlogPosting/i.test(entry?.['@type']))
            ?? nodes.find(entry => entry?.['@type'] === 'WebPage');
        author ||= byline(article?.author);
        published ||= publicationDate(article?.datePublished);
    }
    author ||= byline(seo?.citation_author) || byline(seo?.['twitter:creator']);
    published ||= publicationDate(seo?.date);
    if (author) element.textContent = element.title = author;
    const date = card.querySelector('.snapshot-created-at__date');
    if (date && published) date.textContent = published;
}

// Both initial and streamed cards can span many pages of archived sidecars.
// Only fetch files as their corresponding cards approach the viewport.
const visible = new IntersectionObserver(entries => {
    for (const {target, isIntersecting} of entries) {
        if (!isIntersecting) continue;
        visible.unobserve(target);
        showMetadata(target);
    }
}, {rootMargin: '300px'});

customElements.define('abx-article-author', class extends HTMLElement {
    connectedCallback() {
        if (this.dataset.seo || this.dataset.jsonld) visible.observe(this);
    }
    disconnectedCallback() {
        visible.unobserve(this);
    }
});
