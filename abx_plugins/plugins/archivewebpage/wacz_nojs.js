// ReplayWeb.page serves its installed UI and the archive through one worker.
// Keep the UI operational while sandboxing every document in wabac's replay
// namespace, including nested frames and responses from its persistent cache.
;(() => {
  const worker = self.sw;
  if (!worker?.replayPrefix || typeof worker.handleFetch !== "function") {
    throw new Error("Missing ReplayWeb.page document handler");
  }
  const handleFetch = worker.handleFetch;
  // Tell the installed viewer that the regular replay document is passive.
  // Only a second, opaque frame may execute code from the recording.
  worker.archiveboxScriptless = true;
  worker.handleFetch = async function (event) {
    const response = await handleFetch.call(this, event);
    if (!event.request.url.startsWith(this.replayPrefix) || !response.body) return response;

    const headers = new Headers(response.headers);
    headers.set("X-ArchiveBox-Replay", "scriptless");
    // Keep upstream restrictions and stream the original bytes. A document
    // policy alone cannot prevent a script being used as a subresource.
    // Opaque origins lose their service worker, sending nested documents and
    // stylesheets to the HTTP server instead of reading them from the WACZ.
    // Preserve worker control, but grant no script, form or navigation tokens.
    headers.append("Content-Security-Policy",
      "sandbox allow-same-origin; script-src 'none'; object-src 'none'; form-action 'none'; connect-src 'none'; worker-src 'none'; base-uri 'none'");
    headers.set("X-Content-Type-Options", "nosniff");
    if (/(?:java|ecma)script/i.test(headers.get("Content-Type") || "")) {
      headers.set("Content-Type", "text/plain; charset=utf-8");
    }
    return new Response(response.body, {status: response.status, statusText: response.statusText, headers});
  };
})();
