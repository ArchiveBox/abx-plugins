export function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text != null) node.textContent = text;
    return node;
}

export function link(value, base, label) {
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
export function body(row, url, root) {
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
        // break. Some sites insert several around each list item.
        for (const part of row.text.trim().replace(/\n(?:[ \t]*\r?\n)+/g, '\n').split(/(https?:\/\/[^\s<>]+)/g))
            text.append(/^https?:/.test(part) ? link(part, url, part) || part : part);
    }
    return text;
}

const number = new Intl.NumberFormat(undefined, {notation: 'compact', maximumFractionDigits: 1});
const views = new Intl.NumberFormat('en', {notation: 'compact', maximumFractionDigits: 0});
function votes(score) {
    if (score == null || !Number.isFinite(Number(score))) return null;
    const stat = el('span', 'abx-post-votes', number.format(score));
    stat.title = Number(score).toLocaleString() + (Number(score) === 1 ? ' vote' : ' votes');
    stat.setAttribute('aria-label', stat.title);
    return stat;
}

function replyLabel(count) {
    return count.toLocaleString() + (count === 1 ? ' reply' : ' replies');
}

export function stats(row) {
    const bar = el('div', 'abx-post-stats');
    const score = votes(row.score);
    if (score) bar.append(score);
    if (row.downvotes != null && Number.isFinite(Number(row.downvotes))) {
        const unit = Number(row.downvotes) === 1 ? 'downvote' : 'downvotes';
        const stat = el('span', null, '▼ ' + number.format(row.downvotes) + ' ' + unit);
        stat.title = Number(row.downvotes).toLocaleString() + ' ' + unit;
        bar.append(stat);
    }
    function count(value, label, formatted) {
        if (value == null || !Number.isFinite(Number(value))) return;
        const stat = el('span', 'abx-post-' + label, formatted);
        stat.title = Number(value).toLocaleString() + ' ' + (Number(value) === 1 ? label.slice(0,-1) : label);
        stat.setAttribute('role', 'img');
        stat.setAttribute('aria-label', stat.title);
        bar.append(stat);
    }
    count(row.likes, 'likes', Number(row.likes).toLocaleString());
    for (const value of row.counters || []) if (value) bar.append(el('span', null, value));
    if (!row.replies.length && row.count) bar.append(el('span', null, replyLabel(Number(row.count))));
    count(row.views, 'views', views.format(row.views).toLowerCase());
    return bar.childElementCount ? bar : null;
}

export function dateLabel(value) {
    if (!value) return '';
    if (/^\d{10,13}$/.test(value)) value = Number(value);
    const time = new Date(typeof value === 'number' && value < 1e12 ? value * 1000 : value);
    return Number.isNaN(time.getTime()) ? String(value) : time.toISOString().slice(0, 10);
}

function comment(reply,base,root,files,quote=false) {
    const item = el(quote ? 'blockquote' : 'div', 'abx-post-comment');
    if (reply.html) item.classList.add('comment');
    const header = el('div', 'abx-post-byline');
    header.append(el('b', null, reply.author || '[deleted]'));
    if (reply.date) header.append(el('time', null, dateLabel(reply.date)));
    const source = reply.url && link(reply.url, base, '↗');
    if (source) {
        source.setAttribute('aria-label', quote ? 'Open quoted post' : 'Open original reply');
        header.append(source);
    }
    item.append(header, body(reply, base, root));
    item.append(attachments(reply,base,root,files));
    const children = replies(reply, base, root, files);
    if (children) item.append(children);
    return item;
}

export function attachments(row,base,root,files) {
    const content = document.createDocumentFragment();
    const media = mediaBox(files, row.media || []);
    if (media.childElementCount) content.append(media);
    for (const item of row.sharedContent || []) {
        if (item.replies) {
            content.append(comment(item,base,root,files,true));
        } else if (item.suggestedAnswer?.length) {
            const poll = el('dl');
            const total = item.suggestedAnswer.reduce((sum,answer)=>sum+(Number(answer.upvoteCount)||0),0);
            for (const answer of item.suggestedAnswer) {
                const choice=el('dt',null,answer.text);
                const count=el('dd');
                if (answer.upvoteCount != null) {
                    const votes=Number(answer.upvoteCount);
                    if (total>0) {
                        const percent=100*votes/total;
                        choice.style.setProperty('--percent',percent+'%');
                        count.append(percent.toFixed(1)+'% · ');
                    }
                    count.append(votes.toLocaleString()+(votes===1?' vote':' votes'));
                }
                poll.append(choice,count);
            }
            content.append(poll);
        } else if (item.url && item.url !== row.url) {
            const target=link(item.url,base,item.headline);
            if (target) content.append(target);
        }
    }
    return content;
}

export function preview(row,base,root,files={},embedded=false) {
    const panel=replies(row,base,root,files);
    if (embedded) return panel;
    const article=el("article","abx-posts snapshot-card");
    if (row.title) article.append(el("h2",null,row.title));
    if (row.author || row.date) article.append(el("strong",null,[row.author,dateLabel(row.date)].filter(Boolean).join(" · ")));
    article.append(body(row,base,root),attachments(row,base,root,files));
    if (panel) {
        if (row.replies.length) panel.open = true;
        article.append(panel);
    }
    return article;
}

export function replies(row, base, root, files, preview = false) {
    const bar = stats(row);
    if (!row.replies.length) return bar;
    // Render only the visible level. A single board can have thousands of
    // comments; closed descendants cost no DOM and initiate no requests.
    const pending = [...row.replies];
    let count = 0;
    while (pending.length) {
        const current = pending.pop();
        count++;
        for (const child of current.replies) pending.push(child);
    }
    // Use the same disclosure at every depth. Only saved replies can
    // expand, even when the site reports a larger total.
    const panel = el('details', 'abx-post-replies');
    const summary = el('summary');
    const toggle = el('span', 'abx-post-toggle', replyLabel(count));
    if (row.count > count) toggle.title = count.toLocaleString() + ' saved · ' + Number(row.count).toLocaleString() + ' total';
    if (bar) summary.append(bar);
    summary.append(toggle);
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
            const item = comment(reply,base,root,files);
            section.append(item);
        }
        panel.append(section);
    });
    return panel;
}

export function mediaBox(files, paths) {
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
