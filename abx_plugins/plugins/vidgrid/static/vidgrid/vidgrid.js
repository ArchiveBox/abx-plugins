// The native search stream replaces the results, or appends just the new rows.
// Keep the player lifetime tied to the part of the page that owns those rows.
customElements.define('abx-vidgrid', class extends HTMLElement {
    connectedCallback() {
        const grid = this.querySelector('.vidgrid');
        const play = this.querySelector('#play-pause-btn');
        const columns = this.querySelector('#columns-slider');
        const seek = this.querySelector('#seek-slider');
        const limit = this.querySelector('#limit-input');
        const empty = this.querySelector('.library-empty');
        const visible = new Set();
        const loading = new Set();
        const active = new Map();
        const mobile = matchMedia('(max-width: 767px), (hover: none), (pointer: coarse)');
        function updateControls() {
            grid.classList.toggle('mobile', mobile.matches);
            for (const video of active.values()) {
                video.controls = !mobile.matches || document.fullscreenElement === video;
            }
        }
        updateControls();
        mobile.onchange = updateControls;
        // Older iPhone web views can require fullscreen even with playsinline.
        // In those views only a tap on an individual player should start video.
        const inline = !('webkitEnterFullscreen' in HTMLVideoElement.prototype)
            || matchMedia('(-webkit-video-playable-inline)').matches;
        play.hidden = !inline;
        let playing = inline;
        let percent = 0;
        let elapsed = 0;
        let started = performance.now();

        // Newly visible videos join the same looping timeline, including
        // time spent paused and a seek made before metadata arrived.
        function position(video) {
            if (!Number.isFinite(video.duration) || !video.duration) return;
            const seconds = (elapsed + (playing ? performance.now() - started : 0)) / 1000;
            video.currentTime = (percent * video.duration + seconds) % video.duration;
        }
        function resume(video) {
            video.play().catch(() => {}); // Native controls remain available if autoplay is blocked.
        }
        function unload(tile) {
            const video = active.get(tile);
            if (!video) return;
            active.delete(tile);
            loading.delete(tile);
            video.pause();
            video.removeAttribute('src');
            video.load();
            video.remove();
        }
        function load(tile) {
            const video = document.createElement('video');
            active.set(tile, video);
            loading.add(tile);
            video.loop = video.muted = video.playsInline = true;
            video.controls = !mobile.matches;
            video.setAttribute('aria-label', tile.getAttribute('aria-label'));
            video.onloadedmetadata = () => {
                if (active.get(tile) !== video) return;
                position(video);
                if (playing) resume(video);
                loading.delete(tile);
                fill();
            };
            video.onerror = () => {
                if (active.get(tile) !== video) return;
                observer.unobserve(tile);
                visible.delete(tile);
                unload(tile);
                tile.hidden = true;
                fill();
            };
            tile.append(video);
            video.src = tile.dataset.videoUrl;
        }
        function fill() {
            for (const tile of visible) {
                if (loading.size >= 3 || active.size >= Number(limit.value)) break;
                if (!active.has(tile)) load(tile);
            }
            empty.hidden = !!grid.querySelector('[data-video-url]:not([hidden])');
        }
        const observer = new IntersectionObserver(entries => {
            for (const {target, isIntersecting} of entries) {
                if (isIntersecting && grid.contains(target) && !target.hidden) visible.add(target);
                else {
                    visible.delete(target);
                    unload(target);
                }
            }
            fill();
        }, {rootMargin: '200px'});
        const changes = new MutationObserver(records => {
            for (const record of records) {
                for (const tile of record.removedNodes) {
                    if (tile.nodeType !== Node.ELEMENT_NODE || grid.contains(tile)) continue;
                    observer.unobserve(tile);
                    visible.delete(tile);
                    unload(tile);
                }
                for (const tile of record.addedNodes) {
                    if (tile.nodeType === Node.ELEMENT_NODE) observer.observe(tile);
                }
            }
            fill();
        });
        changes.observe(grid, {childList: true});
        for (const tile of grid.children) observer.observe(tile);
        fill();

        play.onclick = () => {
            if (!inline) return;
            if (playing) elapsed += performance.now() - started;
            else started = performance.now();
            playing = !playing;
            play.textContent = playing ? play.dataset.pause : play.dataset.play;
            for (const video of active.values()) playing ? resume(video) : video.pause();
        };
        this.querySelector('#randomize-btn').onclick = () => {
            // Keep DOM order stable for the search stream's retained rows.
            const tiles = Array.from(grid.children);
            for (let i = tiles.length - 1; i > 0; i--) {
                const j = Math.floor(Math.random() * (i + 1));
                [tiles[i], tiles[j]] = [tiles[j], tiles[i]];
            }
            tiles.forEach((tile, i) => tile.style.order = i);
        };
        limit.onchange = () => {
            limit.value = Math.max(10, Math.min(200, Number(limit.value) || 80));
            for (const tile of Array.from(active.keys()).slice(Number(limit.value))) unload(tile);
            fill();
        };
        columns.oninput = () => {
            columns.nextElementSibling.value = columns.value;
            grid.style.setProperty('--columns', columns.value);
        };
        grid.onclick = event => {
            const tile = event.target.closest('[data-video-url]');
            const video = active.get(tile);
            // Only expand from this user gesture. Reuse the playing element so
            // scrolling new tiles into view never opens another player.
            if (mobile.matches && video && video.readyState >= 1) {
                // A single video can play with sound while the grid is paused.
                // Restore the grid settings when the native player closes.
                function returnToGrid() {
                    video.muted = true;
                    if (!playing) video.pause();
                    video.controls = !mobile.matches;
                    video.onfullscreenchange = null;
                }
                if (video.webkitEnterFullscreen) {
                    video.webkitEnterFullscreen();
                    video.addEventListener('webkitendfullscreen', returnToGrid, {once: true});
                } else if (document.fullscreenEnabled) {
                    video.onfullscreenchange = () => {
                        if (document.fullscreenElement === video) video.controls = true;
                        else returnToGrid();
                    };
                    video.requestFullscreen().catch(() => location.assign(tile.querySelector('a').href));
                } else return; // The full-tile link opens the standard preview.
                event.preventDefault();
                if (video.paused) resume(video);
                return;
            }
            if (event.target.closest('a')) return;
            if (tile && event.clientY < tile.getBoundingClientRect().bottom - 60) {
                columns.value = 3;
                columns.oninput();
                tile.scrollIntoView({behavior: 'smooth', block: 'center'});
            }
        };
        seek.oninput = () => seek.nextElementSibling.value = seek.value + '%';
        seek.onchange = () => {
            percent = Number(seek.value) / 100;
            elapsed = 0;
            started = performance.now();
            for (const video of active.values()) position(video);
        };
        this.cleanup = () => {
            mobile.onchange = null;
            changes.disconnect();
            observer.disconnect();
            for (const tile of active.keys()) unload(tile);
        };
    }

    disconnectedCallback() {
        this.cleanup();
    }
});
