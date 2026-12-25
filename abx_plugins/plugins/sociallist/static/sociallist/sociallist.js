// Keep one copy of each installed icon in the view. Matching the original
// host also covers older captures without a dedicated network result.
const brands = new Map();
for (const template of document.querySelectorAll('template[data-social-domains]')) {
    const icon = template.content.querySelector('.abx-output-icon');
    if (icon) for (const domain of template.dataset.socialDomains.split(' ')) brands.set(domain, icon);
}

function siteIcon(host) {
    // Match whole labels, preferring weixin.qq.com over qq.com.
    for (let domain = host; domain.includes('.'); domain = domain.slice(domain.indexOf('.') + 1)) {
        const brand = brands.get(domain);
        if (brand) return brand.cloneNode(true);
    }
    const icon = el('span', 'abx-post-avatar', host === 'news.ycombinator.com' ? 'Y' : host.charAt(0).toUpperCase());
    icon.style.setProperty('--hue', [...host].reduce((x,c) => (x * 31 + c.charCodeAt(0)) % 360, 0));
    icon.setAttribute('aria-hidden', 'true');
    return icon;
}

function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text != null) node.textContent = text;
    return node;
}

function link(value, base, label) {
    try {
        const url = new URL(value, base);
        if (!['https:', 'http:'].includes(url.protocol)) return null;
        const a = el('a', null, label || url.hostname.replace(/^www\./, ''));
        a.href = url.href;
        a.target = '_blank';
        a.rel = 'noopener noreferrer';
        return a;
    } catch { return null; }
}

// Never mount captured markup in the admin. An inert template also avoids
// loading remote images while interpreting a forum's HTML and entities.
function body(row, url, root) {
    const text = el('div', 'abx-post-body');
    if (row.html) {
        const source = el('template');
        source.innerHTML = row.html;
        const copy = (node, parent) => {
            if (node.nodeType === Node.TEXT_NODE) return parent.append(node.data);
            if (['STYLE', 'SCRIPT', 'IFRAME', 'OBJECT', 'SVG', 'TEMPLATE'].includes(node.tagName)) return;
            // Responses keeps a host/path alias for each archived resource.
            // Use that alias only on the isolated snapshot origin. Never load
            // an image, tracking pixel or video from the original website.
            if (['IMG', 'VIDEO', 'SOURCE'].includes(node.tagName)) {
                const src = node.getAttribute('src');
                const saved = src && link(src, url);
                if (!saved || !root) return;
                const original = new URL(saved.href);
                const alias = 'responses/' + original.hostname + original.pathname;
                const media = mediaBox({[alias]: root.replace(/\/$/, '') + '/' + alias + '?raw=1'}, [alias]);
                if (media.childElementCount) parent.append(media);
                return;
            }
            let child;
            if (node.tagName === 'A') child = link(node.getAttribute('href'), url, ' ');
            if (['P', 'BR', 'EM', 'I', 'STRONG', 'B', 'BLOCKQUOTE', 'CODE', 'PRE', 'UL', 'OL', 'LI', 'DEL'].includes(node.tagName))
                child = el(node.tagName);
            if (child) parent.append(child);
            for (const item of node.childNodes) copy(item, child || parent);
        };
        for (const node of source.content.childNodes) copy(node, text);
    } else if (typeof row.text === 'string') {
        text.classList.add('plain');
        text.dir = 'auto';
        // Render blank lines between plain-text paragraphs as a single
        // break. Some providers insert several around each list item.
        for (const part of row.text.trim().replace(/\n(?:[ \t]*\r?\n)+/g, '\n').split(/(https?:\/\/[^\s<>]+)/g))
            text.append(/^https?:/.test(part) ? link(part, url, part) || part : part);
    }
    return text;
}

const number = new Intl.NumberFormat(undefined, {notation: 'compact', maximumFractionDigits: 1});
function votes(score) {
    if (score == null || !Number.isFinite(Number(score))) return null;
    const stat = el('span', 'abx-post-votes', number.format(score));
    stat.title = Number(score).toLocaleString() + (Number(score) === 1 ? ' vote' : ' votes');
    stat.setAttribute('aria-label', stat.title);
    return stat;
}

