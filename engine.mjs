// Streaming engine for Multi Torrent Search (runs with Node.js + webtorrent).
// Usage: node engine.mjs <magnet-or-.torrent-url> <download-folder>
// Talks to the app with one JSON message per line on stdout,
// and takes commands as JSON lines on stdin: {"cmd":"select","index":N} / {"cmd":"quit"}
import fs from 'node:fs'
import http from 'node:http'
import path from 'node:path'
import readline from 'node:readline'
import { fileURLToPath } from 'node:url'

// --- Compatibility fix -------------------------------------------------------
// webtorrent 2.8.x calls arr2hex() on a text info-hash, but newer uint8-util
// only accepts byte arrays and crashes. Teach arr2hex to accept text too.
const HERE = path.dirname(fileURLToPath(import.meta.url))
const MARK = '/* mts-patched */'
function findUint8Files (dir, out = [], depth = 0) {
  if (depth > 6) return out
  let entries = []
  try { entries = fs.readdirSync(dir, { withFileTypes: true }) } catch { return out }
  for (const e of entries) {
    if (!e.isDirectory()) continue
    const full = path.join(dir, e.name)
    if (e.name === 'uint8-util') {
      const f = path.join(full, 'dist', 'src', 'node.js')
      if (fs.existsSync(f)) out.push(f)
    } else if (e.name === 'node_modules' || depth > 0) {
      findUint8Files(full, out, depth + 1)
    }
  }
  return out
}
for (const f of findUint8Files(path.join(HERE, 'node_modules'))) {
  try {
    let src = fs.readFileSync(f, 'utf8')
    if (src.includes(MARK)) continue
    const wrap = "(d) => (typeof d === 'string' ? Buffer.from(d).toString('hex') : __origArr2hex(d))"
    if (/export\s+const\s+arr2hex\s*=/.test(src)) {
      src = src.replace(/export\s+const\s+arr2hex\s*=/, 'const __origArr2hex =') + `\nexport const arr2hex = ${wrap}\n`
    } else if (/export\s+function\s+arr2hex\b/.test(src)) {
      src = src.replace(/export\s+function\s+arr2hex\b/, 'function __origArr2hex') + `\nexport const arr2hex = ${wrap}\n`
    } else if (/(const|let|var)\s+arr2hex\s*=/.test(src)) {
      src = src.replace(/(const|let|var)\s+arr2hex\s*=/, 'const __origArr2hex =') + `\nconst arr2hex = ${wrap}\n`
    } else if (/function\s+arr2hex\b/.test(src)) {
      src = src.replace(/function\s+arr2hex\b/, 'function __origArr2hex') + `\nconst arr2hex = ${wrap}\n`
    } else continue
    fs.writeFileSync(f, src + MARK + '\n')
  } catch {}
}
const { default: WebTorrent } = await import('webtorrent')
// -----------------------------------------------------------------------------

const [, , torrentId, outDir] = process.argv
const send = (o) => process.stdout.write(JSON.stringify(o) + '\n')

if (!torrentId || !outDir) {
  send({ type: 'error', message: 'usage: engine.mjs <magnet> <folder>' })
  process.exit(1)
}

// Turn a magnet link into a ready-parsed torrent object ourselves. Some
// webtorrent/magnet-uri version combos leave out infoHashBuffer and crash.
function base32ToHex (s) {
  const alpha = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ234567'
  let bits = ''
  for (const ch of s.toUpperCase()) bits += alpha.indexOf(ch).toString(2).padStart(5, '0')
  let hex = ''
  for (let i = 0; i + 4 <= bits.length; i += 4) hex += parseInt(bits.slice(i, i + 4), 2).toString(16)
  return hex.slice(0, 40)
}

