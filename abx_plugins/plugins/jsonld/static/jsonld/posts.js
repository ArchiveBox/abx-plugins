const {list,objects,types,names,select,mediaPaths} = await import(window.archiveboxThreadModules?.records || "./records.js");
const video = /\.(mp4|mov|webm|m4v|ogv|mkv)$/i;
const image = /\.(jpe?g|gif|png|webp|avif)$/i;
const accepted = new Set(["DiscussionForumPosting","SocialMediaPosting","Comment","Question","Answer","Review","BlogPosting"]);

export function post(node, resolve=value=>value, seen=new Set()) {
    seen.add(node);
    let score=node.upvoteCount, likes, views;
    const counters = objects(node.interactionStatistic).map(counter => {
        const action = String(counter.interactionType?.['@type'] ?? counter.interactionType ?? '').split('/').pop();
        const label = {VoteAction:'votes', DislikeAction:'dislikes', ShareAction:'shares', CommentAction:'comments', ReactAction:'reactions'}[action];
        const value = counter.userInteractionCount ?? counter.description;
        if (!value && value !== 0) return '';
        // Keep counts numeric until the same renderer used by forum posts
        // can format the visible count and its full accessible label.
        if (counter.description !== 'Saves' && Number.isFinite(Number(value))) {
            if (action === 'LikeAction') { likes ??= Number(value); return ''; }
            if (action === 'ViewAction' || action === 'WatchAction') { views ??= Number(value); return ''; }
        }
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
    // A quoted post can itself contain another quote. Keep it separate
    // from comment so expanding or counting replies never counts quotes.
    const sharedContent=[];
    // An inline quote may quote an ancestor again. Resolving its @id to
    // the full thread would reintroduce that ancestor's comments.
    for (const value of objects(node.sharedContent)) {
        const item=value["@type"] ? value : resolve(value);
        if (types(item).includes("SocialMediaPosting")) {
            if (!seen.has(item) && seen.size<10000) sharedContent.push(post(item,resolve,seen));
        } else if (types(item).includes("Question")) {
            sharedContent.push({suggestedAnswer:objects(item.suggestedAnswer).map(resolve)});
        } else if (typeof item.url==="string") sharedContent.push({url:item.url,headline:item.headline});
    }
    const replies=[];
    for(const child of [node.acceptedAnswer,node.suggestedAnswer,node.comment].flatMap(objects)) {
        const item=resolve(child);
        if (seen.has(item) || seen.size>10000) continue;
        const reply=post(item,resolve,seen);
        if (child===node.acceptedAnswer) reply.counters.unshift("✓ Accepted answer");
        replies.push(reply);
    }
    if(node.reviewRating?.ratingValue) counters.unshift("★ "+node.reviewRating.ratingValue);
    return {
        "@type":types(node), title:node.headline || node.name,
        author:names(objects(node.author).length ? list(node.author).map(resolve) : node.author),
        date:node.datePublished || node.dateCreated, text:node.articleBody || node.reviewBody || node.text || node.description,
        url:node.url || (/^https?:/.test(node["@id"]) ? node["@id"] : undefined),
        sharedContent,score,downvotes:node.downvoteCount,likes,views,
        count:node.commentCount,counters,replies,
        video:objects(node.video),
        images:[node.image,node.video,node.audio,node.associatedMedia,node.thumbnailUrl].flat(),
    };
}

export async function discussions(files,signal,source) {
    const entries=await select(files,new Set([...accepted,"VideoObject","AudioObject","MusicRecording","ImageObject","WebPage","Article","NewsArticle"]),signal);
    const matches=entries.filter(({node})=>types(node).some(type=>accepted.has(type)) || node.comment);
    // A document can contain a thread, a second description of the same
    // thread, and its replies as separate graph nodes. Preserve distinct posts.
    const nested=new Set();
    for (const {node,resolve} of matches) {
        for (const item of [node.comment,node.acceptedAnswer,node.suggestedAnswer].flatMap(objects)) nested.add(resolve(item));
    }
    const roots=new Map(), threads=new Map(), posts=new Map(), orphans=new Set();
    for (const {node,path,resolve,document} of matches) {
        // A reply permalink can be the only saved part of a thread. Show
        // it once while keeping unrelated graph comments out of the list.
        if (nested.has(node)) continue;
        const permalink = node.url || node["@id"];
        // A provider may have captured a reply without access to its parent.
        // Keep that reply even when another thread in this file matches the URL.
        const orphan = node.parentItem && !resolve(node.parentItem)?.["@type"];
        if (!orphan && (node.parentItem || types(node).some(type=>type==="Comment" || type==="Answer")) &&
            !(permalink && (permalink === source || permalink === document?.url))) continue;
        const key=node["@id"] || node.url || node;
        const row=post(node,resolve);
        if (orphan) orphans.add(row);
        const pending=[row];
        while(pending.length) {
            const child=pending.pop();
            // A permalink may point at a reply. Older captures can also list
            // unconnected posts in @graph. Only the thread containing the
            // permalink belongs in the list, even after a redirect.
            if (document?.["@graph"] && child.url && (child.url===document.url || child.url===source)) threads.set(path,key);
            child.path=path;
            child.media=mediaPaths(files,path,child.images);
            if (child.url && !posts.has(child.url)) posts.set(child.url,child);
            pending.push(...child.replies,...child.sharedContent.filter(item=>item.replies));
        }
        const previous=roots.get(key);
        if (!previous || row.replies.length>previous.replies.length) roots.set(key,row);
    }
    const rows=[];
    for (const [key,row] of roots) {
        if (orphans.has(row) || !threads.has(row.path) || threads.get(row.path)===key) rows.push(row);
    }
    // A saved media object may contain a more complete discussion of the
    // same URL. Merge only an exact match and keep distinct comments.
    for(const {node,path,resolve} of entries.filter(({node})=>!types(node).some(type=>accepted.has(type)))) {
        const row=posts.get(node.url) || (source && rows.length===1 && source===node.url ? rows[0] : null);
        if(!row)continue;
        // Several extractors may save the same gallery under different
        // filenames. Keep one source per media type, including all of its
        // files, and never treat the page author's avatar as an attachment.
        if (node.contentUrl) {
            const paths=mediaPaths(files,path,[node.contentUrl,node.image]);
            const kind = video.test(paths[0]) ? video : image.test(paths[0]) ? image : null;
            const plugin = path.split('/')[0] + '/';
            if (!kind || !row.media.some(name=>kind.test(name) && !name.startsWith(plugin))) {
                for (const name of paths) if (!row.media.includes(name)) row.media.push(name);
            }
        } else if (!row.media.length && !row.video.length && row.title) {
            row.media.push(...mediaPaths(files,path,[node.image]));
        }
        const keys=new Set(row.replies.map(r=>JSON.stringify([r.author,r.text])));
        for(const reply of post(node,resolve).replies) {
            if(!keys.has(JSON.stringify([reply.author,reply.text]))) row.replies.push(reply);
        }
    }
    for (const row of posts.values()) {
        if (!row.video.length || row.media.some(name=>video.test(name))) continue;
        row.media.push(...mediaPaths(files,row.path || "",row.video.map(item=>item.thumbnailUrl)));
        for (const item of row.video) if (item.url) row.sharedContent.push({url:item.url,headline:"Video ↗"});
    }
    return rows;
}
