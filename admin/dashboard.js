'use strict'

const $ = id => document.getElementById(id)
const num = n => n.toLocaleString('en-US')
const percent = (n, total) => total ? (100 * n / total).toFixed(1) + '%' : '—'
const stamp = unix => new Date(unix * 1000).toISOString().slice(0, 16).replace('T', ' ')
const sum = (rows, key) => rows.reduce((total, row) => total + row[key], 0)
const titles = { overview: 'Service overview', reports: 'Diagnostics', installations: 'Installations' }
const services = { tmdb: 'TMDB', omdb: 'OMDb', recommendations: 'AI recommendations', diagnosis: 'AI diagnosis' }
let token, stats, pending, revokeId
let days = 7
let search = ''

function element(tag, ...children) {
  const node = document.createElement(tag)
  node.append(...children)
  return node
}

function empty(message) {
  const note = element('div', message)
  note.className = 'empty'
  return note
}

function cards(id, data) {
  $(id).replaceChildren(...data.map(([label, count, detail]) => {
    const card = element('div', element('span', label), element('strong', num(count)), element('small', detail))
    card.className = 'stat'
    return card
  }))
}

function table(id, headings, rows, message) {
  if (!rows.length) return $(id).replaceChildren(empty(message))
  const table = element('table')
  table.setAttribute('aria-label', $(id).closest('section').querySelector('h2').textContent)
  const head = table.createTHead().insertRow()
  for (const name of headings) head.append(element('th', name))
  const body = table.createTBody()
  for (const values of rows) {
    const row = body.insertRow()
    values.forEach((value, i) => {
      const cell = row.insertCell()
      cell.dataset.label = headings[i]
      cell.append(value)
    })
  }
  const scroll = element('div', table)
  scroll.className = 'scroll'
  $(id).replaceChildren(scroll)
}

function meter(value, max, label) {
  const bar = element('progress')
  bar.setAttribute('aria-label', label)
  bar.max = max || 1
  bar.value = value
  return bar
}

function quota(label, enabled, used, limit, detail) {
  const usage = num(used) + (limit === null ? ' used · Unlimited' : ' / ' + num(limit))
  const heading = element('div', label, element('span', usage))
  heading.className = 'row'
  const note = element('small', enabled ? detail : 'Provider not configured')
  if (limit === null) return element('div', heading, note)
  const bar = meter(used, limit, label)
  if (used >= limit) bar.className = 'full'
  return element('div', heading, bar, note)
}

function overview() {
  const { installations: i, daily, limits: l } = stats
  const requests = sum(daily, 'requests')
  const errors = sum(daily, 'errors')
  cards('summary', [
    ['Active installations', days === 7 ? i.week : i.month, num(i.new) + ' new enrollments'],
    ['API requests', requests, num(Math.round(requests / days)) + ' daily average'],
    ['AI requests', sum(daily, 'ai'), num(sum(stats.services, 'tokens')) + ' reported tokens'],
    ['API errors', errors, requests ? percent(errors, requests) + ' of requests' : 'No requests yet'],
  ])
  const paused = l.aiDaily === 0 || l.aiPerInstall === 0
  $('quotas').replaceChildren(
    quota('OMDb', l.omdbEnabled, l.omdbUsed, l.omdbDaily, num(Math.max(0, l.omdbDaily - l.omdbUsed)) + ' upstream requests left'),
    quota('AI provider', l.aiEnabled, l.aiUsed, l.aiDaily, paused ? 'Requests paused' : num(l.aiPerInstall) + ' requests per installation'),
  )
  $('model').textContent = l.aiEnabled ? 'AI model · ' + l.aiModel : 'AI provider not configured'
  table('providers', ['Service', 'Configuration', 'Requests', 'Errors', 'Avg. latency', 'Cache hits', 'Tokens'], stats.services.map(s => {
    const ai = s.name === 'recommendations' || s.name === 'diagnosis'
    const enabled = ai ? l.aiEnabled : l[s.name + 'Enabled']
    const status = !enabled ? 'Off' : ai && paused ? 'Paused' : 'Enabled'
    const state = element('span', status)
    state.className = 'state' + (status === 'Enabled' ? ' enabled' : '')
    return [services[s.name], state, num(s.requests), num(s.errors), s.requests ? num(s.latencyMs) + ' ms' : '—',
      s.name === 'recommendations' ? '—' : percent(s.hits, s.requests), ai ? num(s.tokens) : '—']
  }), 'No providers configured.')
  chart()
}