function toTorrentId (id) {
  if (!id.startsWith('magnet:')) return id
  const params = new URLSearchParams(id.slice(id.indexOf('?') + 1))
  const xt = params.getAll('xt').find((x) => x.toLowerCase().startsWith('urn:btih:'))
  if (!xt) return id
  let hash = xt.slice(9)
  if (hash.length === 32) hash = base32ToHex(hash)
  hash = hash.toLowerCase()
  const name = params.get('dn') || undefined
  return {
    infoHash: hash,
    infoHashBuffer: Buffer.from(hash, 'hex'),
    name,
    dn: name,
    announce: params.getAll('tr'),
    urlList: params.getAll('ws')
  }
}

process.on('uncaughtException', (e) => {
  send({ type: 'error', message: String(e?.stack || e).split('\n').slice(0, 3).join(' ') })
  process.exit(1)
})

const client = new WebTorrent()
let torrent = null
let file = null
let doneSent = false

function quit (code = 0) {
  try { client.destroy(() => process.exit(code)) } catch { process.exit(code) }
  setTimeout(() => process.exit(code), 3000)
}

client.on('error', (e) => { send({ type: 'error', message: String(e?.message || e) }); quit(1) })

torrent = client.add(toTorrentId(torrentId), { path: outDir, deselect: true }, (t) => {
  // Don't download anything until a file is picked
  try { t.deselect(0, t.pieces.length - 1, false) } catch {}
  t.files.forEach((f) => { try { f.deselect() } catch {} })
  send({
    type: 'meta',
    name: t.name,
    files: t.files.map((f, i) => ({ i, name: f.name, path: f.path, length: f.length }))
  })
})
torrent.on('error', (e) => { send({ type: 'error', message: String(e?.message || e) }); quit(1) })

setInterval(() => {
  if (!file) {
    send({ type: 'status', peers: torrent ? torrent.numPeers : 0 })
    return
  }
  send({
    type: 'progress',
    downloaded: file.downloaded,
    length: file.length,
    speed: client.downloadSpeed,
    peers: torrent.numPeers
  })
  if (!doneSent && file.progress >= 1) {
    doneSent = true
    send({ type: 'done', path: path.join(torrent.path, file.path) })
  }
}, 1000)

function choose (i) {
  file = torrent.files[i]
  if (!file) { send({ type: 'error', message: 'no such file' }); return }
  file.select()

  const server = http.createServer((req, res) => {
    const total = file.length
    let start = 0
    let end = total - 1
    const headers = { 'Accept-Ranges': 'bytes', 'Content-Type': 'application/octet-stream' }
    const range = req.headers.range
    if (range) {
      const m = /bytes=(\d*)-(\d*)/.exec(range)
      if (m) {
        if (m[1]) start = Number(m[1])
        if (m[2]) end = Number(m[2])
        if (!m[1] && m[2]) { start = total - Number(m[2]); end = total - 1 }
      }
      if (start >= total || start > end) {
        res.writeHead(416, { 'Content-Range': `bytes */${total}` })
        return res.end()
      }
      res.writeHead(206, { ...headers, 'Content-Range': `bytes ${start}-${end}/${total}`, 'Content-Length': end - start + 1 })
    } else {
      res.writeHead(200, { ...headers, 'Content-Length': total })
    }
    if (req.method === 'HEAD') return res.end()
    const stream = file.createReadStream({ start, end })
    stream.pipe(res)
    res.on('close', () => { try { stream.destroy() } catch {} })
    stream.on('error', () => res.destroy())
  })

  server.listen(0, '127.0.0.1', () => {
    const port = server.address().port
    send({
      type: 'ready',
      url: `http://127.0.0.1:${port}/${encodeURIComponent(file.name)}`,
      path: path.join(torrent.path, file.path)
    })
  })
}

const rl = readline.createInterface({ input: process.stdin })
rl.on('line', (line) => {
  let m
  try { m = JSON.parse(line) } catch { return }
  if (m.cmd === 'select') choose(m.index)
  if (m.cmd === 'quit') quit(0)
})
rl.on('close', () => quit(0))   // app closed the window
process.on('SIGTERM', () => quit(0))
