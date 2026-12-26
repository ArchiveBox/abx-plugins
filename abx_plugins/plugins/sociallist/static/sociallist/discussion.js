const footer = document.getElementById('snapshot-discussion');
const outputs = new Set(JSON.parse(footer.dataset.outputs));
const source = footer.dataset.url;
const modules = window.archiveboxThreadModules || {};
const records = document.getElementById('thread-records');
const header = document.querySelector('#main-frame-wrapper > .snapshot-header');
const frame = document.getElementById('main-frame');
const title = document.createElement('strong');
title.hidden = true;
// Issue titles often contain an entire file path or API route.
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
    const {loadPosts} = await import(modules.posts || './posts.js');
    const rows = await loadPosts(files, new AbortController().signal, source).catch(() => []);
    const row = rows.length === 1 ? rows[0] : rows.find(row => row.url === source);
    if (!row?.replies.length) return footer.remove();
    const {replies} = await import(modules.sociallist || './sociallist.js');
    const panel = replies(row, source, null, files);
    // A long thread can push the entire repository out of view. Keep its
    // subject and reply count together in the expandable summary above Git.
    if (row.title) {
        title.textContent = row.title;
        panel.querySelector('summary').append(title);
    }
    panel.open = footer.parentElement !== header;
    footer.append(panel);
}, {rootMargin: '250px'});

function select(card) {
    // YouTube's thread is already attached to the saved player. Replace the
    // history entry so Back doesn't reopen the same thread in a loop.
    if (card?.dataset.pluginName === 'youtube' && !location.hash.includes('?')) {
        const player = document.querySelector('.thumb-card[data-plugin-name="ytdlp"][data-output-path]');
        if (player && outputs.has(player.dataset.outputPath)) {
            location.replace('#' + player.dataset.outputPath.split('/').map(encodeURIComponent).join('/'));
            return;
        }
    }
    footer.hidden = !outputs.has(card?.dataset.outputPath);
    if (footer.hidden || !header) return;
    // Move the original panel so switching outputs preserves expanded replies
    // and never loads a second copy of the same discussion.
    const repository = card.dataset.outputPath.startsWith('git/');
    title.hidden = !repository;
    if (repository && footer.parentElement !== header) header.append(footer);
    else if (!repository && footer.parentElement === header) frame.after(footer);
}
document.addEventListener('snapshot-preview-selected', event => select(event.detail.card));
select(document.querySelector('.thumb-card.selected-card'));
observer.observe(footer);
