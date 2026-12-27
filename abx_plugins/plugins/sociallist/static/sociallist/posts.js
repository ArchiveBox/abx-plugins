// Normalize the files that actually exist in the snapshot. The page and its
// metadata may refer to live embeds, but only saved URLs may become media.
const list = value => (Array.isArray(value) ? value : [value]).filter(Boolean);
const objects = value => list(value).filter(item => typeof item === 'object');
const nameOf = value => list(value).map(x => typeof x === 'string' ? x :
    x.name || x.display_name || x.username || x.screen_name || x.nickname || x.uniqueId || x.alternateName).filter(Boolean).join(', ');
const types = obj => list(obj?.['@type']).map(type => String(type).split('/').pop());
const first = value => list(value)[0];
const posts = new Set(['DiscussionForumPosting', 'SocialMediaPosting', 'Comment', 'Question', 'BlogPosting', 'ScholarlyArticle', 'VideoObject', 'Review', 'Answer']);
const identifier = value => String(value ?? '').replace(/^t[13]_/, '');

// Keep partial captures readable even when a parent is missing, a later
// record is the parent, or a broken export contains a cycle.
function thread(rows) {
    const ids = new Map();
    for (const row of rows) {
        for (const id of row.ids) if (id != null && id !== '') ids.set(identifier(id), row);
    }
    const roots = [];
    for (const row of rows) {
        const parent = ids.get(identifier(row.parent));
        let ancestor = parent;
        while (ancestor && ancestor !== row) ancestor = ancestor.attached;
        if (!parent || ancestor) roots.push(row);
        else {
            row.attached = parent;
            parent.replies.push(row);
        }
    }
    return roots;
}

export function forum(records) {
    const groups = new Map();
    for (const {type, item, extractor} of objects(records)) {
        if (!item || !['thread', 'post'].includes(type)) continue;
        // A board export contains multiple threads, each with its own post numbers.
        const key = JSON.stringify(item.path || []);
        if (!groups.has(key)) groups.set(key, {rows: [], extractor});
        const group = groups.get(key);
        if (type === 'thread') group.topic = item;
        else group.rows.push(item);
    }
    return Array.from(groups.values(), ({rows, topic = {}, extractor}) => {
        // HN repeats the story as a post with an empty subpath. Traditional
        // forums put the opening message in the first numbered post.
        const opening = rows.find(p => !p.subpath?.length || p.data?.post_number === 1) || rows[0] || topic;
        const item = entry => {
            const data = entry.data || {};
            const path = entry.subpath || [];
            const id = path.at(-1) ?? data.id;
            return {
                path: 'forumdl/forum.jsonl',
                ids: [id, data.id, data.post_id, data.post_number, entry.url],
                parent: data.reply_to_post_number ?? data.parent ?? data.parent_id ?? path.at(-2),
                author: nameOf(entry.author || data.by || data.username || data.display_username || data.details?.created_by?.username),
                date: entry.creation_time || data.created_at || data.time,
                html: entry.content || data.cooked || data.text || data.raw || data.body,
                url: extractor === 'hackernews' && id ? 'https://news.ycombinator.com/item?id=' + id : entry.url,
                score: data.score ?? data.upvoteCount ?? entry.score ?? data.votes, likes: data.like_count ?? data.likes_count ?? entry.like_count ?? data.actions_summary?.find?.(a => a?.id === 2)?.count, replies: [],
            };
        };
        const top = item(opening);
        top.title = topic.title || topic.data?.title || topic.data?.topic_title || topic.data?.subject || opening.data?.title;
        top.url = topic.url || top.url;
        top.link = topic.data?.url;
        top.score ??= topic.data?.score;
        top.replies = thread(rows.filter(row => row !== opening).map(item));
        top.extractor = extractor;
        top.id = topic.data?.id ?? topic.path?.at(-1);
        return top;
    });
}

