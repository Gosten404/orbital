// Puente local entre O.R.B.I.T.A.L y WhatsApp Web (Baileys). Solo escucha en 127.0.0.1 y exige token.
// WA_FAKE=1: sin WhatsApp; contactos de contacts.json y envíos anotados en fake_sent.jsonl (pruebas).
import http from 'node:http'
import fs from 'node:fs'
import path from 'node:path'

const PORT = Number(process.env.WA_PORT || 8791)
const TOKEN = process.env.WA_TOKEN || ''
const DATA = process.env.WA_DATA || '.'
const AUTH = process.env.WA_AUTH || path.join(DATA, 'auth')
const PHONE = (process.env.WA_PHONE || '').replace(/\D/g, '')
const FAKE = process.env.WA_FAKE === '1'
fs.mkdirSync(DATA, { recursive: true })

const info = { state: 'connecting', me: null, pairing: null }
const contacts = new Map()
const CFILE = path.join(DATA, 'contacts.json')
const QFILE = path.join(DATA, 'qr.txt')
const IFILE = path.join(DATA, 'inbox.jsonl')
const inbox = []
try { for (const c of JSON.parse(fs.readFileSync(CFILE, 'utf8'))) contacts.set(c.id, c) } catch {}

let saveTimer = null
function saveContacts() {
  clearTimeout(saveTimer)
  saveTimer = setTimeout(() => {
    try { fs.writeFileSync(CFILE + '.tmp', JSON.stringify([...contacts.values()])); fs.renameSync(CFILE + '.tmp', CFILE) } catch {}
  }, 500)
}
function upsert(c) {
  if (!c || !c.id) return
  const n = { ...(contacts.get(c.id) || { id: c.id }) }
  if (c.name) n.name = c.name
  if (c.notify) n.notify = c.notify
  if (c.phoneNumber) n.phone = c.phoneNumber
  if (c.lid) n.lid = c.lid
  contacts.set(c.id, n)
  saveContacts()
}
function pushInbox(m) {
  inbox.push(m)
  if (inbox.length > 500) inbox.shift()
  try { fs.appendFileSync(IFILE, JSON.stringify(m) + '\n') } catch {}
}

let sendFn = async () => { throw new Error('WhatsApp no conectado') }

if (FAKE) {
  info.state = 'open'; info.me = 'fake@s.whatsapp.net'
  sendFn = async (to, msg) => {
    const rec = { to, ...msg, ts: Date.now() }
    fs.appendFileSync(path.join(DATA, 'fake_sent.jsonl'), JSON.stringify(rec) + '\n')
    return 'fake-' + Date.now()
  }
} else {
  connect().catch(e => { info.state = 'error'; info.error = String(e) })
}

