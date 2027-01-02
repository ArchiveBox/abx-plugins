import { pathToFileURL } from 'node:url'
import { dirname, join } from 'node:path'
import { writeFileSync } from 'node:fs'

const [, , modulePath, file, tracker] = process.argv
const { default: WebTorrent } = await import(pathToFileURL(modulePath))
// Only the explicitly selected tracker may learn about this catalog.
// Disable other discovery channels and automatic router port forwarding.
const client = new WebTorrent({ dht: false, lsd: false, natUpnp: false, natPmp: false, utp: false })
const torrent = client.seed(file, { private: true, announce: [tracker] })
torrent.once('trackerAnnounce', () => writeFileSync(join(dirname(file), 'info_hash.txt'), torrent.infoHash))
process.once('SIGTERM', () => client.destroy(() => process.exit()))
