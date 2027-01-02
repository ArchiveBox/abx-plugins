// Each streamed group has one authorized metadata URL. The collection never
// needs to open the original books or trust remote URLs from a saved record.
customElements.define("abx-books", class extends HTMLElement {
  async connectedCallback() {
    if (this.loaded) return;
    this.loaded = true;
    const files = JSON.parse(this.dataset.files || "{}");
    const url = files["ebooks/books.ldjson"];
    let books = [];
    if (url) {
      try {
        const response = await fetch(url);
        if (response.ok) books = await response.json();
      } catch {
        // The original remains readable if the optional metadata was evicted.
      }
    }
    const byPath = new Map();
    if (Array.isArray(books)) {
      for (const book of books) {
        const path = book?.contentUrl;
        if (typeof path === "string") byPath.set(path.startsWith("../") ? path.slice(3) : "ebooks/" + path, book);
      }
    }
    // A catalog page often offers the same edition in several formats.
    // Group only within this snapshot so separate captures stay selectable.
    const editions = new Map();
    for (const card of this.querySelectorAll(".card")) {
      const path = card.dataset.path;
      const format = path.split(".").pop().toUpperCase();
      const book = byPath.get(path);
      const title = card.querySelector(".title-text");
      const authors = card.querySelector(".book-authors");
      const cover = card.querySelector(".card-thumbnail");
      if (typeof book?.name === "string") title.textContent = book.name;
      else if (this.children.length > 1) title.textContent = path.split("/").pop();
      const names = Array.isArray(book?.author) ? book.author.map(person => person?.name).filter(Boolean) : [];
      if (book?.name && names.length) {
        const key = JSON.stringify([book.name, names]);
        const primary = editions.get(key);
        if (primary) {
          let formats = primary.querySelector("select");
          if (!formats) {
            formats = document.createElement("select");
            formats.setAttribute("aria-label", "Editions of " + book.name);
            formats.addEventListener("change", () => location.assign(formats.value));
            const original = primary.querySelector(".card-media");
            formats.add(new Option(original.dataset.format, original.querySelector(".card-thumbnail").href));
            original.append(formats);
          }
          const number = Array.from(formats.options).filter(option => option.text.split(" ")[0] === format).length;
          formats.add(new Option(format + (number ? " " + (number + 1) : ""), cover.href));
          card.remove();
          continue;
        }
        editions.set(key, card);
      }
      authors.textContent = names.join(", ");
      authors.title = authors.textContent;
      title.title = title.textContent;
      cover.setAttribute("aria-label", "Read " + title.textContent);
      card.querySelector(".card-media").dataset.format = format;
      cover.querySelector("span").textContent = title.textContent;
      const imageUrl = files["ebooks/" + book?.image];
      if (imageUrl) {
        const image = new Image();
        image.alt = "";
        image.loading = "lazy";
        image.decoding = "async";
        image.onerror = () => image.remove();
        // Admin thumbnails crop portrait images to a square. Load the
        // complete saved cover from the same authorized snapshot instead.
        const file = new URL(card.dataset.url, location.href);
        const prefix = "../".repeat(path.split("/").length - 1);
        image.src = new URL(prefix + "ebooks/" + encodeURIComponent(book.image) + "?raw=1", file);
        cover.append(image);
      }
    }
  }
});
