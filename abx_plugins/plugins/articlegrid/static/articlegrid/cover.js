// Only this snapshot-origin card can see the nested reader. Never expose
// the archived document to the admin page, just report an image match.
window.addEventListener('message', event => {
    if (event.source !== parent || !event.ports[0] || !Array.isArray(event.data?.articleCover)) return;
    const card = document.querySelector('iframe');
    const matches = new Set(event.data.articleCover);
    function key(src) {
        try {
            const url = new URL(src, location.href);
            // WordPress commonly uses a resized copy in the body and the
            // original in og:image. Retain query parameters identifying files.
            url.pathname = url.pathname.replace(/-\d+x\d+(?=\.\w+$)/i, '');
            url.hash = '';
            for (const name of ['w', 'h', 'width', 'height', 'resize']) url.searchParams.delete(name);
            return url.href;
        } catch { return ''; }
    }
    const covers = new Set([...matches].map(key).filter(Boolean));
    const check = () => {
        const reader = card.contentDocument?.querySelector('#reader');
        if (!reader) return;
        const inspect = () => {
            const images = reader.contentDocument?.images;
            if (!images) return;
            for (const image of images) {
                if (!covers.has(key(image.src)) && !covers.has(key(image.currentSrc))) continue;
                // Keep the saved cover when an inline image failed to load.
                const notify = () => event.ports[0].postMessage(true);
                if (image.naturalWidth) notify();
                else if (!image.complete) image.addEventListener('load', notify, {once: true});
            }
        };
        reader.addEventListener('load', inspect, {once: true});
        inspect();
    };
    card.addEventListener('load', check, {once: true});
    check();
});
