;(() => {
  const root = document.getElementById('peers')
  const initial = JSON.parse(document.getElementById('peer-data').textContent)
  const isSuperuser = root.dataset.edit === 'true'
  const mine = initial.id,
    localVersion = initial.version
  let directoryAvailable,
    peers = [],
    localAddresses = [],
    selected,
    revision = 0
  const switches = Array.from(root.querySelectorAll('[data-action=advertise]'))
  const notice = document.createElement('p')
  notice.id = 'notice'
  notice.setAttribute('role', 'alert')
  root.querySelector('aside .section').append(notice)
  function render(data) {
    directoryAvailable = data.directoryAvailable
    peers = data.peers
    localAddresses = data.addresses
    // The guide covers the whole row so disabled controls work with touch
    // and keyboard navigation, including when the tailnet disappears mid-session.
    root.querySelector('#tailnet a').hidden = Boolean(data.advertiseUrls[2])
    for (const el of switches) {
      const index = Number(el.dataset.index)
      const url = data.advertiseUrls[index]
      const unavailable = index === 2 && !url
      el.disabled = unavailable || !isSuperuser
      el.setAttribute('aria-checked', !unavailable && data.advertise[index])
      const copy = el.closest('.block').querySelector('.advertiseUrl')
      copy.hidden = !data.advertise[index] || !url
      copy.title = copy.hidden ? '' : url
      copy.firstElementChild.textContent = copy.title
      if (el.parentElement.classList.contains('restricted')) el.parentElement.tabIndex = unavailable ? -1 : 0
    }
    notice.textContent = data.error
    notice.hidden = !data.error
    refreshAvailable()
    peers
      .filter((p) => p.state === 'connected')
      .forEach((p) => {
        updatePeerAddress(p)
        if (selected?.key === p.key && modal.open) showAddresses(p)
      })
  }
  async function api(params) {
    const generation = ++revision
    const response = await fetch(
      params ? './' : '?data=1',
      params
        ? {
            method: 'POST',
            body: new URLSearchParams(params),
            headers: { 'X-CSRFToken': root.querySelector('[name=csrfmiddlewaretoken]').value },
          }
        : {}
    )
    if (!response.headers.get('Content-Type')?.includes('application/json'))
      throw Error('Refresh the page and try again.')
    const data = await response.json()
    if (!response.ok) throw Error(data.error)
    if (data.remote) return data.remote
    if (generation === revision) render(data)
  }
  function showError(error) {
    if (!modal.open) {
      notify(error.message)
      return
    }
    let warning = modal.querySelector('.requestError')
    if (!warning) {
      warning = document.createElement('p')
      warning.className = 'error requestError'
      warning.setAttribute('role', 'alert')
      modal.querySelector('.modalBody').prepend(warning)
    }
    warning.textContent = error.message
  }
  const paths = {
    tailscale:
      '<g fill="currentColor" stroke="none">' +
      [4, 12, 20]
        .flatMap((y) =>
          [4, 12, 20].map(
            (x) =>
              '<circle cx="' +
              x +
              '" cy="' +
              y +
              '" r="3" opacity="' +
              (y === 12 || (x === 12 && y === 20) ? 1 : 0.32) +
              '"/>'
          )
        )
        .join('') +
      '</g>',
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
  const icon = (name, cls = '') =>
    '<svg aria-hidden="true" class="' + cls + '" viewBox="0 0 24 24">' + paths[name] + '</svg>'
  const $ = (id) => document.getElementById(id),
    modal = $('modal')
  root.querySelectorAll('[data-i]').forEach((el) => (el.outerHTML = icon(el.dataset.i, el.dataset.i)))
  const esc = (s) =>
    String(s).replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;').replaceAll('"', '&quot;')
  const viewActions = new Set(['edit', 'review', 'copy', 'close'])
  const permissionTip = document.createElement('div')
  permissionTip.id = 'permissionTip'
  permissionTip.setAttribute('role', 'tooltip')
  permissionTip.innerHTML = icon('lock') + '<span>Ask a superuser to make changes.</span>'
  permissionTip.hidden = true
  root.append(permissionTip)

  function hidePermissionTip() {
    permissionTip.hidden = true
  }
  function showPermissionTip(target) {
    hideAddressTip()
    // Native dialogs occupy their own top layer. Keep the hint inside that layer.
    const container = target.closest('dialog') || root
    if (permissionTip.parentElement !== container) container.append(permissionTip)
    permissionTip.hidden = false
    const box = target.getBoundingClientRect()
    const bounds = container === modal ? modal.getBoundingClientRect() : { left: 0, right: innerWidth, top: 0 }
    permissionTip.style.maxWidth = bounds.right - bounds.left - 20 + 'px'
    const center = box.left + box.width / 2
    const width = permissionTip.offsetWidth
    const left = Math.max(bounds.left + 10, Math.min(bounds.right - width - 10, center - width / 2))
    const above = box.top - permissionTip.offsetHeight - 9
    const below = above < bounds.top + 8
    permissionTip.classList.toggle('below', below)
    permissionTip.style.left = left + 'px'
    permissionTip.style.top = (below ? box.bottom + 9 : above) + 'px'
    permissionTip.style.setProperty('--pointer', Math.max(13, Math.min(width - 13, center - left)) + 'px')
  }

  // Disabled controls don't consistently receive pointer or focus events. Put the
  // explanation on their surrounding element so keyboard and touch users get it too.
  function restrictChanges(root) {
    if (isSuperuser) return
    for (const control of root.querySelectorAll(
      'button[data-action],.localName button,.localName input,#sharing input'
    )) {
      if (viewActions.has(control.dataset.action) || control.disabled) continue
      control.disabled = true
      if (control.hidden) continue
      control.removeAttribute('title')
      const target = control.closest('.shareChoice') || document.createElement('span')
      if (!target.parentNode) {
        control.replaceWith(target)
        target.append(control)
      }
      control.setAttribute('aria-describedby', permissionTip.id)
      if (target.classList.contains('restricted')) continue
      target.classList.add('restricted')
      target.tabIndex = 0
      target.setAttribute('aria-disabled', 'true')
      target.setAttribute('aria-describedby', permissionTip.id)
      target.setAttribute('aria-label', control.getAttribute('aria-label') || target.innerText.trim())
      target.onpointerenter = target.onfocus = () => showPermissionTip(target)
      target.onpointerleave = target.onblur = hidePermissionTip
      target.onclick = (e) => {
        e.preventDefault()
        e.stopPropagation()
        showPermissionTip(target)
      }
    }
  }
  if (!isSuperuser) {
    document.addEventListener('pointerdown', (e) => {
      if (!e.target.closest('.restricted')) hidePermissionTip()
    })
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && !permissionTip.hidden) {
        e.preventDefault()
        hidePermissionTip()
      }
    })
    document.addEventListener('scroll', hidePermissionTip, true)
    window.addEventListener('resize', hidePermissionTip)
    modal.addEventListener('close', () => {
      hidePermissionTip()
      root.append(permissionTip)
    })
  }

  $('myVersion').textContent = 'ArchiveBox ' + localVersion
  for (const el of switches) {
    const label = el.closest('.block').querySelector('.grow')
    const copy = document.createElement('button')
    copy.className = 'plain advertiseUrl'
    copy.dataset.action = 'copy'
    copy.setAttribute('aria-label', 'Copy server URL ' + label.textContent.trim().toLowerCase())
    copy.innerHTML = '<span></span>' + icon('copy')
    label.append(copy)
  }
  // Renaming the local server must never disclose that name to an existing or new peer.
  const serverId = $('serverId'),
    copyId = serverId.querySelector('button')
  serverId.querySelector('span').textContent = mine

  let savedName = initial.name
  nameEditor($('myId'), 'Edit server name', savedName, (value) => {
    if (savedName !== value) {
      api({ action: 'rename', name: value })
        .then(() => (savedName = value))
        .catch((error) => {
          $('myId').textContent = savedName || mine
          serverId.hidden = !savedName
          ;(savedName ? serverId : $('myId').parentNode).append(copyId)
          showError(error)
        })
    }
    serverId.hidden = !value
    ;(value ? serverId : $('myId').parentNode).append(copyId)
  })
  restrictChanges($('overview'))
  let timer
  const label = (p) => esc(p.alias || p.id)
  const source = (p) => ['On the local network', 'Across the internet', 'Server URL', 'On your tailnet'][p.source]
  const action = (key, title, style = '', p) =>
    '<button class="' + style + '" data-action="' + key + '" data-id="' + (p?.key || '') + '">' + title + '</button>'
  const identity = (p, info = source(p), inlineId = false) =>
    '<div class="identity"><div class="avatar ' +
    p.color +
    '">' +
    icon('server') +
    '</div><div><div class="name">' +
    label(p) +
    (inlineId && p.alias ? ' <small class="rowId">' + p.id + '</small>' : '') +
    '</div><div class="sub">' +
    (p.version ? '<span class="version">' + esc(p.version) + '</span>' : '') +
    '<span>' +
    (p.alias && !inlineId ? p.id + ' · ' : '') +
    info +
    '</span></div></div></div>'
  const statusOrder = ['incoming', 'sent', 'connected', 'available']
  const statusLabels = {
    incoming: 'Wants to connect',
    sent: 'Request sent',
    connected: 'Connected',
    available: 'Available',
  }
  function peerTotal(n, outgoing) {
    // An unanswered request is different from an explicit choice to share zero snapshots.
    if (n == null) return '<span class="unknown">—</span>'
    const direction = outgoing ? 'You share' : 'They share'
    const description = direction + ' ' + snapshotCount(n)
    return (
      '<span class="peerTotal ' +
      (outgoing ? 'out' : 'in') +
      '" title="' +
      description +
      '" aria-label="' +
      description +
      '">' +
      icon('shareArrow') +
      '<b>' +
      n.toLocaleString() +
      '</b><span class="shortLabel">' +
      (outgoing ? 'shared' : 'received') +
      '</span></span>'
    )
  }
  function peerRow(p) {
    const connected = p.state === 'connected',
      outgoing = connected || p.state === 'sent',
      incoming = connected || p.state === 'incoming'
    const status = statusLabels[p.state]
    const info = connected ? '<button class="peerAddress" type="button"></button>' : source(p)
    let controls, indicator
    switch (p.state) {
      case 'incoming':
        indicator = icon('inbox')
        controls = action('decline', 'Decline', '', p) + action('review', 'Review', 'primary', p)
        break
      case 'sent':
        indicator = icon('send')
        controls = action('cancel', 'Cancel', '', p)
        break
      case 'connected':
        indicator = '<i class="dot" title="' + (p.online ? 'Online' : 'Offline') + '"></i>'
        controls =
          action('edit', isSuperuser ? 'Manage' : 'View', '', p) +
          '<button data-action="disconnect" data-id="' +
          p.key +
          '" aria-label="Disconnect ' +
          label(p) +
          '" title="Disconnect">' +
          icon('unlink') +
          '</button>'
        break
      case 'available':
        indicator = icon('radar')
        controls = action('ask', 'Connect', '', p)
    }
    return (
      '<tr class="peer ' +
      p.state +
      (connected && !p.online ? ' offline' : '') +
      '" data-id="' +
      p.key +
      '">' +
      '<td>' +
      identity(p, info, true) +
      '</td>' +
      '<td class="status"><span class="flex">' +
      indicator +
      status +
      '</span>' +
      (connected && !p.online ? '<small>Offline</small>' : '') +
      '</td>' +
      '<td class="shared">' +
      peerTotal(outgoing ? p.count || 0 : null, true) +
      '</td>' +
      '<td class="received">' +
      peerTotal(incoming ? p.received : null, false) +
      '</td>' +
      '<td class="as">' +
      (outgoing ? '<span class="shownAs">' + esc(p.shownAs || mine) + '</span>' : '<span class="unknown">—</span>') +
      '</td>' +
      '<td class="controls"><div>' +
      controls +
      '</div></td></tr>'
    )
  }
  function refreshAvailable() {
    const visible = peers.slice()

    const direction = $('statusHeading').getAttribute('aria-sort') === 'ascending' ? 1 : -1
    visible.sort((a, b) => direction * (statusOrder.indexOf(a.state) - statusOrder.indexOf(b.state)))
    const list = $('peerRows')
    const empty =
      directoryAvailable == null
        ? 'Discovering peers…'
        : directoryAvailable
        ? 'No peers found.'
        : 'Unable to fetch peer server list via mDNS, is the internet disconnected?'
    const rows = visible.map(peerRow).join('') || '<tr><td colspan="6" class="empty">' + empty + '</td></tr>'
    // Leave focus and in-progress button clicks intact on periodic checks.
    if (rows !== lastRows) {
      hideAddressTip()
      list.innerHTML = rows
      restrictChanges(list)
      list.querySelectorAll('.peerAddress').forEach(bindAddressTip)
      visible.filter((p) => p.state === 'connected').forEach(updatePeerAddress)
      lastRows = rows
    }
  }
  let lastRows = ''
  $('sortStatus').onclick = () => {
    const column = $('statusHeading')
    column.setAttribute('aria-sort', column.getAttribute('aria-sort') === 'ascending' ? 'descending' : 'ascending')
    refreshAvailable()
  }

  setInterval(() => {
    if (!document.hidden) api().catch(showError)
  }, 4000)
  function openPanel(title, body, buttons = '') {
    hidePermissionTip()
    hideAddressTip()
    $('toast').hidden = true
    modal.innerHTML =
      '<div class="modalHead"><h2 id="modal-title">' +
      title +
      '</h2><button class="plain" data-action="close" aria-label="Close">' +
      icon('close') +
      '</button></div><div class="modalBody">' +
      body +
      '</div>' +
      (buttons ? '<footer>' + buttons + '</footer>' : '')
    if (!modal.open) modal.showModal()
    modal.scrollTop = 0
  }
  function notify(msg) {
    clearTimeout(timer)
    $('toast').textContent = msg
    $('toast').hidden = false
    timer = setTimeout(() => ($('toast').hidden = true), 2400)
  }
  function finish(msg) {
    modal.close()
    refreshAvailable()
    notify(msg)
  }
  // The peer's choice is read-only. Neither approval nor editing our choice changes their offer.
  const shareOptions = [
    ['none', 'No data'],
    ['public', 'All Public snapshots'],
    ['specific', 'Specific snapshots'],
    ['all', 'All Public, Unlisted, and Private snapshots'],
  ]
  const snapshotCount = (n) => n.toLocaleString() + (n === 1 ? ' snapshot' : ' snapshots')
  function latency(ms) {
    return ms == null ? '' : '<span class="latency">' + ms + ' ms</span>'
  }
  function addressList(items, active, offline) {
    const rows = items.map(([network, url, ms]) => {
      const current = url === active
      const marker = current ? '<i class="activeAddress" title="In use" role="img" aria-label="In use"></i>' : ''
      return (
        '<li' +
        (current ? ' class="current"' : '') +
        '>' +
        marker +
        '<span class="addressURL">' +
        esc(url) +
        '</span><span class="interface">' +
        esc(network) +
        '</span>' +
        latency(ms) +
        '</li>'
      )
    })
    return '<h3>Addresses' + (offline ? '<span>Offline</span>' : '') + '</h3><ul>' + rows.join('') + '</ul>'
  }

  // Keep the trigger in place while the mobile peer roams. Replacing the table
  // would lose keyboard focus and close a tooltip that is still being read.
  const addressTip = $('peerAddressTip')
  let addressTrigger, tipTimer
  function updatePeerAddress(p) {
    const button = $('peerRows').querySelector('tr[data-id="' + p.key + '"] .peerAddress')
    if (!button) return
    const [, url, ms] = p.lastAddress
    button.hidden = !url
    button.innerHTML = '<span class="addressText">' + esc(url) + '</span>' + latency(ms)
    if (button === addressTrigger) showAddressTip(button)
  }
  function showAddressTip(button) {
    hidePermissionTip()
    clearTimeout(tipTimer)
    addressTrigger?.removeAttribute('aria-describedby')
    addressTrigger = button
    const p = peers.find((p) => p.key === button.closest('tr').dataset.id)
    addressTip.innerHTML = addressList(p.addresses, p.online ? p.lastAddress[1] : null, !p.online)
    addressTip.querySelector('h3').innerHTML =
      'Addresses<span>Discovered ' +
      ['on the local network', 'across the internet', 'via server URL', 'on your tailnet'][p.source] +
      '</span>'
    addressTip.hidden = false
    button.setAttribute('aria-describedby', addressTip.id)
    // The table clips its rounded corners, so anchor outside it and flip near the top.
    const rect = button.getBoundingClientRect()
    const center = rect.left + rect.width / 2
    const left = Math.max(12, Math.min(innerWidth - addressTip.offsetWidth - 12, rect.left - 18))
    const above = button.closest('.identity').getBoundingClientRect().top - addressTip.offsetHeight - 11
    addressTip.classList.toggle('below', above < 10)
    addressTip.style.left = left + 'px'
    addressTip.style.top = (above < 10 ? rect.bottom + 10 : above) + 'px'
    addressTip.style.setProperty('--tip-x', center - left - 5 + 'px')
  }
  function hideAddressTip() {
    clearTimeout(tipTimer)
    addressTrigger?.removeAttribute('aria-describedby')
    addressTrigger = null
    addressTip.hidden = true
    addressTip.replaceChildren()
  }
  function bindAddressTip(button) {
    const hover = () => showAddressTip(button)
    button.onpointerenter = (e) => {
      if (e.pointerType !== 'touch') hover()
    }
    button.onpointerleave = () => {
      if (button === addressTrigger && !button.matches(':focus-visible')) tipTimer = setTimeout(hideAddressTip, 220)
    }
    button.onfocus = () => {
      if (button.matches(':focus-visible')) hover()
    }
    button.onblur = () => {
      if (button === addressTrigger) hideAddressTip()
    }
    button.onclick = () => (button === addressTrigger ? hideAddressTip() : hover())
  }
  addressTip.onpointerenter = () => clearTimeout(tipTimer)
  addressTip.onpointerleave = hideAddressTip
  document.addEventListener('pointerdown', (e) => {
    if (addressTrigger && !addressTip.contains(e.target) && !addressTrigger.contains(e.target)) hideAddressTip()
  })
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && addressTrigger) hideAddressTip()
  })
  window.addEventListener('scroll', hideAddressTip, { passive: true })
  window.addEventListener('resize', hideAddressTip)

  function showAddresses(p) {
    const exchange = modal.querySelector('.exchange')
    if (!exchange || p.state !== 'connected') return
    exchange.dataset.peer = p.id

    const local = localAddresses.map(([name, url]) => [name, url, p.latencies?.[url]])
    for (const side of ['local', 'remote']) {
      const card = exchange.querySelector('.' + side)
      let block = card.querySelector('.addresses')
      if (!block) {
        block = document.createElement('section')
        block.className = 'addresses'
        block.setAttribute('aria-live', 'polite')
        block.setAttribute('aria-label', side === 'local' ? 'Your server' : p.alias || p.id)
        card.append(block)
      }
      block.innerHTML =
        side === 'local'
          ? addressList(local, p.online ? p.active : null, false)
          : addressList(p.addresses, p.online ? p.lastAddress[1] : null, !p.online)
    }
  }
  function sharing(p, hasOffer) {
    const warning =
      '<span class="shareWarning">' +
      icon('warning') +
      '<span><strong>Warning: Full admin access.</strong> Only use this option if you personally own both servers!</span></span>'
    const choices = shareOptions
      .map(
        ([value, title]) =>
          '<div class="shareChoice"><label><input type="radio" name="share" id="' +
          value +
          '" value="' +
          value +
          '" ' +
          ((p.share || 'none') === value ? 'checked' : '') +
          '><span>' +
          title +
          (value === 'all' ? warning : '') +
          '</span></label>' +
          (value === 'specific'
            ? '<div id="scopeQuery" ' +
              (p.share === 'specific' ? '' : 'hidden') +
              '><p id="queryError" class="error" hidden>Enter a search to choose which snapshots to share.</p></div>'
            : '') +
          '</div>'
      )
      .join('')
    const ours =
      '<section class="serverCard local"><div class="cardHead">' +
      identity({ id: mine, color: 'rose', version: localVersion }, 'Your server') +
      '<output id="shareCount" class="shareCount" aria-live="polite" aria-atomic="true"></output></div><fieldset class="pick" id="sharing" aria-label="What you share with ' +
      label(p) +
      '">' +
      choices +
      '</fieldset></section>'
    const count = hasOffer
      ? '<span class="shareCount received">' + snapshotCount(p.received) + '</span>'
      : '<span class="pending">' + icon('clock') + '</span>'
    // Until the peer replies, every option is unchecked, including “No data”.
    const offer = shareOptions
      .map(([value, title]) => {
        const chosen = hasOffer && p.offered === value
        const filter =
          chosen && value === 'specific' && p.offeredQuery
            ? '<span class="filter">' + icon('globe') + esc(p.offeredQuery) + '</span>'
            : ''
        return (
          '<label class="theirChoice' +
          (chosen ? ' chosen' : '') +
          '"><input type="radio" name="remoteShare" value="' +
          value +
          '" disabled ' +
          (chosen ? 'checked' : '') +
          '><span>' +
          title +
          filter +
          '</span></label>'
        )
      })
      .join('')
    const theirs =
      '<section class="serverCard remote"><div class="cardHead">' +
      identity(p, hasOffer ? 'Shared with you' : 'Will see what you share.') +
      count +
      '</div><fieldset class="pick" disabled aria-label="What ' +
      label(p) +
      ' shares with you">' +
      offer +
      '</fieldset></section>'
    // Keep the requester first in both visual and reading order, including after approval.
    const right = hasOffer && p.requestedByPeer
    const arrow = (cls) =>
      '<svg class="' +
      cls +
      '" aria-hidden="true" viewBox="0 0 86 22" preserveAspectRatio="none"><path vector-effect="non-scaling-stroke" d="M2 11H83M74 3l9 8-9 8"/></svg>'
    const oursArrow = arrow('fromUs' + (right ? ' back' : ''))
    const theirsArrow = hasOffer && p.offered !== 'none' ? arrow('fromPeer' + (right ? '' : ' back')) : ''
    const bridge =
      '<div id="arrows" aria-hidden="true">' + (right ? theirsArrow + oursArrow : oursArrow + theirsArrow) + '</div>'
    return '<div class="exchange">' + (right ? theirs + bridge + ours : ours + bridge + theirs) + '</div>'
  }
  function mountSearch(p) {
    const panel = $('scopeQuery')
    // Use the same editor that ArchiveBox mounts in the Smart Folder dialog.
    panel.prepend($('shareField').content.cloneNode(true))
    const input = $('share-query')
    input.value = p.query || ''
    window.archiveboxSearchField(panel)
    input.dispatchEvent(new Event('archivebox:load'))
    const count = $('shareCount')

    let generation = 0,
      timeout
    function updateCount() {
      const scope = modal.querySelector('[name=share]:checked').value
      const query = scope === 'specific' ? input.value.trim() : ''
      const id = ++generation
      clearTimeout(timeout)
      if (scope === 'none' || (scope === 'specific' && !query)) {
        count.textContent = snapshotCount(0)
        return
      }
      timeout = setTimeout(
        async () => {
          try {
            const r = await fetch('?' + new URLSearchParams({ count: scope, q: query }))
            if (!r.ok) throw Error('Check your snapshot search.')
            const data = await r.json()
            if (id === generation) count.textContent = snapshotCount(data.count)
          } catch (error) {
            if (id === generation) count.textContent = '—'
          }
        },
        query ? 200 : 0
      )
    }
    // Typing, pasting, clearing and suggestion selection all update the editor's input.
    input.oninput = () => {
      $('queryError').hidden = true
      updateCount()
    }
    updateCount()
    $('sharing').onchange = (e) => {
      if (e.target.name !== 'share') return
      panel.hidden = !$('specific').checked
      updateCount()
      if (!panel.hidden) panel.scrollIntoView({ block: 'nearest' })
    }
  }

  function request(p, mode) {
    selected = p
    const edit = mode === 'edit',
      review = mode === 'review'
    const title = edit
      ? isSuperuser
        ? 'Manage connection'
        : 'Connection details'
      : review
      ? 'Review connection request'
      : 'Request connection'
    const scope = sharing(p, review || edit)
    const alt = edit
      ? action('disconnect', 'Disconnect', 'link', p)
      : review
      ? action('decline', 'Decline', 'link', p)
      : ''
    openPanel(
      title,
      scope,
      alt +
        '<span class="grow"></span>' +
        action('close', isSuperuser ? 'Cancel' : 'Close') +
        action(
          edit ? 'save' : review ? 'accept' : 'send',
          edit ? 'Save changes' : review ? 'Approve' : 'Send request',
          'primary',
          p
        )
    )
    // Never mount the editable search widget in a read-only dialog.
    if (isSuperuser) mountSearch(p)
    else {
      $('shareCount').textContent = snapshotCount(p.count || 0)
      if (p.share === 'specific')
        $('scopeQuery').innerHTML = '<input type="search" aria-label="Search snapshots" value="' + esc(p.query) + '">'
    }
    if (edit) {
      showAddresses(p)
    }
    // Keep edits local to this dialog until the user sends, approves or saves this connection.
    nameEditor(modal.querySelector('.local .name'), 'Edit name shown to ' + label(p), p.shownAs)
    restrictChanges(modal)
  }

  // Check each DNS label separately so a dotted hostname can exceed 63 characters.
  function checkHostname(input) {
    const value = input.value
    const valid =
      !value ||
      (value.length <= 253 && value.split('.').every((part) => /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/i.test(part)))
    input.setCustomValidity(valid ? '' : 'Enter a valid hostname, such as ' + mine + '.')
    return input.checkValidity()
  }
  function nameEditor(name, prompt, initial, onChange) {
    const row = document.createElement('div')
    row.className = 'localName'
    name.replaceWith(row)
    name.textContent = initial || mine
    row.append(name)
    row.insertAdjacentHTML(
      'beforeend',
      '<button type="button" class="plain" aria-label="' +
        prompt +
        '" title="' +
        prompt +
        '">' +
        icon('pencil') +
        '</button>' +
        '<input hidden aria-label="Server hostname" spellcheck="false" autocapitalize="none" autocomplete="off" maxlength="253" placeholder="' +
        mine +
        '">' +
        '<button type="button" hidden class="plain confirmName" aria-label="Done" title="Done">' +
        icon('check') +
        '</button>'
    )
    const input = row.querySelector('input'),
      [editName, confirm] = row.querySelectorAll('button')
    input.oninput = () => checkHostname(input)
    input.value = initial || ''
    onChange?.(input.value)
    if (!isSuperuser) return
    function editing(active) {
      name.hidden = editName.hidden = active
      input.hidden = confirm.hidden = !active
    }
    function finishName(cancel = false) {
      if (cancel) input.value = name.textContent
      if (!checkHostname(input)) return false
      const value = input.value.toLowerCase()
      input.value = value === mine ? '' : value
      name.textContent = input.value || mine
      editing(false)
      onChange?.(input.value)
      return true
    }
    editName.onclick = () => {
      input.value = name.textContent
      editing(true)
      input.select()
    }
    confirm.onclick = () => {
      if (finishName()) editName.focus()
      else input.focus()
    }
    row.onfocusout = (e) => {
      if (!input.hidden && !row.contains(e.relatedTarget)) finishName()
    }
    row.onkeydown = (e) => {
      if (input.hidden || e.isComposing || !['Enter', 'Escape'].includes(e.key)) return
      e.preventDefault()
      if (finishName(e.key === 'Escape')) editName.focus()
      else input.focus()
    }
  }
  const field = (label, id, v, help = '', type = 'text') =>
    '<label class="field">' +
    label +
    '<input type="' +
    type +
    '" id="' +
    id +
    '" value="' +
    esc(v) +
    '" required><small>' +
    help +
    '</small></label>'
  $('peerRows').onclick = (e) => {
    const row = e.target.closest('.connected')
    if (row && !e.target.closest('button,.restricted'))
      request(
        peers.find((p) => p.key === row.dataset.id),
        'edit'
      )
  }
  root.addEventListener('click', async (e) => {
    const btn = e.target.closest('[data-action]')
    if (!btn) return
    const a = btn.dataset.action,
      p = modal.contains(btn) ? selected : peers.find((p) => p.key === btn.dataset.id)
    if (!isSuperuser && !viewActions.has(a)) return
    btn.disabled = true
    try {
      switch (a) {
        case 'close':
          modal.close()
          break
        case 'edit':
        case 'review':
        case 'ask':
          request(p, a)
          break
        case 'send':
        case 'accept':
        case 'save': {
          const hostname = modal.querySelector('.localName input')
          if (!checkHostname(hostname)) {
            hostname.focus()
            return
          }
          const name = hostname.value.toLowerCase()
          const share = modal.querySelector('[name=share]:checked').value
          const query = share === 'specific' ? $('share-query').value.trim() : ''
          if (share === 'specific' && !query) {
            $('queryError').hidden = false
            modal.querySelector('.query').focus()
            $('queryError').scrollIntoView({ block: 'nearest' })
            return
          }

          await api({ action: a, key: p.key, name: name === mine ? '' : name, share, query, url: p.url || '' })
          finish({ accept: 'Connected to ' + p.id, send: 'Request sent to ' + p.id, save: 'Connection updated' }[a])
          break
        }
        case 'disconnect':
          selected = p
          openPanel(
            'Disconnect ' + label(p) + '?',
            '<p>This ends snapshot sharing in both directions.</p>',
            action('close', 'Cancel') + action('remove', 'Disconnect', 'primary', p)
          )
          break
        case 'remove':
        case 'cancel':
        case 'decline':
          await api({ action: a, key: p.key })
          finish({ remove: 'Peer disconnected', cancel: 'Request canceled', decline: 'Request declined' }[a])
          break
        case 'connect':
          openPanel(
            'Connect by URL',
            '<p>Enter the address of the ArchiveBox server you want to connect to.</p>' +
              field('Server URL', 'serverUrl', '', 'Use the full URL, including the port if needed.', 'url'),
            action('close', 'Cancel') + action('next', 'Continue', 'primary')
          )
          $('serverUrl').placeholder = 'https://demo.archivebox.io'
          $('serverUrl').focus()
          $('serverUrl').oninput = () => $('serverUrl').setCustomValidity('')
          break
        case 'next': {
          const input = $('serverUrl')
          if (!input.reportValidity()) return
          const url = new URL(input.value)
          if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password) {
            input.setCustomValidity('Enter another server’s HTTP or HTTPS address.')
            input.reportValidity()
            return
          }

          const remote = await api({ action: 'lookup', url: url.href })
          remote.color = 'sky'
          request(remote, 'ask')
          break
        }
        case 'advertise':
          await api({ action: a, index: btn.dataset.index, enabled: btn.getAttribute('aria-checked') === 'false' })
          break
        case 'copy': {
          const text = btn === copyId ? mine : btn.title
          if (navigator.clipboard) await navigator.clipboard.writeText(text)
          else {
            // Browsers omit the Clipboard API on plain HTTP LAN and tailnet origins.
            const input = document.createElement('textarea')
            input.value = text
            input.style.position = 'fixed'
            root.append(input)
            input.select()
            const copied = document.execCommand('copy')
            input.remove()
            if (!copied) throw new Error('Could not copy to clipboard.')
          }
          btn.querySelector('svg').outerHTML = icon('check')
          setTimeout(() => (btn.querySelector('svg').outerHTML = icon('copy')), 1400)
          break
        }
      }
    } catch (error) {
      showError(error)
    } finally {
      btn.disabled = false
    }
  })
  // Drop unsent names and addresses as soon as their dialog is dismissed.
  modal.addEventListener('close', () => {
    if (!modal.open) {
      modal.replaceChildren()
      selected = null
    }
  })
  modal.addEventListener('click', (e) => {
    if (e.target !== modal) return
    const r = modal.getBoundingClientRect()
    if (e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom) modal.close()
  })

  render(initial)
})()