function stats(row, showVotes = true) {
    const bar = el('div', 'abx-post-stats');
    const score = showVotes && votes(row.score);
    if (score) bar.append(score);
    for (const [value, icon, label] of [[row.downvotes,'▼','downvotes'], [row.likes,'♥','likes'], [row.views,'','views']]) {
        if (value == null || !Number.isFinite(Number(value))) continue;
        const unit = Number(value) === 1 ? label.replace(/s$/, '') : label;
        const stat = el('span', null, (icon ? icon + ' ' : '') + number.format(value) + ' ' + unit);
        stat.title = Number(value).toLocaleString() + ' ' + unit;
        bar.append(stat);
    }
    for (const value of row.counters || []) if (value) bar.append(el('span', null, value));
    return bar;
}

function dateLabel(value) {
    if (!value) return '';
    if (/^\d{10,13}$/.test(value)) value = Number(value);
    const time = new Date(typeof value === 'number' && value < 1e12 ? value * 1000 : value);
    return Number.isNaN(time.getTime()) ? String(value) : time.toISOString().slice(0, 10);
}

export function replies(row, base, root, files, preview = false) {
    if (!row.replies.length) return null;
    const panel = el('details', 'abx-post-replies');
    // Render only the visible level. A single board can have thousands of
    // comments; closed descendants cost no DOM and initiate no requests.
    const pending = [...row.replies];
    let count = 0;
    while (pending.length) {
        const current = pending.pop();
        count++;
        for (const child of current.replies) pending.push(child);
    }
    const label = count.toLocaleString() + (count === 1 ? ' reply' : ' replies');
    const summary = el('summary');
    const score = preview && votes(row.score);
    if (score) summary.append(score);
    summary.append(el('span', 'abx-post-toggle', row.count > count ? label + ' saved · ' + Number(row.count).toLocaleString() + ' total' : label));
    if (preview) {
        // Preserve lazy expansion. Read one comment as plain text without
        // instantiating media or links for any of the collapsed replies.
        const first = row.replies[0];
        const snippet = el('span', 'abx-post-preview');
        snippet.setAttribute('aria-hidden', 'true');
        if (first.author) snippet.append(el('b', null, first.author + '  '));
        const excerpt = first.html ? body(first, base).textContent : first.text;
        if (typeof excerpt === 'string') snippet.append(excerpt.trim().slice(0, 240));
        if (snippet.textContent) summary.append(snippet);
    }
    panel.append(summary);
    panel.addEventListener('toggle', () => {
        if (!panel.open || panel.childElementCount > 1) return;
        const section = el('section');
        for (const reply of row.replies) {
            const item = el('div', 'abx-post-comment');
            if (reply.path === 'forumdl/forum.jsonl') item.classList.add('comment');
            const header = el('div', 'abx-post-byline');
            header.append(el('b', null, reply.author || '[deleted]'));
            if (reply.date) header.append(el('time', null, dateLabel(reply.date)));
            header.append(stats(reply));
            const source = reply.url && link(reply.url, base, '↗');
            if (source) {
                source.setAttribute('aria-label', 'Open original reply');
                header.append(source);
            }
            item.append(header, body(reply, base, root));
            const media = mediaBox(files, reply.media || []);
            if (media.childElementCount) item.append(media);
            const children = replies(reply, base, root, files);
            if (children) item.append(children);
            section.append(item);
        }
        panel.append(section);
    });
    return panel;
}

