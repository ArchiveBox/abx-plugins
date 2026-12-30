#!/usr/bin/env -S abxpkg run --script --deps-from=../chrome/config.json:required_binaries,config.json:required_binaries python3
# /// script
# requires-python = ">=3.12"
# ///

import os
import errno
import base64
import hashlib
import json
import re
import shutil
import tempfile
from pathlib import Path

from abx_plugins.plugins.base.utils import load_config, write_text_atomic


EXTENSION_NAME = "archivewebpage"

config = load_config(hydrate_binaries=False, hydrate_user_agent=False)
if not config.ARCHIVEWEBPAGE_ENABLED:
    raise SystemExit(0)

extensions_dir = Path(os.environ["CHROMEWEBSTORE_EXTENSIONS_DIR"])
metadata_path = extensions_dir / f"{EXTENSION_NAME}.extension.json"
if not metadata_path.is_file():
    raise RuntimeError(f"Chrome extension metadata was not prepared: {metadata_path}")
metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
manifest_path = Path(metadata["unpacked_path"]) / "manifest.json"
if not manifest_path.is_file():
    raise RuntimeError(f"Chrome extension manifest was not prepared: {manifest_path}")

personas = Path(os.environ["PERSONAS_DIR"])
crawl = Path(os.environ["CRAWL_DIR"])
source = manifest_path.parent
version = json.loads(manifest_path.read_text())["version"]
if version != "0.17.5":
    raise RuntimeError("ArchiveWeb.page service-worker patch requires release 0.17.5")
destination = personas / ".archivewebpage" / f"{version}-service-workers16"
# The provider pins the release ZIP. Check its original worker and the
# exact patched output so a warm crawl can verify both files without
# rebuilding the multi-megabyte script. Keep the full patch checks for
# other installations of this version supplied through the env provider.
with (source / "bg.js").open("rb") as worker:
    pinned = hashlib.file_digest(worker, "sha256").hexdigest() == (
        "8f3d467f52d77e1e2026549dab005ff3d04181c5af8a3e989689600d000e5c51"
    )


