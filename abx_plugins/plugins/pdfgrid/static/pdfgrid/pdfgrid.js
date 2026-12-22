function doiOf(value) {
    if (typeof value !== 'string') return '';
    const doi = value.match(/10\.\d{4,}\/[^?#\s]+/i)?.[0];
    if (doi) return doi;
    const arxiv = value.match(/arxiv.org\/(?:pdf|abs)\/(\d{4}\.\d{4,5})/i);
    return arxiv ? '10.48550/arXiv.' + arxiv[1] : '';
}

function matchWork(works, path, source, title, single) {
    // Citation Graph can also include references. File order is unrelated
    // to citation order, so only use an identifier or an exact title match.
    const key = value => String(value || '').toLowerCase().replace(/[^\p{L}\p{N}]/gu, '');
    const stem = key(path.split('/').pop().replace(/\.pdf$/i, ''));
    const explicit = works.find(work => {
        const doi = doiOf(work?.doi);
        return (doi && stem.endsWith(key(doi))) || (work?.title && key(work.title) === stem)
            || (doi && /\/arxiv\./i.test(doi) && path.includes(doi.split(/arxiv\./i)[1]));
    });
    if (explicit) return explicit;
    const doi = doiOf(source);
    if (doi && single) {
        // OpenAlex may return the conference DOI for an arXiv preprint.
        // Require an exact title match before using that publication's authors.
        return works.find(work => key(doiOf(work?.doi)) === key(doi))
            || works.find(work => work?.title && key(work.title) === key(title));
    }
    if (single && works.length === 1) return works[0];
}

customElements.define('abx-papers', class extends HTMLElement {
    async connectedCallback() {
        const url = this.dataset.works;
        let works = [];
        if (url) {
            try {
                const response = await fetch(url, {mode: 'same-origin'});
                const metadata = response.ok && await response.json();
                if (Array.isArray(metadata)) works = metadata;
            } catch {
                // A missing optional graph leaves the original page title intact.
            }
        }
        const papers = [...this.querySelectorAll('.card')];
        for (const card of papers) {
            const link = card.querySelector('.card-url');
            const path = card.dataset.path;
            const producer = path.split('/')[0];
            const single = papers.filter(item => item.dataset.path.startsWith(producer + '/')).length === 1;
            const title = card.querySelector('.title-text');
            const work = matchWork(works, path, link.href, title.textContent, single);
            const domain = link.querySelector('code');
            if (typeof work?.title === 'string' && work.title.trim()) title.textContent = work.title;
            else if (/\.pdf$/i.test(title.textContent.trim()) || title.textContent === link.href) title.textContent = domain.textContent;
            title.title = title.textContent;
            const authors = card.querySelector('.paper-authors');
            if (Array.isArray(work?.authorships)) {
                const names = work.authorships.map(entry => entry?.author?.display_name).filter(name => typeof name === 'string');
                authors.textContent = authors.title = names.join(', ');
            }
            const doi = doiOf(work?.doi) || (single ? doiOf(link.href) : '');
            if (doi) domain.textContent += ' · ' + doi;
        }
    }
});