export function post(node) {
    const author = node.author || node.owner || node.user || node.uploader || node.channel;
    let score = node.score ?? node.upvoteCount ?? node.ups;
    const counters = objects(node.interactionStatistic).map(counter => {
        const action = String(counter.interactionType?.['@type'] ?? counter.interactionType ?? '').split('/').pop();
        const label = {ViewAction:'views', WatchAction:'views', LikeAction:'likes', VoteAction:'votes', DislikeAction:'dislikes', ShareAction:'shares', CommentAction:'comments', ReactAction:'reactions'}[action];
        const value = counter.userInteractionCount ?? counter.description;
        if (!value && value !== 0) return '';
        if (action === 'VoteAction' && Number.isFinite(Number(value))) {
            score ??= value;
            return '';
        }
        if (action === 'ReactAction' && counter.name) return counter.name + ' ' + value.toLocaleString();
        if (action === 'ReactAction' && counter.description) return counter.description;
        const formatted = typeof value === 'number' ? value.toLocaleString() : value;
        const unit = counter.description === 'Saves' ? 'saves' : label;
        return [formatted, Number(value) === 1 ? unit?.replace(/s$/, '') : unit].filter(Boolean).join(' ');
    });
    const comments = node.comment || node.comments?.data || node.comments || node.replies?.data || node.replies;
    const children = [...objects(node.acceptedAnswer), ...objects(node.suggestedAnswer), ...objects(comments)];
    const seen = new Set();
    const replies = children.flatMap(entry => {
        // Reddit listings wrap comments in kind/data pairs, including "more"
        // placeholders for replies the capture never downloaded.
        if (entry.kind === 'more') return [];
        if (entry.kind === 'Listing') return objects(entry.data?.children).filter(c => c.kind === 't1').map(c => post(c.data));
        const id = entry['@id'] || entry.id || entry.url;
        if (id && seen.has(id)) return [];
        if (id) seen.add(id);
        const child = post(entry.kind === 't1' ? entry.data : entry);
        if (entry === node.acceptedAnswer) child.counters.unshift('✓ Accepted answer');
        return [child];
    });
    return {
        ids: [node.id, node['@id'], node.url, node.tweet_id, node.post_id, node.comment_id, node.pk, node.cid],
        parent: node.parentItem?.['@id'] || node.parentItem?.url || node.parentItem || node.parent_id || node.parent || node.reply_to_id || node.in_reply_to_status_id_str || node.in_reply_to_status_id || node.reply_id,
        title: node.headline || node.title || node.name,
        author: nameOf(author) || node.author_name,
        date: node.datePublished || node.dateCreated || node.uploadDate || node.timestamp || node.date || node.created_utc || node.createTime,
        text: node.articleBody || node.text || node.selftext || node.body || node.full_text || node.content || node.caption?.text || node.caption || node.description || node.desc,
        score, downvotes: node.downvoteCount ?? node.downs,
        likes: node.like_count ?? node.comment_like_count ?? node.likeCount ?? node.likes_count ?? node.favorite_count ?? node.stats?.diggCount ?? node.digg_count ?? (typeof node.likes === 'number' ? node.likes : null),
        views: node.view_count ?? node.stats?.playCount,
        count: node.commentCount ?? node.comment_count ?? node.num_comments ?? node.reply_count ?? node.stats?.commentCount,
        counters, url: node.webpage_url || node.permalink || node.url || (/^https?:/.test(node['@id']) ? node['@id'] : null),
        link: first(node.sharedContent)?.url || node.url_overridden_by_dest,
        images: [...list(node.image), ...list(node.thumbnailUrl), ...list(node.video)].map(x => x.contentUrl || x.url || x),
        replies: thread(replies),
    };
}

function structured(graph) {
    const nodes = objects(graph).flatMap(x => [x, ...objects(x['@graph'])]);
    // Multiple JSON-LD blocks can describe the same post. Merge fields
    // so a video block cannot erase the separate comment block.
    const byId = new Map();
    for (const n of nodes) if (n['@id']) byId.set(n['@id'], {...byId.get(n['@id']), ...n});
    const resolve = x => byId.get(x?.['@id']) || x;
    const top = nodes.flatMap(n => types(n).includes('QAPage') ? objects(n.mainEntity).map(resolve) :
        types(n).includes('ItemList') ? objects(n.itemListElement).map(e => resolve(e.item || e)) : [n]);
    const candidates = [...new Set(top.map(resolve).filter(n => types(n).some(t => posts.has(t))))];
    return thread(candidates.filter(n => !candidates.some(p => p !== n &&
        [...objects(p.comment), ...objects(p.acceptedAnswer), ...objects(p.suggestedAnswer)].some(c => resolve(c) === n)))
        .map(n => post({...n, comment: n.comment ? objects(n.comment).map(resolve) : undefined})));
}