def prepare_extension() -> str:
    script = (source / "bg.js").read_text()
    # ArchiveWeb.page 0.17.5 normalizes sha-256: to sha256: before looking
    # up deduplicated bodies in IndexedDB. Store them under that same key
    # or WACZ export silently drops responses larger than 1024 bytes.
    # Inline responses otherwise get a different CDX label (sha-256:) at
    # export than their WARC-Payload-Digest (sha256:). Set the digest here
    # without changing the later size check for separate payload storage.
    old_digest = 'e.payload&&e.payload.length>this.minDedupSize&&(e.digest||(e.digest=await(0,vt.Yl)(e.payload,"sha-256")))'
    if script.count(old_digest) != 1:
        raise RuntimeError(
            "ArchiveWeb.page payload digest patch does not match pinned release",
        )
    script = script.replace(
        old_digest,
        'e.payload&&(e.digest||(e.digest=await(0,vt.Yl)(e.payload,"sha-256","sha256")))',
    )
    # V8's crawl seed deliberately repeats Math.random() after a worker restart.
    # AWP uses that RNG for persistent collection IDs: a restarted worker can
    # overwrite an existing collection instead of creating a new one. Storage
    # identities must remain unique independently of captured-page determinism.
    # These are the three bundled copies of wabac's randomId implementation; keep
    # its alphanumeric format while using the browser's unseeded Web Crypto UUIDs.
    old_random_id = (
        "return Math.random().toString(36).substring(2,15)"
        "+Math.random().toString(36).substring(2,15)"
    )
    if script.count(old_random_id) != 3:
        raise RuntimeError(
            "ArchiveWeb.page collection-ID patch does not match pinned release",
        )
    script = script.replace(
        old_random_id,
        'return crypto.randomUUID().replaceAll("-","")',
    )
    old = '"Network.setBypassServiceWorker",{bypass:!0}'
    if script.count(old) != 1:
        raise RuntimeError(
            "ArchiveWeb.page service-worker patch does not match pinned release",
        )
    # AWP bypasses workers in every recording session, including child frames.
    # That changes what the page does: ReplayWeb.page's worker-owned replay URLs
    # fall through to the website, recursively embed it, and eventually wedge the
    # renderer. Preserve normal worker handling so all extractors see the actual
    # page; AWP still records its Network response events and bodies.
    script = script.replace(old, '"Network.setBypassServiceWorker",{bypass:!1}')
    # Worker-generated responses have no bytes transferred over the network, even
    # when their body is nonempty. AWP's wire-byte gate otherwise silently drops
    # these bodies from the WACZ after the live page has rendered successfully.
    old_payload = 't.encodedDataLength&&(n=yield this.fetchPayloads(t,e,r,"Network.getResponseBody"))'
    if script.count(old_payload) != 1:
        raise RuntimeError(
            "ArchiveWeb.page worker-response patch does not match pinned release",
        )
    script = script.replace(
        old_payload,
        '(t.encodedDataLength||e.fromServiceWorker)&&(n=yield this.fetchPayloads(t,e,r,"Network.getResponseBody"))',
    )
    # A top-level worker response can commit its frame before loadingFinished,
    # without passing through Fetch interception. Removing that pending response
    # here archives a null body and prevents Network.getResponseBody from ever
    # running. Only commit an already acquired payload; leave the ordinary loading
    # completion path responsible for responses whose bodies are still pending.
    old_document = (
        "const r=this.removeReqResp(this.loaderId);return r&&this.fullCommit(r,t),!0"
    )
    if script.count(old_document) != 1:
        raise RuntimeError(
            "ArchiveWeb.page document-response patch does not match pinned release",
        )
    script = script.replace(
        old_document,
        "const r=this.pendingReqResp(this.loaderId,!0);"
        "return r&&r.payload&&(this.removeReqResp(this.loaderId),this.fullCommit(r,t)),!0",
    )
    # CDP reuses the network request ID across redirects. The old response's empty
    # payload and Fetch flag must not masquerade as the next response's acquired
    # body. Keep the redirect record, then start a fresh request/response lifecycle.
    redirect_patches = (
        (
            "const e=this.pendingReqResp(t.requestId);let r=null;",
            "let e=this.pendingReqResp(t.requestId);let r=null;",
        ),
        (
            "r=e.toDBRecord(null,this.pageInfo,this.archiveCookies)}e.fillRequest(t)",
            "r=e.toDBRecord(null,this.pageInfo,this.archiveCookies);"
            "this.removeReqResp(t.requestId);e=this.pendingReqResp(t.requestId)}e.fillRequest(t)",
        ),
    )
    for before, after in redirect_patches:
        if script.count(before) != 1:
            raise RuntimeError(
                "ArchiveWeb.page redirect-response patch does not match pinned release",
            )
        script = script.replace(before, after)
    # AWP has one status port per recorder. Concurrent helpers overwrite it, and
    # closing either helper can strand the other handshake. Subscribe every live
    # popup independently; moving or disconnecting a popup removes only that port.
    popup_patches = (
        # Only the two packaged extension documents may own a recorder port.
        (
            't.sender.url!==chrome.runtime.getURL("popup.html")',
            't.sender.url!==chrome.runtime.getURL("popup.html")&&t.sender.url!==chrome.runtime.getURL("helper.html")',
        ),
        # The packaged helper arms a blank tab before the navigation hook.
        # An inherited recorder can retain "about:blank" as its openUrl on
        # reassignment. Replaying that navigation races the navigation hook.
        # Keep real child navigations and interactive popup reloads intact.
        # Downloads and redirect responses can arrive before Page.frameNavigated.
        # AWP's toDBRecord drops them without a page ID. Reserve just the ID,
        # so a download can be recorded without indexing a blank page.
        (
            "yield this.start(),this.failureMsg=null,this.openUrl?",
            """this.abxBeforeNavigation = (!this.openUrl || this.openUrl === "about:blank") &&
                this.port?.sender?.url === chrome.runtime.getURL("helper.html") &&
                (yield chrome.tabs.get(this.tabId)).url === "about:blank";
            if (this.abxBeforeNavigation && !this.pageInfo.id) this.pageInfo.id = this.newPageId();
            yield this.start();
            this.failureMsg = null;
            if (this.abxBeforeNavigation) return;
            this.openUrl?""",
        ),
        # sessionInit already disables the cache for the recorded target.
        # Clearing the entire profile on each attach also evicts sibling
        # tabs' cached responses and contends with their outstanding I/O.
        (
            'yield this.send("Network.clearBrowserCache",null,t)',
            'this.abxBeforeNavigation||(yield this.send("Network.clearBrowserCache",null,t))',
        ),
        # _doAttach reports status while running is still false. Confirm
        # readiness at the state transition instead of waiting for a later
        # page event or periodic UI update in a busy extension renderer.
        (
            "yield this._doAttach(),this.running=!0,this.stopping=!1,",
            "yield this._doAttach(),this.running=!0,this.stopping=!1,"
            "this.abxBeforeNavigation&&this.doUpdateStatus(),",
        ),
        # startUpdates can precede recorder creation. Another popup or an inherited
        # tab recorder can appear before startRecording, whose existing-recorder
        # branch otherwise ignores the requesting port and never acknowledges it.
        # Subscribe at the actual start operation and report the existing state;
        # callers can then stop/reassign an inherited collection without losing it.
        (
            "let e=null;const{waitForTabUpdate:n}=r;",
            """if (r.port) {
            const recorder = self.recorders[t];
            recorder.popupPorts ??= new Set(recorder.port ? [recorder.port] : []);
            recorder.popupPorts.add(r.port);
            recorder.port = r.port;
            if (recorder.running) recorder.doUpdateStatus();
        }
        let e=null;const{waitForTabUpdate:n}=r;""",
        ),
        (
            'case"startUpdates":r=n.tabId,self.recorders[r]&&(self.recorders[r].port=t,self.recorders[r].doUpdateStatus()),t.postMessage(yield lg(gg));break;',
            """case"startUpdates": {
            const previous = self.recorders[r];
            previous?.popupPorts?.delete(t);
            if (previous?.port === t) previous.port = null;
            r = n.tabId;
            const recorder = self.recorders[r];
            if (recorder) {
                recorder.popupPorts ??= new Set(recorder.port ? [recorder.port] : []);
                recorder.popupPorts.add(t);
                recorder.port = t;
                recorder.doUpdateStatus();
            } else if (n.requireRecorder === true) {
                t.postMessage({
                    type: "status",
                    recording: false,
                    failureMsg: `ArchiveWeb.page recorder no longer exists for tab ${r}`,
                });
                break;
            }
            if (!n.requireRecorder) t.postMessage(yield lg(gg));
            break;
        }""",
        ),
        (
            "this.port){const e=this.getStatusMsg();this.port.postMessage(e)}",
            "(this.popupPorts?.size||this.port)){const e=this.getStatusMsg();for(const p of this.popupPorts||[this.port])p.postMessage(e)}",
        ),
        (
            "self.recorders[r]&&(self.recorders[r].port=null)",
            "self.recorders[r]?.popupPorts?.delete(t);if(self.recorders[r]?.port===t)self.recorders[r].port=null",
        ),
    )
    for before, after in popup_patches:
        if script.count(before) != 1:
            raise RuntimeError(
                "ArchiveWeb.page popup-port patch does not match pinned release",
            )
        script = script.replace(before, after)
    # Native cookie stripping deletes from a Headers view, but serializes the
    # original dictionary. Correct that dictionary too. Only archive records change:
    # the browser still sends authentication cookies to the original site.
    # Pass the native policy per recorder, never through shared extension storage.
    # Its asynchronous init must not overwrite a snapshot's explicit policy; child
    # recorders inherit the opener policy, and unconfigured recorders default safe.
    cookie_patches = (
        (
            'i.headers.delete("cookie")',
            '(i.headers.delete("cookie"),Object.keys(i.headersDict).forEach(k=>{'
            'if(k.toLowerCase()==="cookie")delete i.headersDict[k]}))',
        ),
        (
            "mg(r,{collId:e,port:t,autorun:i},n.url)",
            "mg(r,{collId:e,port:t,autorun:i,archiveCookies:n.archiveCookies},n.url)",
        ),
        (
            'this.archiveCookies="1"===(yield He("archiveCookies"))',
            'this.archiveCookies=(yield He("archiveCookies"),this.abxArchiveCookies??!1)',
        ),
        (
            "let e=null;const{waitForTabUpdate:n}=r;",
            "self.recorders[t].abxArchiveCookies=r.archiveCookies??"
            "self.recorders[t].abxArchiveCookies??!1;"
            "self.recorders[t].archiveCookies=self.recorders[t].abxArchiveCookies;"
            "let e=null;const{waitForTabUpdate:n}=r;",
        ),
        (
            "mg(e.id,{waitForTabUpdate:i,collId:s,openUrl:r,autorun:fg})",
            "mg(e.id,{waitForTabUpdate:i,collId:s,openUrl:r,autorun:fg,"
            "archiveCookies:self.recorders[e.openerTabId]?.abxArchiveCookies??!1})",
        ),
    )
    for before, after in cookie_patches:
        if script.count(before) != 1:
            raise RuntimeError(
                "ArchiveWeb.page cookie-policy patch does not match pinned release",
            )
        script = script.replace(before, after)
    destination.parent.mkdir(parents=True, exist_ok=True)
    if not destination.exists():
        # Publish a complete directory atomically. Concurrent crawls can reuse the
        # identical versioned copy; none can observe a half-copied extension.
        with tempfile.TemporaryDirectory(
            prefix=".prepare-",
            dir=destination.parent,
        ) as temporary:
            staging = Path(temporary) / "extension"
            shutil.copytree(source, staging)
            (staging / "bg.js").write_text(script)
            # The automation port needs extension APIs, not the popup UI.
            # Avoid loading its bundle and subscribing to the foreground tab.
            (staging / "helper.html").write_text(
                "<!doctype html><title>ArchiveWeb.page</title>",
            )
            try:
                staging.rename(destination)
            except OSError as error:
                if error.errno not in (errno.EEXIST, errno.ENOTEMPTY):
                    raise
    return script


