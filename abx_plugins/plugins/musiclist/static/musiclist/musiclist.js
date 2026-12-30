const text = (...values) => values.find(value => typeof value === 'string' && value.trim())?.trim() || '';

function duration(value) {
    if (typeof value === 'string' && /^\d+:\d\d(:\d\d)?$/.test(value)) return value;
    if (!(Number(value) > 0 && Number.isFinite(Number(value)))) return '';
    const seconds = Math.floor(value);
    const parts = [Math.floor(seconds / 60) % 60, seconds % 60];
    if (seconds >= 3600) parts.unshift(Math.floor(seconds / 3600));
    return parts.map((part, i) => i ? String(part).padStart(2, '0') : part).join(':');
}

function podcastInfo(title, page) {
    // Overcast and PodPulse append the show after the episode. An episode
    // can itself contain several dashes, so split from the show end.
    const source = / — Overcast$/i.test(page) || title === page + ' (1)' ? page : title;
    const suffix = source.match(/^(.+) [—–-] (.+?)(?: — Overcast| notes and takeaways)$/i)
        || source.match(/^(.+) [—–-] (.+? podcasts?)$/i);
    // An embedded player can belong to a different series from its
    // containing page. Prefer its own show name over the page playlist.
    const prefix = !suffix && (source.match(/^(.+? podcasts?) [—–:-] (.+)$/i)
        || source.match(/^(.+?) [—–-] (.*\bpodcast part \d+.*|(?:episode|ep\.?)\s*#?\d+.*)$/i));
    const episode = (suffix ? suffix[1] : prefix ? prefix[2] : source).trim();
    const number = episode.match(/^#(\d+)\s+[—–-]\s+/);
    return {
        album: suffix ? suffix[2] : prefix ? prefix[1] : '',
        title: number ? episode.slice(number[0].length) : episode,
        number: Number(number?.[1] || episode.match(/\b(?:episode|part|ep\.?)\s*#?(\d+)\b/i)?.[1]) || 0,
    };
}

function trackInfo(row, images, info, snapshot, multiple) {
    const path = row.dataset.path;
    const stem = path.replace(/\.[^/.]+$/, '');
    const filename = stem.split('/').pop().replaceAll('_', ' ');
    const page = snapshot.dataset.title;
    const folderShow = path.match(/^podcast_archiver\/episodes\/([^/]+)\//)?.[1];
    // The snapshot title belongs to the whole page. Keep it beside the
    // cover and use individual filenames while sidecars load or are missing.
    const title = text(info.track, info.title, info.original_title, (multiple || folderShow) && filename, page, filename);
    const podcast = snapshot.hasAttribute('data-podcast') ? podcastInfo(title, page) : null;
    const show = text(info.series, info.podcast, info.podcast_title, info.show, folderShow);
    const album = text(info.album, show, podcast?.album, info.playlist_title, info.playlist, multiple && page);
    const artist = text(info.artist, info.author?.name, info.author, info.creator, info.album_artist, info.uploader, info.channel);
    const number = Number(info.episode_number || info.track_number || podcast?.number || info.playlist_index) || 0;
    // Prefer the track's saved thumbnail. Reuse a cover from the same
    // folder for playlists and feeds with just one piece of artwork.
    const folder = path.slice(0, path.lastIndexOf('/') + 1);
    const thumbnail = text(info.thumbnail, info.image?.href, info.image);
    const cover = images.get(stem) || images.get(folder + thumbnail.replace(/\.[^/.]+$/, ''))
        || images.get(folder + 'cover') || images.get(folder + 'folder') || images.get(folder + 'thumbnail')
        || images.get(folder + 'artwork') || images.get(folder);
    const owner = text(info.album_artist, info.album && artist, info.playlist_uploader, artist);
    // A show spans snapshots and guest artists. For music, distinguish
    // albums called "Live" by different artists and keep playlists intact.
    const id = snapshot.dataset.snapshotId;
    const group = podcast && (show || podcast.album || info.album) ? 'podcast' : info.album ? owner : info.playlist_id || id;
    const key = album ? JSON.stringify([album, group]).toLowerCase() : id;
    return {row, key, album, artist, owner, title: podcast?.title || title, number, cover, time: duration(info.duration || info.duration_string)};
}

// A saved preview can be missing or unreadable. Only request the next
// candidate when the browser fails to load the current one.
function showCover(image, covers) {
    let index = 0;
    function next() {
        const url = covers[index++];
        image.hidden = !url;
        if (!url) image.removeAttribute('src');
        else if (image.getAttribute('src') !== url) image.src = url;
    }
    // The admin changelist sets opacity to zero on any failed image.
    // A successful fallback reuses that same element.
    image.onload = () => image.style.removeProperty('opacity');
    image.onerror = next;
    next();
}

function albumGroup(tracks) {
    const section = document.createElement('section');
    section.className = 'music-album';
    const {album, owner, covers} = tracks[0];
    const heading = document.createElement('div');
    heading.className = 'music-cover';
    const art = document.createElement('span');
    art.textContent = '♫';
    if (covers.length) {
        const image = new Image();
        image.alt = '';
        image.loading = 'lazy';
        showCover(image, covers);
        art.append(image);
    }
    const label = document.createElement('strong');
    label.textContent = album || owner || (covers.length ? tracks[0].title : '');
    label.title = label.textContent;
    const byline = document.createElement('small');
    byline.textContent = album && album !== owner ? owner : '';
    heading.append(art, label, byline);
    const rows = document.createElement('div');
    rows.className = 'music-tracks';
    for (const track of tracks) {
        const {row, title, artist, time} = track;
        row.querySelector('.music-number').textContent = track.displayNumber;
        row.querySelector('.music-title').textContent = title;
        row.querySelector('.music-artist').textContent = artist;
        const clock = row.querySelector('.music-time');
        clock.textContent = time || clock.textContent || '—';
        row.querySelector('button').title = [title, artist, album].filter(Boolean).join(' · ');
        rows.append(row);
    }
    section.append(heading, rows);
    return section;
}

// Use the displayed album order, including split tracks. Match by URL
// so replacing streamed rows does not interrupt active playback.
function setupPlayer(bar, albums) {
    const player = bar.querySelector('audio');
    const play = bar.querySelector('.music-play');
    const repeat = bar.querySelector('.music-repeat');
    const shuffle = bar.querySelector('.music-shuffle');
    const art = bar.querySelector('img');
    const label = bar.querySelector('strong');
    const credit = bar.querySelector('small');
    const download = bar.querySelector('.music-download');
    const progress = bar.querySelector('.music-progress');
    const seek = progress.querySelector('input');
    const volume = bar.querySelector('.music-volume input');
    let order = [];
    let displayed = [];
    let current;
    let shuffled = false;

    function updateTime() {
        const end = Number.isFinite(player.duration) ? player.duration : 0;
        seek.disabled = !end;
        seek.max = Math.ceil(end);
        seek.value = player.currentTime || 0;
        progress.firstElementChild.textContent = duration(player.currentTime) || '0:00';
        progress.lastElementChild.textContent = duration(end) || current?.time || '0:00';
        seek.setAttribute('aria-valuetext', progress.firstElementChild.textContent);
    }
    function sync() {
        const playing = !player.paused;
        play.classList.toggle('playing', playing);
        play.title = playing ? play.dataset.pause : play.dataset.play;
        play.setAttribute('aria-label', play.title);
        for (const button of albums.querySelectorAll('button')) {
            const active = button.dataset.src === player.src;
            button.classList.toggle('playing', active && playing);
            button.setAttribute('aria-pressed', String(active && playing));
            if (active && player.duration) button.querySelector('.music-time').textContent = duration(player.duration);
        }
        updateTime();
    }
    function select(track) {
        current = track;
        label.textContent = track.title;
        credit.textContent = [track.artist, track.album].filter(Boolean).join(' · ');
        label.title = [track.title, credit.textContent].filter(Boolean).join(' · ');
        const {cover, covers} = track;
        showCover(art, cover && cover !== covers[0] ? [cover, ...covers.filter(url => url !== cover)] : covers);
        const url = new URL(track.src, document.baseURI);
        if (url.searchParams.has('raw')) url.searchParams.set('download', '1');
        download.href = url.href;
        download.download = track.row.dataset.path.split('/').pop();
    }
    function start(track) {
        select(track);
        if (player.src !== track.src) player.src = track.src;
        player.play().catch(sync);
    }
    function step(direction, automatic = false) {
        const index = order.indexOf(current);
        if (!order.length || (automatic && (index < 0 || index === order.length - 1))) return sync();
        if (index < 0) return start(direction > 0 ? order[0] : order.at(-1));
        start(order[(index + direction + order.length) % order.length]);
    }
    // Preserve the current track and shuffle the rest once. Back and Next
    // then follow the same sequence without repeating random picks.
    function reorder() {
        order = displayed.slice();
        if (!shuffled) return;
        const index = order.indexOf(current);
        if (index > 0) order.unshift(...order.splice(index, 1));
        for (let i = order.length - 1; i > 1; i--) {
            const j = 1 + Math.floor(Math.random() * i);
            [order[i], order[j]] = [order[j], order[i]];
        }
    }
    albums.onclick = event => {
        const button = event.target.closest('button');
        if (!button) return;
        if (player.src === button.dataset.src && !player.paused) return player.pause();
        start(order.find(track => track.row === button.closest('.music-row')));
    };
    play.onclick = () => player.paused ? start(current) : player.pause();
    bar.querySelector('.music-prev').onclick = () => step(-1);
    bar.querySelector('.music-next').onclick = () => step(1);
    shuffle.onclick = () => {
        shuffled = !shuffled;
        shuffle.setAttribute('aria-pressed', String(shuffled));
        reorder();
    };
    repeat.onclick = () => {
        player.loop = !player.loop;
        repeat.setAttribute('aria-pressed', String(player.loop));
    };
    seek.oninput = () => { player.currentTime = Number(seek.value); };
    volume.oninput = () => { player.volume = Number(volume.value); };
    const speed = bar.querySelector('.music-speed input');
    if (speed) {
        const readout = bar.querySelector('.music-speed output');
        const toggle = bar.querySelector('.music-speed-toggle');
        const ticks = bar.querySelector('.music-speed-ticks');
        // Equally spaced anchors give 1–2.5× most of the travel. Interpolate
        // between them so the labels are shortcuts, not snapping points.
        const rates = [0.5, 1, 1.25, 1.5, 1.75, 2, 2.25, 2.5, 3, 3.5, 4];
        rates.forEach((rate, index) => {
            const tick = document.createElement('span');
            tick.textContent = rate + '×';
            tick.onmousedown = event => event.preventDefault();
            tick.onclick = () => {
                speed.value = index;
                speed.oninput();
                speed.focus({preventScroll: true});
            };
            ticks.append(tick);
        });
        speed.oninput = () => {
            const position = speed.valueAsNumber;
            const i = Math.min(Math.floor(position), rates.length - 2);
            const rate = Number((rates[i] + (rates[i + 1] - rates[i]) * (position - i)).toFixed(2));
            // Loading a new episode resets playbackRate to defaultPlaybackRate.
            player.defaultPlaybackRate = player.playbackRate = rate;
            readout.value = toggle.textContent = rate + '×';
            speed.setAttribute('aria-valuetext', toggle.textContent);
        };
        speed.oninput();

        // Keep menus local to this player, including when it is swapped out.
        for (const button of bar.querySelectorAll('[aria-expanded]')) {
            const panel = button.nextElementSibling;
            const close = () => button.setAttribute('aria-expanded', 'false');
            // Safari doesn't focus clicked buttons. Keep focus in the menu
            // when opening the volume control from More.
            button.onmousedown = event => event.preventDefault();
            button.onclick = () => {
                button.focus({preventScroll: true});
                button.setAttribute('aria-expanded', String(button.getAttribute('aria-expanded') !== 'true'));
            };
            const dismiss = event => {
                if (event.relatedTarget !== button && !panel.contains(event.relatedTarget)) close();
            };
            button.addEventListener('focusout', dismiss);
            panel.addEventListener('focusout', dismiss);
            button.onkeydown = panel.onkeydown = event => {
                if (event.key !== 'Escape' || button.getAttribute('aria-expanded') !== 'true') return;
                event.stopPropagation();
                button.focus({preventScroll: true});
                close();
            };
        }
    }
    player.ontimeupdate = updateTime;
    player.onplay = player.onpause = player.ondurationchange = sync;
    player.onended = () => step(1, true);
    return tracks => {
        displayed = tracks;
        const selected = tracks.find(track => track.src === player.src) || (player.src ? current : tracks[0]);
        bar.hidden = !selected;
        if (selected) select(selected);
        reorder();
        sync();
    };
}

customElements.define('abx-musiclist', class extends HTMLElement {
    connectedCallback() {
        const source = this.querySelector('[data-snapshot-rows]');
        const albums = this.querySelector('.music-albums');
        const updatePlayer = setupPlayer(this.querySelector('.music-player'), albums);
        const cache = new WeakMap();
        const collator = new Intl.Collator(undefined, {numeric: true, sensitivity: 'base'});
        const head = this.querySelector('.music-head');
        let sort = '', direction = 1;
        head.onclick = event => {
            const button = event.target.closest('button[data-sort]');
            if (!button) return;
            direction = sort === button.dataset.sort ? -direction : 1;
            sort = button.dataset.sort;
            for (const item of head.querySelectorAll('button')) {
                item.setAttribute('aria-pressed', String(item === button));
                delete item.dataset.direction;
            }
            button.dataset.direction = direction;
            render();
        };
        // Direct MP3 links often have no duration in yt-dlp's JSON. Ask
        // the browser for metadata only once those rows are on screen.
        this.durations = new IntersectionObserver(entries => {
            for (const {target, isIntersecting} of entries) {
                if (!isIntersecting) continue;
                this.durations.unobserve(target);
                const probe = new Audio();
                probe.preload = 'metadata';
                probe.onloadedmetadata = () => {
                    const time = duration(probe.duration);
                    if (time) {
                        target.querySelector('.music-time').textContent = time;
                        if (sort === 'time') schedule();
                    }
                    probe.removeAttribute('src');
                    probe.load();
                };
                probe.src = target.querySelector('button').dataset.src;
            }
        });
        // Keep the player outside the regrouped results so appended search
        // batches and late metadata cannot interrupt an in-progress track.
        // Index sidecars once per snapshot. A large feed can have hundreds
        // of entries, and the search stream may append more captures later.
        // Limit the whole collection to one batch at a time. Coalesce
        // metadata updates so large feeds don't regroup after every request.
        const pending = [];
        let reading = false;
        const readSidecars = async () => {
            if (reading) return;
            reading = true;
            try {
                while (pending.length && this.isConnected) {
                    await Promise.allSettled(pending.splice(0, 8).map(read => read()));
                    if (this.isConnected) schedule();
                }
            } finally {
                reading = false;
            }
        };
        const readTracks = snapshot => {
            const files = JSON.parse(snapshot.dataset.files);
            const images = new Map();
            const sidecars = [];
            for (const [name, url] of Object.entries(files)) {
                if (name.endsWith('.info.json')) {
                    sidecars.push(name);
                } else {
                    images.set(name.slice(0, name.lastIndexOf('.')), url);
                    const folder = name.slice(0, name.lastIndexOf('/') + 1);
                    images.set(folder, images.has(folder) ? null : url);
                }
            }
            // Use the first page tile for extension captures, whose viewport
            // screenshot can start partway down the page.
            const screenshot = images.get('screenshot/screenshot') || images.get('screenshot/screenshot-1')
                || images.get('chrome_extension_screenshot/screenshot-1') || images.get('chrome_extension_screenshot/screenshot')
                || images.get('chrome_extension_viewport/screenshot-1') || images.get('chrome_extension_viewport/screenshot');
            const favicon = images.get('favicon/favicon') || images.get('favicon/');
            const rows = snapshot.querySelectorAll('.music-row');
            return Array.from(rows, row => {
                const path = row.dataset.path;
                const stem = path.replace(/\.[^/.]+$/, '');
                // yt-dlp can trim a trailing period from the final audio name
                // while keeping it in the original metadata filename.
                const url = files[stem + '.info.json'] || files[path + '.info.json'] || files[stem + '..info.json']
                    || (rows.length === 1 && sidecars.length === 1 ? files[sidecars[0]] : null);
                const track = trackInfo(row.cloneNode(true), images, {}, snapshot, rows.length > 1);
                track.screenshot = screenshot;
                track.favicon = favicon || snapshot.dataset.favicon;
                track.date = Number(row.querySelector('.music-date').dataset.time);
                track.src = row.querySelector('button').dataset.src;
                // A search refresh can restore the selection before albums render.
                track.row.querySelector('[data-snapshot-select]').checked = snapshot.querySelector('.action-select').checked;
                const checkDuration = () => {
                    if (!track.time && snapshot.isConnected) this.durations.observe(track.row);
                };
                if (url) {
                    pending.push(async () => {
                        if (!snapshot.isConnected) return;
                        try {
                            const response = await fetch(url, {mode: 'same-origin'});
                            const info = response.ok && await response.json();
                            if (info && typeof info === 'object' && snapshot.isConnected) {
                                Object.assign(track, trackInfo(track.row, images, info, snapshot, rows.length > 1));
                            }
                        } finally {
                            checkDuration();
                        }
                    });
                } else {
                    checkDuration();
                }
                return track;
            });
        };
        const render = () => {
            const groups = new Map();
            const focus = albums.contains(document.activeElement) ? document.activeElement : null;
            for (const snapshot of source.children) {
                if (!cache.has(snapshot)) cache.set(snapshot, readTracks(snapshot));
                for (const track of cache.get(snapshot)) {
                    if (!groups.has(track.key)) groups.set(track.key, []);
                    groups.get(track.key).push(track);
                }
            }
            if (pending.length) readSidecars();
            // Number within the original album before sorting. A sorted album
            // may span several runs, especially after the next page arrives.
            for (const group of groups.values()) {
                // A later episode may have real show artwork even when the
                // first snapshot only has a screenshot or favicon.
                const candidates = ['cover', 'screenshot', 'favicon'].flatMap(key => group.map(track => track[key]));
                const covers = [...new Set(candidates.filter(Boolean))];
                const unnumbered = group.every(track => !track.number);
                if (group.every(track => track.number)) group.sort((a, b) => a.number - b.number);
                group.forEach((track, index) => {
                    // Sorting can split the album into runs with no artwork of their own.
                    track.covers = covers;
                    track.displayNumber = track.number || (unnumbered && group.length > 1 ? index + 1 : '');
                });
            }
            const tracks = Array.from(groups.values()).flat();
            if (sort) {
                for (const track of tracks) {
                    const time = track.time || track.row.querySelector('.music-time').textContent;
                    track.sortValue = sort === 'number' ? track.displayNumber
                        : sort === 'album' ? track.album || track.owner
                        : sort === 'time' ? time.includes(':') && time.split(':').reduce((n, part) => 60 * n + Number(part), 0)
                        : track[sort];
                }
                tracks.sort(({sortValue: a}, {sortValue: b}) => {
                    if (!a || !b) return Number(!a) - Number(!b);
                    return direction * (typeof a === 'number' ? a - b : collator.compare(a, b));
                });
            }
            // Only adjacent tracks can share artwork without changing the
            // chosen order. Playback follows the same sequence as the rows.
            const runs = [];
            for (const track of tracks) {
                if (runs.at(-1)?.[0].key !== track.key) runs.push([]);
                runs.at(-1).push(track);
            }
            albums.replaceChildren(...runs.map(albumGroup));
            focus?.focus({preventScroll: true});
            this.querySelector('.library-empty').hidden = groups.size > 0;
            updatePlayer(tracks);
        };
        const schedule = () => {
            cancelAnimationFrame(this.frame);
            this.frame = requestAnimationFrame(render);
        };
        this.observer = new MutationObserver(schedule);
        this.observer.observe(source, {childList: true});
        render();
    }

    disconnectedCallback() {
        this.observer?.disconnect();
        this.durations?.disconnect();
        cancelAnimationFrame(this.frame);
        this.querySelector('audio')?.pause();
    }
});
