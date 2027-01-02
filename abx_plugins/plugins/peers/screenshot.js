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

async function waitForCollection(page, selector) {
  // A rejected catalog request leaves the dialog open. Surface its actual
  // error immediately instead of timing out waiting for a missing option.
  await page.waitForSelector(selector + ', #requestError:not(:empty)')
  const error = await page.$eval('#requestError', el => el.textContent)
  if (error) throw Error(error)
}

async function selectWikipedia(page, url) {
  await connect(page, 'kiwix')
  await page.type('#kiwixUrl', url)
  await page.type('#kiwixQuery', 'Wikipedia')
  await page.click('#modal [data-action=next]')
  await waitForCollection(page, '#kiwixBook option:checked[value^="wikipedia_en_climate-change_mini_"]')
  return page.$eval('#kiwixBook', select => select.value)
}

exports['ArchiveBox peer configuration'] = page => connect(page, 'archivebox')
exports['Request connection'] = async page => {
  await connect(page, 'archivebox')
  await page.type('#serverUrl', 'https://web.archivebox.io')
  await page.click('#modal [data-action=next]')
  await waitForCollection(page, '#sharing .shareWarning')
  // Preview both scopes without sending a connection request to the peer.
  await page.waitForSelector('#sharing .shareWarning', { hidden: true })
  await page.click('#sharing [value=all]')
  await page.waitForSelector('#sharing .shareWarning', { visible: true })
  await Promise.all([
    page.waitForResponse(response => new URL(response.url()).searchParams.get('count') === 'public'),
    page.click('#sharing [value=public]'),
  ])
  await page.waitForSelector('#sharing .shareWarning', { hidden: true })
}
exports['BitTorrent peer configuration'] = page => connect(page, 'bittorrent')
exports['Torznab configuration'] = async page => {
  await connect(page, 'bittorrent')
  await page.select('#catalogChoice', '')
}
exports['Kiwix peer configuration'] = (page, dir) => wikipedia(dir, async url => {
  await selectWikipedia(page, url)
})

exports['Kiwix sharing'] = async page => {
  const row = 'tr[data-adapter="kiwix"]'
  const enabled = await page.$(row + '.connected')
  if (!enabled) await page.click(row + ' [data-action=enable]')
  const edit = row + '.connected [data-action=edit]'
  await page.waitForSelector(edit)
  const key = await page.$eval(edit, el => el.closest('tr').dataset.id)
  try {
    // Discovery can move a row under the pointer as more servers appear.
    await page.focus(edit)
    await page.keyboard.press('Enter')
    await page.waitForSelector('#modal[open] #sharing [name=include_files]')
    // Preview a scope without saving a new share on the gallery collection.
    if (await page.$('[name=share][value=none]:checked')) {
      await Promise.all([
        page.waitForResponse(response => new URL(response.url()).searchParams.get('count') === 'public'),
        page.click('[name=share][value=public]'),
      ])
    }
    const files = '#sharing [name=include_files]'
    if (!await page.$(files + ':checked')) await page.click(files)
    await page.waitForSelector('.exchange .remote #editUrl')
    await page.waitForSelector('.exchange .local .outgoing')
    const header = await page.$eval('.local .cardHead + .direction h3', el => el.innerText.trim())
    if (header !== 'Choose what to share with them') throw Error('Missing local sharing heading')
    const remote = await page.$eval('.remote .cardHead + .direction h3', el => el.innerText.trim())
    if (remote !== 'Shared with you') throw Error('Missing incoming sharing heading')
    const panel = await page.$eval('template[data-share-dialog]', el => !!el.content.querySelector('dialog [data-share-review]'))
    if (!panel) throw Error('Missing share review panel')
    const label = await page.$eval(files, el => el.closest('label').innerText)
    if (!label.includes('Share full web captures in addition to URL and tags') || !label.includes('logins')) {
      throw Error('The capture option must explain Persona login exposure')
    }
    // A long collection name or a changing delivery count can resize either card.
    const aligned = await page.evaluate(() => {
      if (!document.querySelector('.local #sharing + .direction:last-child')) return false
      if (matchMedia('(width <= 720px)').matches) return true
      const center = selector => {
        const box = document.querySelector(selector).getBoundingClientRect()
        return box.top + box.height / 2
      }
      return Math.abs(center('.fromPeer') - center('.remote .direction h3')) < 1 &&
        Math.abs(center('.fromUs') - center('.local .outgoing h3')) < 1
    })
    if (!aligned) throw Error('Sharing arrows must align with their sources')
    if (await page.$('.remote .delivery')) throw Error('Outgoing counts belong on your server')
  } finally {
    if (!enabled) {
      const cleanup = await page.browserContext().newPage()
      await cleanup.goto(page.url())
      await cleanup.click('tr[data-id="' + key + '"] [data-action=disable]')
      await cleanup.waitForSelector('tr[data-id="' + key + '"] [data-action=enable]')
      await cleanup.close()
    }
  }
}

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
exports['Linkwarden peer configuration'] = async page => {
  // A hosted account token must never go to an editable destination.
  await connect(page, 'karakeep')
  await page.waitForSelector('#karakeepFields:not([hidden]) #karakeepUrl[required]')
  for (const type of ['raindrop', 'instapaper']) {
    await page.click('#peer-' + type)
    await page.waitForSelector('#' + type + 'Fields:not([hidden]) input[type=password][required]')
    if (await page.$('#' + type + 'Fields input[type=url]')) throw Error('Hosted server must be fixed')
  }
  await page.keyboard.press('Escape')
  await linkwarden(page)
}

