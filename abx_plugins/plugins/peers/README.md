# Peers

Search other archives from the Library. Choose what each connection shares from ArchiveBox and what it brings back. Searching alone saves nothing locally.

## Bookmark sync

**Linkwarden** · Sync a collection or an entire account.

![Adding kernel in Linkwarden and networking in ArchiveBox to the same bookmark](../../../docs/assets/peers/linkwarden.gif)

**Karakeep** · Sync links and tags with a self-hosted server.

![Sharing ooopsie.dev with Karakeep and importing a new bookmark into ArchiveBox](../../../docs/assets/peers/karakeep.gif)

**Raindrop.io** · Search across collections and save new links to Unsorted.

**Instapaper** · Tag a public snapshot `instapaper` to send it when sharing is enabled.

![Connection setup in ArchiveBox for Linkwarden, Raindrop.io and Instapaper](../../../docs/assets/peers/bookmark-connections.gif)

Automatic imports start with new bookmarks and save them as private snapshots. Tag sync applies additions and removals to linked records. Only snapshots in the outgoing selection send edits back. Deleting a bookmark leaves its snapshot intact.

## Archived pages

**Browsertrix** · Share WACZ files with an authenticated collection. Import existing and future recordings as private snapshots, including their tags. A crawl with multiple pages stays together in one snapshot. Tag edits sync without uploading the recording again.

![WACZ replay and changes to tags in Browsertrix and ArchiveBox](../../../docs/assets/peers/browsertrix.gif)

**ArchiveBox** · Each server chooses which snapshots the other can search. Open a result to replay it on the server that holds it.

![Connecting two ArchiveBox servers and searching each from the other](../../../docs/assets/peers/archivebox.gif)

**Kiwix** · Publish public snapshots as a ZIM. Select Include archived files to read saved pages offline.

![The saved Rust article in Kiwix before and after adding the performance tag in ArchiveBox](../../../docs/assets/peers/kiwix.gif)

**BitTorrent and WebTorrent** · Seed a public snapshot list or include archived files in a ZIP. Each update produces a new magnet link.

![BitTorrent tracker and ZIP downloads from WebTorrent before and after a tag change](../../../docs/assets/peers/bittorrent.gif)

![Selecting public snapshots and archived files for a WebTorrent tracker](../../../docs/assets/peers/webtorrent.gif)

Kiwix and torrent shares publish new versions. Edits to a downloaded copy stay local.
