exports.WebTorrent = async page => {
  // Discovery redraws the rows after navigation. Wait for the images in
  // the rendered table so multi-size icons aren't captured mid-decode.
  await page.waitForSelector('#peerRows tr[data-adapter="webtorrent"] .avatar img')
  await page.evaluate(async () => {
    await document.fonts.ready
    await Promise.all([...document.querySelectorAll('#peerRows .avatar img')].map(img => img.decode()))
  })
}

exports['WebTorrent peer configuration'] = async (page) => {
  await page.focus('button[data-action=connect]')
  await page.keyboard.press('Enter')
  await page.waitForSelector('#modal[open] [role=tab]')
  await page.click('#peer-webtorrent')
}

// Big Buck Bunny is the published WebTorrent demo torrent.
const hash = 'dd8255ecdc7ca55fb0bbf81323d87062db1f6d1c'
const { lookup } = require('../peers/screenshot.js')
exports['tracker.openwebtorrent.com lookup'] = page => lookup(page, 'webtorrent', 'tracker.openwebtorrent.com', hash)
exports['tracker.webtorrent.dev lookup'] = page => lookup(page, 'webtorrent', 'tracker.webtorrent.dev', hash)
