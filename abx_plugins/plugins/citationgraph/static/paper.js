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
  url.searchParams.set("previewer_paper", index);
  if (!pk && $("search").value) url.searchParams.set("previewer_filter", $("search").value);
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
  return group;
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

function showGraph(p,data,batches=[[],[],[]]) {
  $("lists").replaceChildren();
  $("inspect").replaceChildren();
  $("legend").replaceChildren();
  const records=new Map(), checked=new Set((data.checked || []).map(id));
  for (const r of data.records || []) {
    for (const url of [r.url,r.work]) if (url && (!records.get(id(url))?.archived || r.archived)) records.set(id(url),r);
  }
  const used = new Set([id(p.doi),id(p.id)]);
  function item(url,reason,record,key=id(url)) {
    const local = pages.get(key);
    const paper = works[local];
    record ||= records.get(key);
    const title = paperTitle(paper?.title) || paperTitle(p.reference_titles?.[url]) || paperTitle(record?.title);
    const date = paper ? year(paper) : record?.year;
    const label = title || "Untitled paper";
    if(record?.match==="author" && !reason.startsWith("By "))reason+=" · By "+record.authors.join(", ");
    return {url,local,record,caption:title,title:date ? label+" ("+date+")" : label,reason:reason+(record?.archived?" · Archived":""),archived:!!record?.archived};
  }
  function collect(urls,reason,reverse) {
    const items=[];
    for (const url of urls || []) {
      const key=id(url);
      if (!key)continue;
      if (used.has(key)) {
        // Deduplicate nodes, not directions. A cited paper may cite back.
        const ref=reverse?.get(key);
        if(ref)ref.reciprocal=true;
        continue;
      }
      used.add(key);
      items.push(item(url,reason,undefined,key));
    }
    return items;
  }
  // DOI and OpenAlex lists overlap. Prefer resolvable identifiers, and
  // replace OpenAlex IDs with the saved titles when a bibliography exists.
  const refs = collect(p.references?.length ? p.references : p.referenced_works,"Referenced");
  const incoming = collect(p.citations,"Cites this paper",new Map(refs.map(r=>[id(r.url),r])));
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
  const identifiers = a=>[a.author?.id,a.author?.orcid||a.raw_orcid].filter(Boolean);
  const by = new Set((p.authorships || []).flatMap(identifiers));
  const sameAuthor = a=>identifiers(a).some(key=>by.has(key));
  for (const other of works) {
    if (p===other || used.has(id(other.doi || other.id)) || used.has(id(other.id))) continue;
    if (refIDs.has(other.id)) {
      refs.push(item(other.doi||other.id,"Referenced"));
    } else {
      const same = other.authorships?.filter(sameAuthor) || [];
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
  const lists=groups.map((rows,i)=>rows.length && list(titles[i],rows));
  if (p.referenced_works?.length && p.references?.length) {
    list("OpenAlex references",p.referenced_works.map(url=>item(url,"OpenAlex reference")));
  }
  const authors=(p.authorships||[]).filter(a=>name(a));
  // Keep the paper and its lists usable if the optional renderer is absent.
  $("connections").hidden=!window.networkGraph || (!authors.length && !connections.length);
  if ($("connections").hidden) return;
  // Keep the layout stable and bounded for widely cited works. The full
  // lists stay searchable and paginated regardless of the canvas budget.
  const caption=paperTitle(p.title)||"Untitled paper";
  const root={key:"root",caption,title:hover(p.doi||p.id,caption),color:palette[3],priority:10000,
    byline:authors,work:p,community:-1};
  const nodes=[root],edges=[],papers=new Map(),writers=new Map(),places=new Map(),citations=new Set();
  const lanes=[[],[],[]],versions=new Map();
  const credits = entry => works[entry.local]?.authorships || entry.record?.authorships ||
    p.reference_authors?.[entry.url]?.map(author=>({author,institutions:author.institutions})) || [];
  function register(point) {
    const {work,item}=point;
    for(const url of [work?.id,work?.doi,item?.url,item?.record?.work])
      if(url)papers.set(id(url),point);
    point.people=new Set();
    point.places=new Set();
    for(const a of point.byline) {
      // An identical display name is not enough to link two researchers.
      const ids=identifiers(a);
      const person=ids.map(key=>writers.get(key)).find(Boolean) || {author:a,label:name(a),papers:new Set()};
      for(const key of ids)writers.set(key,person);
      person.papers.add(point);
      point.people.add(person);
      // An affiliation belongs to this publication. Never propagate it
      // to another paper merely because the author appears on both.
      for(const org of a.institutions||[]) {
        if(!org.display_name)continue;
        const key=org.id || org.display_name;
        if(!places.has(key))places.set(key,{label:org.display_name,papers:new Set(),people:new Set()});
        const place=places.get(key);
        place.papers.add(point);
        place.people.add(person);
        point.places.add(place);
      }
    }
  }
  register(root);
  function cite(a,b) {
    const pair=a.key+">"+b.key;
    if(a===b || citations.has(pair))return;
    citations.add(pair);
    edges.push({a,b,label:"cites",weight:1,color:a===root?palette[0]:palette[1]});
  }
  const fields=[p.references?.length?"references":"referenced_works","citations","related_works"];
  const more=[];
  groups.forEach((items,k)=>{
    // Keep unresolved identifiers searchable without sorting or drawing
    // thousands of anonymous records. Only lay out a bounded title sample.
    const ranked=items.filter(r=>r.caption);
    for(const r of ranked) {
      r.byline=credits(r).filter(name);
      r.shared=r.byline.filter(sameAuthor).length;
    }
    ranked.sort((a,b)=>b.shared-a.shared || Number(b.archived)-Number(a.archived) ||
      Number(b.local!=null)-Number(a.local!=null) || Number(!!b.byline.length)-Number(!!a.byline.length));
    // Keep the initial papers visible when drilling into a bibliography.
    // Only the current extra batch needs cards, even after thousands of hits.
    const initial=ranked.slice(0,100);
    const remaining=[...ranked.slice(100),...items.filter(r=>!r.caption)];
    const batch=batches[k].length;
    const next=remaining.slice(batch*100,batch*100+100);
    // Keep earlier titles available to search and the complete list even
    // when their cards have been replaced by the next hundred.
    let loaded=0;
    for(let i=0;i<Math.min(batch*100,remaining.length);i++) {
      const r=remaining[i];
      const result=batches[k][Math.floor(i/100)][r.url];
      if(result) {
        r.title=r.caption=paperTitle(result[0]);
        r.byline=result[1].map(author=>({author,institutions:author.institutions}));
        r.shared=r.byline.filter(sameAuthor).length;
      }
      if(r.caption && i>=(batch-1)*100) {
        r.loaded=true;
        initial.push(r);
        loaded++;
      }
    }
    if(remaining.length) {
      const count=remaining.length-batch*100;
      const caption=batch && !loaded?"No titles found":count>0?"+"+count.toLocaleString()+" other "+(count===1?"paper":"papers"):loaded+" more "+(loaded===1?"paper":"papers");
      more[k]={key:"more-"+k,caption,title:caption,lane:k,color:palette[k],community:-1,
        priority:900,more:true,next,batch,people:new Set(),places:new Set()};
    }
    for(const [j,record] of initial.entries()) {
      const work=works[record.local] || record.record;
      // Conference and journal versions can carry different DOIs. Fold
      // only complete matching bylines with stable IDs and identical titles.
      const ids=record.byline.map(a=>identifiers(a)[0]);
      const version=ids.length>1 && ids.length<32 && ids.every(Boolean)
        ? JSON.stringify([record.caption.toLowerCase(),...ids]) : null;
      const urls=[record.url,work?.id,work?.doi,record.record?.work].filter(Boolean);
      const existing=urls.map(u=>papers.get(id(u))).find(Boolean) || versions.get(version);
      const point=existing || {key:k+"-"+j,caption:record.caption,title:hover(record.url,record.title,record.reason),
        item:record,byline:record.byline,work,lane:k,priority:500-j,versions:[]};
      if(version)versions.set(version,point);
      if(existing) {
        for(const url of urls)papers.set(id(url),point);
        if(point!==root)point.versions.push(record);
      } else {
        nodes.push(point);
        lanes[k].push(point);
        register(point);
      }
      if(k===0)cite(root,point);
      if(k===1 || record.reciprocal)cite(point,root);
    }
  });
  for(const point of nodes) {
    for(const url of point.work?.referenced_works||[]) {
      const target=papers.get(id(url));
      if(target)cite(point,target);
    }
  }
  function cluster(partition,colors) {
    // Cluster coauthors across all three columns. A large collaboration
    // should carry no more weight per author than a two-person paper.
    const authors=new Map(),coauthors=[];
    for(const node of nodes) {
      const people=[...node.people];
      for(const person of people)if(!authors.has(person))authors.set(person,authors.size);
      for(let i=0;i<people.length;i++)
        for(let j=0;j<i;j++)coauthors.push([authors.get(people[i]),authors.get(people[j]),1/(people.length-1)]);
    }
    const teams=partition({count:authors.size,edges:coauthors});
    const swatches=new Map();
    for(const [person,i] of authors) {
      const team=teams[i];
      if(team<0)continue;
      if(!swatches.has(team))swatches.set(team,colors[swatches.size%colors.length]);
      person.color=swatches.get(team);
    }
    // Run NetworkGraph's Leiden partition inside each citation direction.
    // Posting lists avoid pairwise scans of large bibliographies. Common
    // references and large institutions get less weight than repeat authors.
    let next=0;
    for(const [k,lane] of lanes.entries()) {
      if(!lane.length)continue;
      const links=[],postings=new Map();
      function add(key,i,weight) {
        if(!postings.has(key))postings.set(key,[]);
        const peers=postings.get(key);
        for(const j of peers.slice(-8))links.push([j,i,weight]);
        peers.push(i);
      }
      lane.forEach((node,i)=>{
        for(const a of node.people)add(a,i,6);
        for(const org of node.places)add(org,i,2);
        for(const ref of (node.work?.referenced_works||[]).slice(0,64))add(ref,i,.25);
      });
      const labels=partition({count:lane.length,edges:links});
      const clusters=new Map();
      lane.forEach((point,i)=>{
        const label=labels[i]===-1 ? point.key : labels[i];
        if(!clusters.has(label))clusters.set(label,[]);
        clusters.get(label).push(point);
      });
      // Keep collaborators together while preserving priority for the
      // selected authors' work and for papers in this collection.
      // Put the new groups next to the button that revealed them.
      const ordered=[...clusters.values()].sort((a,b)=>
        Number(b.some(m=>m.item.loaded))-Number(a.some(m=>m.item.loaded)) ||
        b[0].item.shared-a[0].item.shared ||
        b.length-a.length || b[0].priority-a[0].priority);
      for(const members of ordered) {
        const community=members.length>1?next++:-1;
        const counts=new Map();
        for(const m of members)for(const key of [...m.places,...m.people])counts.set(key,(counts.get(key)||0)+1);
        const lead=[...counts].filter(([,n])=>n>1).sort((a,b)=>b[1]-a[1])[0]?.[0];
        for(const m of members) {
          m.community=community;
          m.color=community<0?palette[k]:colors[community%colors.length];
          // Never present a cluster's most prolific author as a
          // contributor to a paper they didn't actually write.
          m.lead=m.people.has(lead)||m.places.has(lead)?lead:null;
        }
      }
      lanes[k]=ordered.flat();
    }
  }

  // Size the graph to its titled papers. Large bibliographies use shorter
  // rows, with the saved lists still containing every unresolved identifier.
  const [references,citing,relatedPapers]=lanes.map((lane,k)=>lane.length+Number(!!more[k]));
  const longest=Math.max(references,citing);
  const sideHeight=Math.max(54*longest,Math.min(112*longest,1050));
  const middleHeight=220+Math.min(112*relatedPapers,Math.max(850,54*relatedPapers));
  const map=$("map");
  map.style.setProperty("--wide",Math.max(sideHeight,middleHeight)+64+"px");
  map.style.setProperty("--narrow",224+sideHeight+relatedPapers*68+"px");
  for(const k of [0,2,1]) {
    const badge=make("span");
    const total=groups[k].length;
    if(k===2)badge.append(["Selected paper",year(p)].filter(Boolean).join(" · "));
    if(total) {
      const label=k===2?"Related":titles[k];
      const button=action(label+" · "+total.toLocaleString(),()=>{
        lists[k].open=true;
        lists[k].scrollIntoView({block:"start"});
      });
      button.title=k===1?"View all citing papers":"View all "+titles[k].toLowerCase();
      badge.append(button);
    } else if(k!==2)badge.append(titles[k]+" · 0");
    $("legend").append(badge);
  }
  function arrange(w,h) {
    const small=w<650;
    function position(node,x,top,width,height) {
      if(!node.original) {
        node.x=(x-w/2)/(w-82);
        node.y=(top+height/2-h/2)/(h-86);
      }
      node.width=Math.round(width);
      node.baseHeight=Math.floor(height);
      node.expandedHeight=node===root?height:162;
    }
    position(root,w/2,18,small?w-32:w*.30,small?148:202);
    for(const [k,papers] of lanes.entries()) {
      const lane=more[k]?[more[k],...papers]:papers;
      if(!lane.length)continue;
      const other=k===2;
      const width=small?(other?w-32:w*.5-26):w*.30;
      const x=other?w/2:k===0?width/2+12:w-width/2-12;
      const top=other?(small?184+sideHeight:238):(small?184:18);
      const space=small?(other?68*lane.length:sideHeight):h-64-(other?220:0);
      const step=Math.min(112,space/lane.length);
      for(const [i,node] of lane.entries()) {
        node.section=other?(node.item?.shared>1?"Other work together":node.item?.shared?"Other work":"Related"):titles[k];
        position(node,x,top+i*step,width,step-8);
      }
    }
    return nodes;
  }
  async function loadMore(point,button) {
    const k=point.lane;
    const urls=new Set(point.next.filter(r=>!r.caption).map(r=>r.url));
    const indices=[];
    (p[fields[k]]||[]).forEach((url,i)=>{if(urls.delete(url))indices.push(i);});
    let results={};
    if(indices.length) {
      // Snapshot frames cannot read admin data. Only the signed-in view
      // requests new metadata, by index into the authorized saved paper.
      const url=explore(null,current);
      url.searchParams.set("titles",fields[k]);
      url.searchParams.set("indices",indices.join(","));
      button.disabled=true;
      button.textContent="Loading…";
      try {
        const response=await fetch(url);
        if(!response.ok)throw Error(response.status);
        results=await response.json();
      } catch {
        button.disabled=false;
        button.textContent="Retry";
        return;
      }
    }
    if(p!==works[current])return;
    batches[k].push(results);
    showGraph(p,data,batches);
    if($("search").value)search();
  }
  let selected,highlight;
  function select(key) {
    selected=key===selected?null:key;
    highlight(selected?.papers);
    if(!selected)return $("inspect").replaceChildren();
    const rows=[...key.papers];
    const peers=new Set((key.people?[...key.people]:rows.flatMap(m=>[...m.people])).filter(a=>a!==key).map(a=>a.label));
    const title=key.label+" · "+rows.length+(rows.length===1?" paper":" papers");
    const info=make("div");
    info.append(make("strong",title));
    if(peers.size)info.append(make("div",(key.author?"Coauthors":"Authors")+" · "+[...peers].slice(0,10).join(", ")));
    const buttons=make("div","","buttons");
    if(key.author)authorLinks(buttons,key.author);
    buttons.append(action("Clear",()=>select(key)));
    $("inspect").replaceChildren(info,buttons);
    if(rows.length>1) {
      const list=make("div","","rows");
      for(const point of rows)list.append(action(point.caption,()=>activate(point)));
      $("inspect").append(list);
    }
    $("inspect").scrollIntoView({block:"nearest"});
  }
  function activate(point) {
    selected=null;
    highlight(null);
    const entry=point.item;
    if(!point.versions?.length && entry?.local!=null)return choose(entry.local);
    if(!point.versions?.length && entry?.record?.has_paper)return location.assign(explore(entry.record.id));
    if(entry) {
      inspect(entry);
      for(const version of point.versions)$("inspect").append(rowActions(version));
    }
    else $("inspect").replaceChildren(make("strong",caption));
    const byline=make("div","","buttons");
    for(const key of [...point.people,...point.places])byline.append(action(key.label,()=>select(key)));
    $("inspect").append(byline);
    $("inspect").scrollIntoView({block:"nearest"});
  }
  function card(box,point,v) {
    if(point.more) {
      if(box.childElementCount)return;
      const k=point.lane;
      box.classList.add("more");
      box.append(make("strong",point.caption));
      const controls=make("div");
      if(point.batch)controls.append(action("← Back",()=>{
        batches[k].pop();
        showGraph(p,data,batches);
      }));
      if(point.next.length) {
        const label="Load "+point.next.length+" more";
        const missing=point.next.some(r=>!r.caption);
        if(missing && !saved && collectionURL) {
          const url=explore(null,current);
          url.searchParams.set("previewer_load",fields[k]);
          const open=link(url,label+" ↗");
          open.title="Load titles in collection";
          controls.append(open);
        } else if(!missing || (saved && canLoadTitles)) {
          const button=action(label,()=>loadMore(point,button));
          controls.append(button);
          point.load=button;
        }
      }
      if(!point.next.length || !controls.childElementCount)controls.append(action("View all",()=>{
        lists[k].open=true;
        lists[k].scrollIntoView({block:"start"});
      }));
      box.append(controls);
      return;
    }
    // Reuse the actual buttons during pan, hover and zoom so keyboard
    // focus and the target under the pointer stay put.
    const detail=point.height>=150 && point!==root;
    box.classList.toggle("dense",point.height<98);
    if(box.detail!==detail || box.small!==v.small) {
      box.replaceChildren();
      box.selected=undefined;
      box.detail=detail;
      box.small=v.small;
      const heading=make("div","","groupName");
      if(point.lead) {
        const group=action(point.lead.label+" · "+point.lead.papers.size+" papers",()=>select(point.lead));
        group.identity=point.lead;
        if(point.lead.color)group.style.setProperty("--author",point.lead.color);
        heading.append(group);
      }
      if(point.lane===2 || point.lane!=null && detail)
        heading.prepend(make("b",point.section));
      if(point.versions?.length)heading.append(make("b",(point.versions.length+1)+" versions"));
      const title=action(point.caption,()=>v.onActivate(point));
      title.className="paperTitle";
      title.title=point.title;
      const byline=make("div","","byline");
      const affiliations=make("div","","places");
      for(const [keys,target] of [[point.people,byline],[point.places,affiliations]]) {
        for(const key of keys) {
          if(key===point.lead && !key.author && keys.size>1 && !detail)continue;
          const button=action(key.label,()=>select(key));
          button.identity=key;
          if(key.color)button.style.setProperty("--author",key.color);
          target.append(button);
        }
      }
      box.classList.toggle("primary",point===root);
      box.classList.toggle("expanded",detail);
      box.append(heading,title,byline,affiliations);
    }
    if(box.selected!==selected) {
      box.selected=selected;
      for(const button of box.querySelectorAll("button")) {
        if(button.identity)button.setAttribute("aria-pressed",String(button.identity===selected));
      }
    }
  }
  draw ??= window.networkGraph($("map"));
  for(const point of more)if(point) {
    nodes.push(point);
    if(point.lane===0)cite(root,point);
    if(point.lane===1)cite(point,root);
  }
  highlight=draw(nodes,edges,activate,{cluster,arrange,card});
  const requested=previewerParams.get("previewer_load");
  if(saved && requested) {
    previewerParams.delete("previewer_load");
    writeState({load:null},true);
    more[fields.indexOf(requested)]?.load?.click();
    map.scrollIntoView({block:"start"});
  }
}
const previewerParams = new URLSearchParams(location.search);
function writeState(params, replace) {
  const url = new URL(location.href);
  for (const [name,value] of Object.entries(params)) {
    if(value==null) url.searchParams.delete("previewer_"+name);
    else url.searchParams.set("previewer_"+name,value);
  }
  if (location.protocol !== "file:") history.replaceState(null,"",url);
  if(parent!==window) parent.postMessage({type:"archivebox-previewer-state",params,replace},"*");
}
async function choose(index) {
  if (current != null && current !== index) writeState({paper:String(index)},false);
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
  if (saved && !lookups.has(index)) {
    const url = new URL(location.href);
    url.searchParams.set("previewer_paper",index);
    url.searchParams.set("neighbors","1");
    lookups.set(index,fetch(url).then(r=>{if(!r.ok)throw Error(r.status);return r.json();}));
  }
  let data={};
  try {data=await lookups.get(index)||{};}
  catch {lookups.delete(index);}
  if (index===current) {
    // The paper and bibliography are still usable if the graph fails.
    // Keep its error local instead of replacing an already rendered title.
    try {
      showGraph(paper,data);
    } catch (error) {
      console.error(error);
      $("connections").hidden=true;
    }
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
      if(![entry.title,entry.url,entry.reason].join(" ").toLowerCase().includes(q) &&
         !entry.byline?.some(a=>authorMatches(a,q)))continue;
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
// Complete papers have a canonical URL. Reference-only nodes participate in
// the graph without turning every citation into a separate saved paper.
function papers(document) {
  const nodes = document["@graph"], incoming = new Map(), titles = {}, bylines = {}, aliases = new Map();
  const byline = person => ({
    display_name:person.name, id:person["@id"], orcid:person.identifier || person.sameAs,
    institutions:(person.affiliation || []).map(org => ({id:org["@id"],display_name:org.name})),
  });
  for (const node of nodes) {
    const key = node["@id"];
    if (node.sameAs) aliases.set(key,node.sameAs);
    for (const url of [key,node.sameAs].filter(Boolean)) {
      if (node.headline) titles[url] = node.headline;
      if (node.author) bylines[url] = node.author.map(byline);
    }
    for (const ref of node.citation || []) {
      if (!incoming.has(ref["@id"])) incoming.set(ref["@id"],[]);
      incoming.get(ref["@id"]).push(key);
    }
  }
  return nodes.filter(node => node.url).map(node => {
    const key = node["@id"], refs = (node.citation || []).map(r => r["@id"]);
    const counts = node.interactionStatistic || [];
    return {
      title:node.headline, doi:node.identifier, id:node.sameAs || key, abstract:node.description,
      publication_date:node.datePublished,publication_year:Number(node.datePublished?.slice(0,4)),
      publisher:node.publisher?.name, type:node.genre, event:node.publication,
      "container-title":[node.isPartOf?.name], volume:node.isPartOf?.isPartOf?.volumeNumber, issue:node.isPartOf?.issueNumber,
      page:node.pagination,biblio:{first_page:node.pageStart,last_page:node.pageEnd},
      topics:(node.keywords || []).map(display_name=>({display_name})),
      locations:(node.encoding || []).map(media=>({pdf_url:media.contentUrl,landing_page_url:media.url,is_oa:media.isAccessibleForFree})),
      authorships:(bylines[key] || []).map(author=>({author,institutions:author.institutions})),
      counts_by_year:counts.filter(n=>n.startTime).map(n=>({year:Number(n.startTime.slice(0,4)),cited_by_count:n.userInteractionCount})),
      cited_by_count:counts.find(n=>!n.startTime)?.userInteractionCount,
      reference_titles:titles, reference_authors:bylines, references:refs.filter(r=>r.startsWith("https://doi.org/")),
      referenced_works:refs.map(r=>aliases.get(r)||r).filter(r=>r.startsWith("https://openalex.org/")),
      citations:incoming.get(key)||[], related_works:(node["http://purl.org/dc/terms/relation"] || []).map(r=>r["@id"]),
    };
  });
}

async function start() {
  if(saved){
    works=papers(JSON.parse(saved.textContent));
    lookups.set(paperIndex,JSON.parse($("saved-links").textContent));
    $("download").href=URL.createObjectURL(new Blob([saved.textContent],{type:"application/ld+json"}));
  }else{
    const file=new URL(output);
    $("files").href=new URL("./",output).href+directory;
    const source = new URL(file);
    source.searchParams.set("preview","1");
    source.searchParams.set("raw","1");
    source.searchParams.set("previewer","source");
    $("raw").href=source.href;
    $("download").href=file.href;
    const response=await fetch(file);
    if(!response.ok)throw Error(response.status);
    works=papers(await response.json());
  }
  works.forEach((p,i)=>{for(const k of [p.doi,p.id])if(k)pages.set(id(k),i);});
  $("search").oninput=()=>{
    writeState({filter:$("search").value || null},true);
    search();
  };
  const requested = Number(previewerParams.get("previewer_paper"));
  const index = Number.isInteger(requested) && works[requested] ? requested : paperIndex;
  $("search").value=previewerParams.get("previewer_filter") || "";
  await choose(index);
  search();
}
start().catch(error=>{
  console.error(error);
  document.querySelector("h2").textContent="Unable to display the saved paper";
});