if pinned:
    # Image builds can ship the validated worker alongside the provider's
    # extensions. Never publish a runtime copy there. Chrome still makes its
    # own writable install, and only the current profile's stores are cleared.
    bundled = extensions_dir.parent / ".archivewebpage" / destination.name
    if bundled.is_dir():
        destination = bundled
    elif not destination.exists():
        prepare_extension()
    with (destination / "bg.js").open("rb") as worker:
        matches = hashlib.file_digest(worker, "sha256").hexdigest() == (
            "091be30633c4b519f3d8517c0e666177bde2839a6754b5823a0d6394f5dcf2b7"
        )
else:
    expected = prepare_extension()
    matches = (destination / "bg.js").read_text() == expected
if not matches:
    raise RuntimeError(
        "Prepared ArchiveWeb.page differs from pinned service-worker patch",
    )
# Each crawl starts new recordings. Clear inherited recorder collections before
# their potentially large databases get copied again into isolated snapshots.
# Keep this policy here: Chrome's generic copier must preserve other plugins'
# storage, website IndexedDB, cookies, and authentication state.
profile = (
    Path(
        os.environ.get("CHROME_USER_DATA_DIR")
        or personas
        / (os.environ.get("ACTIVE_PERSONA") or "Default")
        / "chrome_profile",
    )
    .expanduser()
    .resolve()
)
identities = [f"name:{EXTENSION_NAME}"]
extension_ids = set()
if webstore_id := metadata.get("webstore_id"):
    identities.append(f"webstore:{webstore_id}")
    if re.fullmatch(r"[a-p]{32}", webstore_id):
        extension_ids.add(webstore_id)
