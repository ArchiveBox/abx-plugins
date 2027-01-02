import "./foliate.bundle.js";

const view = document.querySelector("foliate-view");
const contents = document.querySelector("#contents");
const nav = document.querySelector("nav");
const links = new Map();
const progress = document.querySelector("input");
const status = document.querySelector("p");
const source = new URL(document.body.dataset.url, location.href);
const options = new URLSearchParams(location.search);
source.searchParams.delete("preview");
source.searchParams.delete("previewer");

// A reading position may be hundreds of chapters down the list.
contents.ontoggle = event => {
  if (event.newState === "open") nav.querySelector("[aria-current]")?.scrollIntoView({block: "nearest"});
};

// EPUB metadata may contain a localized value or a list of contributors.
function label(value) {
  if (Array.isArray(value)) return value.map(label).filter(Boolean).join(", ");
  if (value && typeof value === "object") return label(value.name ?? Object.values(value)[0]);
  return value || "";
}

function chapters(items, level = 0) {
  for (const item of items ?? []) {
    if (item.href) {
      const button = document.createElement("button");
      button.style.setProperty("--level", Math.min(level, 5));
      if (!level) button.dataset.section = "";
      button.textContent = item.label;
      button.onclick = () => {
        contents.hidePopover();
        view.goTo(item.href);
      };
      nav.append(button);
      links.set(item.href, button);
    }
    chapters(item.subitems, level + 1);
  }
}

function keyboard(event) {
  if (event.key === "Escape" && contents.matches(":popover-open")) return contents.hidePopover();
  if (event.altKey || event.metaKey || event.ctrlKey || /INPUT|SELECT|TEXTAREA/.test(event.target.tagName)) return;
  if (event.key === "ArrowRight") view.goRight();
  else if (event.key === "ArrowLeft") view.goLeft();
  else return;
  event.preventDefault();
}

let size = 18;
progress.oninput = () => progress.style.setProperty("--position", progress.value / 10 + "%");
function textSize(delta) {
  size = Math.min(34, Math.max(12, size + delta));
  view.renderer.setStyles?.("body {font-size:" + size + "px !important;line-height:1.6 !important}");
}

try {
  // Direct downloads already belong to their original producer. A metadata
  // card can only select a local book file in a known output directory.
  if (source.pathname.endsWith("/books.ldjson")) {
    const listing = await fetch(source);
    if (!listing.ok) throw Error(listing.status);
    const first = JSON.parse((await listing.text()).split("\n")[0]);
    const match = /^\.\.\/(staticfile|ao3\/files|googledocs\/files)\/([^/\\]+\.(?:epub|mobi|azw3?|fb[2z]|fb2\.zip|cbz))$/i.exec(first.contentUrl);
    if (!match) throw Error("Missing book");
    source.pathname = new URL("../" + match[1] + "/" + encodeURIComponent(match[2]), source).pathname;
  }
  const response = await fetch(source);
  if (!response.ok) throw Error(response.status);
  // Use the original file, including its folder. Revisions, preview modes
  // and the metadata card all refer to the same position on this origin.
  const positionKey = "ebooks:position:" + source.pathname;
  let lastLocation = options.get("previewer_cfi");
  try {
    lastLocation ||= localStorage.getItem(positionKey);
  } catch {
    // A sandbox can deny storage while still allowing local reading.
  }
  const book = new File([await response.blob()], source.pathname.toLowerCase(), {type: response.headers.get("Content-Type") || ""});
  view.addEventListener("external-link", event => event.preventDefault());
  view.addEventListener("load", event => {
    event.detail.doc.addEventListener("keydown", keyboard);
    // Native light dismissal stops at the book's sandboxed iframe boundary.
    event.detail.doc.addEventListener("pointerdown", () => contents.hidePopover());
  });
  view.addEventListener("relocate", ({ detail }) => {
    const { fraction, tocItem, cfi } = detail;
    if (Number.isFinite(fraction)) {
      progress.value = Math.round(1000 * fraction);
      progress.oninput();
      document.querySelector("output").textContent = Math.round(100 * fraction) + "%";
    }
    nav.querySelector("[aria-current]")?.removeAttribute("aria-current");
    links.get(tocItem?.href)?.setAttribute("aria-current", "location");
    if (cfi) {
      // A CFI tracks the text across changes in font size and viewport.
      // Save immediately because changing files removes this entire frame.
      try {
        localStorage.setItem(positionKey, cfi);
      } catch {
        // The permalink still works when storage is disabled or full.
      }
      parent.postMessage({type: "archivebox-previewer-state", params: {cfi}, replace: true}, "*");
    }
    status.hidden = true;
    view.dataset.state = "ready";
  });
  await view.open(book);
  view.renderer.setAttribute("max-column-count", "1");
  const metadata = view.book.metadata;
  document.querySelector("strong").textContent = label(metadata?.title) || document.title;
  document.querySelector("#author").textContent = label(metadata?.author);
  chapters(view.book.toc);
  document.querySelector("#previous").onclick = () => view.prev();
  document.querySelector("#next").onclick = () => view.next();
  document.querySelector("#smaller").onclick = () => textSize(-2);
  document.querySelector("#larger").onclick = () => textSize(2);
  document.querySelector(".controls").hidden = !view.renderer.setStyles;
  progress.onchange = () => view.goToFraction(Number(progress.value) / 1000);
  document.addEventListener("keydown", keyboard);
  textSize(0);
  // The surrounding file browser owns the permalink and history.
  await view.init({ lastLocation });
} catch (error) {
  status.textContent = "Unable to open book";
  view.dataset.state = "error";
  console.error(error);
}
