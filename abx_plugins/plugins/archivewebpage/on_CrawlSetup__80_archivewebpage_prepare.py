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

from abx_plugins.plugins.base.utils import write_text_atomic


EXTENSION_NAME = "archivewebpage"

extensions_dir = Path(os.environ["CHROMEWEBSTORE_EXTENSIONS_DIR"])
metadata_path = extensions_dir / f"{EXTENSION_NAME}.extension.json"
if not metadata_path.is_file():
    raise RuntimeError(f"Chrome extension metadata was not prepared: {metadata_path}")
metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
manifest_path = Path(metadata["unpacked_path"]) / "manifest.json"
if not manifest_path.is_file():
    raise RuntimeError(f"Chrome extension manifest was not prepared: {manifest_path}")

# The host already supplies the resolved crawl paths. This hook uses no
# plugin settings, so avoid rebuilding Chrome's config model to read them.
personas = Path(os.environ["PERSONAS_DIR"])
crawl = Path(os.environ["CRAWL_DIR"])
source = manifest_path.parent
version = json.loads(manifest_path.read_text())["version"]
if version != "0.17.0":
    raise RuntimeError("ArchiveWeb.page service-worker patch requires release 0.17.0")
destination = personas / ".archivewebpage" / f"{version}-service-workers9"
# The provider pins the release ZIP. Check its original worker and the
# exact patched output so a warm crawl can verify both files without
# rebuilding the multi-megabyte script. Keep the full patch checks for
# other installations of this version supplied through the env provider.
with (source / "bg.js").open("rb") as worker:
    pinned = hashlib.file_digest(worker, "sha256").hexdigest() == (
        "1a94bfb7c5094ff644a8ce8df1d17583d81e355bd10ee0e6084628419a123aa4"
    )


def prepare_extension() -> str:
    script = (source / "bg.js").read_text()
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
    old_payload = 'e.encodedDataLength&&(r=yield this.fetchPayloads(e,t,i,"Network.getResponseBody"))'
    if script.count(old_payload) != 1:
        raise RuntimeError(
            "ArchiveWeb.page worker-response patch does not match pinned release",
        )
    script = script.replace(
        old_payload,
        '(e.encodedDataLength||t.fromServiceWorker)&&(r=yield this.fetchPayloads(e,t,i,"Network.getResponseBody"))',
    )
    # A top-level worker response can commit its frame before loadingFinished,
    # without passing through Fetch interception. Removing that pending response
    # here archives a null body and prevents Network.getResponseBody from ever
    # running. Only commit an already acquired payload; leave the ordinary loading
    # completion path responsible for responses whose bodies are still pending.
    old_document = (
        "const i=this.removeReqResp(this.loaderId);return i&&this.fullCommit(i,e),!0"
    )
    if script.count(old_document) != 1:
        raise RuntimeError(
            "ArchiveWeb.page document-response patch does not match pinned release",
        )
    script = script.replace(
        old_document,
        "const i=this.pendingReqResp(this.loaderId,!0);"
        "return i&&i.payload&&(this.removeReqResp(this.loaderId),this.fullCommit(i,e)),!0",
    )
    # CDP reuses the network request ID across redirects. The old response's empty
    # payload and Fetch flag must not masquerade as the next response's acquired
    # body. Keep the redirect record, then start a fresh request/response lifecycle.
    redirect_patches = (
        (
            "const t=this.pendingReqResp(e.requestId);let i=null;",
            "let t=this.pendingReqResp(e.requestId);let i=null;",
        ),
        (
            "i=t.toDBRecord(null,this.pageInfo,this.archiveCookies)}t.fillRequest(e)",
            "i=t.toDBRecord(null,this.pageInfo,this.archiveCookies);"
            "this.removeReqResp(e.requestId);t=this.pendingReqResp(e.requestId)}t.fillRequest(e)",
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
        # startUpdates can precede recorder creation. Another popup or an inherited
        # tab recorder can appear before startRecording, whose existing-recorder
        # branch otherwise ignores the requesting port and never acknowledges it.
        # Subscribe at the actual start operation and report the existing state;
        # callers can then stop/reassign an inherited collection without losing it.
        (
            "let t=null;const{waitForTabUpdate:r}=i;",
            """if (i.port) {
            const recorder = self.recorders[e];
            recorder.popupPorts ??= new Set(recorder.port ? [recorder.port] : []);
            recorder.popupPorts.add(i.port);
            recorder.port = i.port;
            if (recorder.running) recorder.doUpdateStatus();
        }
        let t=null;const{waitForTabUpdate:r}=i;""",
        ),
        (
            'case"startUpdates":i=r.tabId,self.recorders[i]&&(self.recorders[i].port=e,self.recorders[i].doUpdateStatus()),e.postMessage(yield og(pg));break;',
            """case"startUpdates": {
            const previous = self.recorders[i];
            previous?.popupPorts?.delete(e);
            if (previous?.port === e) previous.port = null;
            i = r.tabId;
            const recorder = self.recorders[i];
            if (recorder) {
                recorder.popupPorts ??= new Set(recorder.port ? [recorder.port] : []);
                recorder.popupPorts.add(e);
                recorder.port = e;
                recorder.doUpdateStatus();
            } else if (r.requireRecorder === true) {
                e.postMessage({
                    type: "status",
                    recording: false,
                    failureMsg: `ArchiveWeb.page recorder no longer exists for tab ${i}`,
                });
                break;
            }
            e.postMessage(yield og(pg));
            break;
        }""",
        ),
        (
            "this.port){const t=this.getStatusMsg();this.port.postMessage(t)}",
            "(this.popupPorts?.size||this.port)){const t=this.getStatusMsg();for(const p of this.popupPorts||[this.port])p.postMessage(t)}",
        ),
        (
            "self.recorders[i]&&(self.recorders[i].port=null)",
            "self.recorders[i]?.popupPorts?.delete(e);if(self.recorders[i]?.port===e)self.recorders[i].port=null",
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
            'n.headers.delete("cookie")',
            '(n.headers.delete("cookie"),Object.keys(n.headersDict).forEach(k=>{'
            'if(k.toLowerCase()==="cookie")delete n.headersDict[k]}))',
        ),
        (
            "gg(i,{collId:t,port:e,autorun:n},r.url)",
            "gg(i,{collId:t,port:e,autorun:n,archiveCookies:r.archiveCookies},r.url)",
        ),
        (
            'this.archiveCookies="1"===(yield Ft("archiveCookies"))',
            'this.archiveCookies=(yield Ft("archiveCookies"),this.abxArchiveCookies??!1)',
        ),
        (
            "let t=null;const{waitForTabUpdate:r}=i;",
            "self.recorders[e].abxArchiveCookies=i.archiveCookies??"
            "self.recorders[e].abxArchiveCookies??!1;"
            "self.recorders[e].archiveCookies=self.recorders[e].abxArchiveCookies;"
            "let t=null;const{waitForTabUpdate:r}=i;",
        ),
        (
            "gg(t.id,{waitForTabUpdate:n,collId:s,openUrl:i,autorun:ug})",
            "gg(t.id,{waitForTabUpdate:n,collId:s,openUrl:i,autorun:ug,"
            "archiveCookies:self.recorders[t.openerTabId]?.abxArchiveCookies??!1})",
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
            "8a756caf7bdf71477620d1a74d018a0e4c15a8fd8863d2f41d4c4250bbebc9f1"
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
