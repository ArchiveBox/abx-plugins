import {el, link, body, dateLabel, attachments, replies} from '../jsonld/discussions.js';

function siteIcon(host, path) {
    // Choose the icon of the actual producer, including newly installed hooks.
    const name = path?.split("/")[0];
    const brand = name && document.querySelector('template[data-discussion-icon="'+CSS.escape(name)+'"]')?.content.firstElementChild;
    if (brand) return brand.cloneNode(true);
    const icon = el('span', 'abx-post-avatar', host.charAt(0).toUpperCase());
    icon.style.setProperty('--hue', [...host].reduce((x,c) => (x*31+c.charCodeAt(0))%360,0));
    icon.setAttribute('aria-hidden','true');
    return icon;
}

function render(template, row, files, multiple, root) {
    const article = template.cloneNode(true);
    const header = article.querySelector('.abx-post-byline');
    const site = header.querySelector('a');
    const original = site.href;
    const host = site.hostname.replace(/^(www|old)\./, '');
    site.textContent = host;
    if (row.url) site.href = link(row.url, original)?.href || original;
    site.title = site.href;
    // Keep the logo or initial until an archived image actually loads.
    const fallback = siteIcon(host,row.path);
    header.prepend(fallback);
    if (header.dataset.favicon) {
        const icon = new Image(22, 22);
        icon.alt = '';
        icon.onload = () => fallback.replaceWith(icon);
        icon.src = header.dataset.favicon;
    }
    const time = header.querySelector('time');
    if (row.author && row.author !== site.textContent) header.insertBefore(el('b', null, row.author), time);
    if (row.date) time.textContent = dateLabel(row.date);
    else if (row.url && row.url !== original && row.replies.length) time.remove();
    else time.title = 'Date added';
    const title = article.querySelector('.abx-post-title');
    if (row.path) {
        const fragment = row.path.split('/').map(encodeURIComponent).join('/');
        // A bare file path opens the source JSON instead of the saved thread.
        title.hash = fragment + '?previewer=discussions';
        article.querySelector('.abx-post-open').href = title.href;
    }
    const content = article.querySelector('.abx-post-content');
    const social = row["@type"].includes("SocialMediaPosting");
    if (row.title) title.textContent = row.title;
    if (typeof row.text === 'string' && row.text && !row.title && (social || multiple || row.replies.length || title.textContent.trim() === row.author || title.textContent.includes(row.text.slice(0, 32)))) title.remove();
    const panel = replies(row, original, root, files, true);
    const excerpt = row.html ? body(row, original).textContent : row.text;
    if (typeof excerpt === 'string' && excerpt.trim() && (!title.parentNode || excerpt.trim() !== title.textContent.trim())) {
        const summary = el(social || row.replies.length ? 'button' : 'a', 'abx-post-summary', excerpt.trim());
        if (summary instanceof HTMLButtonElement) {
            // The disclosure owns the state so either control can open or
            // close this level without disturbing an expanded descendant.
            summary.type = 'button';
            summary.setAttribute('aria-expanded', 'false');
            if (row.replies.length) {
                summary.onclick = () => { panel.open = !panel.open; };
                panel.addEventListener('toggle', () => summary.setAttribute('aria-expanded', String(panel.open)));
            } else summary.onclick = () => summary.setAttribute('aria-expanded', String(summary.getAttribute('aria-expanded') !== 'true'));
        } else summary.href = content.dataset.article || title.href;
        summary.dir = 'auto';
        content.append(summary);
    }
    article.append(attachments(row, original, root, files));
    if (panel) article.append(panel);
    return article;
}

const visible = new IntersectionObserver(entries => {
    for (const {target, isIntersecting} of entries) {
        if (!isIntersecting) continue;
        visible.unobserve(target);
        target.load();
    }
}, {rootMargin: '500px'});

customElements.define('abx-discussions', class extends HTMLElement {
    connectedCallback() {
        if (!this.loaded) visible.observe(this);
    }
    disconnectedCallback() {
        visible.unobserve(this);
        this.controller?.abort();
    }
    async load() {
        const controller = this.controller = new AbortController();
        const files = JSON.parse(this.dataset.files);
        const owner = this.querySelector('.action-select');
        const template = this.querySelector('article');
        try {
            const {discussions} = await import('../jsonld/posts.js');
            const rows = await discussions(files, controller.signal, template.querySelector('.abx-post-byline a').href);
            if (controller.signal.aborted) return;
            if (!rows.length) return;
            const items = rows.map(row => render(template, row, files, rows.length > 1, this.dataset.root));
            // Only the hidden Django checkbox is submitted. The library syncs
            // each visible checkbox, including those added after select-all.
            for (const item of items) item.querySelector('input').checked = owner.checked;
            template.replaceWith(...items);
            this.loaded = true;
        } catch (error) {
            if (!controller.signal.aborted) console.warn('Discussions', error);
        }
    }
});