function mediaBox(files, paths) {
    const box = el('div', 'abx-post-media');
    const images = paths.filter(path => /\.(?:jpe?g|gif|png|webp|avif)$/i.test(path));
    const videos = paths.filter(path => /\.(?:mp4|webm|mov|m4v|mkv|ogv)$/i.test(path));
    const audios = paths.filter(path => /\.(?:mp3|m4a|aac|ogg|wav|opus|flac)$/i.test(path));
    for (const path of [...videos, ...audios]) {
        const video = videos.includes(path);
        const player = el(video ? 'video' : 'audio');
        player.controls = true;
        player.preload = 'none';
        player.playsInline = true;
        player.src = files[path];
        const i = images.findIndex(img => img.replace(/\.[^.]+$/, '') === path.replace(/\.[^.]+$/, ''));
        if (i >= 0 && video) player.poster = files[images.splice(i, 1)[0]];
        box.append(player);
    }
    for (const path of images) {
        const button = el('button');
        button.type = 'button';
        button.setAttribute('aria-label', 'Expand saved image');
        button.setAttribute('aria-expanded', 'false');
        const img = el('img');
        img.loading = 'lazy';
        img.alt = '';
        img.src = files[path];
        img.onerror = () => button.remove();
        button.append(img);
        button.onclick = () => {
            const open = button.classList.toggle('expanded');
            button.setAttribute('aria-expanded', String(open));
            button.setAttribute('aria-label', open ? 'Collapse saved image' : 'Expand saved image');
        };
        box.append(button);
    }
    return box;
}

function render(template, row, files, multiple, root) {
    const article = template.cloneNode(true);
    const header = article.querySelector('.abx-post-byline');
    const site = header.querySelector('a');
    const original = site.href;
    const host = site.hostname.replace(/^(www|old)\./, '');
    const channel = new URL(original).pathname.match(/^\/(r\/[^/]+|@[^/]+)\//);
    site.textContent = channel?.[1] || host;
    if (row.url) site.href = link(row.url, original)?.href || original;
    site.title = site.href;
    // Keep the logo or initial until an archived image actually loads.
    const threadIcon = row.path === 'comments/comments.json' && document.querySelector('template[data-social-comments]');
    const fallback = threadIcon?.content?.firstElementChild?.cloneNode(true) || siteIcon(host);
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
        title.hash = fragment;
        article.querySelector('.abx-post-open').href = title.href;
    }
    const content = article.querySelector('.abx-post-content');
    if (row.title) title.textContent = row.title;
    if (typeof row.text === 'string' && row.text && !row.title && (multiple || row.replies.length || title.textContent.trim() === row.author || title.textContent.includes(row.text.slice(0, 32)))) title.remove();
    // A summary is a single link, even when the original includes HTML
    // anchors or media. Prefer the reader, then the saved thread itself.
    const excerpt = row.html ? body(row, original).textContent : row.text;
    if (typeof excerpt === 'string' && excerpt.trim() && (!title.parentNode || excerpt.trim() !== title.textContent.trim())) {
        const summary = el('a', 'abx-post-summary', excerpt.trim());
        summary.href = content.dataset.article || title.href;
        summary.dir = 'auto';
        content.append(summary);
    }
    const media = mediaBox(files, row.media || []);
    if (media.childElementCount) article.append(media);
    const bar = stats(row, !row.replies.length);
    const comments = replies(row, original, root, files, true);
    if (row.link && row.link !== original) {
        const target = link(row.link, original);
        if (target) header.append(target);
    }
    if (!comments && row.count) bar.append(el('span', null, row.count + ' comments'));
    if (comments) {
        if (bar.childElementCount) comments.firstChild.prepend(bar);
        article.append(comments);
    } else if (bar.childElementCount) header.append(bar);
    return article;
}

const visible = new IntersectionObserver(entries => {
    for (const {target, isIntersecting} of entries) {
        if (!isIntersecting) continue;
        visible.unobserve(target);
        target.load();
    }
}, {rootMargin: '500px'});

customElements.define('abx-sociallist', class extends HTMLElement {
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
            const {loadPosts} = await import('./posts.js');
            const rows = await loadPosts(files, controller.signal, template.querySelector('.abx-post-byline a').href);
            if (controller.signal.aborted) return;
            const items = rows.map(row => render(template, row, files, rows.length > 1, this.dataset.root));
            // Only the hidden Django checkbox is submitted. The library syncs
            // each visible checkbox, including those added after select-all.
            for (const item of items) item.querySelector('input').checked = owner.checked;
            template.replaceWith(...items);
            this.loaded = true;
        } catch (error) {
            if (!controller.signal.aborted) console.warn('Social Media', error);
        }
    }
});
