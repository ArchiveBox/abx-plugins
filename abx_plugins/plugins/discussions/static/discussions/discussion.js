const footer = document.getElementById('snapshot-discussion');
const outputs = new Set(JSON.parse(footer.dataset.outputs));
const source = footer.dataset.url;
const modules = window.archiveboxThreadModules || {};
const records = document.getElementById('thread-records');
const header = document.querySelector('#main-frame-wrapper > .snapshot-header');
const title = document.createElement('strong');
title.hidden = true;
// Long titles must fit the same viewport as the comments.
title.style.overflowWrap = 'anywhere';

// Reuse one thread across readers and preserve the user's expanded replies
// as the snapshot switches between cards. Never repeat the original post.
const observer = new IntersectionObserver(async entries => {
    if (!entries.some(entry => entry.isIntersecting)) return;
    observer.disconnect();
    const files = records ? JSON.parse(records.textContent) : {};
    if (!records) {
        for (const path of JSON.parse(footer.dataset.files)) {
            const url = new URL(location.href);
            url.searchParams.set('preview_metadata', path);
            files[path] = url.href;
        }
    }
    const {discussions} = await import(modules.posts || '../jsonld/posts.js');
    const rows = await discussions(files, new AbortController().signal, source).catch(() => []);
    const row = rows.find(row => row.url === source && row.replies.length) || rows.find(row=>row.replies.length);
    if (!row?.replies.length) return footer.remove();
    const {preview} = await import(modules.discussions || '../jsonld/discussions.js');
    const panel = preview(row, source, null, files,true);
    // A long thread can push the entire page out of view. Keep its
    // subject and reply count together in the expandable summary in the header.
    if (row.title) {
        title.hidden = false;
        title.textContent = row.title;
        panel.querySelector('summary').append(title);
    }
    panel.open = footer.parentElement !== header;
    footer.append(panel);
}, {rootMargin: '250px'});

function select(card) {
    footer.hidden = !outputs.has(card?.dataset.outputPath);
    if (footer.hidden || !header) return;
    // Keep the same expanded thread when switching between file previews.
    if (header && footer.parentElement !== header) header.append(footer);
    title.hidden = !title.textContent;
}
document.addEventListener('snapshot-preview-selected', event => select(event.detail.card));
select(document.querySelector('.thumb-card.selected-card'));
observer.observe(footer);