function svg(tag, attrs, ...children) {
  const node = document.createElementNS('http://www.w3.org/2000/svg', tag)
  for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, v)
  node.append(...children)
  return node
}

function chart() {
  const width = $('chart').clientWidth
  if (!stats || !width) return
  const data = stats.daily
  const values = data.map(day => day[$('metric').value])
  const peak = Math.max(...values)
  $('readout').textContent = ''
  if (!peak) return $('chart').replaceChildren(empty('No activity for this metric in the selected period.'))
  const step = Math.max(1, Math.pow(10, Math.floor(Math.log10(peak / 4))))
  const max = 4 * Math.ceil(peak / 4 / step) * step
  const amount = new Intl.NumberFormat('en-US', { notation: 'compact', maximumFractionDigits: 2 })
  const date = i => new Date(data[i].date).toLocaleDateString('en-US', { month: 'short', day: 'numeric', timeZone: 'UTC' })
  const gap = (width - 72) / (data.length - 1)
  const x = i => 49 + gap * i
  const y = i => 159 - values[i] / max * 146
  const graph = svg('svg', {
    width, height: 193, tabindex: 0, role: 'slider', 'aria-label': $('metric').selectedOptions[0].textContent + ' by day',
    'aria-valuemin': 0, 'aria-valuemax': data.length - 1,
  })
  for (let i = 0; i <= 4; i++) {
    const top = 159 - 146 * i / 4
    graph.append(svg('path', { d: 'M49 ' + top + ' H' + x(data.length - 1), stroke: 'var(--line)' }),
      svg('text', { x: 39, y: top + 4, 'text-anchor': 'end' }, amount.format(max * i / 4)))
  }
  const labels = Math.min(data.length, Math.max(2, Math.floor((width - 72) / 62) + 1))
  for (let i = 0; i < labels; i++) {
    const index = Math.round(i * (data.length - 1) / (labels - 1))
    graph.append(svg('text', { x: x(index), y: 185, 'text-anchor': 'middle' }, date(index)))
  }
  const line = 'M' + values.map((_, i) => x(i) + ' ' + y(i)).join(' L')
  const point = svg('g', {})
  graph.append(svg('linearGradient', { id: 'wash', x1: 0, y1: 0, x2: 0, y2: 1 },
    svg('stop', { offset: 0, 'stop-color': '#55e1c2', 'stop-opacity': .28 }),
    svg('stop', { offset: 1, 'stop-color': '#55e1c2', 'stop-opacity': .015 })),
    svg('path', { d: line + ' V159 H49 Z', fill: 'url(#wash)' }),
    svg('path', { d: line, stroke: 'var(--mint)', 'stroke-width': 2.5, 'stroke-linejoin': 'round', fill: 'none' }), point)
  let current
  function select(index) {
    current = Math.min(data.length - 1, Math.max(0, index))
    const label = date(current) + ' UTC'
    const value = num(values[current])
    graph.setAttribute('aria-valuenow', current)
    graph.setAttribute('aria-valuetext', label + ', ' + value)
    $('readout').replaceChildren(label, element('b', value))
    point.replaceChildren(
      svg('path', { d: 'M' + x(current) + ' 13 V159', stroke: '#55e1c285', 'stroke-dasharray': '3 4' }),
      svg('circle', { cx: x(current), cy: y(current), r: 4, fill: 'var(--panel)', stroke: 'var(--mint)', 'stroke-width': 2.5 }))
  }
  graph.onpointerdown = graph.onpointermove = event => select(Math.round((event.clientX - graph.getBoundingClientRect().left - 49) / gap))
  graph.onkeydown = event => {
    const index = { ArrowRight: current + 1, ArrowLeft: current - 1, Home: 0, End: data.length - 1 }[event.key]
    if (typeof index === 'number') {
      event.preventDefault()
      select(index)
    }
  }
  select(data.length - 1)
  $('chart').replaceChildren(graph)
}