async function search(page, adapter, name, query, configure, links, minimum = 2) {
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
    if ((adapter === 'linkwarden' && !existing) || adapter === 'browsertrix') {
      // The gallery adds a public collection. Only authenticated peers
      // can authorize automatic imports or edits to local tags.
      await activate(row + ' [data-action=edit]')
      await peers.waitForSelector('#modal[open] .remote #editUrl')
      if (await peers.$('#modal [name=import_wacz], #modal [name=import_bookmarks], #modal [name=sync_tags]')) {
        throw Error('Public ' + adapter + ' collection offers automatic sync')
      }
      await peers.click('#modal footer [data-action=close]')
    }
    await page.bringToFront()
    await page.type('[aria-controls=searchbar-options]', query + ' peer:' + name)
    // Catalogs stream matches separately. Wait for the last chunk so the
    // screenshot shows the final count and no in-progress request bar.
    const [response] = await Promise.all([
      page.waitForResponse(res => new URL(res.url()).pathname.endsWith('/search-stream/')),
      page.keyboard.press('Enter'),
    ])
    const stream = await response.text()
    // Once the final batch has arrived, an empty result is definitive.
    // Only wait for the browser to render rows actually in the response.
    const failure = stream.match(/^error (.+)$/m)
    if (failure) throw Error(name + ': ' + failure[1])
    if (!stream.includes('data-external-server')) throw Error('No search results from ' + name)
    // Both compact and wide layouts have a hidden copy of the peer link.
    // Require the visible article titles from the intended collection.
    const rows = 'tr[data-external-server="' + name + '"]'
    for (const link of links) {
      await page.waitForSelector(rows + ' .field-title_str > a[href*="' + link + '"]', { visible: true })
    }
    // A specific release can match a single torrent. A catalog search needs
    // multiple distinct rows so an isolated link cannot pass for a result list.
    await page.waitForFunction((selector, count) => {
      const titles = [...document.querySelectorAll(selector + ' .field-title_str > a')]
      return new Set(titles.filter(a => a.innerText.trim()).map(a => a.href)).size >= count
    }, {}, rows, minimum)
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

exports['Kiwix Wikipedia search'] = (page, dir) => wikipedia(dir, async url => {
  await search(page, 'kiwix', null, 'water security', peers => selectWikipedia(peers, url),
    ['/Water_security', '/Water_security_in_Australia'])
  // Kiwix puts the matched words in child elements after the leading dots.
  const excerpt = await page.$eval('.field-title_str > a[href$="/Water_security"] + .external-description', el => el.textContent)
  if (!/water|security/i.test(excerpt) || /^[.…]/.test(excerpt)) throw Error('Missing Wikipedia search excerpt')
})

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
    await waitForCollection(peers, '#kiwixBook option[value="' + book + '"]')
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
    await peers.select('#catalogChoice', 'https://tracker.openzim.org/announce')
    return 'tracker.openzim.org'
  }, ['https://browse.library.kiwix.org/content/'])

exports['Academic Torrents search'] = page => search(page, 'bittorrent', 'academictorrents.com', 'Wikipedia',
  async peers => {
    await connect(peers, 'bittorrent')
    await peers.select('#catalogChoice', 'https://academictorrents.com/announce.php')
    return 'academictorrents.com'
  }, ['https://academictorrents.com/details/'])

exports.lookup = async (page, adapter, name, query) => {
  await search(page, adapter, name, query, null, [new URL('/admin/peers/', page.url()).href], 1)
  const title = await page.$eval('tr[data-external-server] .field-title_str > a', el => el.textContent)
  if (title !== query) throw Error('Missing torrent title')
}

exports['BitTorrent catalog search'] = page =>
  search(page, 'bittorrent', 'bt1.archive.org', '"Stack Exchange Data Dump"', null, ['https://archive.org/details/stackexchange'])
