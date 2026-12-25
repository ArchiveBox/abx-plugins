const footer = document.getElementById('snapshot-discussion');
const outputs = new Set(JSON.parse(footer.dataset.outputs));
const source = footer.dataset.url;
const modules = window.archiveboxThreadModules || {};
const records = document.getElementById('thread-records');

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
    panel.open = true;
    footer.append(panel);
}, {rootMargin: '250px'});

function select(card) {
    footer.hidden = !outputs.has(card?.dataset.outputPath);
}
document.addEventListener('snapshot-preview-selected', event => select(event.detail.card));
select(document.querySelector('.thumb-card.selected-card'));
observer.observe(footer);