async function read(url, signal) {
    if (!url) return null;
    if (typeof url === 'object') return url; // Already parsed by the portable export.
    try {
        const response = await fetch(url, {mode: 'same-origin', signal});
        return response.ok ? await response.json() : null;
    } catch {
        // A missing, oversized or malformed sidecar must not hide other results.
        return null;
    }
}

async function downloads(files, paths, signal) {
    const groups = new Map();
    // Bound parallel requests for galleries with a metadata file per slide.
    for (let i = 0; i < paths.length && !signal.aborted; i += 4) {
        const batch = paths.slice(i, i + 4);
        const entries = await Promise.all(batch.map(path => read(files[path], signal)));
        entries.forEach((info, j) => {
            if (!info || typeof info !== 'object') return;
            const path = batch[j];
            if (info._type === 'playlist' && paths.length > 1) return;
            const stem = path.replace(/(?:\.info)?\.json$/i, '');
            const media = Object.keys(files).filter(p => !p.endsWith('.json') && (p === stem || p.startsWith(stem + '.')));
            const id = info.tweet_id || info.submission_id || info.post_id || info.shortcode || info.id || info.webpage_url || path;
            if (!groups.has(id)) groups.set(id, {...post(info), path, media: []});
            groups.get(id).media.push(...media);
        });
    }
    return thread([...groups.values()]);
}

// yt-dlp canonicalizes watch links, dropping timestamps and share parameters.
function youtubeId(value) {
    try {
        const url = new URL(value);
        if (url.hostname === 'youtu.be') return url.pathname.split('/')[1];
        if (/(^|\.)youtube\.com$/.test(url.hostname)) {
            return url.pathname === '/watch' ? url.searchParams.get('v') : url.pathname.match(/^\/(?:shorts|live|embed)\/([^/]+)/)?.[1];
        }
    } catch { return null; }
}

