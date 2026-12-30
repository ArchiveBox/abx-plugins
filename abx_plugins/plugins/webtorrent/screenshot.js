exports['WebTorrent peer configuration'] = async (page) => {
  await page.focus('button[data-action=connect]')
  await page.keyboard.press('Enter')
  await page.waitForSelector('#modal[open] [role=tab]')
  await page.click('#peer-webtorrent')
}