keys = []
if manifest_key := json.loads(manifest_path.read_text()).get("key"):
    keys.append(manifest_key)
for identity in identities:
    key_file = (
        profile
        / "archivebox-extension-keys"
        / f"{hashlib.sha256(identity.encode()).hexdigest()}.pub"
    )
    if key_file.is_file():
        keys.append(key_file.read_text().strip())
for key in keys:
    public_key = base64.b64decode(key, validate=True)
    if not public_key:
        raise ValueError("Empty ArchiveWeb.page extension identity")
    extension_ids.add(
        hashlib.sha256(public_key)
        .hexdigest()[:32]
        .translate(str.maketrans("0123456789abcdef", "abcdefghijklmnop")),
    )
if extension_ids and profile.is_dir():
    # Filesystem removal is only safe before Chrome opens these databases.
    # Refuse a live or unresolved browser lock instead of corrupting its stores.
    if os.path.lexists(profile / "SingletonLock"):
        raise RuntimeError(
            "Stop Chrome before clearing ArchiveWeb.page recording storage",
        )
    for directory in profile.iterdir():
        indexed_db = directory / "IndexedDB"
        if not indexed_db.is_dir():
            continue
        if not indexed_db.resolve().is_relative_to(profile.resolve()):
            raise ValueError(
                "ArchiveWeb.page IndexedDB directory escapes the Chrome profile",
            )
        for extension_id in extension_ids:
            for suffix in ("", ".indexeddb.leveldb", ".indexeddb.blob"):
                store = indexed_db / f"chrome-extension_{extension_id}_0{suffix}"
                if store.is_symlink():
                    store.unlink()
                elif store.is_dir():
                    shutil.rmtree(store)
prepared_path = crawl / "chrome" / "extensions" / "archivewebpage.extension.json"
prepared_path.parent.mkdir(parents=True, exist_ok=True)
write_text_atomic(
    prepared_path,
    json.dumps(
        {
            "name": EXTENSION_NAME,
            "version": version,
            "unpacked_path": str(destination.resolve()),
        },
    ),
)
