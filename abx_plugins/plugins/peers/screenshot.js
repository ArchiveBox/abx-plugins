const { execFileSync, spawn } = require('node:child_process')
const { createHash } = require('node:crypto')
const { once } = require('node:events')
const { createReadStream, existsSync } = require('node:fs')
const { createServer } = require('node:net')
const { join } = require('node:path')

// Gallery workers have no permanent Kiwix library. Verify the release before
// extracting its executable and reuse it only within this gallery run.
const releases = {
  'linux-x64': ['linux-x86_64', '15c1737f506181916b5c1785eec82b0ebb8f0a8b0fece821de2e25d3c83128e5'],
  'linux-arm64': ['linux-armv8', 'ef3c65e9ac9580faf6d6064b61796f439ad88487f0d9c4dae89dcdab5844e1c1'],
  'darwin-arm64': ['macos-arm64', '05517a349f61a4166e8311ed2c7dff067e9055d6c91016c8e10918e4be1f4af9'],
  'darwin-x64': ['macos-x86_64', 'ee5cc55bbfc19e53de363f7522d766327e2ffe7ce1c51a5dfa780dd7268c0fa4'],
}

async function wikipedia(dir, run) {
  const [platform, digest] = releases[process.platform + '-' + process.arch]
  const tools = 'kiwix-tools_' + platform + '-4.0.0'
  const binary = tools + '/kiwix-serve'
  const download = 'https://download.kiwix.org/'
  if (!existsSync(join(dir, binary))) {
    const archive = tools + '.tar.gz'
    execFileSync('curl', ['-fsSL', download + 'release/kiwix-tools/' + archive, '-o', archive], { cwd: dir })
    const hash = createHash('sha256')
    for await (const chunk of createReadStream(join(dir, archive))) hash.update(chunk)
    if (hash.digest('hex') !== digest) throw Error('Invalid kiwix-tools release')
    execFileSync('tar', ['-xzf', archive, binary], { cwd: dir })
  }
  // Old editions rotate off the mirror. Use the newest small English edition
  // with a full-text index, preserving the actual OPDS collection name.
  const catalog = download + 'zim/wikipedia/'
  const listing = execFileSync('curl', ['-fsSL', catalog], { encoding: 'utf8' })
  const zim = listing.match(/wikipedia_en_climate-change_mini_\d{4}-\d{2}\.zim/g)?.sort().at(-1)
  if (!zim) throw Error('Wikipedia climate change collection unavailable')
  if (!existsSync(join(dir, zim))) execFileSync('curl', ['-fsSL', catalog + zim, '-o', zim], { cwd: dir })

  const socket = createServer().listen(0, '127.0.0.1')
  await once(socket, 'listening')
  const port = socket.address().port
  socket.close()
  await once(socket, 'close')
  const server = spawn(join(dir, binary), ['--address=127.0.0.1', '--port=' + port, '--attachToProcess=' + process.pid, zim], {
    cwd: dir, stdio: ['ignore', 'pipe', 'inherit'],
  })
  try {
    await Promise.race([
      once(server.stdout, 'data'),
      once(server, 'exit').then(() => { throw Error('kiwix-serve failed to start') }),
    ])
    return await run('http://127.0.0.1:' + port)
  } finally {
    server.kill()
  }
}

async function connect(page, type) {
  await page.focus('button[data-action=connect]')
  await page.keyboard.press('Enter')
  await page.waitForSelector('#modal[open] [role=tab]')
  await page.click('#peer-' + type)
}

async function selectWikipedia(page, url) {
  await connect(page, 'kiwix')
  await page.type('#kiwixUrl', url)
  await page.type('#kiwixQuery', 'Wikipedia')
  await page.click('#modal [data-action=next]')
  await page.waitForSelector('#kiwixBook option:checked[value^="wikipedia_en_climate-change_mini_"]')
  return page.$eval('#kiwixBook', select => select.value)
}

exports['ArchiveBox peer configuration'] = page => connect(page, 'archivebox')
exports['BitTorrent peer configuration'] = page => connect(page, 'bittorrent')
exports['Kiwix peer configuration'] = (page, dir) => wikipedia(dir, async url => {
  await selectWikipedia(page, url)
})

exports['Browsertrix peer configuration'] = async page => {
  await connect(page, 'browsertrix')
  await page.click('#modal [data-action=next]')
  await page.waitForSelector('#browsertrixCollection option[value="webrecorder-websites"]')
  await page.select('#browsertrixCollection', 'webrecorder-websites')
}