function reports() {
  const { issues, installations: i, downloads: d } = stats
  cards('report-summary', [
    ['Diagnostics enabled', i.diagnostics, 'Current installations'],
    ['Analytics enabled', i.analytics, 'Current installations'],
    ['Downloads completed', d.completed, 'Latest analytics snapshots'],
    ['Downloads failed', d.failed, 'Latest analytics snapshots'],
  ])
  const filter = $('filter').value.toLowerCase().trim()
  const matching = issues.filter(issue => [issue.code, issue.version].some(text => text.toLowerCase().includes(filter)))
  table('issues', ['Error code', 'Version', 'Events', 'Installations', 'Last seen (UTC)'], matching.map(issue => {
    const code = element('div', element('code', issue.code))
    if (issue.advice) code.append(element('details', element('summary', 'AI guidance'), element('p', issue.advice)))
    return [code, issue.version, num(issue.count), num(issue.affected), stamp(issue.lastSeen)]
  }), filter ? 'No matching issues.' : 'No reported issues in this period.')
}

function installations() {
  const { installations: i, recent } = stats
  cards('enrollments', [
    ['Enrolled', i.total, 'Current installations'], ['Active today', i.today, 'Since midnight UTC'],
    ['Weekly active', i.week, 'Last 7 days'], ['Monthly active', i.month, 'Last 30 days'],
  ])
  for (const [id, key] of [['versions', 'version'], ['platforms', 'platform']]) {
    const rows = stats[id]
    const total = id === 'versions' ? i.total : sum(rows, 'count')
    const ranks = rows.map(row => {
      const rank = element('div', element('span', row[key]), meter(row.count, total, row[key]), element('b', num(row.count)))
      rank.className = 'rank'
      return rank
    })
    if (!ranks.length) ranks.push(empty(id === 'versions' ? 'No installations yet.' : 'No recent analytics snapshots.'))
    $(id).replaceChildren(...ranks)
  }
  $('results').textContent = 'Up to 50 most recently active installations' + (search ? ' matching “' + search + '”.' : '.')
  table('recent', ['Installation ID', 'Version', 'Preferences', 'Enrolled (UTC)', 'Last seen (UTC)', 'Access'], recent.map(row => {
    const options = [row.diagnostics && 'Diagnostics', row.analytics && 'Analytics', row.ai && 'AI'].filter(Boolean)
    const button = element('button', 'Revoke')
    button.setAttribute('aria-label', 'Revoke ' + row.id)
    button.onclick = () => openDialog(row.id)
    return [element('code', row.id), row.version, options.join(', ') || 'Metadata only', stamp(row.created), stamp(row.lastSeen), button]
  }), search ? 'No matching installations.' : 'No installations yet.')
}

function navigate() {
  $('notice').textContent = ''
  const name = location.hash.slice(1)
  const page = Object.hasOwn(titles, name) ? name : 'overview'
  for (const link of document.querySelectorAll('nav a')) {
    if (link.hash === '#' + page) link.setAttribute('aria-current', 'page')
    else link.removeAttribute('aria-current')
  }
  for (const id of Object.keys(titles)) $(id).hidden = page !== id
  $('period').hidden = page === 'installations'
  $('title').textContent = titles[page]
  if (stats) {
    $('title').focus()
    window.scrollTo(0, 0)
  }
}

function updateDailyLimit() {
  $('daily').parentElement.hidden = $('daily').disabled = $('unlimited').checked
}

function openDialog(id) {
  if (pending) return
  revokeId = id
  $('limits').hidden = $('limits').disabled = !!id
  $('unlimited').checked = stats.limits.aiDaily === null
  $('daily').value = stats.limits.aiDaily ?? ''
  updateDailyLimit()
  $('per-install').value = stats.limits.aiPerInstall
  $('modal-title').textContent = id ? 'Revoke installation access?' : 'Edit AI limits'
  $('explanation').textContent = id
    ? 'Revoke ' + id + ' and erase its installation records and reports. Anonymous service totals remain. This cannot be undone.'
    : 'Changes apply immediately. Set a limit to zero to pause upstream AI requests.'
  $('save').textContent = id ? 'Revoke access' : 'Save limits'
  $('save').className = id ? 'danger' : 'primary'
  $('change-error').textContent = ''
  $('dialog').showModal()
}

