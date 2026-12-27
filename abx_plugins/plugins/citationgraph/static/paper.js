const $ = id => document.getElementById(id);
const make = (tag, text, cls) => {
  const el = document.createElement(tag);
  if (text) el.textContent = text;
  if (cls) el.className = cls;
  return el;
};
function action(label, onclick) {
  const button = make("button", label);
  button.onclick = onclick;
  return button;
}
function link(href, label, cls) {
  const el = make("a", label, cls);
  if (!URL.canParse(href,location.href)) return el;
  const url = new URL(href, location.href);
  if (["http:", "https:"].includes(url.protocol) || (location.protocol === "file:" && url.protocol === "file:")) {
    el.href = url;
    el.target = "_blank";
    el.rel = "noopener noreferrer";
  }
  return el;
}
function download(label, text, mime, filename) {
  return action(label, () => {
    const a = make("a");
    a.href = URL.createObjectURL(new Blob([text], {type:mime}));
    a.download = filename;
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 10000);
  });
}
const doi = url => String(url || "").replace(/^https?:\/\/(?:dx\.)?doi\.org\//i, "");
const id = url => doi(url).toLowerCase();
// Some providers use the resolver URL itself for an untitled work.
const paperTitle = title => typeof title==="string" && !/^(?:https?:\/\/(?:(?:dx\.)?doi\.org\/|openalex\.org\/))?(?:10\.\d{4,9}\/|W\d+$)/i.test(title.trim()) ? title.trim() : "";
const hover = (url,...parts) => [url && doi(url),...parts].filter(Boolean).join(" · ");
const name = a => a.author?.display_name || a.raw_author_name || "";
const year = p => p.publication_year || p.published?.["date-parts"]?.[0]?.[0];
const saved = $("saved-papers");
const pages = new Map();
const lookups = new Map();
const palette = ["#087f78","#ae5b17","#6352aa","#92254e"];
let works, current, draw, connections=[];
function explore(pk, index = 0) {
  const url = new URL(pk ? "/admin/citationgraph/"+pk+"/" : collectionURL, adminURL);
  if (index) url.searchParams.set("paper", index);
  return url;
}
function snapshot(pk) {
  return new URL("/archive/"+pk+"/", adminURL);
}
function authorQuery(a) {
  const url = new URL("/admin/core/snapshot/", adminURL);
  const words = name(a).toLowerCase().match(/\p{L}{2,}/gu)?.filter(w=>!["and","or","not"].includes(w));
  const terms = [a.raw_orcid || a.author?.orcid,a.author?.id].filter(Boolean).map(s=>JSON.stringify(s));
  terms.unshift(words?.length ? "("+words.join(" ")+")" : JSON.stringify(name(a)));
  url.searchParams.set("q", terms.join(" OR "));
  return url;
}
function citation(p, venue, authors) {
  const clean = value => String(value || "").replace(/[\r\n\t]+/g," ").trim();
  const bib = value => clean(value).replace(/[\\{}%&#_$]/g,"\\$&");
  const conference = !!p.event || p.type === "proceedings-article";
  const pages = p.page || [p.biblio?.first_page,p.biblio?.last_page].filter(Boolean).join("-");
  const key = ((authors[0] || "paper").split(" ").pop().replace(/[^a-z0-9]/ig,"") || "paper") + (year(p)||"");
  const fields = {
    title:p.title, author:authors.join(" and "), year:year(p),
    [conference ? "booktitle" : "journal"]:venue, publisher:p.publisher,
    volume:p.volume || p.biblio?.volume, number:p.issue || p.biblio?.issue,
    pages:pages.replace(/-+/g,"--"), doi:doi(p.doi), url:p.doi || p.id,
  };
  const rows = [["TY",conference?"CONF":"JOUR"],["TI",p.title],...authors.map(n=>["AU",n]),
    ["PY",year(p)],["T2",venue],["PB",p.publisher],["VL",fields.volume],["IS",fields.number],
    ["SP",pages.split("-")[0]],["EP",pages.split("-")[1]],["DO",fields.doi],["UR",fields.url],["AB",p.abstract]];
  const ris = rows.filter(r=>r[1]).map(([k,v])=>k+"  - "+clean(v)).join("\r\n")+"\r\nER  - \r\n";
  const text = "@"+(conference?"inproceedings":"article")+"{"+key+",\n"+
    Object.entries(fields).filter(r=>r[1]).map(([k,v])=>"  "+k+" = {"+bib(v)+"}").join(",\n")+"\n}\n";
  const copy = action("Copy BibTeX",async()=>{
    try {
      await navigator.clipboard.writeText(text);
      copy.textContent = "Copied";
      setTimeout(()=>copy.textContent="Copy BibTeX",1600);
    } catch {
      const textarea = make("textarea");
      textarea.value = text;
      textarea.readOnly = true;
      copy.after(textarea);
      textarea.select();
      textarea.onblur = ()=>textarea.remove();
    }
  });
  $("actions").append(copy,download("BibTeX ↓",text,"application/x-bibtex",key+".bib"),
    download("RIS ↓",ris,"application/x-research-info-systems",key+".ris"));
}
function showMetadata(p,index) {
  for (const k of ["authors","actions","topics","abstract","timeline"]) $(k).replaceChildren();
  document.querySelector("h2").textContent = paperTitle(p.title) || "Untitled paper";
  const venue = p["container-title"]?.[0] || p.event?.name || p.primary_location?.source?.display_name;
  const date = p.published?.["date-parts"]?.[0] || p.publication_date?.split("-") || [];
  const month = Number(date[1]);
  const published = month && date[0] ? new Date(Number(date[0]),month-1).toLocaleString("en",{month:"long",year:"numeric"}) : year(p);
  $("publication").textContent = [published,venue,p.event?.location,p.page && "pp. "+p.page].filter(Boolean).join(" · ");
  const actions = $("actions");
  if (p.doi) {
    const resolver=link(p.doi,"DOI ↗");
    resolver.title=doi(p.doi);
    actions.append(resolver);
  }
  if (index === 0) {
    actions.append($("pdf").content.cloneNode(true));
  }
  if (p.id && p.id !== p.doi) actions.append(link(p.id,"OpenAlex"));
  const seen = new Set([p.doi,p.id]);
  for (const loc of p.locations || []) {
    for (const url of [loc.landing_page_url,loc.pdf_url]) {
      if (!url || seen.has(url) || !/^https?:\/\//i.test(url) || !URL.canParse(url)) continue;
      seen.add(url);
      const host = new URL(url).hostname;
      const text = url===loc.pdf_url ? (loc.is_oa?"Open PDF":"Publisher PDF") : host==="arxiv.org"?"arXiv":host;
      actions.append(link(url,text));
    }
  }
  if (!saved && adminURL) actions.append(link(explore(null,index),"Find related papers in collection"));
  const authors = p.authorships || [];
  citation(p,venue,authors.map(name).filter(Boolean));
  showAuthors(p);
  if (p.abstract) {
    const text = make("p",p.abstract,"collapsed");
    $("abstract").append(text);
    const more = action("Show abstract",()=>{
      const collapsed = text.classList.toggle("collapsed");
      more.textContent = collapsed?"Show abstract":"Show less";
      more.setAttribute("aria-expanded",String(!collapsed));
    });
    more.setAttribute("aria-expanded","false");
    if (text.scrollHeight > text.clientHeight+1) $("abstract").append(more);
  }
  for (const topic of p.topics || []) $("topics").append(make("span",topic.display_name));
  showTimeline(p);
}
function showAuthors(p) {
  $("authors").replaceChildren();
  const q=$("search").value.trim().toLowerCase();
  const match=[p.title,p.doi,p.id].join(" ").toLowerCase().includes(q);
  for (const a of p.authorships || []) {
    if (!match && !authorMatches(a,q)) continue;
    const row = make("div","","author");
    row.append(make("strong",name(a)));
    authorLinks(row,a);
    const places = (a.institutions||[]).map(i=>i.display_name).filter(Boolean);
    if (places.length || a.raw_affiliation_strings?.length) row.append(make("small",places.join(" · ") || a.raw_affiliation_strings[0]));
    $("authors").append(row);
  }
}
function authorLinks(row,a) {
  const aid = /^https:\/\/openalex\.org\/(A\d+)$/.exec(a.author?.id);
  if (aid) row.append(link("https://openalex.org/authors/"+aid[1],"OpenAlex"));
  if (a.raw_orcid || a.author?.orcid) row.append(link(a.raw_orcid || a.author.orcid,"ORCID"));
  if (adminURL && name(a)) row.append(link(authorQuery(a),"Other papers"));
}
function authorMatches(a,q) {
  return [name(a),a.raw_orcid,a.author?.orcid,a.author?.id].join(" ").toLowerCase().includes(q);
}
function showTimeline(p) {
  const years = [...(p.counts_by_year||[])].sort((a,b)=>a.year-b.year);
  if (years.length) {
    const bars = make("div");
    const peak = Math.max(1,...years.map(y=>y.cited_by_count));
    const counts = new Map(years.map(y=>[y.year,y.cited_by_count]));
    for (let y=Math.max(years[0].year,years.at(-1).year-19);y<=years.at(-1).year;y++) {
      const count = counts.get(y)||0, bar=make("i");
      bar.style.height = Math.max(2,24*count/peak)+"px";
      bar.style.opacity = count ? 1 : .2;
      bar.title = y+" · "+count+" citations";
      bar.setAttribute("aria-label",bar.title);
      bars.append(bar);
    }
    $("timeline").append(make("strong","Citations by year"),make("span",String(years[0].year)),bars,make("span",String(years.at(-1).year)));
    if (p.cited_by_count) $("timeline").append(make("span",p.cited_by_count.toLocaleString()+" total on OpenAlex"));
  }
}
function rowActions(item) {
  const buttons = make("div","","buttons");
  if(item.author)authorLinks(buttons,item.author);
  if (item.local != null) buttons.append(action("Explore",()=>choose(item.local)));
  if (item.record) {
    buttons.append(link(snapshot(item.record.id),"Open snapshot"));
    if (item.record.has_paper) buttons.append(link(explore(item.record.id),"Explore citations"));
  }
  if (item.url) {
    const source=link(item.url,item.url.includes("doi.org/")?"DOI ↗":"OpenAlex ↗");
    source.title=doi(item.url);
    buttons.append(source);
  }
  return buttons;
}
function inspect(item) {
  $("inspect").replaceChildren(make("strong",item.title+" · "+item.reason),rowActions(item));
}
function list(title,items) {
  const group = make("details"), rows = make("div","","rows");
  const more = action("Show more",expand);
  let offset = 0;
  function expand() {
    for (const item of items.slice(offset,offset+40)) {
      const row = make("div","","row");
      const label = item.url ? link(item.url,item.title) : link(snapshot(item.record.id),item.title);
      if(item.url)label.title=doi(item.url);
      row.append(label,make("small",item.reason),rowActions(item));
      rows.append(row);
      offset++;
    }
    more.hidden = offset >= items.length;
  }
  group.append(make("summary",title+" ("+items.length.toLocaleString()+")"));
  group.append(rows,more);
  group.ontoggle=()=>{if(group.open && !offset)expand();};
  $("lists").append(group);
}
// Every batch goes through the native Add page, where the user can choose
// ownership, folder and plugins. Keep the entire query below proxy URL limits.
function archiveLinks(items) {
  const box = make("div","","line");
  let batch = [], count = 0;
  function flush() {
    const add = new URL("/add/",adminURL);
    add.searchParams.set("url",batch.join("\n"));
    add.searchParams.set("depth","0");
    box.append(link(add,"Archive missing references ("+batch.length+")"+(box.childElementCount?" · Batch "+(box.childElementCount+1):"")));
    batch = []; count=0;
  }
  for (const item of items) {
    const size=encodeURIComponent(item.url).length+3;
    if (count+size>5500 && batch.length) flush();
    count+=size; batch.push(item.url);
  }
  if (batch.length) flush();
  return box;
}

function showGraph(p,data) {
  $("lists").replaceChildren();
  $("inspect").replaceChildren();
  $("legend").replaceChildren();
  const records=new Map(), checked=new Set((data.checked || []).map(id));
  for (const r of data.records || []) {
    for (const url of [r.url,r.work]) if (url && (!records.get(id(url))?.archived || r.archived)) records.set(id(url),r);
  }
  const used = new Set([id(p.doi),id(p.id)]);
  function item(url,reason,record) {
    const key = id(url);
    const local = pages.get(key);
    const paper = works[local];
    record ||= records.get(key);
    const title = paperTitle(paper?.title) || paperTitle(p.reference_titles?.[url]) || paperTitle(record?.title);
    const date = year(paper||{}) || record?.year;
    const label = title || "Untitled paper";
    if(record?.match==="author" && !reason.startsWith("By "))reason+=" · By "+record.authors.join(", ");
    return {url,local,record,caption:title,title:date ? label+" ("+date+")" : label,reason:reason+(record?.archived?" · Archived":""),archived:!!record?.archived};
  }
  function collect(urls,reason) {
    const items=[];
    for (const url of urls || []) {
      if (!url || used.has(id(url))) continue;
      used.add(id(url));
      items.push(item(url,reason));
    }
    return items;
  }
  // DOI and OpenAlex lists overlap. Prefer resolvable identifiers, and
  // replace OpenAlex IDs with the saved titles when a bibliography exists.
  const refs = collect(p.references?.length ? p.references : p.referenced_works,"Referenced");
  const incoming = collect(p.citations,"Cites this paper");
  const related = [];
  for (const record of data.records || []) {
    const {url,work,match} = record;
    if (!match || (url && used.has(id(url))) || (work && used.has(id(work)))) continue;
    const reason = match==="author" ? "By "+record.authors.join(", ") :
      match==="references" ? record.shared+" shared references" : "Author name or DOI match";
    related.push(item(url,reason,record));
    if(url)used.add(id(url));
    if(work)used.add(id(work));
  }
  const refIDs = new Set(p.referenced_works || []);
  const by = new Set((p.authorships || []).map(a=>a.author?.id).filter(Boolean));
  for (const other of works) {
    if (p===other || used.has(id(other.doi || other.id)) || used.has(id(other.id))) continue;
    if (refIDs.has(other.id)) {
      refs.push(item(other.doi||other.id,"Referenced"));
    } else {
      const same = other.authorships?.filter(a=>by.has(a.author?.id)) || [];
      const common = other.referenced_works?.filter(x=>refIDs.has(x)).length;
      if (!common && !same.length) continue;
      related.push(item(other.id,same.length ? "By "+same.map(name).join(", ") : common+" shared references"));
    }
    used.add(id(other.id));
  }
  related.push(...collect(p.related_works,"Related on OpenAlex"));
  const groups=[refs,incoming,related];
  const titles=["References","Cited by","Related papers and mentions"];
  const missing=refs.filter(x=>checked.has(id(x.url)) && !x.archived && x.url.startsWith("https://doi.org/"));
  connections=groups.flat();
  const archived=connections.filter(x=>x.archived);
  if (archived.length) list("Already in your collection",archived);
  if(missing.length)$("lists").append(archiveLinks(missing));
  groups.forEach((rows,i)=>{
    if(rows.length)list(titles[i],rows);
  });
  if (p.referenced_works?.length && p.references?.length) {
    list("OpenAlex references",p.referenced_works.map(url=>item(url,"OpenAlex reference")));
  }
  const authors=(p.authorships||[]).filter(a=>name(a));
  $("connections").hidden=!authors.length && !connections.length;
  if ($("connections").hidden) return;
  // Keep the layout stable and bounded for widely cited works. The full
  // lists stay searchable and paginated regardless of the canvas budget.
  const caption=paperTitle(p.title)||"Untitled paper";
  const root = {key:"root",x:0,y:0,caption,title:hover(p.doi||p.id,caption),radius:15,
    color:palette[3],archived:true,priority:1000};
  const nodes=[root],edges=[];
  const width=$("map").clientWidth, small=width<600;
  // Reserve the top row for the byline. Long collaborations keep the full
  // author list above, with the first and last authors visible on the map.
  const count=Math.min(authors.length,Math.max(2,Math.floor(width/170)));
  const byline=authors.slice(0,count);
  if(count<authors.length)byline[count-1]=authors.at(-1);
  const authorColor="#1e65aa";
  if(count){
    const badge=make("span","Authors "+authors.length);
    badge.style.setProperty("--color",authorColor);
    $("legend").append(badge);
  }
  const authorNodes=byline.map((author,i)=>{
    const caption=name(author);
    const point={key:"author-"+i,x:((i+.5)/count-.5)*.9,y:-.46,caption,title:caption+" · Author",
      priority:900-i,radius:9,color:authorColor,archived:true,item:{title:caption,reason:"Author",author}};
    nodes.push(point);
    edges.push({a:point,b:root,label:"author of",color:authorColor,weight:1});
    return point;
  });
  groups.forEach((items,k)=>{
    if(!items.length)return;
    const badge=make("span",titles[k]+" "+items.length.toLocaleString());
    badge.style.setProperty("--color",palette[k]);
    $("legend").append(badge);
    // Keep unresolvable links available in the lists without crowding out
    // real titles on the canvas or treating an identifier as a paper name.
    const ranked = items.filter(item=>item.caption).sort((a,b)=>Number(b.record?.match==="author")-Number(a.record?.match==="author") || Number(b.archived)-Number(a.archived) ||
      Number(b.local!=null)-Number(a.local!=null) || Number(!!b.record)-Number(!!a.record));
    const take = Math.min(ranked.length,k===2 ? (small?2:5) : (small?4:10));
    const cols = k===2 ? take : take>6 ? 2 : 1;
    const rows = Math.ceil(take/cols);
    for (let j=0;j<take;j++) {
      const record=ranked[j], col=j%cols, row=Math.floor(j/cols);
      const x = k===2 ? ((j+.5)/take-.5)*.82 : (k===0?-1:1)*(cols===1?.32:col?.41:.22);
      const y = k===2 ? .44 : ((row+.5)/rows-.5)*.76+col*.045;
      const point={key:k+"-"+j,x,y,color:palette[k],radius:record.archived?10:8,priority:100-j,
        caption:record.caption,title:hover(record.url,record.title,record.reason),archived:record.archived,item:record};
      nodes.push(point);
      edges.push({a:k===1?point:root,b:k===1?root:point,color:point.color,weight:1,
        label:k===2?record.reason:"cites",undirected:k===2});
      for(const a of authorNodes){
        const aid=a.item.author.author?.id;
        if(record.record?.authors?.includes(a.caption) || (aid && works[record.local]?.authorships?.some(e=>e.author?.id===aid)))
          edges.push({a,b:point,label:"author of",color:authorColor,weight:1});
      }
    }
  });
  for (const [text,color] of [["Archived","#526c85"],["Discovered","#526c85"]]) {
    const badge=make("span",text);
    badge.style.setProperty("--color",color);
    $("legend").append(badge);
  }
  draw ??= networkGraph($("map"));
  draw(nodes,edges,point=>{
    if(point===root) return $("inspect").replaceChildren();
    const entry=point.item;
    if(entry.local!=null) return choose(entry.local);
    if(entry.record?.has_paper) return location.assign(explore(entry.record.id));
    inspect(entry);
  });
}
async function choose(index) {
  current=index;
  connections=[];
  const paper=works[index];
  $("connections").hidden=true;
  $("lists").replaceChildren();
  showMetadata(paper,index);
  for(const button of document.querySelectorAll("aside button[value]")) {
    if (+button.value===index) button.setAttribute("aria-current","true");
    else button.removeAttribute("aria-current");
  }
  if (saved) {
    const url = new URL(location.href);
    url.searchParams.set("paper",index);
    if(index!==paperIndex || url.href!==location.href) history.replaceState(null,"",url);
    if (!lookups.has(index)) {
      url.searchParams.set("neighbors","1");
      lookups.set(index,fetch(url).then(r=>{if(!r.ok)throw Error(r.status);return r.json();}));
    }
  }
  let data={};
  try {data=await lookups.get(index)||{};}
  catch {lookups.delete(index);}
  if (index===current) {
    showGraph(paper,data);
    if($("search").value)search();
  }
}
function search() {
  const q=$("search").value.trim().toLowerCase();
  if(current!=null)showAuthors(works[current]);
  const aside=document.querySelector("aside");
  aside.replaceChildren();
  works.forEach((p,i)=>{
    const text=[p.title,p.doi,p.id].join(" ").toLowerCase();
    if(!q || text.includes(q) || p.authorships?.some(a=>authorMatches(a,q))) {
      if(works.length===1)return;
      const button=action(paperTitle(p.title)||"Untitled paper",()=>choose(i));
      button.title=hover(p.doi||p.id,p.title);
      button.value=i;
      if(i===current)button.setAttribute("aria-current","true");
      aside.append(button);
    }
  });
  if(q){
    const p=works[current];
    const urls=new Set(p.referenced_works||[]);
    let n=0;
    for (const entry of connections) {
      if(n===40)break;
      urls.delete(entry.url);
      if(![entry.title,entry.url,entry.reason].join(" ").toLowerCase().includes(q))continue;
      const button=action(entry.title,()=>{
        if(entry.local!=null)return choose(entry.local);
        inspect(entry);
        $("inspect").scrollIntoView({block:"nearest"});
      });
      aside.append(button);
      n++;
    }
    for(const url of urls){
      if(n===40)break;
      if(![url,p.reference_titles?.[url]].join(" ").toLowerCase().includes(q))continue;
      const source=link(url,paperTitle(p.reference_titles?.[url])||"Untitled paper");
      source.title=doi(url);
      aside.append(source);
      n++;
    }
    if(!aside.childElementCount && !$("authors").childElementCount && ![p.title,p.doi,p.id].join(" ").toLowerCase().includes(q))aside.append(make("p","No matching papers or authors"));
  }
}
async function start() {
  if(saved){
    works=JSON.parse(saved.textContent);
    lookups.set(paperIndex,JSON.parse($("saved-links").textContent));
    $("download").href=URL.createObjectURL(new Blob([saved.textContent],{type:"application/json"}));
  }else{
    const file=new URL("works.json",output);
    $("files").href=new URL("./",output).href+directory;
    $("raw").href=file.href+"?preview=1&raw=1";
    $("download").href=file.href;
    const response=await fetch(file);
    if(!response.ok)throw Error(response.status);
    works=await response.json();
  }
  works.forEach((p,i)=>{for(const k of [p.doi,p.id])if(k)pages.set(id(k),i);});
  $("search").oninput=search;
  search();
  await choose(paperIndex);
}
start().catch(error=>{
  console.error(error);
  document.querySelector("h2").textContent="Unable to display the saved paper";
});