async function linkwarden(page) {
  await connect(page, 'linkwarden')
  await page.type('#linkwardenUrl', 'https://bookmarks.gadgeteerza.co.za/public/collections/105')
  await page.keyboard.press('Home')
  await page.keyboard.press('Tab')
}
exports['Linkwarden peer configuration'] = linkwarden

async function search(page, adapter, name, query, configure, links) {
  // Leave existing peer choices intact when a local gallery reuses a collection.
  // Keep the Peers tab open for cleanup even if the Library search fails.
  const peers = await page.browserContext().newPage()
  // Discovery inserts rows above the presets and replaces the controls.
  // Wait for the list before focusing a control in it.
  const url = new URL('/admin/peers/', page.url()).href
  await Promise.all([peers.waitForResponse(url + '?data=1'), peers.goto(url)])
  const findRow = (type, source) => [...document.querySelectorAll('#peerRows tr')]
    .find(tr => tr.dataset.adapter === type && tr.querySelector('.name').textContent === source)?.dataset.id
  const existing = name && await peers.evaluate(findRow, adapter, name)
  if (!existing) {
    if (!configure) throw Error('Missing default peer ' + name)
    name = await configure(peers)
    await peers.click('#modal [data-action=next]')
    await peers.waitForSelector('#modal[open]', {hidden: true})
  }
  const id = await peers.waitForFunction(findRow, {}, adapter, name)
  const row = 'tr[data-id="' + await id.jsonValue() + '"]'
  const enable = row + ' [data-action=enable]'
  const disable = row + ' [data-action=disable]'
  // On narrow screens the fixed status bar can cover a partially visible
  // row. Activate its actual button with the keyboard in every viewport.
  const activate = async selector => {
    await peers.focus(selector)
    await peers.keyboard.press('Enter')
  }
  const wasDisabled = existing && await peers.$(enable)
  try {
    if (wasDisabled) {
      await activate(enable)
      await peers.waitForSelector(disable)
    }
    await page.bringToFront()
    await page.type('[aria-controls=searchbar-options]', query + ' peer:' + name)
    // Catalogs stream matches separately. Wait for the last chunk so the
    // screenshot shows the final count and no in-progress request bar.
    const [response] = await Promise.all([
      page.waitForResponse(res => new URL(res.url()).pathname.endsWith('/search-stream/')),
      page.keyboard.press('Enter'),
    ])
    await response.buffer()
    // Both compact and wide layouts have a hidden copy of the peer link.
    // Require the visible article titles from the intended collection.
    const rows = 'tr[data-external-server="' + name + '"]'
    for (const link of links) {
      await page.waitForSelector(rows + ' .field-title_str > a[href*="' + link + '"]', { visible: true })
    }
    // An exact info hash identifies one torrent. A catalog search needs
    // multiple distinct rows so an isolated link cannot pass for a result list.
    await page.waitForFunction((selector, count) => {
      const titles = [...document.querySelectorAll(selector + ' .field-title_str > a')]
      return new Set(titles.filter(a => a.innerText.trim()).map(a => a.href)).size >= count
    }, {}, rows, /^[a-f0-9]{40}$/.test(query) ? 1 : 2)
    // Keep the temporary Kiwix server alive until its actual ZIM icon loads.
    if (adapter === 'kiwix') {
      await page.waitForFunction(selector => {
        const icon = document.querySelector(selector + ' img:is([src*="/meta/Illustration_"], [src$="/-/favicon"])')
        return icon?.naturalWidth > 0 && icon.getClientRects().length
      }, {}, rows)
    }
    // Remote previews may load after the search stream closes. Wait for the
    // visible ones to decode or show the actual fallback used by the Library.
    await page.$$eval(rows + ' img.screenshot-thumbnail', images => Promise.allSettled(
      images.filter(img => img.getClientRects().length && img.getBoundingClientRect().top < innerHeight)
        .map(img => img.decode()),
    ))
  } finally {
    await peers.bringToFront()
    if (wasDisabled && await peers.$(disable)) {
      await activate(disable)
      await peers.waitForSelector(enable)
    } else if (!existing) {
      await activate(row + ' [data-action=delete]')
      await peers.click('#modal [data-action=delete]')
      await peers.waitForSelector(row, {hidden: true})
    }
    await peers.close()
    await page.bringToFront()
  }
}

exports['Kiwix Wikipedia search'] = (page, dir) => wikipedia(dir, url =>
  search(page, 'kiwix', null, 'water security', peers => selectWikipedia(peers, url),
    ['/Water_security', '/Water_security_in_Australia']))

exports['Internet-in-a-Box search'] = page => search(page, 'kiwix', 'iiab.live', 'kiwix',
  null, ['/A/Kiwix', '/A/ZIM_(file_format)'])