function logout() {
  token = stats = null
  pending?.abort()
  document.body.replaceChildren()
  location.reload()
}

async function request(path, data) {
  const headers = { Authorization: 'Bearer ' + token }
  if (data) headers['Content-Type'] = 'application/json'
  const response = await fetch('/v1/admin/' + path, {
    method: data ? 'POST' : 'GET', headers, body: JSON.stringify(data), credentials: 'omit',
    signal: AbortSignal.any([pending.signal, AbortSignal.timeout(20000)]), cache: 'no-store', redirect: 'error',
  })
  if (response.status === 401 && stats) logout()
  if (!response.ok) {
    const message = {
      400: 'Check the values and try again.', 401: 'The administrator token is invalid.',
      404: 'The installation could not be found. Refresh the dashboard.',
      429: 'Too many requests. Try again shortly.', 503: 'Cloud administration is unavailable. Check the server configuration.',
    }[response.status]
    throw new Error(message || 'The server returned HTTP ' + response.status + '. Try again.')
  }
  return response.json()
}

async function load(range = days, query = search, change = false) {
  if (pending) return
  pending = new AbortController()
  for (const id of ['error', 'login-error', 'change-error', 'notice']) $(id).textContent = ''
  const controls = document.querySelectorAll('button:not(#logout), #query')
  for (const button of controls) button.disabled = true
  const updated = $('updated').textContent
  $('updated').textContent = 'Refreshing…'
  $('auth').querySelector('button').textContent = 'Signing in…'
  try {
    if (change) {
      if (revokeId) await request('revoke', { id: revokeId })
      else await request('limits', {
        aiDaily: $('unlimited').checked ? null : $('daily').valueAsNumber,
        aiPerInstall: $('per-install').valueAsNumber,
      })
      $('dialog').close()
      $('notice').textContent = revokeId ? 'Installation access revoked.' : 'AI limits saved.'
    }
    const result = await request('stats?' + new URLSearchParams({ days: range, search: query }))
    const first = !stats
    days = range
    search = query
    stats = result
    $('login').hidden = true
    $('console').hidden = $('logout').hidden = document.querySelector('nav').hidden = false
    if (first) navigate()
    $('updated').textContent = 'Updated ' + stamp(stats.now).slice(-5) + ' UTC'
    for (const button of $('period').children) button.setAttribute('aria-pressed', Number(button.value) === days)
    overview()
    reports()
    installations()
  } catch (error) {
    if (!document.body.childElementCount) return
    const target = !stats ? 'login-error' : $('dialog').open ? 'change-error' : 'error'
    const message = error.constructor === Error ? error.message : 'Could not reach the Cloud API. Please try again.'
    $(target).textContent = message + (target === 'error' ? ' Displaying the last successful refresh.' : '')
    $('updated').textContent = updated
    if (!stats) {
      token = null
      $('token').focus()
    }
  } finally {
    pending = null
    for (const button of controls) button.disabled = false
    if ($('auth')) $('auth').querySelector('button').textContent = 'Sign in'
  }
}

$('auth').onsubmit = event => {
  event.preventDefault()
  if (pending) return
  token = $('token').value.trim()
  $('token').value = ''
  load()
}
$('logout').onclick = logout
$('refresh').onclick = () => load()
for (const button of $('period').children) button.onclick = () => load(Number(button.value))
$('metric').onchange = chart
new ResizeObserver(chart).observe($('chart'))
$('filter').oninput = reports
$('search').onsubmit = event => {
  event.preventDefault()
  load(days, $('query').value.toLowerCase())
}
$('edit').onclick = () => openDialog()
$('unlimited').onchange = updateDailyLimit
$('change').onsubmit = event => {
  event.preventDefault()
  load(days, search, true)
}
$('cancel').onclick = () => $('dialog').close()
$('dialog').oncancel = event => { if (pending) event.preventDefault() }
window.onhashchange = navigate
window.onpageshow = event => { if (event.persisted) logout() }