async function connect() {
  const B = await import('@whiskeysockets/baileys')
  const makeWASocket = B.makeWASocket || B.default
  const pino = (await import('pino')).default
  const { state: auth, saveCreds } = await B.useMultiFileAuthState(AUTH)
  const { version } = await B.fetchLatestBaileysVersion()
  const sock = makeWASocket({
    version, auth, logger: pino({ level: 'silent' }), browser: B.Browsers.ubuntu('Orbital'),
    printQRInTerminal: false, syncFullHistory: false, markOnlineOnConnect: false,
  })
  sock.ev.on('creds.update', saveCreds)
  sock.ev.on('contacts.upsert', cs => cs.forEach(upsert))
  sock.ev.on('contacts.update', cs => cs.forEach(upsert))
  sock.ev.on('messaging-history.set', h => (h.contacts || []).forEach(upsert))
  sock.ev.on('messages.upsert', ({ messages, type }) => {
    if (type !== 'notify') return
    for (const m of messages) {
      const jid = m.key?.remoteJid || ''
      if (m.key?.fromMe || jid.endsWith('@g.us') || jid.includes('broadcast')) continue
      const x = m.message || {}
      const text = x.conversation || x.extendedTextMessage?.text || x.imageMessage?.caption || x.videoMessage?.caption || ''
      const kind = x.imageMessage ? 'imagen' : x.audioMessage ? 'audio' : x.videoMessage ? 'video' : x.documentMessage ? 'documento' : x.stickerMessage ? 'sticker' : 'texto'
      pushInbox({ id: m.key.id, from: jid, name: m.pushName || '', ts: Number(m.messageTimestamp || 0) * 1000 || Date.now(), kind, text })
    }
  })
  sock.ev.on('connection.update', async u => {
    const { connection, lastDisconnect, qr } = u
    if (qr) {
      info.state = 'qr'
      if (PHONE && !sock.authState.creds.registered) {
        try { info.pairing = await sock.requestPairingCode(PHONE) } catch (e) { info.error = String(e) }
      } else {
        try { (await import('qrcode-terminal')).default.generate(qr, { small: true }, t => fs.writeFileSync(QFILE, t)) } catch {}
      }
    }
    if (connection === 'open') {
      info.state = 'open'; info.me = sock.user?.id || null; info.pairing = null
      try { fs.unlinkSync(QFILE) } catch {}
    }
    if (connection === 'close') {
      const code = lastDisconnect?.error?.output?.statusCode
      sendFn = async () => { throw new Error('WhatsApp no conectado') }
      if (code === B.DisconnectReason.loggedOut) { info.state = 'logged_out' } else { info.state = 'connecting'; setTimeout(() => connect().catch(() => {}), 3000) }
    }
  })
  sendFn = async (to, msg) => {
    const jid = to.includes('@') ? to : `${to}@s.whatsapp.net`
    let content
    if (msg.kind === 'text') content = { text: msg.text }
    else if (msg.kind === 'image') content = { image: fs.readFileSync(msg.path), caption: msg.caption || undefined }
    else if (msg.kind === 'audio') content = { audio: fs.readFileSync(msg.path), ptt: !!msg.ptt, mimetype: msg.ptt ? 'audio/ogg; codecs=opus' : (msg.mimetype || 'audio/mpeg') }
    else throw new Error('tipo no admitido: ' + msg.kind)
    try { await sock.sendPresenceUpdate('composing', jid); await new Promise(r => setTimeout(r, Math.min(3000, 400 + (msg.text || '').length * 25))) } catch {}
    const r = await sock.sendMessage(jid, content)
    return r?.key?.id || ''
  }
}

function body(req) {
  return new Promise((res, rej) => {
    let b = ''
    req.on('data', d => { b += d; if (b.length > 2e6) { rej(new Error('cuerpo demasiado grande')); req.destroy() } })
    req.on('end', () => { try { res(b ? JSON.parse(b) : {}) } catch (e) { rej(e) } })
  })
}
const out = (res, code, obj) => { res.writeHead(code, { 'content-type': 'application/json' }); res.end(JSON.stringify(obj)) }

http.createServer(async (req, res) => {
  if (!TOKEN || req.headers.authorization !== 'Bearer ' + TOKEN) return out(res, 401, { error: 'token' })
  const url = new URL(req.url, 'http://127.0.0.1')
  try {
    if (req.method === 'GET' && url.pathname === '/status') return out(res, 200, { ...info, contacts: contacts.size, fake: FAKE })
    if (req.method === 'GET' && url.pathname === '/contacts') return out(res, 200, [...contacts.values()])
    if (req.method === 'GET' && url.pathname === '/inbox') {
      const since = Number(url.searchParams.get('since') || 0)
      return out(res, 200, inbox.filter(m => m.ts > since))
    }
    if (req.method === 'POST' && url.pathname === '/send') {
      const b = await body(req)
      if (!b.to || !b.msg) return out(res, 400, { error: 'faltan to o msg' })
      return out(res, 200, { id: await sendFn(String(b.to), b.msg) })
    }
    return out(res, 404, { error: 'ruta' })
  } catch (e) { return out(res, 500, { error: String(e.message || e) }) }
}).listen(PORT, '127.0.0.1')