exports['kiwix.archivebox.io search'] = page => search(page, 'kiwix', 'kiwix.archivebox.io', 'pandas dataframe',
  null, ['/content/stackoverflow.com_en_all_'])

exports['Browsertrix search'] = page => search(page, 'browsertrix', 'webrecorder-websites', 'browsertrix',
  null, ['docs.browsertrix.com%2Fdeploy', 'docs.browsertrix.com%2Fdevelop'])

exports['Linkwarden search'] = page => search(page, 'linkwarden', 'bookmarks.gadgeteerza.co.za-105', 'linux',
  async peers => {
    await linkwarden(peers)
    return 'bookmarks.gadgeteerza.co.za-105'
  }, ['/public/links/'])

exports['Internet Archive search'] = page => search(page, 'archiveorg', 'archive.org', 'linux',
  null, ['https://archive.org/details/'])

exports['Archive.today URL lookup'] = page => search(page, 'archivetoday', 'archive.today', 'url:https://github.com/ArchiveBox/ArchiveBox',
  null, ['https://archive.today/'])

exports['Arquivo.pt URL lookup'] = page => search(page, 'arquivo', 'arquivo.pt', 'https://github.com/',
  null, ['https://arquivo.pt/wayback/'])

exports['Ghostarchive search'] = page => search(page, 'ghostarchive', 'ghostarchive.org', 'itslinuxfoss.com',
  null, ['https://ghostarchive.org/archive/'])

function collection(page, term, book, query, path) {
  return search(page, 'kiwix', book, query, async peers => {
    await connect(peers, 'kiwix')
    await peers.type('#kiwixUrl', 'https://iiab.live/kiwix')
    await peers.type('#kiwixQuery', term)
    await peers.click('#modal [data-action=next]')
    await peers.waitForSelector('#kiwixBook option[value="' + book + '"]')
    await peers.select('#kiwixBook', book)
    return book
  }, ['/kiwix/content/' + book + path])
}

exports['Project Gutenberg search'] = page => collection(page, 'Gutenberg', 'gutenberg_en_all_2022-12', 'sherlock', '/A/')
exports['Raspberry Pi Stack Exchange search'] = page => collection(page, 'Raspberry Pi',
  'raspberrypi.stackexchange.com_en_all_2023-05', 'gpio', '/questions/')

exports['OpenZIM catalog search'] = page => search(page, 'bittorrent', 'tracker.openzim.org', 'wikipedia',
  async peers => {
    await connect(peers, 'bittorrent')
    await peers.type('#trackerUrl', 'https://tracker.openzim.org/announce')
    await peers.type('#catalogUrl', 'https://opds.library.kiwix.org/catalog/v2/entries')
    return 'tracker.openzim.org'
  }, ['https://browse.library.kiwix.org/content/'])

// Check a torrent published by the selected tracker’s community. WebTorrent’s
// demo swarm can be absent from the Internet Archive tracker.
exports.lookup = (page, adapter, name, hash) =>
  search(page, adapter, name, hash, null, [new URL('/admin/peers/', page.url()).href, '/' + hash + '/'])

exports['BitTorrent info hash lookup'] = async page => {
  // A torrent can lose its last seeder between gallery runs. Ask the tracker
  // for active releases in one scrape, then look one up through the Library.
  const releases = [
    '724e45856e9435999bada455c2bc10abec1921e0', // stackexchange
    '9132fa0997b430e863d3e053509a263c54ce12f3', // stackexchange_20241231
    '5301d943b64fa79bc6e1ab36fae18dec67995bfb', // Sintel
    '3199b4b18580a8ff930bc0902af8cbd64c36fce3', // ubuntu-20.04-desktop-amd64_202505
    '5c377a10f291bfbdd1cd5474ce09a2d710aefe12', // ubuntu-25.04-desktop-amd64
  ]
  const query = releases.map(hash => 'info_hash=' + hash.replace(/../g, '%$&')).join('&')
  const response = await fetch('http://bt1.archive.org:6969/scrape?' + query)
  if (!response.ok) throw Error('Internet Archive tracker returned ' + response.status)
  // The keys are raw 20-byte hashes, so decoding the response as UTF-8 would
  // corrupt them. Only a hash from the list above can become a search term.
  const files = Buffer.from(await response.arrayBuffer()).toString('latin1')
  const hash = releases.find(id => {
    const key = '20:' + Buffer.from(id, 'hex').toString('latin1') + 'd8:completei'
    return /^[1-9]/.test(files.split(key)[1] || '')
  })
  if (!hash) throw Error('No seeded Internet Archive release found')
  await exports.lookup(page, 'bittorrent', 'bt1.archive.org', hash)
}
