const {list,objects,types,names,select,mediaPaths} = await import(window.archiveboxThreadModules?.records || "./records.js");
const accepted = new Set(["DiscussionForumPosting","SocialMediaPosting","Comment","Question","Answer","Review","BlogPosting"]);

export function post(node, resolve=value=>value, seen=new Set()) {
    seen.add(node);
    let score=node.upvoteCount;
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
        title:node.headline || node.name,
        author:names(objects(node.author).length ? list(node.author).map(resolve) : node.author),
        date:node.datePublished || node.dateCreated, text:node.articleBody || node.reviewBody || node.text || node.description,
        url:node.url || (/^https?:/.test(node["@id"]) ? node["@id"] : undefined),
        link:list(node.sharedContent)[0]?.url, score,downvotes:node.downvoteCount,
        count:node.commentCount,counters,replies,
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
    const roots=new Map(), threads=new Map();
    for (const {node,path,resolve,document} of matches) {
        // Missing ancestors do not turn a reply into a top-level post.
        if (nested.has(node) || node.parentItem || types(node).some(type=>type==="Comment" || type==="Answer")) continue;
        const key=node["@id"] || node.url || node;
        const row=post(node,resolve);
        row.path=path;
        const pending=[row];
        while(pending.length) {
            const child=pending.pop();
            // A permalink may point at a reply. Older captures can also list
            // unconnected posts in @graph. Only the thread containing the
            // permalink belongs in the list, even after a redirect.
            if (document?.["@graph"] && child.url && (child.url===document.url || child.url===source)) threads.set(path,key);
            child.media=mediaPaths(files,path,child.images);
            pending.push(...child.replies);
        }
        const previous=roots.get(key);
        if (!previous || row.replies.length>previous.replies.length) roots.set(key,row);
    }
    const rows=[];
    for (const [key,row] of roots) {
        if (!threads.has(row.path) || threads.get(row.path)===key) rows.push(row);
    }
    // A saved media object may contain a more complete discussion of the
    // same URL. Merge only an exact match and keep distinct comments.
    for(const {node,path,resolve} of entries.filter(({node})=>!types(node).some(type=>accepted.has(type)))) {
        const row=rows.find(r=>r.url===node.url) || (rows.length===1 && source===node.url ? rows[0] : null);
        if(!row)continue;
        row.media.push(...mediaPaths(files,path,[node.contentUrl,node.image]));
        const keys=new Set(row.replies.map(r=>JSON.stringify([r.author,r.text])));
        for(const reply of post(node,resolve).replies) {
            if(!keys.has(JSON.stringify([reply.author,reply.text]))) row.replies.push(reply);
        }
    }
    return rows;
}
