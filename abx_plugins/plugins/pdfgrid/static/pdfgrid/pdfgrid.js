import {select,names,list,mediaPaths} from '../jsonld/records.js';

function doiOf(value) {
    if (typeof value !== 'string') return '';
    const doi = value.match(/10\.\d{4,}\/[^?#\s]+/i)?.[0];
    if (doi) return doi;
    const arxiv = value.match(/arxiv.org\/(?:pdf|abs)\/(\d{4}\.\d{4,5})/i);
    return arxiv ? '10.48550/arXiv.' + arxiv[1] : '';
}

function matchWork(works, path, source, title, single) {
    // Multiple PDFs on one page need an exact match. The order of saved
    // posts need not match the order of downloaded files.
    const key = value => String(value || '').toLowerCase().replace(/[^\p{L}\p{N}]/gu, '');
    const stem = key(path.split('/').pop().replace(/\.pdf$/i, ''));
    const explicit = works.find(work => {
        const doi = doiOf(work?.url);
        return (doi && stem.endsWith(key(doi))) || (work?.title && key(work.title) === stem)
            || (doi && /\/arxiv\./i.test(doi) && path.includes(doi.split(/arxiv\./i)[1]));
    });
    if (explicit) return explicit;
    const doi = doiOf(source);
    if (doi && single) {
        // OpenAlex may return the conference DOI for an arXiv preprint.
        // Require an exact title match before using that publication's authors.
        return works.find(work => key(doiOf(work?.url)) === key(doi))
            || works.find(work => work?.title && key(work.title) === key(title));
    }
    if (single && works.length === 1) return works[0];
}

customElements.define('abx-papers', class extends HTMLElement {
    async connectedCallback() {
        if (this.loaded) return;
        this.loaded = true;
        const files = JSON.parse(this.dataset.files || '{}');
        const papers = [...this.querySelectorAll('.card')];
        const records=await select(files,new Set(["ScholarlyArticle","Book","DigitalDocument","Report","Article"]));
        const works=records.filter(({node})=>node.url || node.mainEntityOfPage || !node["@id"]).map(({node,path,resolve})=>({
            title:node.headline || node.name,url:node.url || node["@id"],text:node.abstract || node.description,
            author:names(list(node.author).map(resolve)),media:mediaPaths(files,path,node.image),
        }));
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
            title.title = [title.textContent, work?.text].filter(Boolean).join('\n\n');
            const authors = card.querySelector('.paper-authors');
            authors.textContent = authors.title = work?.author || '';
            // A saved first page belongs to the exact PDF. Only use a post
            // cover from this snapshot when there is no per-file preview.
            const cover = work?.media?.find(file => /\.(png|jpe?g|webp|avif)$/i.test(file));
            const preview = files['pdftoppm/' + path + '.png'] || (single && files[cover]);
            if (preview) {
                const image = new Image();
                image.loading = 'lazy';
                image.decoding = 'async';
                image.alt = '';
                image.onerror = () => image.remove();
                image.src = preview;
                card.querySelector('.card-thumbnail').append(image);
            }
            const doi = doiOf(work?.url) || (single ? doiOf(link.href) : '');
            if (doi) domain.textContent += ' · ' + doi;
        }
    }
});
