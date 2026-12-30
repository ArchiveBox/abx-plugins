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
    await page.keyboard.press('Enter')
    // Both compact and wide layouts have a hidden copy of the peer link.
    // Require the visible article titles from the intended collection.
    const rows = 'tr[data-external-server="' + name + '"]'
    for (const link of links) {
      await page.waitForSelector(rows + ' .field-title_str > a[href*="' + link + '"]', { visible: true })
    }
    await page.waitForFunction(selector => {
      const titles = [...document.querySelectorAll(selector + ' .field-title_str > a')]
      return titles.filter(a => a.innerText.trim()).length >= 2
    }, {}, rows)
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

exports['kiwix.archivebox.io search'] = page => search(page, 'kiwix', 'kiwix.archivebox.io', 'buttons',
  null, ['/components/button-group/', '/components/buttons/'])

exports['Browsertrix search'] = page => search(page, 'browsertrix', 'webrecorder-websites', 'browsertrix',
  null, ['docs.browsertrix.com%2Fdeploy', 'docs.browsertrix.com%2Fdevelop'])

exports['Linkwarden search'] = page => search(page, 'linkwarden', 'bookmarks.gadgeteerza.co.za-105', 'linux',
  async peers => {
    await linkwarden(peers)
    return 'bookmarks.gadgeteerza.co.za-105'
  }, ['/public/links/'])
