// Read only the host's authorized preview URLs. Neither @context nor an
// identifier in the captured document can initiate a network request.
export const list = value => value == null ? [] : [value].flat();
export const objects = value => list(value).filter(item => item && typeof item === 'object' && !Array.isArray(item));
export const types = node => list(node?.['@type']).filter(t => typeof t === 'string').map(t => t.split(/[/#:]/).pop());
export const names = value => list(value).map(person => typeof person === 'string' ? person : person?.name).filter(Boolean).join(', ');

async function read(url, signal) {
    if (typeof url === 'object') return url;
    try {
        const response = await fetch(url, {mode:'same-origin', signal});
        return response.ok ? await response.json() : null;
    } catch {
        // A missing or malformed optional document must not hide its siblings.
        return null;
    }
}

export function records(document) {
    const nodes = [], ids = new Map();
    function visit(value, depth) {
        if (depth > 32) return;
        for (const node of objects(value)) {
            if (node['@graph']) visit(node['@graph'],depth+1);
            if (types(node).includes('ItemList')) {
                for (const item of objects(node.itemListElement)) visit(item.item || item,depth+1);
            } else if (types(node).includes('QAPage')) visit(node.mainEntity,depth+1);
            else if (node['@type'] || node['@id']) nodes.push(node);
            const id = node['@id'];
            if (typeof id === 'string' && id) ids.set(id,{...ids.get(id),...node});
        }
    }
    visit(document,0);
    // Resolve references within one document. A fragment like #author may
    // identify a different person in every saved file.
    const resolve = node => ids.get(node?.['@id']) || node;
    return {nodes:[...new Set(nodes.map(resolve))], resolve};
}

export function mediaPaths(files,path,values) {
    const media = new Set();
    for (const item of list(values)) {
        const ref = typeof item === 'string' ? item : item?.contentUrl;
        if (!ref || typeof ref !== 'string' || /^(?:[a-z]+:|\/)/i.test(ref)) continue;
        try {
            const key = decodeURIComponent(new URL(ref,new URL('/'+path,location.href)).pathname.slice(1));
            if (Object.hasOwn(files,key) && /\.(?:png|webp|jpe?g|gif|avif|mp4|webm|mov|m4v|mp3|wav|ogg|m4a|aac|opus|flac)$/i.test(key)) media.add(key);
        } catch { /* Ignore broken filenames in third-party metadata. */ }
    }
    return [...media];
}

export async function select(files, accepted, signal) {
    const paths = Object.keys(files).filter(path => path.endsWith('.jsonld'));
    const documents = new Map();
    for (let i=0; i<paths.length && !signal?.aborted; i+=4) {
        const batch = paths.slice(i,i+4);
        const data = await Promise.all(batch.map(path => read(files[path],signal)));
        batch.forEach((path,index) => documents.set(path,data[index]));
    }
    const matches = [];
    for (const [path,document] of documents) {
        const {nodes,resolve} = records(document);
        for (let node of nodes) {
            if (!types(node).some(type => accepted.has(type))) continue;
            // isBasedOn may point to an already captured JSON Pointer. Only
            // follow object keys in this snapshot, never external references.
            const pointer = typeof node.isBasedOn === 'string' && node.isBasedOn.match(/^\.\.\/([\w-]+\/[\w.-]+\.jsonld)#\/((?:@graph|\d+)(?:\/(?:@graph|\d+))*)$/);
            if (pointer) {
                const source = pointer[2].split('/').reduce((item,k) => item?.[k], documents.get(pointer[1]));
                if (source && typeof source === 'object') node = {...source,...node};
            }
            matches.push({node,path,resolve,document});
        }
    }
    return matches;
}
