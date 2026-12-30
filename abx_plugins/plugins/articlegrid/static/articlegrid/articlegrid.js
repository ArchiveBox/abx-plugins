import {select,mediaPaths} from "../jsonld/records.js";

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

function showPreview(card, articles) {
    const image = card.querySelector('.article-cover');
    const frame = card.querySelector('.card-thumbnail iframe');
    if (!frame) return;
    const description = articles.map(a=>a.description).find(text => typeof text === 'string' && text.trim());
    const preview=frame.parentElement;
    if (description) preview.dataset.description=description.trim();
    const sources=articles.flatMap(a=>[a.image,a.thumbnailUrl].flat()).map(image=>image?.url || image);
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
    const card=element.closest('.card');
    if (!card) return;
    const files=JSON.parse(element.dataset.jsonld || "{}");
    const selected=await select(files,new Set(["Article","TechArticle","BlogPosting","ScholarlyArticle","NewsArticle","Report","WebPage"]));
    const page = new URL(card.querySelector('.card-url').href);
    page.hash = '';
    // Page graphs also describe linked articles. Only the current article
    // can supply the byline, publication date and cover for this card.
    const matched = [], unkeyed = [];
    for (const item of selected) {
        const {node} = item;
        const main = node.mainEntityOfPage;
        const target = node.url || (typeof main === 'string' ? main : main?.['@id'] || main?.url) || node['@id'];
        if (!target) {
            if (node.name || node.headline) unkeyed.push(item);
            continue;
        }
        try {
            const url = new URL(target, page);
            url.hash = '';
            if (url.href === page.href) matched.push(item);
        } catch { /* Ignore invalid optional metadata. */ }
    }
    const articles = (matched.length ? matched : unkeyed)
        .sort((a,b)=>Number(a.node["@type"]==="WebPage")-Number(b.node["@type"]==="WebPage"));
    // Only use an archived image linked by the article. Never request
    // third-party images from the library page.
    const image=card.querySelector(".article-cover");
    const cover=articles.flatMap(({path,node})=>mediaPaths(files,path,[node.image,node.thumbnailUrl].flat())).find(path=>/\.(png|webp|jpe?g|gif|avif)$/i.test(path));
    if (image && cover) {
        image.src=files[cover];
        image.hidden=false;
    }
    showPreview(card,articles.map(item=>item.node));
    const author=articles.map(({node,resolve})=>byline([node.author].flat().map(resolve))).find(Boolean);
    const published=publicationDate(...articles.map(({node})=>node.datePublished));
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
        if (this.dataset.jsonld) visible.observe(this);
    }
    disconnectedCallback() {
        visible.unobserve(this);
    }
});
