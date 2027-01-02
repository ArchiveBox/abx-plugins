;(() => {
  const $ = (id) => document.getElementById(id)
  const root = $('peers'),
    modal = $('modal'),
    editable = root.dataset.edit === 'true'
  const initial = JSON.parse($('peer-data').textContent)
  const mine = initial.id
  const bookmarks = ['linkwarden', 'karakeep', 'raindrop', 'instapaper']
  const instapaperQuery = 'permissions:public AND tags:^instapaper$'
  let peers,
    selected,
    revision = 0,
    lastRows,
    toastTimer,
    tipTimer,
    tipTarget
  const icons = {
    tailscale: `<g fill="currentColor" stroke="none">${[4, 12, 20]
      .flatMap((y) =>
        [4, 12, 20].map(
          (x) => `<circle cx="${x}" cy="${y}" r="3" opacity="${y === 12 || (x === 12 && y === 20) ? 1 : 0.32}"/>`
        )
      )
      .join('')}</g>`,
    inbox: '<path d="M4 5h16l2 9v5H2v-5zM2 14h6l2 2h4l2-2h6M12 2v9m-3-3 3 3 3-3"/>',
    unlink: '<path d="m9.5 14.5 5-5M7 10l-3 3a5 5 0 0 0 7 7l3-3M10 7l3-3a5 5 0 0 1 7 7l-3 3M3 3l18 18"/>',
    shareArrow: '<path d="M3 12h18m-7-7 7 7-7 7"/>',
    pencil: '<path d="M14.4 5.6l4 4M4 16 16.8 3.2a1.7 1.7 0 0 1 2.4 0l1.6 1.6a1.7 1.7 0 0 1 0 2.4L8 20l-5 1z"/>',
    warning:
      '<path d="M10.4 4a1.85 1.85 0 0 1 3.2 0l8 14a1.86 1.86 0 0 1-1.6 2.8H4A1.86 1.86 0 0 1 2.4 18z"/><path d="M12 9v4m0 3h.01"/>',
    check: '<circle cx="12" cy="12" r="9.4"/><path d="m8 12 3 3 5-6"/>',
    server:
      '<rect x="3" y="3.5" width="18" height="7" rx="2"/><rect x="3" y="13.5" width="18" height="7" rx="2"/><path d="M7 7h1M7 17h1"/>',
    copy: '<rect x="8" y="8" width="13" height="13" rx="2"/><path d="M15 5q0-2-2-2H5q-2 0-2 2v8q0 2 2 2"/>',
    plus: '<path d="M12 4v16M4 12h16"/>',
    close: '<path d="M6 6l12 12M18 6 6 18"/>',
    wifi: '<path d="M2 8a16 16 0 0 1 20 0M5 12a11 11 0 0 1 14 0m-11 4a6 6 0 0 1 8 0"/><circle cx="12" cy="19" r=".7"/>',
    globe: '<circle cx="12" cy="12" r="9.5"/><ellipse cx="12" cy="12" rx="4.5" ry="9.5"/><path d="M3 12h18"/>',
    clock: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3.5 2"/>',
    lock: '<rect x="5" y="10" width="14" height="11" rx="2"/><path d="M8 10V7a4 4 0 1 1 8 0v3m-4 5v2"/>',
    radar:
      '<path d="M21.5 12a9.5 9.5 0 1 1-9.5-9.5M17.5 12A5.5 5.5 0 1 1 12 6.5M12 12l8-8"/><circle cx="12" cy="12" r="1"/>',
    send: '<path d="M21 3 3 10l7 3 3 8ZM10 13 21 3"/>',
  }
  const icon = (name) => `<svg aria-hidden="true" viewBox="0 0 24 24">${icons[name]}</svg>`
  const esc = (value) =>
    String(value).replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;').replaceAll('"', '&quot;')
  const count = (n) => n.toLocaleString() + (n === 1 ? ' snapshot' : ' snapshots')
  const source = ['On the local network', 'Across the internet', 'Server URL', 'On your tailnet']
  const labels = { incoming: 'Wants to connect', sent: 'Request sent', connected: 'Connected', available: 'Available' }
  const button = (action, text, style = '') => `<button data-action="${action}" class="${style}">${text}</button>`
  const logos = JSON.parse($('peer-icons').textContent)
  const logo = (type) => logos[type] ? `<img src="${esc(logos[type])}" alt="">` : icon('server')
  const peerType = () => modal.querySelector('[role=tab][aria-selected=true]')?.value
  const identity = (p, description) => `<div class="identity">
    <div class="avatar ${p.color}">${logo(p.adapter || 'archivebox')}</div><div><div class="name">${esc(p.id).replaceAll('.', '.<wbr>')}</div>
    <div class="sub"><span class="version">${esc(p.version || '')}</span><span>${description}</span></div></div></div>`
  // Use the share sheet's link for live previews too. Remote data can
  // supply a count and peer name, never HTML or the link destination.
  function snapshotCount(n, url, text = count(n)) {
    if (!n || !url) return text
    const link = $('snapshotCount').content.firstElementChild.cloneNode()
    link.href = url
    link.textContent = text
    return link.outerHTML
  }
  const sharedUrl = p => editable ? '?shared=' + p.key : ''
  const receivedUrl = p => p.state === 'connected' ? root.dataset.library + '?q=' + encodeURIComponent('peer:' + p.id) : ''
  function total(n, outgoing, url) {
    if (n == null) return ''
    const label = (outgoing ? 'You share ' : 'They share ') + count(n)
    return `<span class="peerTotal ${outgoing ? 'shared' : 'received'}" title="${label}" aria-label="${label}">${icon('shareArrow')}
      <b>${snapshotCount(n, url, n.toLocaleString())}</b><span>${outgoing ? 'shared' : 'received'}</span></span>`
  }
  const pending = p => p.awaitingReview ? `<p class="awaitingReview">${snapshotCount(p.awaitingReview, '?pending=' + p.key)} awaiting review</p>` : ''
  function access(p) {
    if (p.adapter) return esc(p.access) + (p.share && p.share !== 'none' ? `<div>${delivery(p)}</div>` : '')
    if (p.state === 'available') return 'No snapshots shared'
    const name = p.count == null ? '' : `<div>They see you as <b>${esc(mine)}</b></div>`
    return total(p.count, true, sharedUrl(p)) + total(p.remote?.count, false, receivedUrl(p)) + name
  }
  function row(p) {
    let [symbol, controls] = {
      incoming: ['inbox', button('decline', 'Decline') + button('review', 'Review', 'primary')],
      sent: ['send', button('cancel', 'Cancel')],
      connected: [
        'check',
        button('edit', editable ? 'Manage' : 'View') +
          `<button data-action="disconnect" aria-label="Disconnect ${esc(p.id)}" title="Disconnect">${icon('unlink')}</button>`,
      ],
      available: ['radar', button('ask', 'Connect')],
    }[p.state]
    if (p.adapter) {
      if (p.state === 'available') symbol = 'globe'
      controls = p.state === 'available' ? button('enable', 'Enable') : button('disable', 'Disable')
      if (p.publish != null) controls = button('edit', editable ? 'Manage' : 'View') + controls
      if (p.removable) controls += p.publish == null ? button('delete', 'Remove') :
        `<button data-action="delete" title="Remove" aria-label="Remove ${esc(p.id)}">${icon('close')}</button>`
    }
    const offline = p.online === false
    return `<tr class="peer ${p.adapter ? 'catalog' : ''} ${p.publish != null ? 'manageable' : ''} ${p.state} ${offline ? 'offline' : ''}" data-id="${p.key}" data-adapter="${esc(p.adapter || 'archivebox')}">
      <td>${identity(p, p.adapter ? esc(p.title) : p.state === 'connected' ? '<button class="peerAddress"></button>' : source[p.source])}</td>
      <td class="status"><span class="flex">${icon(symbol)}${labels[p.state]}</span>${offline ? '<small>Offline</small>' : ''}</td>
      <td class="access">${access(p)}${pending(p)}</td>
      <td class="controls"><div>${controls}</div></td></tr>`
  }
  const latency = (ms) => (ms == null ? '' : `<span class="latency">${ms} ms</span>`)
  function addresses(p, hint = '') {
    const items = p.urls ? p.urls.map((url) => ['', url]) : peers.addresses
    return (
      `<h3>Addresses<span>${hint || (p.online === false ? 'Offline' : '')}</span></h3><ul>` +
      items
        .map(([name, url], i) => {
          const active = !i && p.online
          return `<li class="${active ? 'current' : ''}">${active ? '<i class="dot" title="In use" role="img" aria-label="In use"></i>' : ''}
        <span class="addressURL">${esc(url)}</span><span class="interface">${esc(name)}</span>${latency(p.timings?.[url])}</li>`
        })
        .join('') +
      '</ul>'
    )
  }

  // One tooltip follows the active control, including inside a native dialog's top layer.
  const tip = $('peerAddressTip')
  function hideTip() {
    tipTarget?.removeAttribute('aria-describedby')
    tipTarget = null
    tip.hidden = true
    root.append(tip)
  }
  const forRow = (el) => peers.peers.find((p) => p.key === el.closest('tr')?.dataset.id)
  function showTip(el) {
    clearTimeout(tipTimer)
    hideTip()
    tipTarget = el
    const permission = el.classList.contains('restricted'),
      p = forRow(el)
    tip.className = permission ? 'permission' : 'addresses'
    tip.innerHTML = permission
      ? icon('lock') + 'Ask a superuser to make changes.'
      : addresses(p, 'Discovered ' + (p.source === 2 ? 'via server URL' : source[p.source].toLowerCase()))
    el.setAttribute('aria-describedby', tip.id)
    if (modal.contains(el)) modal.append(tip)
    tip.hidden = false
    const box = el.getBoundingClientRect(),
      center = box.left + box.width / 2
    const x = Math.max(
      12,
      Math.min(innerWidth - tip.offsetWidth - 12, permission ? center - tip.offsetWidth / 2 : box.left - 18)
    )
    const y = (el.closest('.identity') || el).getBoundingClientRect().top - tip.offsetHeight - 11
    tip.classList.toggle('below', y < 10)
    tip.style.left = x + 'px'
    tip.style.top = (y < 10 ? box.bottom + 10 : y) + 'px'
    tip.style.setProperty('--pointer', center - x + 'px')
  }
  // Disabled inputs cannot receive focus, so use the enclosing label or wrapper.
  function bind(container) {
    if (!editable)
      for (const control of container.querySelectorAll('button[data-action], .localName input, #sharing input')) {
        if (['edit', 'review', 'copy', 'close'].includes(control.dataset.action) || control.hidden || control.disabled)
          continue
        control.disabled = true
        const target = control.closest('.shareChoice') || document.createElement('span')
        if (!target.parentNode) {
          control.replaceWith(target)
          target.append(control)
        }
        target.classList.add('restricted')
        target.tabIndex = 0
        target.setAttribute('aria-disabled', 'true')
        target.setAttribute('aria-label', control.ariaLabel || target.innerText.trim())
      }
    for (const el of container.querySelectorAll('.restricted,.peerAddress')) {
      el.onpointerenter = (e) => e.pointerType !== 'touch' && showTip(el)
      el.onpointerleave = () => {
        if (!el.matches(':focus-visible')) tipTimer = setTimeout(hideTip, 220)
      }
      el.onfocus = () => el.matches(':focus-visible') && showTip(el)
      el.onblur = hideTip
      el.onclick = (e) => {
        e.preventDefault()
        tipTarget === el ? hideTip() : showTip(el)
      }
    }
  }
  tip.onpointerenter = () => clearTimeout(tipTimer)
  tip.onpointerleave = hideTip
  document.addEventListener('pointerdown', (e) => {
    if (!tipTarget?.contains(e.target) && !tip.contains(e.target)) hideTip()
  })
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && tipTarget) {
      e.preventDefault()
      hideTip()
    }
  })
  window.addEventListener('resize', hideTip)
  window.addEventListener('scroll', hideTip, true)

  function render(data) {
    peers = data
    $('notice').textContent = data.error
    $('localhost').hidden = !data.localhostUrl
    const local = $('localhost').querySelector('.advertiseUrl')
    local.title = local.firstElementChild.textContent = data.localhostUrl || ''
    $('tailnet').querySelector('a').hidden = !!data.advertiseUrls[2]
    for (const toggle of root.querySelectorAll('.toggle')) {
      const i = +toggle.dataset.index,
        url = data.advertiseUrls[i],
        unavailable = i !== 1 && !url
      toggle.disabled = !editable || unavailable
      toggle.ariaChecked = String(!unavailable && data.advertise[i])
      if (toggle.parentElement.classList.contains('restricted')) toggle.parentElement.tabIndex = unavailable ? -1 : 0
      const copy = toggle.closest('.block').querySelector('.advertiseUrl')
      copy.hidden = !url || !data.advertise[i]
      copy.firstElementChild.textContent = copy.title = url || ''
    }
    const order = (p) => Object.keys(labels).indexOf(p.state)
    const direction = $('statusHeading').ariaSort === 'descending' ? -1 : 1
    const empty =
      data.directoryAvailable == null
        ? 'Discovering peers…'
        : data.directoryAvailable
          ? 'No peers found.'
          : 'Unable to fetch peer server list via mDNS, is the internet disconnected?'
    const rows =
      data.peers
        .sort((a, b) => direction * (order(a) - order(b)))
        .map(row)
        .join('') || `<tr><td colspan="4" class="empty">${empty}</td></tr>`
    // Updating latency should not destroy keyboard focus or close the open tooltip.
    if (rows !== lastRows) {
      hideTip()
      $('peerRows').innerHTML = lastRows = rows
      bind($('peerRows'))
    }
    // Only replace the outgoing status. Both the search and remote
    // credentials may have unsaved edits when a transfer finishes.
    if (modal.open && selected?.publish && modal.querySelector('.local .outgoing')) {
      const peer = data.peers.find((p) => p.key === selected.key)
      if (peer && JSON.stringify(peer.delivery) !== JSON.stringify(selected.delivery)) {
        selected.delivery = peer.delivery
        if ($('received')) $('received').outerHTML = received(selected)
        modal.querySelector('.local .outgoing').outerHTML = sharing(selected)
      }
    }
    for (const el of root.querySelectorAll('.peerAddress')) {
      const p = forRow(el),
        url = p.urls[0]
      el.hidden = !url
      const dot = p.online == null ? '' : `<i class="dot" title="${p.online ? 'Online' : 'Offline'}"></i>`
      el.innerHTML = `${dot}<span class="addressText">${esc(url)}</span>${latency(p.timings?.[url])}`
      if (el === tipTarget) showTip(el)
      if (selected?.key === p.key && modal.querySelector('.remote .addresses'))
        modal.querySelector('.remote .addresses').innerHTML = addresses(p)
    }
  }
  $('sortStatus').onclick = () => {
    const column = $('statusHeading')
    column.ariaSort = column.ariaSort === 'ascending' ? 'descending' : 'ascending'
    render(peers)
  }

  function notify(message) {
    clearTimeout(toastTimer)
    $('toast').textContent = message
    toastTimer = setTimeout(() => ($('toast').textContent = ''), 2400)
  }
  async function api(params, measure) {
    const id = ++revision
    const post = {
      method: 'POST',
      body: new URLSearchParams(params),
      headers: { 'X-CSRFToken': root.querySelector('[name=csrfmiddlewaretoken]').value },
    }
    const url = params ? './' : measure === 'status' ? '?status=1' : '?data=1' + (measure ? '&measure=' + measure : '')
    const response = await fetch(url, params ? post : {})
    if (!response.headers.get('Content-Type')?.includes('application/json'))
      throw Error('Refresh the page and try again.')
    const result = await response.json()
    if (!response.ok) throw Error(result.error)
    if (result.remote) return result.remote
    if (id === revision) render(result)
  }
  function error(e) {
    if (modal.open) {
      $('requestError').textContent = e.message
      $('requestError').scrollIntoView({ block: 'nearest' })
    } else notify(e.message)
  }
  function panel(title, body, action, label, extra = '') {
    hideTip()
    $('toast').textContent = ''
    modal.innerHTML = `<div class="modalHead"><h2 id="modal-title">${title}</h2>
      <button class="plain" data-action="close" aria-label="Close">${icon('close')}</button></div>
      <div class="modalBody"><p class="error" role="alert" id="requestError"></p>${body}</div>
      <footer>${extra}<span class="grow"></span>${button('close', editable ? 'Cancel' : 'Close')}${button(action, label, 'primary')}</footer>`
    if (!modal.open) modal.showModal()
    modal.scrollTop = 0
  }
  const options = {
    none: 'No data',
    public: 'All Public snapshots',
    specific: 'Specific snapshots',
    all: 'All Public, Unlisted, and Private snapshots',
  }
  function delivery(p) {
    const result = p.delivery
    if (!result) return 'Waiting to share'
    if (result.failed) return `${result.sent || 0} shared · ${result.failed} failed`
    if (result.digest === '') return 'Connecting to tracker…'
    const files = result.files == null ? '' : ` · ${result.files} ${result.files === 1 ? 'file' : 'files'}`
    const pending = p.adapter === 'browsertrix' ? 'awaiting WACZ' : 'pending'
    return total(result.sent, true, result.sent === p.count ? sharedUrl(p) : '') + files + (result.pending ? ` · ${result.pending} ${pending}` : '')
  }
  function sharing(p) {
    const files = modal.querySelector('[name=include_files]')?.checked ?? p.includeFiles
    const content = files && p.publicOnly
      ? p.adapter === 'kiwix' ? 'ArchiveBox builds a local ZIM with saved pages and tags.' : 'Seed a ZIP with archived files and a JSONL index on this tracker.'
      : p.publish
    const link = p.delivery?.zim ? '<a href="?zim=' + p.key + '">Download ZIM</a>'
      : p.delivery?.magnet ? `<a href="${esc(p.delivery.magnet)}">Magnet link</a>` : ''
    return `<div class="direction outgoing"><h3>${icon('send')} ${p.adapter === 'kiwix' ? 'Export to Kiwix automatically' : 'Share automatically'}</h3>
        <p>${esc(content || (p.adapter === 'browsertrix' ? 'Use an organization URL and access token to upload WACZ recordings.' : 'Use a collection URL and access token to send bookmarks.'))}</p>
        ${p.publish ? '<p>Includes current matches and future changes.</p>' : ''}
        ${p.share && p.share !== 'none' ? `<p class="delivery">${delivery(p)} ${link}</p>` : ''}
        ${p.delivery?.zim ? `<p>Monitor <code>peers/${p.key}/<wbr>library.xml</code> with kiwix-serve.</p>` : ''}
      </div>`
  }
  function connectionFields(p) {
    const tracker = p.adapter === 'bittorrent'
    const zim = p.adapter === 'kiwix'
    const browsertrix = p.adapter === 'browsertrix'
    const account = bookmarks.includes(p.adapter) && p.adapter !== 'linkwarden'
    const hosted = account && p.adapter !== 'karakeep'
    if (p.trackers) {
      return `<label class="field">Tracker URL<select id="editUrl">${p.trackers.map(url =>
        `<option ${url === p.url ? 'selected' : ''}>${esc(url)}</option>`).join('')}</select></label>`
    }
    const label = tracker ? 'Tracker announce URL' : browsertrix ? 'Gallery or organization URL' :
      zim || account ? 'Server URL' : 'Server or collection URL'
    const name = p.collection ? (zim || browsertrix ? p.id : 'Collection ' + p.collection) :
      p.url.includes('/public/collections/') ? 'Public collection' : 'All collections'
    return `<label class="field">${label}<input type="url" id="editUrl" ${hosted ? 'readonly' : 'required'} value="${esc(p.url)}"></label>
      ${tracker ? `<label class="field">Torznab feed URL<input type="url" id="editCatalog" value="${esc(p.feed)}" placeholder="Optional"></label>` : ''}
      ${zim ? '' : `<label class="field">${tracker ? 'Torznab API key' : 'Access token'}
        <input id="editToken" type="password" autocomplete="new-password" placeholder="${p.hasToken ? 'Saved · enter to replace' : 'Optional'}"></label>`}
      ${zim ? '<label class="field">Find collections<input id="editQuery" type="search" placeholder="Search this library"></label>' : ''}
      ${tracker || account ? '' : `<div class="field"><div class="flex"><label for="editCollection">Collection</label>
        <button class="link" data-action="collections">${zim ? 'Search' : 'Find collections'}</button></div>
        <select id="editCollection"><option value="${esc(p.collection || '')}">${esc(name)}</option></select></div>`}`
  }
  function connectionParams(p) {
    const params = { url: $('editUrl').value.trim() }
    if ($('editToken')) params.token = $('editToken').value.trim()
    if ($('editCatalog')) params.catalog = $('editCatalog').value.trim()
    if ($('editCollection')) params[p.adapter === 'kiwix' ? 'book' : 'collection'] = $('editCollection').value
    return params
  }
  function editConnection(p) {
    const fields = $('connectionFields')
    const save = modal.querySelector('[data-action=save]')
    const token = $('editToken')
    const collection = $('editCollection')
    const original = JSON.stringify(connectionParams(p))
    fields.oninput = (event) => {
      $('requestError').textContent = ''
      if (event.target !== $('editQuery')) $('remoteCount').textContent = ''
      // The saved credential stays on the server. A new token typed for
      // one destination must never travel with a subsequent address edit.
      if (event.target === $('editUrl') || event.target === $('editCatalog')) {
        if (token && (!p.feed || event.target === $('editCatalog'))) {
          token.value = ''
          token.placeholder = p.hasToken && (p.adapter === 'bittorrent' ? $('editCatalog').value === p.feed : $('editUrl').value === p.url)
            ? 'Saved · enter to replace' : 'Optional'
        }
      }
      if (collection && event.target === $('editUrl')) {
        const label = p.adapter === 'browsertrix' ? 'Find collections' :
          p.adapter === 'linkwarden' && event.target.value.includes('/collections/') ? 'Collection from URL' : 'All collections'
        collection.replaceChildren(new Option(label, ''))
      }
      const changed = JSON.stringify(connectionParams(p)) !== original
      save.disabled = !p.publish && !changed
      save.textContent = changed && !modal.querySelector('[name=share][value=none]:checked') ? 'Save and share' : 'Save changes'
      fields.dataset.changed = String(changed)
    }
    save.disabled = !p.publish
    if ($('editQuery')) $('editQuery').onkeydown = (event) => {
      if (event.key === 'Enter') fields.querySelector('[data-action=collections]').click()
    }
    // Resolve labels and counts only for the open connection. A slow
    // catalog must never replace a typed URL, token or selection.
    if (collection && p.collection) findCollections(p, false).catch(() => {
      // Leave the saved selection editable when its server is offline.
      if (fields.isConnected) $('remoteCount').textContent = ''
    })
  }
  async function findCollections(p, manual) {
    const select = $('editCollection')
    const params = connectionParams(p)
    const q = $('editQuery')?.value.trim() || ''
    const result = await api({ action: 'collections', key: p.key, ...params, q })
    if (!select.isConnected || JSON.stringify(params) !== JSON.stringify(connectionParams(p)) ||
        q !== ($('editQuery')?.value.trim() || '')) return
    const options = Object.entries(result.books || result.collections).map(([value, name]) => new Option(name, value))
    if (p.adapter !== 'browsertrix' && !q) options.unshift(new Option('All collections', ''))
    const current = select.value
    const match = options.some((option) => option.value === current)
    if (!manual && !match) return
    select.replaceChildren(...options)
    if (match) select.value = current
    const number = result.counts?.[current]
    if (current && current === p.collection && params.url === p.url && !params.token && Number.isSafeInteger(number) && number >= 0) {
      const unit = p.adapter === 'linkwarden' ? 'bookmark' : p.adapter === 'kiwix' ? 'article' : 'page'
      $('remoteCount').textContent = `${number.toLocaleString()} ${unit}${number === 1 ? '' : 's'}`
    }
    if (manual) {
      select.dispatchEvent(new Event('input', { bubbles: true }))
      select.focus()
    }
  }
  function received(p) {
    if (!p.importBookmarks && !p.importWacz && !p.syncTags) return ''
    const failed = p.delivery?.received === false
    const text = failed ? 'Sync failed' : p.delivery?.received ? 'Synced' : 'Waiting to sync'
    return `<span class="${failed ? 'error' : 'delivery'}" id="received" aria-live="polite"> · ${text}</span>`
  }
  function importFields(p) {
    const browsertrix = p.adapter === 'browsertrix'
    const incoming = editable && (browsertrix || bookmarks.includes(p.adapter)) && p.hasToken
      ? `<fieldset aria-label="Shared with you">
          ${browsertrix ? `<div class="shareChoice"><label><input type="checkbox" name="import_wacz" ${p.importWacz ? 'checked' : ''}>
            <span>Automatically import WACZ files<small>Save current and future recordings as private snapshots.</small></span></label></div>` :
          `<div class="shareChoice"><label><input type="checkbox" name="import_bookmarks" ${p.importBookmarks ? 'checked' : ''}>
            <span>Automatically import new bookmarks<small>Save new URLs as private snapshots.</small></span></label></div>`}
          <div class="shareChoice"><label><input type="checkbox" name="sync_tags" ${p.syncTags ? 'checked' : ''}>
            <span>Sync tag changes to ArchiveBox</span></label></div>
        </fieldset>`
      : ''
    return incoming + (editable ? `<div id="connectionFields">${connectionFields(p)}</div>` : '')
  }
  function shareFields(p, local, offer) {
    const choices = Object.entries(p.adapter === 'instapaper' ? { none: options.none, specific: 'Public snapshots tagged instapaper' } : options)
      .filter(([value]) => p.publish === '' ? value === 'none' : !(p.publicOnly && value === 'all'))
      .map(([value, title]) => {
        const checked = offer?.share === value
        const warning =
          value === 'all' && local
            ? `<span class="shareWarning">${icon('warning')}
        <span><strong>Warning: Includes private snapshots.</strong> Only use this option if you personally own both servers!</span></span>`
            : ''
        const filter =
          !local && checked && offer.query ? `<span class="filter">${icon('globe')}${esc(offer.query)}</span>` : ''
        const field =
          local && value === 'specific'
            ? `<div id="scopeQuery" ${checked ? '' : 'hidden'}>
        <p id="queryError" class="error" hidden>Enter a search to choose which snapshots to share.</p></div>`
            : ''
        return `<div class="shareChoice"><label><input type="radio" name="${local ? 'share' : 'remoteShare'}"
        value="${value}" ${checked ? 'checked' : ''}><span>${p.publicOnly && value === 'specific' ? 'Specific public snapshots' : title}${warning}${filter}</span></label>${field}</div>`
      })
      .join('')
    const files = local && p.publicOnly && p.publish
      ? `<div class="shareChoice"><label><input type="checkbox" name="include_files" ${p.includeFiles ? 'checked' : ''}>
          <span>Share full web captures in addition to URL and tags<small>Make sure it’s OK to share all logins from the Personas used for these captures.</small></span></label></div>`
      : ''
    const address =
      p.state === 'connected' && !p.adapter
        ? `<section class="addresses" aria-label="${esc(local ? 'Your server' : p.id)}" aria-live="polite">${addresses(local ? initial : p)}</section>`
        : ''
    return `<fieldset ${local ? 'id="sharing"' : 'disabled'} ${local && p.publish === '' ? 'disabled' : ''} aria-label="${local ? 'What you share with ' + esc(p.id) : 'What ' + esc(p.id) + ' shares with you'}">${choices}${files}</fieldset>
      ${local && p.adapter ? sharing(p) : address}`
  }
  // Both sides use the same header and arrow anchors. Only the controls
  // below them depend on what the connected service supports.
  function card(p, local) {
    const external = !local && p.adapter
    const offer = local ? { share: p.share || 'none', count: p.count || 0 } : p.remote
    const server = local ? { ...initial, color: 'rose' } : external ? { ...p, id: p.title.split(' · ')[0] } : p
    const info = local ? 'Your server' : external ? esc(p.host || p.id) : 'Their server'
    const total = external ? '<span id="remoteCount" class="shareCount"></span>'
      : offer ? `<output class="shareCount" aria-live="polite">${snapshotCount(offer.count, local ? sharedUrl(p) : receivedUrl(p))}</output>` : icon('clock')
    const detail = local ? pending(p) : external ? `<p>${esc(p.access)}${received(p)}</p>` : ''
    return `<section class="serverCard ${local ? 'local' : 'remote'}">
      <div class="cardHead">${identity(server, info)}${total}</div>
      <div class="direction"><h3>${local ? icon('send') + ' Choose what to share with them' : icon('inbox') + ' Shared with you'}</h3>${detail}</div>
      ${external ? importFields(p) : shareFields(p, local, offer)}</section>`
  }
  function request(p) {
    selected = p
    const incoming = p.state === 'incoming',
      edit = p.state === 'connected'
    const [title, action, label, extra] = incoming
      ? ['Review connection request', 'accept', 'Approve', button('decline', 'Decline', 'link')]
      : edit
        ? [
            editable ? 'Manage connection' : 'Connection details',
            'save',
            p.awaitingReview ? 'Review and share' : 'Save changes',
            p.adapter ? button('disable', 'Disable', 'link') : button('disconnect', 'Disconnect', 'link'),
          ]
        : ['Request connection', 'send', 'Send request', '']
    const arrow = (cls) =>
      `<svg class="${cls}" viewBox="0 0 86 22" preserveAspectRatio="none"><path vector-effect="non-scaling-stroke" d="M2 11H83M74 3l9 8-9 8"/></svg>`
    const remote = p.adapter || (p.remote && p.remote.share !== 'none') ? arrow('fromPeer back') : ''
    const arrows = arrow('fromUs') + remote
    panel(
      title,
      `<div class="exchange">${card(p, true)}${card(p, false)}<div id="arrows" aria-hidden="true">${arrows}</div></div>`,
      action,
      label,
      extra
    )
    const field = $('scopeQuery')
    if (editable && p.adapter) editConnection(p)
    if (!editable) {
      modal.querySelector('footer .primary').hidden = true
      modal.querySelector('footer [data-action=close]').textContent = 'Close'
    }
    if (editable && p.publish !== '') {
      field.prepend($('shareField').content.cloneNode(true))
      const input = $('share-query')
      input.value = p.adapter === 'instapaper' ? instapaperQuery : p.query || ''
      window.djangoSearchQueryInput(field)
      input.dispatchEvent(new Event('search:load'))
      let timer,
        generation = 0,
        includeFiles = !!p.includeFiles
      function update() {
        const scope = $('sharing').querySelector('[name=share]:checked').value
        if ($('connectionFields')?.dataset.changed === 'true') {
          modal.querySelector('[data-action=save]').textContent = scope === 'none' ? 'Save changes' : 'Save and share'
        }
        const files = modal.querySelector('[name=include_files]')
        if (files) {
          files.disabled = scope === 'none'
          if (files.disabled) files.checked = false
          if (includeFiles !== files.checked) {
            includeFiles = files.checked
            modal.querySelector('.local .outgoing').outerHTML = sharing(selected)
          }
        }
        const q = scope === 'specific' ? input.value.trim() : ''
        const id = ++generation,
          output = modal.querySelector('.local output')
        const showing = scope === 'specific' && p.adapter !== 'instapaper'
        const reveal = field.hidden && showing
        field.hidden = !showing
        if (reveal) field.scrollIntoView({ block: 'nearest' })
        $('queryError').hidden = true
        clearTimeout(timer)
        if (scope === 'none' || (showing && !q)) return (output.textContent = count(0))
        // Only the latest input can replace the live count.
        timer = setTimeout(
          async () => {
            const response = await fetch('?' + new URLSearchParams({ count: scope, q, public: !!p.publicOnly }))
              .then((r) => r.json())
              .catch(() => null)
            if (id === generation) output.innerHTML = response?.count == null ? '—' : snapshotCount(response.count, response.url)
          },
          q ? 200 : 0
        )
      }
      input.oninput = $('sharing').onchange = update
      update()
    } else if (p.share === 'specific')
      field.innerHTML = `<input type="search" aria-label="Search snapshots" value="${esc(p.query)}">`
    bind(modal)
    if (edit && !p.adapter) api(null, p.key).catch(error)
  }

  const name = $('hostname')
  function rename(cancel) {
    if (name.hidden) return
    if (cancel) name.value = mine
    if (!name.reportValidity()) return name.focus()
    name.hidden = true
    root.querySelector('[data-action=rename]').focus()
    if (name.value.toLowerCase() !== mine)
      api({ action: 'rename', name: name.value })
        .then(() => location.reload())
        .catch(error)
  }
  name.onkeydown = (e) => {
    if (!e.isComposing && ['Enter', 'Escape'].includes(e.key)) {
      e.preventDefault()
      rename(e.key === 'Escape')
    }
  }
  name.onblur = (e) => {
    if (!e.relatedTarget?.matches('.confirmName')) rename(false)
  }
  async function copy(btn) {
    const text = btn.classList.contains('advertiseUrl') ? btn.title : mine
    if (navigator.clipboard) await navigator.clipboard.writeText(text)
    else {
      // The Clipboard API is unavailable on plain HTTP LAN origins.
      const input = document.createElement('textarea')
      input.value = text
      root.append(input)
      input.select()
      const copied = document.execCommand('copy')
      input.remove()
      if (!copied) throw Error('Could not copy to clipboard.')
    }
    btn.querySelector('svg').outerHTML = icon('check')
    setTimeout(() => (btn.querySelector('svg').outerHTML = icon('copy')), 1400)
  }
  root.onclick = async (e) => {
    if (e.target.closest('.restricted')) return
    const btn = e.target.closest('[data-action]')
    if (!btn) {
      if (e.target.closest('tr.connected:not(.catalog), tr.manageable') && !e.target.closest('button, a')) request(forRow(e.target))
      return
    }
    const action = btn.dataset.action,
      p = modal.contains(btn) ? selected : forRow(btn)
    if (['ask', 'edit', 'review'].includes(action)) return request(p)
    if (action === 'close') return modal.close()
    if (action === 'copy') return copy(btn).catch(error)
    if (!editable) return
    if (action === 'rename') {
      name.hidden = false
      name.value = mine
      return name.select()
    }
    if (action === 'done') return rename(false)
    if (action === 'connect') {
      panel('Connect by URL', $('urlForm').innerHTML, 'next', 'Continue')
      const next = modal.querySelector('[data-action=next]')
      const catalog = $('catalogChoice')
      catalog.onchange = () => {
        const preset = catalog.selectedOptions[0]
        const tracker = $('trackerUrl')
        tracker.value = preset.value
        tracker.readOnly = !!tracker.value
        $('catalogHint').hidden = !tracker.value
        $('customCatalog').hidden = !!tracker.value
        $('catalogSite').href = preset.dataset.site || ''
        $('catalogSite').textContent = 'Browse ' + preset.text
        $('catalogUrl').value = preset.dataset.feed || ''
        $('catalogKey').value = ''
        $('requestError').textContent = ''
        // Use the saved connection when a preset is already listed. Adding
        // another copy could overwrite an existing catalog's credentials.
        const saved = tracker.value && peers.peers.find(p => p.adapter === 'bittorrent' && p.id === new URL(tracker.value).hostname)
        catalog.dataset.key = saved?.key || ''
        next.disabled = saved?.state === 'connected'
        next.textContent = next.disabled ? 'Connected' : saved ? 'Enable' : 'Add tracker'
      }
      $('catalogUrl').oninput = () => { $('catalogKey').value = '' }
      for (const type of ['kiwix', 'browsertrix', ...bookmarks]) {
        const token = $(type + 'Token')
        $(type + 'Fields').oninput = (event) => {
          // A token belongs to the server for which it was entered.
          if (event.target === $(type + 'Url') && token) token.value = ''
          $('requestError').textContent = ''
          if (bookmarks.includes(type) || event.target.tagName === 'SELECT') return
          $(type + 'Results').hidden = true
          next.textContent = 'Find collections'
        }
      }
      const tabs = [...$('peerType').children]
      for (const tab of tabs) {
        tab.insertAdjacentHTML('afterbegin', logo(tab.value))
        tab.onclick = () => selectTab(tab)
        // Keep one tab stop for the group so Tab goes straight to the active form.
        tab.onkeydown = (event) => {
          const index = tabs.indexOf(tab)
          const target = { ArrowLeft: tabs.at(index - 1), ArrowRight: tabs[(index + 1) % tabs.length], Home: tabs[0], End: tabs.at(-1) }[event.key]
          if (target) {
            event.preventDefault()
            target.focus()
            target.click()
          }
        }
      }
      function selectTab(tab) {
        if (tab.ariaSelected === 'true') return
        for (const item of tabs) {
          item.ariaSelected = String(item === tab)
          item.tabIndex = item === tab ? 0 : -1
        }
        const type = tab.value
        const panel = $(tab.getAttribute('aria-controls'))
        for (const section of modal.querySelectorAll('[role=tabpanel]')) section.hidden = section !== panel
        panel.setAttribute('aria-labelledby', tab.id)
        const preset = panel === $('trackerChoices')
        $('requestError').textContent = ''
        next.textContent = preset ? 'Enable' : type === 'bittorrent' ? 'Add tracker' : 'Continue'
        next.disabled = false
        if (type === 'bittorrent') return catalog.onchange()
        if (bookmarks.includes(type)) next.textContent = 'Add peer'
        if (type === 'kiwix' || type === 'browsertrix') {
          $(type + 'Results').hidden = true
          next.textContent = 'Find collections'
          return
        }
        if (preset) {
          const options = peers.peers.filter((peer) => peer.adapter === type)
          $('trackerChoice').replaceChildren(
            ...options.map((peer) => {
              const choice = new Option(peer.id, peer.key)
              choice.disabled = peer.state === 'connected'
              if (choice.disabled) choice.text += ' (Connected)'
              return choice
            })
          )
          const choice = $('trackerChoice')
          const hint = $('trackerHint')
          // With every tracker connected the browser selects nothing. Keep a
          // tracker visible for the search hint and leave Enable disabled.
          if (choice.selectedIndex < 0 && options.length) choice.selectedIndex = 0
          choice.onchange = () => {
            const option = options[choice.selectedIndex]
            next.disabled = !option || option.state === 'connected'
            hint.hidden = !option
            if (option) {
              const link = $('trackerCatalog')
              link.href = option.catalog
              link.textContent = 'Browse ' + option.title + ' free torrents'
              hint.textContent = 'Search by title, magnet link or info hash. Try Big Buck Bunny peer:' + option.id
            }
          }
          choice.onchange()
        }
      }
      $('serverUrl').oninput = () => $('serverUrl').setCustomValidity('')
      if (p?.adapter) return $('peer-' + p.adapter).click()
      return tabs[0].focus()
    }
    if (action === 'delete' && !modal.contains(btn)) {
      selected = p
      return panel(
        'Remove ' + esc(p.id) + '?',
        p.adapter === 'bittorrent' ? '<p>Stop seeding and remove this tracker and its catalog settings.</p>' : '<p>Stop searching and sharing with this peer.</p>',
        'delete',
        'Remove'
      )
    }
    if (action === 'disconnect') {
      selected = p
      return panel(
        'Disconnect ' + esc(p.id) + '?',
        '<p>This ends snapshot sharing in both directions.</p>',
        'remove',
        'Disconnect'
      )
    }
    btn.disabled = true
    try {
      if (action === 'advertise')
        return await api({ action, index: btn.dataset.index, enabled: btn.ariaChecked === 'false' })
      if (['enable', 'disable', 'delete'].includes(action)) {
        await api({ action, key: p.key })
        return modal.close()
      }
      if (action === 'collections') {
        if (!$('editUrl').reportValidity()) return
        await findCollections(p, true)
        return
      }
      const type = peerType()
      if (action === 'next' && ['kiwix', 'browsertrix', ...bookmarks].includes(type)) {
        const input = $(type + 'Url')
        if (!input.reportValidity()) return
        const params = { action: type, url: input.value }
        const token = $(type + 'Token')
        if (token) params.token = token.value
        if (bookmarks.includes(type)) {
          if (!token.reportValidity()) return
          await api(params)
          return modal.close()
        }
        const zim = type === 'kiwix'
        if (zim) params.q = $('kiwixQuery').value
        const select = zim ? $('kiwixBook') : $('browsertrixCollection')
        const results = $(type + 'Results')
        if (!results.hidden) {
          await api({ ...params, [zim ? 'book' : 'collection']: select.value })
          return modal.close()
        }
        const catalog = await api(params)
        // Catalog lookups may finish after a tab switch or a change of account.
        if (!select.isConnected || peerType() !== type || params.url !== input.value ||
            (zim ? params.q !== $('kiwixQuery').value : params.token !== token.value)) return
        const choices = Object.entries(zim ? catalog.books : catalog.collections).map(([name, title]) => new Option(title, name))
        if (zim && !params.q.trim()) choices.unshift(new Option('All collections', ''))
        select.replaceChildren(...choices)
        if (zim) {
          select.onchange = () => {
            $('kiwixName').textContent = select.value
          }
          select.onchange()
        }
        $('requestError').textContent = ''
        results.hidden = false
        btn.textContent = 'Add peer'
        return select.focus()
      }
      if (action === 'next' && !$('trackerChoices').hidden) {
        await api({ action: 'enable', key: $('trackerChoice').value })
        return modal.close()
      }
      if (action === 'next' && type === 'bittorrent') {
        if ($('catalogChoice').dataset.key) {
          await api({ action: 'enable', key: $('catalogChoice').dataset.key })
          return modal.close()
        }
        if (!$('trackerUrl').reportValidity() || !$('catalogUrl').reportValidity()) return
        await api({
          action: 'tracker',
          url: $('trackerUrl').value,
          catalog: $('catalogUrl').value,
          token: $('catalogKey').value,
        })
        return modal.close()
      }
      if (action === 'next') {
        const input = $('serverUrl')
        if (!input.reportValidity()) return
        const url = new URL(input.value)
        if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password) {
          input.setCustomValidity('Enter another server’s HTTP or HTTPS address.')
          return input.reportValidity()
        }
        return request({ ...(await api({ action: 'lookup', url: url.href })), color: 'sky' })
      }
      const share = modal.querySelector('[name=share]:checked')?.value
      const query = share === 'specific' ? (p.adapter === 'instapaper' ? instapaperQuery : $('share-query').value.trim()) : ''
      if (share === 'specific' && !query && ['send', 'accept', 'save'].includes(action)) {
        $('queryError').hidden = false
        modal.querySelector('.query').focus()
        return $('queryError').scrollIntoView({ block: 'nearest' })
      }
      const includeFiles = !!modal.querySelector('[name=include_files]:checked')
      const params = { action, key: p.key, share, query, include_files: includeFiles }
      if (p.adapter) {
        params.revision = p.revision
        if (bookmarks.includes(p.adapter) || p.adapter === 'browsertrix') {
          params.import_wacz = !!modal.querySelector('[name=import_wacz]:checked')
          params.import_bookmarks = !!modal.querySelector('[name=import_bookmarks]:checked')
          params.sync_tags = !!modal.querySelector('[name=sync_tags]:checked')
        }
        if ($('connectionFields').dataset.changed === 'true') {
          if (!$('editUrl').reportValidity() || ($('editCatalog') && !$('editCatalog').reportValidity())) return
          Object.assign(params, connectionParams(p))
          if ($('editQuery')) params.q = $('editQuery').value.trim()
        }
      } else params.url = p.url || ''
      // Keep the exact draft while the shared Persona review is open.
      // A changed selection on the server can require a fresh review.
      let result = await api(params)
      while (result?.review) {
        if (!modal.open || !btn.isConnected) return
        const choice = await window.reviewCaptureShare(result.review)
        if (!choice) return
        result = await api({ ...params, share_action: choice, confirmation: result.confirmation })
        if (result?.redirect) return location.assign(result.redirect)
      }
      modal.close()
      notify(
        {
          save: 'Connection updated',
          send: 'Request sent to ' + p.id,
          accept: 'Connected to ' + p.id,
          cancel: 'Request canceled',
          remove: 'Peer disconnected',
          decline: 'Request declined',
        }[action]
      )
    } catch (e) {
      error(e)
    } finally {
      btn.disabled = false
    }
  }
  root.querySelectorAll('[data-i]').forEach((el) => (el.outerHTML = icon(el.dataset.i)))
  for (const block of root.querySelectorAll('.block .grow')) {
    block.insertAdjacentHTML(
      'beforeend',
      `<button class="plain advertiseUrl" data-action="copy"
      aria-label="Copy server URL ${block.textContent.trim().toLowerCase()}"><span></span>${icon('copy')}</button>`
    )
  }
  modal.onclose = () => {
    if (modal.open) return
    hideTip()
    modal.replaceChildren()
    selected = null
  }
  bind($('overview'))
  render(initial)
  setInterval(() => {
    if (!document.hidden && peers.peers.some((p) => p.importBookmarks || p.syncTags || (p.publish && p.share && p.share !== 'none'))) {
      api(null, 'status').catch(error)
    }
  }, 15000)
  document.onvisibilitychange = () => {
    if (!document.hidden) api().catch(error)
  }
  api().catch(error)
})()