export async function loadPosts(files, signal, source) {
    const paths = Object.keys(files);
    const host = new URL(source).hostname.replace(/^www\./, '');
    const channel = paths.find(path => /^(?!seo\/|gallerydl\/|ytdlp\/)([a-z0-9_]+)\/\1\.json$/.test(path));
    // Native post files contain their own metadata. Only older captures
    // and providers that save pointers need the SEO graph as well.
    const [records, entry] = await Promise.all(['forumdl/forum.jsonl', channel].map(path => read(files[path], signal)));
    const pointers = typeof entry?.isBasedOn === 'string' || channel?.startsWith('whatsapp/');
    const [graph, meta] = !records?.length && (!entry || pointers)
        ? await Promise.all(['seo/jsonld.json', 'seo/seo.json'].map(path => read(files[path], signal)))
        : channel === 'comments/comments.json' && !entry?.articleBody ? [null, await read(files['seo/seo.json'], signal)] : [];
    const seo = key => first(meta?.[key]);
    // Generic forum exports flatten inline reviews and lose emoji counts.
    const conversation = /^(github|gitlab|gitea|mastodon|bluesky|comments)\//.test(channel);
    let rows = conversation && entry?.comment?.length ? [] : forum(records);
    if (!rows.length && entry) {
        // Resolve only local graph pointers emitted by the capture hooks.
        const ref = entry.isBasedOn;
        const source = typeof ref === 'string' && /^\.\.\/seo\/jsonld\.json#\/\d+(?:\/(?:@graph|\d+))*$/.test(ref)
            ? ref.split('#/')[1].split('/').reduce((obj, key) => obj?.[key], graph) : null;
        rows = objects(entry.itemListElement || [{...source, ...entry}]).map(item => {
            const row = post(item.item || item);
            if (pointers) row.author ||= seo('og:title');
            if (ref === '../seo/seo.json') row.text ||= seo('og:description');
            row.path = channel;
            return row;
        });
    }
    const sidecars = paths.filter(p => /^(?:gallerydl\/.+\.json|ytdlp\/.+\.info\.json)$/i.test(p));
    const video = channel === 'youtube/youtube.json' && youtubeId(source);
    if (channel && rows.length === 1 && (video || !rows[0].replies.length) && sidecars.length === 1) {
        // Media downloads can finish after the post hook. Only attach a
        // download's comments to the exact post they were captured from.
        const [saved] = await downloads(files, sidecars, signal);
        if (saved?.replies.length && (saved.url === source || saved.url === rows[0].url || (video && video === youtubeId(saved.url)))) {
            // YouTube often renders only the pinned comment. Keep any
            // distinct DOM comments alongside the complete downloaded tree.
            const key = reply => JSON.stringify([reply.author, reply.text]);
            const seen = new Set(saved.replies.map(key));
            rows[0].replies = saved.replies.concat(rows[0].replies.filter(reply => !seen.has(key(reply))));
        }
    }
    if (!rows.length) {
        rows = await downloads(files, sidecars, signal);
        const data = structured(graph);
        // Only ask the host to project page data for platforms with a DOM
        // reader. Never download raw page scripts into the admin document.
        if (files['dom/output.html'] && /(^|\.)(facebook|instagram|reddit|x|twitter|tiktok|threads)\.(com|net)$/.test(host)) {
            const saved = structured(await read(files['dom/output.html'], signal));
            // A single SEO block often describes the page or a video while
            // the page itself holds the replies or a whole feed of posts.
            if (saved.length && (!data.length || saved.length > 1 || saved.some(row => row.replies.length) && !data.some(row => row.replies.length))) {
                if (saved.length === 1 && data.length === 1) saved[0].title ||= data[0].title;
                data.splice(0, data.length, ...saved);
            }
        }
        if (!rows.length) rows = data;
        else if (data.length === 1 && rows.length === 1) {
            const row = rows[0];
            if (!row.replies.length) row.replies = data[0].replies;
            row.text ||= data[0].text;
            row.author ||= data[0].author;
            row.score ??= data[0].score;
        }
    }
    if (!rows.length) rows.push({replies: []});
    const media = paths.filter(p => !/\.(jsonl?|html)$/i.test(p));
    const cover = media.find(p => p.startsWith('seo/featured-image.'));
    if (rows.length === 1) {
        // A permalink may point to a reply. Its date, preview and media
        // belong to that reply, not the root of the captured conversation.
        let row = rows[0];
        const pending = [...row.replies];
        while (pending.length) {
            const child = pending.pop();
            if (child.url === source) {
                row = child;
                break;
            }
            pending.push(...child.replies);
        }
        if (!row.text) row.title ||= seo('og:title');
        if (!row.html && !row.text) row.text = seo('og:description') || seo('description');
        row.date ||= seo('article:published_time');
        row.author ||= seo('author');
        // First pages belong to individual PDFs, not every post on a page.
        if (!row.media?.length) row.media = media.filter(p => !p.startsWith('seo/') && !p.startsWith('pdftoppm/'));
        // A fragment jumps to a reply inside the same page. Its Open
        // Graph cover still illustrates the post, not the reply.
        const page = rows[0].url === source.split('#')[0] ? rows[0] : row;
        if (!page.media?.length && cover) page.media = [cover];
    }
    // Associate named attachments with their own post, even in a gallery.
    const names = new Map(media.map(path => [path.split('/').pop(), path]));
    const savedMedia = new Set(media);
    const pending = [...rows];
    while (pending.length) {
        const row = pending.pop();
        pending.push(...row.replies);
        for (const ref of row.images || []) {
            if (typeof ref !== 'string') continue;
            // Match relative JSON-LD images against the authorized manifest.
            // An external URL must never become the src of an admin image.
            let path;
            if (ref.startsWith('../')) {
                try { path = decodeURIComponent(ref.slice(3)); } catch { continue; }
                if (!savedMedia.has(path)) continue;
                // An explicit saved cover supersedes the page's SEO fallback.
                if (cover && row.media?.length === 1 && row.media[0] === cover) row.media = [];
            } else path = names.get(ref.split(/[?#]/)[0].split('/').pop());
            if (path) (row.media ??= []).push(path);
        }
        row.media = [...new Set(row.media)];
    }
    return rows;
}
