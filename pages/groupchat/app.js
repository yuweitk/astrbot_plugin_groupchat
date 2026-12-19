import { setupMentions, validMember } from './mention.js';
import { renderMarkdown, markdownText, safeUrl } from './markdown.js';

const bridge = window.AstrBotPluginPage;
const $ = id => document.getElementById(id);
const area = $('msg-area');
const list = $('chat-list');
const input = $('input');
const drafts = new Map();
const bots = new Map();
let chats = [];
let kind = 'all';
let repliesOnly = false;
let current = null;
let listVersion = 0;
let listing = false;
let connected = false;
let botVersion = 0;
let backendVersion = "";

// Page bridge 使用插件内的相对路径。兼容控制台额外的 data 外层。
async function request(path, params, post = false) {
  let result = post ? await bridge.apiPost(path, params) : await bridge.apiGet(path, params);
  for (let n = 0; n < 5 && result != null; n++) {
    // PluginViewFrame passes response.data.data directly, while some hosts keep the envelope.
    if (path === 'original' && Array.isArray(result.parts)) return {success:true,data:result};
    if (['moderate','directory'].includes(path) && Array.isArray(result.items) && typeof result.status === 'string') {
      return { success: true, data: result };
    }
    if (['media', 'media_data'].includes(path) && typeof result === 'string' && result.startsWith('data:')) {
      return { success: true, data: result };
    }
    if (path === 'media_chunk' && result && typeof result.base64 === 'string') {
      return { success: true, data: result };
    }
    if (path === 'stats' && result.by_kind) return {success:true,data:result};
    if (path === 'runtime' && typeof result.version === 'string' && !result.data) {
      return { success: true, data: result };
    }
    if (result.success === false || ['error', 'failed', 'unknown'].includes(result.status)) {
      const hint = result.error?.hint || result.hint || asText(result.error) || result.error?.message || result.message || result.detail;
      const failure = new Error(hint || '请求失败');
      failure.hint = asText(hint).slice(0, 300);
      failure.unknown = result.status === 'unknown' || !!result.unknown || !!result.error?.unknown || /结果未知|未确认|未返回明确|超时|timeout/i.test(hint);
      throw failure;
    }
    if (result.success === true && result.data?.success === undefined) return result;
    if (!post && Array.isArray(result)) return { success: true, data: result };
    if (result.data === undefined) break;
    result = result.data;
  }
  throw new Error('返回格式异常');
}

function failureText(action, error) {
  const hint = error?.hint || error?.error?.hint;
  const unknown = error?.unknown ?? !hint;
  const advice = unknown && !/先核对|先在 QQ|避免重复/.test(hint) ? '，请先核对 QQ 会话，避免重复操作。' : '';
  return `${action}${unknown ? '结果未知' : '失败'}${hint ? ' · ' + hint : ''}${advice}`;
}

function node(tag, cls, text) {
  const el = document.createElement(tag);
  el.className = cls;
  if (text != null) el.textContent = text;
  return el;
}
function time(ts) {
  if (!ts) return '';
  const d = new Date(ts * 1000);
  const clock = d.toTimeString().slice(0, 5);
  return d.toDateString() === new Date().toDateString() ? clock : `${d.getMonth()+1}/${d.getDate()} ${clock}`;
}
const keyOf = c => JSON.stringify([c.bot, c.kind, c.openid]);
const target = c => ({ bot: c.bot, kind: c.kind, chat: c.openid });
const title = c => c.name && c.name !== c.openid ? c.name : `${c.kind === 'private' ? '用户' : '群聊'} · ${c.openid.slice(-6)}`;
const botName = c => c.bot_name || bots.get(c.bot) || c.bot || '未知机器人';
const typeName = c => c.kind === 'group' ? '群聊' : '私聊';
const roles = { owner: '群主', admin: '管理员' };
const sum = (rows, field) => rows.reduce((total, row) => total + (row[field] || 0), 0);

function renderBots() {
  const select = $('bot');
  const selected = select.value;
  for (const c of chats) {
    if (c.bot && (c.bot_name || !bots.has(c.bot))) bots.set(c.bot, c.bot_name || c.bot);
  }
  if (selected && !bots.has(selected)) bots.set(selected, select.selectedOptions[0].text);
  const signature = JSON.stringify([...bots]);
  if (select.dataset.options === signature) return;
  select.dataset.options = signature;
  select.replaceChildren(new Option('全部机器人', ''));
  for (const [id, name] of bots) select.add(new Option(name, id));
  select.value = selected;
}

async function loadBots() {
  const version = ++botVersion;
  try {
    const { data } = await request('bots');
    if (version !== botVersion) return;
    const rows = data?.bots ?? data;
    const options = Array.isArray(rows) ? rows : Object.entries(rows).map(([id, value]) =>
      typeof value === 'object' ? { id, ...value } : { id, name: value });
    bots.clear();
    $('bot').title = '';
    for (const item of options) {
      if (item == null) continue;
      const id = String(typeof item === 'object' ? item.bot ?? item.id ?? item.bot_id ?? item.platform_id ?? item.key ?? item.value ?? '' : item);
      if (id) bots.set(id, item.bot_name || item.display_name || item.label || (/^qq_official(_webhook)?$/.test(item.name) ? id : item.name) || id);
    }
    renderBots();
    renderList();
    renderHeader();
  } catch (error) {
    if (version === botVersion) $('bot').title = '机器人列表获取失败，使用会话数据。';
  }
}

function renderList() {
  const query = $('search').value.trim().toLowerCase();
  const matches = chats.filter(c => (kind === 'all' || kind === c.kind) &&
    [c.name, c.note, c.openid, c.bot, botName(c), c.last_text, c.last_reply].some(s => String(s ?? '').toLowerCase().includes(query)));
  // last_reply 也包含已读的历史回复，replies 只用于计数。
  const rows = matches.filter(c => !repliesOnly || c.last_reply || c.replies > 0);
  const total = sum(chats, 'unread');
  $('unread').hidden = !total;
  $('unread').textContent = total;
  $('unread').title = `共 ${total} 条未读消息`;
  $('reply-count').textContent = sum(matches, 'replies') || '';
  $('side-foot').textContent = `${rows.length} 个会话 · ${sum(rows, repliesOnly ? 'replies' : 'unread')} 条未读`;
  const items = rows.map(c => {
    // div 而非 button：会话项内还要放「⋯」按钮，HTML 不允许 button 嵌套。
    const item = node('div', 'chat-item');
    item.setAttribute('role', 'button');
    item.tabIndex = 0;
    item.setAttribute('aria-current', String(current?.key === keyOf(c)));
    item.title = `${title(c)} · ${botName(c)}`;
    const avatar = makeAvatar(title(c), c.avatar, c.kind);
    const info = node('span', 'ci-info');
    const top = node('span', 'ci-top');
    top.append(node('strong', '', title(c)), node('time', '', time(c.last_ts)));
    const meta = node('span', 'ci-meta');
    meta.append(node('span', 'tag', typeName(c)), node('span', '', botName(c)));
    if(c.pinned)meta.append(node('span','tag','置顶'));
    if(c.takeover||c.takeover_until>Date.now()/1000)meta.append(node('span','tag','人工'));
    const bottom = node('span', 'ci-bottom');
    bottom.append(node('span', 'ci-preview', (repliesOnly ? c.last_reply : c.last_text) || '（无文字）'));
    if (c.replies) bottom.append(node('span', 'reply-badge', `${c.replies} 回复`));
    if (!repliesOnly && c.unread) bottom.append(node('span', 'count', c.unread));
    info.append(top, meta, bottom);
    // 显式入口：触屏上长按不可靠，也容易与点击冲突，故提供可见的「⋯」按钮。
    const more = node('button', 'ci-more', '⋯');
    more.type = 'button';
    more.setAttribute('aria-label', `${title(c)} 的操作菜单`);
    more.title = '会话操作';
    more.onclick = e => {
      e.preventDefault();
      e.stopPropagation();
      const box = more.getBoundingClientRect();
      openChatMenu(c, item, box.right - 4, box.bottom + 4);
    };
    // 按钮内按下时不要冒泡去触发会话项自己的点击
    more.onpointerdown = e => e.stopPropagation();

    item.append(avatar, info, more);
    item.onclick = () => openChat(c);
    item.onkeydown = e => {
      if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); openChat(c); }
    };
    item.oncontextmenu = e => { e.preventDefault(); openChatMenu(c, item, e.clientX, e.clientY); };
    return item;
  });
  if (!items.length) items.push(node('p', 'hint', listing && !chats.length ? '正在加载会话…' :
    query ? '没有匹配的会话' : repliesOnly ? '暂无回复我的消息' : '暂无会话记录'));
  list.replaceChildren(...items);
}

// 会话操作菜单。入口：会话项右侧「⋯」按钮（主）与桌面右键（辅）。
let chatMenu = null;
function closeChatMenu() {
  if (!chatMenu) return;
  chatMenu.remove();
  chatMenu = null;
}
function openChatMenu(chat, item, x, y) {
  closeChatMenu();
  const menu = node('div', 'chat-menu');
  menu.setAttribute('role', 'menu');
  const label = node('p', 'chat-menu-title', title(chat));
  const pin = node('button', 'chat-menu-item', chat.pinned ? '取消置顶' : '置顶会话');
  pin.onclick = () => { closeChatMenu(); togglePin(chat); };
  const del = node('button', 'chat-menu-item danger', '删除会话记录');
  del.onclick = () => { closeChatMenu(); confirmDeleteChat(chat); };
  menu.append(label, pin, del);
  document.body.append(menu);
  // 先量尺寸再定位：下方放不下就向上翻转，左右也夹在视口内。
  const box = menu.getBoundingClientRect();
  const gap = 6;
  let left = Math.min(x, innerWidth - box.width - 8);
  let top = y;
  if (top + box.height > innerHeight - 8) top = y - box.height - gap * 4;
  menu.style.left = `${Math.max(8, left)}px`;
  menu.style.top = `${Math.max(8, Math.min(top, innerHeight - box.height - 8))}px`;
  chatMenu = menu;
  setTimeout(() => {
    document.addEventListener('pointerdown', outside, { once: true });
    document.addEventListener('keydown', esc, { once: true });
  });
  function outside(e) { if (!menu.contains(e.target)) closeChatMenu(); }
  function esc(e) { if (e.key === 'Escape') closeChatMenu(); }
}
async function togglePin(chat) {
  try {
    await request('preferences', { ...target(chat), pinned: !chat.pinned }, true);
    chat.pinned = !chat.pinned;
    renderList();
  } catch (e) {
    $('list-error').textContent = e.hint || '置顶操作失败';
  }
}
async function confirmDeleteChat(chat) {
  const name = title(chat);
  const ok = await askConfirm(
    `删除「${name}」的本地记录？`,
    '只删除本插件保存的消息、附件、收藏和置顶设置。QQ 上的消息不受影响，AstrBot 自身的会话历史也不会被清除。此操作无法撤销。',
    '删除',
  );
  if (!ok) return;
  try {
    const data = await request('delete_chat', { ...target(chat), confirm: name }, true);
    chats = chats.filter(c => keyOf(c) !== keyOf(chat));
    if (current && current.key === keyOf(chat)) openChat(null);
    renderList();
    $('list-error').textContent = `已删除 ${data.messages || 0} 条本地记录`;
  } catch (e) {
    $('list-error').textContent = e.hint || '删除失败';
  }
}
// 页内确认框，避免部分内置浏览器屏蔽原生 confirm()。
function askConfirm(heading, detail, action) {
  return new Promise(resolve => {
    const dialog = node('dialog', 'gc-confirm');
    const h = node('h2', '', heading);
    const p = node('p', '', detail);
    const row = node('div', 'gc-confirm-actions');
    const no = node('button', '', '取消');
    const yes = node('button', 'danger', action || '确认');
    row.append(no, yes);
    dialog.append(h, p, row);
    const done = value => { dialog.close(); dialog.remove(); resolve(value); };
    no.onclick = () => done(false);
    yes.onclick = () => done(true);
    dialog.oncancel = e => { e.preventDefault(); done(false); };
    document.body.append(dialog);
    dialog.showModal();
  });
}

async function loadChats() {
  const version = ++listVersion;
  const bot = $('bot').value;
  listing = true;
  $('btn-refresh').classList.add('busy');
  if (!chats.length) renderList();
  try {
    const { data, version: running } = await request('chats', { kind: 'all', bot, limit: 200 });
    if (version !== listVersion) return;
    if (!Array.isArray(data)) throw new Error('会话格式异常');
    const next = data.map(c => ({ ...c, bot: String(c.bot ?? ''), openid: String(c.openid ?? ''), kind: c.kind || 'group' }))
      .filter(c => c.openid && (!bot || bot === c.bot));
    const changed = JSON.stringify(chats) !== JSON.stringify(next);
    chats = next;
    renderBots();
    $('list-error').textContent = '';
    backendVersion = running || backendVersion;
    showVersion();
    $('sync').classList.add('online');
    if (changed || !chats.length) {
      listing = false;
      if (current) {
        const previous = current.chat;
        current.chat = chats.find(c => keyOf(c) === current.key) || previous;
        if (current.loaded && previous.kind === 'private' && previous.name !== current.chat.name) {
          renderMessages(current, current.rows);
        }
      }
      renderHeader();
      renderList();
    }
  } catch (error) {
    if (version !== listVersion) return;
    $('list-error').textContent = '会话刷新失败，稍后重试。';
    $('sync').textContent = '等待重试';
    $('sync').classList.remove('online');
    listing = false;
    if (!chats.length) renderList();
  } finally {
    if (version === listVersion) {
      listing = false;
      $('btn-refresh').classList.remove('busy');
    }
  }
}

function renderHeader() {
  if (!current) return;
  const { chat, rows } = current;
  $('head-name').textContent = title(chat);
  $('head-name').title = title(chat);
  $('head-meta').textContent = `${typeName(chat)} · ${botName(chat)}`;
  $('head-meta').title = `${$('head-meta').textContent} · ${rows.length} 条记录`;
  syncTakeoverButton();
}

// 会话头部的接管开关：始终可见，一键切换，不依赖「更多」折叠区。
function syncTakeoverButton() {
  const btn = $('btn-takeover');
  if (!btn) return;
  const on = !!current?.takeover;
  btn.setAttribute('aria-pressed', String(on));
  btn.textContent = on ? '人工接管中' : '人工接管';
  btn.classList.toggle('on', on);
  btn.disabled = !current;
}

async function loadTakeoverState() {
  if (!current) return;
  const { chat } = current;
  try {
    const r = await request('workbench', target(chat));
    const data = r?.data ?? r;
    if (current?.chat !== chat) return;
    current.takeover = !!data?.takeover;
    current.takeoverUntil = Number(data?.takeover_until || 0);
    syncTakeoverButton();
  } catch {
    // 工作台不可用时不显示状态，但不影响聊天本身
  }
}

async function toggleTakeover() {
  if (!current) return;
  const { chat } = current;
  const next = !current.takeover;
  const btn = $('btn-takeover');
  btn.disabled = true;
  try {
    const r = await request('preferences', { ...target(chat), takeover: next }, true);
    if (r?.success === false) throw new Error(r.error || '切换失败');
    if (current?.chat === chat) {
      current.takeover = next;
      syncTakeoverButton();
    }
    loadChats();
  } catch (e) {
    btn.disabled = false;
    alert(failureText('切换人工接管', e));
  }
}

// 每次打开均创建新视图，连 A → B → A 的旧请求也不能更新新视图。
function openChat(chat) {
  mentions.close();
  $('past').hidden = true;
  $('recall-dialog').close();
  if (viewer.open) viewer.close();
  imageObserver?.disconnect();
  resizeObserver?.disconnect();
  resizeObserver?.observe(area);
  releaseMedia(area);
  current = null;
  $('app').classList.toggle('opened', !!chat);
  $('thread').hidden = !chat;
  $('welcome').hidden = !!chat;
  area.replaceChildren();
  $('history-error').textContent = '';
  $('latest').hidden = true;
  input.value = '';
  $('img-thumb').removeAttribute('src');
  if (chat) {
    const key = keyOf(chat);
    if (!drafts.has(key)) drafts.set(key, { text: '', markdown: true, revision: 0, mentions: new Map(), recalled: new Map(), recalling: new Set(), card: {}, keyboard: '', kind: chat.kind });
    const draft = drafts.get(key);
    current = { chat, key, draft, replies: repliesOnly, rows: [], version: 0, readSeq: -1, pinned: true, takeover: false, takeoverUntil: 0 };
    $('reply-info').hidden = !repliesOnly;
    renderHeader();
    restoreFields(draft);
    renderComposer();
    area.append(node('p', 'hint', '正在加载消息…'));
    loadHistory(current);
    loadTakeoverState();
  }
  renderList();
}

// 媒体地址只接受 QQ 媒体域名。同步限制浏览器重定向后的图片和音视频来源。
const mediaHosts = ['gchat.qpic.cn', 'c2cpicdw.qpic.cn', 'multimedia.nt.qq.com',
  'multimedia.nt.qq.com.cn'];
const avatarHosts = ['qlogo.cn', '*.qlogo.cn', 'qpic.cn', '*.qpic.cn'];
const sources = hosts => hosts.map(host => `https://${host}`).join(' ');
const policy = document.createElement('meta');
policy.httpEquiv = 'Content-Security-Policy';
policy.content = `img-src data: 'self' https://*.myqcloud.com ${sources([...mediaHosts, ...avatarHosts])}; media-src data: blob: 'self' ${sources(mediaHosts)}`;
document.head.append(policy);
function qqMedia(value, hosts = mediaHosts) {
  if (typeof value !== 'string' || value.length > 8192 || /[\s\x00-\x1f\x7f\\#]/.test(value)) return '';
  const host = /^https:\/\/([a-z0-9.-]+)(?:[/?]|$)/i.exec(value)?.[1];
  if (!host) return '';
  const domain = host.toLowerCase();
  return hosts.some(h => h.startsWith('*.') ? domain.endsWith(h.slice(1)) : domain === h) ? value : '';
}

function makeAvatar(name, value, cls, selectable = false) {
  const avatar = node(selectable ? 'button' : 'span', `avatar ${cls}`, Array.from(name)[0]);
  const url = qqMedia(value, avatarHosts);
  if (url) {
    const img = node('img', '');
    img.alt = '';
    img.referrerPolicy = 'no-referrer';
    img.loading = 'lazy';
    img.onerror = () => img.remove();
    img.onload = () => img.classList.add('loaded');
    img.src = url;
    avatar.append(img);
  }
  return avatar;
}
function authorAvatar(view, m, name, mine) {
  const selectable = !mine && !m.self && view.chat.kind === 'group' && !!m.sender;
  const avatar = makeAvatar(name, m.avatar, 'author-avatar', selectable);
  if (!selectable) return avatar;
  avatar.title = `长按或右键 @${name}`;
  avatar.setAttribute('aria-label', `提及 ${name}`);
  const add = () => {
    if (avatar.isConnected) addMention(view, m.sender, name);
  };
  let timer;
  const cancel = () => clearTimeout(timer);
  avatar.onpointerdown = e => {
    if (e.button !== 0) return;
    cancel();
    timer = setTimeout(add, 500);
  };
  avatar.onpointerup = avatar.onpointercancel = avatar.onpointerleave = cancel;
  avatar.oncontextmenu = e => { e.preventDefault(); cancel(); add(); };
  avatar.onclick = e => { if (e.detail === 0) add(); }; // 键盘和辅助技术激活
  return avatar;
}

const viewer = $('viewer');
$('viewer-close').onclick = () => viewer.close();
viewer.onclick = e => { if (e.target === viewer) viewer.close(); };
viewer.onclose = () => {
  viewer.classList.remove('zoomed');
  $('original').removeAttribute('src');
};
$('viewer-zoom').onclick = () => viewer.classList.toggle('zoomed');
function showOriginal(img) {
  $('original').src = img.src;
  $('original').onerror = () => viewer.close();
  viewer.showModal();
  viewer.scrollTo(0, 0);
}

const lazyImages = new WeakMap();
const imageObserver = window.IntersectionObserver && new IntersectionObserver(entries => {
  for (const entry of entries) {
    if (entry.isIntersecting) {
      imageObserver.unobserve(entry.target);
      lazyImages.get(entry.target)?.();
      lazyImages.delete(entry.target);
    }
  }
}, { root: area, rootMargin: '180px 0px' });

const mediaNames = new Map([['image', '图片'], ['audio', '语音'], ['video', '视频'], ['file', '附件']]);
const asText = value => typeof value === 'string' ? value : '';
function fileName(part) {
  const name = asText(part.name).trim();
  return /[\\/:?\u0000-\u001f]/.test(name) ? '' : name;
}
// Same-origin streaming endpoint: keeps the dashboard cookie, supports Range.
function mediaUrl(view, seq, index, part) {
  const c = view.chat;
  const query = new URLSearchParams({
    bot: c.bot, kind: c.kind, chat: c.openid, seq: String(seq), index: String(index),
  });
  if (part?.archive) query.set('archive', '1');
  return `/api/v1/plugins/extensions/astrbot_plugin_groupchat/media?${query}`;
}

// 通过 bridge 分片拉取媒体并拼成 Blob，避免 iframe 直链鉴权和单次超大 base64 的问题。
async function fetchMediaBlob(view, seq, index, part) {
  const CHUNK = 512 * 1024;
  const pieces = [];
  let offset = 0;
  let mime = 'application/octet-stream';
  for (let guard = 0; guard < 4096; guard++) {
    const params = { ...target(view.chat), seq, index, offset, length: CHUNK };
    if (part.archive) params.archive = '1';
    const { data } = await request('media_chunk', params);
    if (!data || typeof data.base64 !== 'string') throw new Error('媒体分片为空');
    if (data.mime) mime = String(data.mime);
    const binary = atob(data.base64);
    const bytes = new Uint8Array(binary.length);
    for (let i = 0; i < binary.length; i++) bytes[i] = binary.charCodeAt(i);
    if (bytes.length) pieces.push(bytes);
    offset += bytes.length;
    if (data.eof || !bytes.length) break;
    if (Number.isFinite(Number(data.total)) && offset >= Number(data.total)) break;
  }
  return new Blob(pieces, { type: mime });
}

function mediaPart(view, seq, part, index) {
  const { type } = part;
  const label = mediaNames.get(type);
  const name = type === 'file' ? fileName(part) : '';
  const box = node('span', `media ${type}`);
  const remote = part.media === true ? '' : qqMedia(part.url);
  const valid = () => current === view && box.isConnected;
  function unavailable() {
    box.replaceChildren(node('span', 'missing', `[${label}] ${name ? name + ' · ' : ''}资源不可用`));
  }
  if (!remote && part.media !== true) {
    unavailable();
    return box;
  }
  const action = node('button', 'media-action', type === 'file' ? `下载 · ${name || label}` :
    type === 'image' ? '加载图片…' : `▶ 播放${label}`);
  box.append(action);
  async function load() {
    if (!valid() || action.disabled) return;
    action.disabled = true;
    action.textContent = `${label}加载中…`;
    try {
      let src = remote;
      if (part.media === true) {
        // Direct stream: the browser fetches bytes itself and can seek in audio/video.
        src = mediaUrl(view, seq, index, part);
      }
      if (!src) return unavailable();
      if (type === 'file') {
        const link = node('a', 'media-action', `下载 · ${name || label}`);
        link.download = name || '附件';
        link.rel = 'noopener noreferrer';
        link.referrerPolicy = 'no-referrer';
        if (remote) link.target = '_blank';
        link.href = src;
        box.replaceChildren(link);
        link.click();
      } else if (type === 'image') {
        const img = node('img', 'thumbnail');
        img.alt = '消息图片';
        img.referrerPolicy = 'no-referrer';
        let fellBack = false;
        // Lossless path is the stream; if the host cannot serve it, fall back to the
        // legacy base64 payload so an image is never lost.
        img.onerror = async () => {
          if (!valid()) return;
          // Any stream failure falls back once through the authenticated bridge.
          // Archived media stays protected because the server re-checks admin.
          if (fellBack) return unavailable();
          fellBack = true;
          try {
            const params = { ...target(view.chat), seq, index };
            if (part.archive) params.archive = '1';
            const { data } = await request('media_data', params);
            if (!valid() || typeof data !== 'string' || !data.startsWith('data:image/')) return unavailable();
            img.src = data;
          } catch { if (valid()) unavailable(); }
        };
        img.onload = () => {
          if (!valid()) return;
          const open = node('button', 'enlarge');
          open.setAttribute('aria-label', '查看原图');
          open.onclick = () => showOriginal(img);
          open.append(img);
          box.replaceChildren(open);
        };
        img.src = src;
      } else {
        const player = node(type, 'player');
        player.controls = true;
        player.playsInline = true;
        player.preload = 'metadata';
        let fellBack = false;
        const showFailed = () => {
          if (!valid()) return;
          if (part.media === true) {
            const link = node('button', 'media-action', `下载${label}`);
            link.onclick = async () => {
              link.disabled = true;
              try {
                const blob = await fetchMediaBlob(view, seq, index, part);
                const url = URL.createObjectURL(blob);
                const a = node('a');
                a.href = url;
                a.download = fileName(part) || `${label}.${type === 'audio' ? 'wav' : 'mp4'}`;
                a.click();
                setTimeout(() => URL.revokeObjectURL(url), 1000);
              } catch { link.disabled = false; }
            };
            box.replaceChildren(node('span', 'missing', `[${label}] 浏览器无法播放，可下载原文件`), link);
            return;
          }
          const link = node('a', 'media-action', `下载${label}`);
          link.href = src;
          link.rel = 'noopener noreferrer';
          link.referrerPolicy = 'no-referrer';
          link.download = '';
          box.replaceChildren(node('span', 'missing', `[${label}] 浏览器无法播放，可下载原文件`), link);
        };
        // 插件页在 iframe 中可能没有携带 dashboard cookie（HTTP 下 Secure cookie
        // 不会发送），直链会返回 Missing API key。失败后走 bridge 分片读取媒体，
        // 拼成 Blob URL 播放，支持拖动进度条，也避免手机单次接收超大 base64。
        const fallbackPlay = async () => {
          if (!valid() || fellBack) return showFailed();
          fellBack = true;
          try {
            const blob = await fetchMediaBlob(view, seq, index, part);
            if (!valid()) return;
            const url = URL.createObjectURL(blob);
            player._blobUrl = url;
            player.onerror = showFailed;
            player.src = url;
            player.load();
            box.replaceChildren(player);
            player.play().catch(() => { /* 浏览器限制异步播放时保留原生播放键。 */ });
          } catch {
            if (valid()) showFailed();
          }
        };
        player.onerror = () => { if (valid()) fallbackPlay(); };
        player.src = src;
        box.replaceChildren(player);
        player.play().catch(() => { /* 浏览器限制异步播放时保留原生播放键。 */ });
      }
    } catch { if (valid()) unavailable(); }
  }
  action.onclick = load;
  if (type === 'image') {
    if (imageObserver) {
      lazyImages.set(box, load);
      imageObserver.observe(box);
    } else queueMicrotask(load);
  }
  return box;
}

function quotePreview(view, seq, text) {
  if (!seq) return node('span', 'quoted', text);
  const jump = node('button', 'quoted jump-quote', text);
  jump.title = '跳转到原消息';
  jump.onclick = () => {
    if (view !== current) return;
    const original = [...area.children].find(el => el.dataset.seq === String(seq));
    if (!original) { jumpTo(seq); return; }
    original.scrollIntoView({ block: 'center' });
    original.classList.add('jumped');
    setTimeout(() => original.classList.remove('jumped'), 1800);
  };
  return jump;
}
function fillBubble(bubble, view, m) {
  if (m.recalled) {
    bubble.append(node('span', 'recalled', '消息已撤回'));
    const toggle = node('button', 'archive-link', '查看本地留档');
    const body = node('div', 'archive-content');
    body.hidden = true;
    let timeout;
    function hide() { clearTimeout(timeout); releaseMedia(body); body.replaceChildren(); body.hidden = true; toggle.textContent = '查看本地留档'; }
    toggle.onclick = async () => {
      if (!body.hidden) return hide();
      toggle.disabled = true;
      try {
        const {data} = await request('original', {...target(view.chat), seq:m.seq});
        if (current !== view || !bubble.isConnected) return;
        fillBubble(body, view, data);
        body.hidden = false;
        toggle.textContent = '收起留档';
        timeout = setTimeout(hide, 60000);
      } catch(e) { report(view.draft, e.hint || '此留档不可查看'); }
      finally {toggle.disabled = false;}
    };
    bubble.append(toggle, body);
    return '';
  }
  const parts = Array.isArray(m.parts) ? m.parts : [];
  const summary = [];
  const quote = asText(m.quote_text);
  if ((quote || m.quote_id || m.quote_seq) && !parts.some(p => p?.type === 'quote')) {
    bubble.append(quotePreview(view, m.quote_seq, quote || '引用消息'));
  }
  if (!parts.length) {
    if (m.image) summary.push('[图片 · 旧记录未保存原图] ');
    summary.push(asText(m.text));
    bubble.append(node('span', 'mr-text', summary.join('') || '（无文字）'));
  }
  parts.forEach((part, i) => {
    const type = part?.type;
    if (mediaNames.has(type)) {
      bubble.append(mediaPart(view, m.seq, part, i));
      summary.push(`[${mediaNames.get(type)}]` + (type === 'file' ? fileName(part) : ''));
      return;
    }
    let text = asText(part?.text);
    let cls = 'mr-text';
    switch (type) {
      case 'text': break;
      case 'markdown':
        // Render inside a detached element; the sanitizer only emits known tags.
        {
          const md = node('span', 'mr-text markdown');
          md.innerHTML = renderMarkdown(text || '');
          summary.push(markdownText(text));
          bubble.append(md);
          return;
        }
      case 'at':
        cls = 'mention';
        text = text || asText(part.name) || '成员';
        if (!text.startsWith('@')) text = '@' + text;
        break;
      case 'face': {
        const label = asText(part.name) || asText(part.text).replace(/^\[|\]$/g, '') || '表情';
        const id = asText(part.id);
        const img = /^\d{1,4}$/.test(id) ? node('img', 'face-img') : null;
        if (img) {
          img.alt = label;
          img.title = label;
          img.loading = 'lazy';
          img.decoding = 'async';
          img.src = `./qface/s${id}.gif`;
          img.onerror = () => { img.replaceWith(node('span', 'face', `[${label}]`)); };
          summary.push(`[${label}]`);
          bubble.append(img);
          return;
        }
        cls = 'face'; text = `[${label}]`;
        break;
      }
      case 'quote': cls = 'quoted'; text ||= quote || '引用消息'; break;
      default: cls = 'missing'; text = '[暂不支持的消息]';
    }
    summary.push(text);
    bubble.append(type === 'quote' ? quotePreview(view, m.quote_seq, text) : node('span', cls, text));
  });
  const label = summary.join('').trim();
  if (parts.length && !label) bubble.append(node('span', 'missing', '（无文字）'));
  return label || '（无文字）';
}

// 保留同一条消息的气泡。昵称、已读和引用权限变化只更新头部与操作。
const bodies = new WeakMap();
const refs = new WeakMap();
function releaseMedia(row) {
  for (const box of row.querySelectorAll('.media.image')) imageObserver?.unobserve(box);
  for (const player of row.querySelectorAll('.player')) {
    // Stop the network request too, not just playback.
    try { player.pause(); player.removeAttribute('src'); player.load(); } catch { /* already detached */ }
    if (player._blobUrl) {
      try { URL.revokeObjectURL(player._blobUrl); } catch { /* already revoked */ }
      player._blobUrl = '';
    }
  }
}
function plainBody(m) {
  if (!m.parts?.length) return asText(m.text);
  return m.parts.filter(part => ['text', 'markdown', 'at', 'face'].includes(part?.type))
    .map(part => part?.type === 'markdown' ? markdownText(asText(part.text)) : (asText(part.text) || asText(part.name))).join('');
}
function secondsLeft(ts, limit) {
  const age = Date.now() / 1000 - Number(ts);
  return age >= 0 && age < limit ? Math.ceil(limit - age) : 0;
}
function recallTime(m) {
  return m?.self && m.msg_id && !m.recalled ? secondsLeft(m.ts, 120) : 0;
}
function incoming(m) {
  return m && !m.self && (!m.source || m.source === 'incoming') && Number.isSafeInteger(m.seq) && m.seq > 0;
}
function askRecall(view, m) {
  if (view !== current || !recallTime(m)) return;
  const dialog = $('recall-dialog');
  $('recall-preview').textContent = `${title(view.chat)} · ${plainBody(m).slice(0, 100) || '附件消息'}`;
  $('recall-confirm').onclick = () => {
    dialog.close();
    if (current === view) recall(view, m.seq);
  };
  dialog.showModal();
}
async function recall(view, seq) {
  const { draft: d, chat } = view;
  const m = view.rows.find(item => item.seq === seq);
  if (d.recalling.has(seq)) return;
  if (!recallTime(m)) return report(d, '已超过 120 秒或消息不可撤回');
  d.recalling.add(seq);
  updateTimers();
  try {
    await request('recall', { ...target(chat), seq }, true);
    // 先更新本地，避免并发历史请求把已撤回消息恢复成可引用。
    d.recalled.set(seq, plainBody(m));
    if (d.quote?.seq === seq) d.quote = null;
    if (current?.draft === d) {
      renderMessages(current, current.rows.map(row => row.seq === seq ? { ...row, recalled: true } : row));
    }
    report(d, '已撤回', false);
    if (current?.draft === d) loadHistory(current);
    loadChats();
  } catch (e) {
    report(d, failureText('撤回', e));
  } finally {
    d.recalling.delete(seq);
    updateTimers();
  }
}
async function copyText(d, text) {
  try {
    await navigator.clipboard.writeText(text);
    report(d, '已复制', false);
  } catch {
    const temp = node('textarea', 'copy-temp');
    temp.value = text;
    document.body.append(temp);
    temp.select();
    let copied = false;
    try { copied = document.execCommand('copy'); } catch { /* 浏览器禁止复制 */ }
    temp.remove();
    report(d, copied ? '已复制' : '复制受限，请手动选择文字复制', !copied);
  }
}
function messageActions(view, m, label) {
  const d = view.draft;
  const actions = node('div', 'message-actions');
  function action(cls, text, fn) {
    const button = node('button', cls, text);
    button.onclick = () => { if (current === view) fn(); };
    actions.append(button);
    return button;
  }
  const text = d.recalled.get(m.seq) ?? plainBody(m);
  if (m.recalled) {
    if (m.self && text && text !== '[消息已撤回]') action('reedit-action', '重新编辑', () => {
      d.text += (d.text ? '\n' : '') + text;
      input.value = d.text;
      editDraft();
      input.focus();
    });
    return actions;
  }
  action('favorite-action', '收藏', async () => { try { await request('preferences', {...target(view.chat),seq:m.seq,favorite:true}, true); report(d,'已收藏，保留期限与原记录一致',false); } catch(e){ report(d,e.hint || '收藏失败'); } });
  if (text) action('copy-action', '复制', () => copyText(d, text));
  if (incoming(m) && m.msg_id) {
    const reply = action('reply-action', '被动回复', () => {
      d.reply = { seq: m.seq, ts: m.ts, label };
      editDraft();
      input.focus();
    });
    reply.dataset.ts = m.ts;
    if (view.chat.kind==='group' && m.can_private && secondsLeft(m.ts,3600)) action('private-action','私聊回复',()=>{
      const text=window.prompt(`以 ${view.chat.bot} 私聊回复 ${m.name||'该成员'}，仅好友可用，和群内共用回复次数`);
      if (!text?.trim() || current!==view || !window.confirm('确认私聊发送给该群消息的原作者？')) return;
      request('send',{...target(view.chat),reply_seq:m.seq,private_reply:true,content:text,markdown:false},true).then(()=>{report(d,'私聊消息已受理',false);loadChats();}).catch(e=>report(d,failureText('私聊回复',e)));
    });
  }
  if (recallTime(m)) action('recall-action', '撤回', () => askRecall(view, m)).dataset.ts = m.ts;
  return actions;
}
function messageRow(view, m, row) {
  const mine = m.source ? m.source !== 'incoming' : !!m.self;
  const nick = m.name && m.name !== m.sender ? m.name : '';
  const author = mine ? `${botName(view.chat)} · ${m.source === 'manual' ? '手动发送' : m.source === 'sdk' ? '插件直发' : '自动回复'}` :
    nick || (view.chat.kind === 'private' ? title(view.chat) : '群成员');
  if (!row) {
    row = node('article', 'msg-row');
    row.dataset.seq = m.seq;
    row.append(node('div', 'mr-head'), node('div', 'bubble'));
    resizeObserver?.observe(row);
  }
  row.classList.toggle('self', mine);
  const [head, bubble] = row.children;
  head.replaceChildren(authorAvatar(view, m, author, mine), node('strong', '', author), node('time', '', time(m.ts)));
  // 只展示从 QQ 成员列表核实过的身份，未知就不显示，避免猜测。
  if (!mine && roles[m.role]) head.append(node('span', `role-badge ${m.role}`, roles[m.role]));
  if (m.reply_to_me) head.append(node('span', 'reply-badge', '回复我'));
  if (m.unread && m.seq > view.readSeq) head.append(node('span', 'new', '未读'));
  const content = JSON.stringify([m.recalled, m.quote_seq, view.sequences.has(m.quote_seq), m.parts?.length ? m.parts : [m.text, m.image], m.quote_text, !!m.quote_id]);
  if (bodies.get(row)?.content !== content) {
    releaseMedia(bubble);
    bubble.replaceChildren();
    bodies.set(row, { content, label: fillBubble(bubble, view, m) });
  }
  const label = `${author}：${bodies.get(row).label}`;
  const actions = messageActions(view, m, label);
  row.children[2]?.remove();
  row.append(actions);
  const canQuote = !!(!m.recalled && m.quotable && m.ref_id);
  bubble.classList.toggle('quotable', canQuote);
  bubble.onclick = null;
  refs.delete(row);
  if (canQuote) {
    const ref = String(m.ref_id);
    refs.set(row, ref);
    const select = () => {
      if (current !== view) return;
      view.draft.quote = { ref, seq: m.seq, label };
      editDraft();
    };
    const button = node('button', 'quote-action', '引用');
    button.onclick = select;
    actions.prepend(button);
    bubble.onclick = e => {
      if (e.target.closest('button, a, audio, video') || !window.getSelection().isCollapsed) return;
      select();
    };
  }
  return row;
}

const atBottom = () => area.scrollHeight - area.scrollTop - area.clientHeight < 4;
function renderMessages(view, rows) {
  const follow = !view.rows.length || following(view);
  const top = area.getBoundingClientRect().top;
  const anchor = !follow && [...area.children].find(el => el.getBoundingClientRect().bottom > top);
  const offset = anchor && anchor.getBoundingClientRect().top - top;
  const old = new Map([...area.children].map(el => [el.dataset.seq, el]));
  const keep = new Set(rows.map(m => String(m.seq)));
  // 先移除滑出历史窗口的行，避免把仍在播放的节点摘下再插入。
  for (const [seq, row] of old) {
    if (keep.has(seq)) continue;
    resizeObserver?.unobserve(row);
    releaseMedia(row);
    row.remove();
  }
  view.rows = rows;
  view.sequences = new Set(rows.map(m => m.seq));
  for (const m of rows) {
    if (!m.recalled) continue;
    if (view.draft.quote?.seq === m.seq) {
      view.draft.quote = null;
      report(view.draft, '引用的消息已撤回，已取消引用');
    }
    if (view.draft.reply?.seq === m.seq) view.draft.reply.recalled = true;
  }
  rows.forEach((m, i) => {
    const row = messageRow(view, m, old.get(String(m.seq)));
    if (area.children[i] !== row) area.insertBefore(row, area.children[i] || null);
  });
  updateTimers();
  mentions.refresh();
  if (!rows.length) area.append(node('p', 'hint', view.replies ? '暂无回复记录' : '暂无聊天记录'));
  if (follow) scrollToLatest();
  else if (anchor) area.scrollTop = anchor.isConnected ? anchor.getBoundingClientRect().top - top + area.scrollTop - offset : 0;
  view.pinned = atBottom();
  $('latest').hidden = view.pinned;
  highlightQuote();
  renderHeader();
}

// 仅在完整会话尾部上报实际渲染的最大序号，滚动看旧消息时不消耗新未读。
async function markRead(view) {
  if (!view || current !== view || view.replies || view.around || view.reading || document.hidden || !area.clientHeight || !atBottom()) return;
  const seq = view.rows.at(-1)?.seq;
  if (!Number.isInteger(seq) || seq <= view.readSeq) return;
  view.reading = true;
  try {
    await request('read', { ...target(view.chat), seq }, true);
    if (current !== view) return;
    view.readSeq = seq;
    for (const el of area.querySelectorAll('.new')) {
      if (+el.closest('.msg-row').dataset.seq <= seq) el.remove();
    }
    if (view.chat.unread || view.chat.replies) loadChats();
  } catch (error) {
    if (current === view) $('history-error').textContent = '已读同步失败，稍后重试。';
  } finally {
    view.reading = false;
    if (view.readSeq === seq) markRead(view);
  }
}

async function loadHistory(view) {
  if (!view || view !== current) return;
  const version = ++view.version;
  view.loading = true;
  $('btn-history').classList.add('busy');
  try {
    const params = { ...target(view.chat), limit: 200 };
    if (view.around) params.around=view.around;
    else if (view.replies) params.replies = '1';
    const { data } = await request('history', params);
    if (view !== current || version !== view.version) return;
    if (!Array.isArray(data)) throw new Error('消息格式异常');
    $('history-error').textContent = '';
    const rows = data.slice().reverse();
    for (const m of rows) {
      if (view.draft.recalled.has(m.seq)) m.recalled = true;
    }
    if (!view.loaded || JSON.stringify(rows) !== JSON.stringify(view.rows)) renderMessages(view, rows);
    view.loaded = true;
    requestAnimationFrame(() => markRead(view));
  } catch (error) {
    if (view !== current || version !== view.version) return;
    $('history-error').textContent = '消息刷新失败，稍后重试。';
    if (!view.loaded) area.replaceChildren(node('p', 'hint', '点击右上角刷新消息'));
  } finally {
    if (view === current && version === view.version) {
      view.loading = false;
      $('btn-history').classList.remove('busy');
    }
  }
}

// 程序滚动的事件可能在下一张图撑高气泡后才到达。仅在用户离开原位置时取消跟随。
function following(view) {
  return atBottom() || (view.pinned && area.scrollTop === view.bottomTop);
}
function scrollToLatest() {
  if (!current) return;
  area.scrollTop = area.scrollHeight;
  current.bottomTop = area.scrollTop;
  current.pinned = true;
  $('latest').hidden = true;
}
function updatePosition() {
  if (!current) return;
  current.pinned = following(current);
  if (current.pinned) current.bottomTop = area.scrollTop;
  $('latest').hidden = current.pinned;
  if (current.pinned) markRead(current);
}
area.onscroll = updatePosition;
// 键盘、输入区和媒体的异步尺寸变化都可能改变底部位置。
const resizeObserver = window.ResizeObserver && new ResizeObserver(() => {
  if (!current?.loaded || !area.clientHeight) return;
  if (following(current)) scrollToLatest();
  updatePosition();
});
$('latest').onclick = scrollToLatest;

function highlightQuote() {
  for (const el of area.children) {
    el.classList.toggle('picked', refs.has(el) && refs.get(el) === current.draft.quote?.ref);
  }
}
function addMention(view, senderId, displayName) {
  if (!view || current !== view || view.chat.kind !== 'group') return false;
  const id = asText(senderId).trim();
  const name = asText(displayName).trim();
  if (!validMember(id) || view.draft.mentions.has(id)) return false;
  if (view.draft.mentions.size >= 50) {
    report(view.draft, '每条消息最多提及 50 人');
    return false;
  }
  view.draft.mentions.set(id, name && name !== id ? name : '群成员');
  editDraft();
  return true;
}
function renderMentions(d) {
  const tags = [];
  for (const [id, name] of d.mentions) {
    const tag = node('button', 'mention-tag');
    tag.setAttribute('aria-label', `移除 @${name}`);
    tag.append(node('span', '', `@${name}`), '×');
    tag.onclick = () => { d.mentions.delete(id); editDraft(); };
    tags.push(tag);
  }
  $('mentions').replaceChildren(...tags);
}
const mentions = setupMentions({ $, node, request, target, currentView: () => current, addMention });
const cardFields = document.querySelectorAll('[data-card]');
function restoreFields(d) {
  input.value = d.text;
  $('use-md').checked = d.markdown;
  $('use-card').checked = !!d.useCard;
  $('keyboard-id').value = d.keyboard;
  for (const el of cardFields) el.value = d.card[el.dataset.card] || '';
  $('formats').textContent = '单件 ≤ 5 MiB，可拖入或粘贴 · 图片 JPG / PNG · 视频 MP4 · 语音 MP3 / WAV / SILK / OGG / FLAC / M4A / AMR（发送时自动转为 SILK）';
}
function hasContent(d) {
  return d.text.trim() || d.attachment?.data || d.useCard || d.mentions.size;
}
function composeWarning(d) {
  if (d.mentions.size && (d.attachment || d.useCard)) return '群 @ 需要 Markdown，请移除 @ 或移除附件、取消卡片，分开发送。';
  if (d.kind === 'group' && /<\s*(?:qqbot-at-(?:user|everyone)\b|@!?[\w-]+\s*>)/i.test(d.text)) return '正文不能使用原始提及标签，请输入 @ 并选择成员。';
  if (d.reply) {
    if (!d.reply.seq) return '请在收到的消息下选择“被动回复”。';
    if (d.reply.recalled) return '原消息已撤回，请重新选择回复对象。';
    if (!secondsLeft(d.reply.ts, 3600)) return '被动回复已过期（60 分钟），请重新选择消息或手动改为主动。';
  }
  return '';
}
function updateTimers() {
  if (!current || document.hidden) return;
  const d = current.draft;
  for (const button of area.querySelectorAll('.recall-action')) {
    const left = secondsLeft(button.dataset.ts, 120);
    if (!left) { button.remove(); continue; }
    button.disabled = d.recalling.has(Number(button.closest('article').dataset.seq));
    button.textContent = button.disabled ? '撤回中…' : `撤回 ${left}s`;
  }
  for (const button of area.querySelectorAll('.reply-action:enabled')) {
    if (secondsLeft(button.dataset.ts, 3600)) continue;
    button.disabled = true;
    button.textContent = '回复已过期';
    button.title = '被动回复限 60 分钟';
  }
  if (d.reply) updateSendButton(d);
}
setInterval(updateTimers, 1000);
document.addEventListener('visibilitychange', updateTimers);
function updateSendButton(d) {
  const warning = composeWarning(d);
  if ($('compose-warning').textContent !== warning) $('compose-warning').textContent = warning;
  $('btn-send').disabled = !!(warning || d.sending || d.attachment?.pending || !hasContent(d));
  const caption = d.sending ? '发送中' : '发送';
  if ($('btn-send').firstChild.textContent !== caption) $('btn-send').firstChild.textContent = caption;
  $('more').textContent = d.expanded ? '收起' : d.useCard || d.keyboard.trim() ? '更多 •' : '更多';
}
function renderComposer() {
  const d = current.draft;
  const follow = following(current);
  $('send-mode').value = d.reply ? 'reply' : 'active';
  $('reply-clear').hidden = !d.reply;
  $('reply-target').textContent = d.reply?.label || (d.reply ? '等待选择消息' : '');
  $('reply-target').title = $('reply-target').textContent;
  $('use-md').disabled = !!d.mentions.size;
  $('use-md').checked = !!d.mentions.size || d.markdown;
  input.placeholder = d.kind === 'group' ? '输入消息，输入 @ 选择成员' : '输入消息，点击消息气泡可引用';
  $('quote-bar').hidden = !d.quote;
  $('quote-text').textContent = d.quote?.label || '';
  $('quote-text').title = $('quote-text').textContent;
  const file = d.attachment;
  $('img-bar').hidden = !file;
  $('img-label').textContent = file?.pending ? '正在读取附件…' : file?.label || '';
  const thumb = $('img-thumb');
  thumb.hidden = file?.type !== 'image' || !file.data;
  if (thumb.hidden) thumb.removeAttribute('src');
  else if (thumb.src !== file.data) thumb.src = file.data;
  $('typing').hidden = d.kind !== 'private';
  $('typing').disabled = !!d.typing;
  $('extras').hidden = !d.expanded;
  $('more').setAttribute('aria-expanded', String(!!d.expanded));
  $('card-fields').hidden = !d.useCard;
  $('status').textContent = d.status || '';
  $('status').classList.toggle('failed', !!d.failed);
  renderMentions(d);
  highlightQuote();
  updateSendButton(d);
  if (follow) scrollToLatest();
}
function editDraft() {
  const d = current.draft;
  d.revision++;
  d.status = '';
  renderComposer();
}
function report(d, message, failed = true) {
  d.failed = failed;
  d.status = message;
  if (current?.draft === d) renderComposer();
}
function fieldEdited() {
  const d = current.draft;
  d.revision++;
  if (d.status) { d.status = ''; renderComposer(); }
  else updateSendButton(d);
}
input.oninput = () => { current.draft.text = input.value; fieldEdited(); };
$('keyboard-id').oninput = e => { current.draft.keyboard = e.target.value; fieldEdited(); };
for (const el of cardFields) {
  el.oninput = () => { current.draft.card[el.dataset.card] = el.value; fieldEdited(); };
}
$('use-md').onchange = e => { current.draft.markdown = e.target.checked; editDraft(); };
$('use-card').onchange = e => { current.draft.useCard = e.target.checked; editDraft(); };
$('more').onclick = () => { current.draft.expanded = !current.draft.expanded; renderComposer(); };
$('send-mode').onchange = e => {
  current.draft.reply = e.target.value === 'reply' ? {} : null;
  editDraft();
};
$('reply-clear').onclick = () => { current.draft.reply = null; editDraft(); };
$('btn-quote-x').onclick = () => { current.draft.quote = null; editDraft(); };
$('btn-img-x').onclick = () => { current.draft.attachment = null; editDraft(); };
$('typing').onclick = async () => {
  if (!current || current.chat.kind !== 'private') return;
  const { chat, draft: d } = current;
  if (d.typing) return;
  d.typing = true;
  $('typing').disabled = true;
  try {
    await request('typing', target(chat), true);
    report(d, '已发送输入中状态', false);
  } catch (e) { report(d, e.hint || '暂时无法发送输入中状态'); }
  finally {
    d.typing = false;
    if (current?.draft === d) $('typing').disabled = false;
  }
};

// 选择器、拖放和粘贴共用校验。始终绑定打开选择器时的草稿。
function attachmentType(file) {
  if (file.type.startsWith('image/') || /\.(png|jpe?g|gif|bmp|webp|avif)$/i.test(file.name)) return 'image';
  if (file.type.startsWith('video/') || /\.(mp4|webm|mkv|mov|avi)$/i.test(file.name)) return 'video';
  if (file.type.startsWith('audio/') || /\.(silk|mp3|wav|flac|ogg|m4a|amr|opus)$/i.test(file.name)) return 'audio';
  return 'file';
}
async function attach(d, files, requested) {
  if (!d || !files?.length) return;
  if (files.length !== 1) return report(d, '每次请选择一个附件');
  const file = files[0];
  if (!file.size || file.size > 5 * 1024 ** 2) return report(d, '附件不能为空，且不能超过 5 MiB');
  const type = requested || attachmentType(file);
  if (type === 'video' && !/\.mp4$/i.test(file.name)) return report(d, '视频仅支持 MP4');
  if (type === 'audio') {
    if (!/\.(mp3|wav|silk|ogg|flac|m4a|amr|opus)$/i.test(file.name)) {
      return report(d, '语音支持 MP3、WAV、SILK、OGG、FLAC、M4A、AMR，发送时自动转为 SILK');
    }
  }
  if (type === 'image' && !/^image\/(jpeg|png)$/i.test(file.type) && !/\.(jpe?g|png)$/i.test(file.name)) {
    return report(d, '图片仅支持 JPG 或 PNG，其他格式可选“文件”发送');
  }
  const item = { type, name: file.name, pending: true,
    label: `${mediaNames.get(type)} · ${file.name} · ${Math.ceil(file.size / 1024)} KiB` };
  d.attachment = item;
  d.revision++;
  report(d, '', false);
  try {
    item.data = await new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(reader.result);
      reader.onerror = reader.onabort = reject;
      reader.readAsDataURL(file);
    });
    if (d.attachment !== item) return;
    item.pending = false;
    if (current?.draft === d) renderComposer();
  } catch {
    if (d.attachment !== item) return;
    d.attachment = null;
    report(d, '附件读取失败，请重新选择');
  }
}
let picker;
function pickAttachment(type) {
  const d = current.draft;
  picker = { d, type };
  const accept = { image: 'image/png,image/jpeg', video: '.mp4', audio: '.mp3,.wav,.silk,.ogg,.flac,.m4a,.amr,.opus' };
  $('file').accept = accept[type] || '';
  $('file').click();
}
$('pick').onclick = () => pickAttachment();
for (const button of document.querySelectorAll('.attachment-options button')) {
  button.onclick = () => pickAttachment(button.dataset.type);
}
$('file').oncancel = () => { picker = null; };
$('file').onchange = e => {
  attach(picker?.d || current?.draft, e.target.files, picker?.type);
  e.target.value = '';
  picker = null;
};
const thread = $('thread');
thread.ondragover = e => {
  if (!e.dataTransfer.types.includes('Files')) return;
  e.preventDefault();
  thread.classList.add('dragging');
};
thread.ondragleave = e => { if (!thread.contains(e.relatedTarget)) thread.classList.remove('dragging'); };
thread.ondrop = e => {
  thread.classList.remove('dragging');
  if (!e.dataTransfer.files.length) return;
  e.preventDefault();
  attach(current?.draft, e.dataTransfer.files);
};
document.addEventListener('paste', e => {
  if (!current || !e.clipboardData?.files.length || e.target.closest('aside')) return;
  e.preventDefault();
  attach(current.draft, e.clipboardData.files);
});
function httpsLink(value) {
  if (!/^https:\/\//i.test(value) || /[\s\\]/.test(value)) return false;
  try {
    const url = new URL(value);
    return !!url.hostname && !url.username && !url.password;
  } catch { return false; }
}
async function send() {
  if (!current) return;
  const { chat, draft: d } = current;
  const { revision, quote, attachment, reply } = d;
  if (d.sending || attachment?.pending || !hasContent(d)) return;
  mentions.close();
  const warning = composeWarning(d);
  if (warning) return updateSendButton(d);
  const body = { ...target(chat), content: d.text.trim(), markdown: d.markdown, ref_id: quote?.ref || '' };
  if (reply) body.reply_seq = reply.seq;
  if (chat.kind === 'group' && d.mentions.size) {
    body.mentions = [...d.mentions.keys()];
    body.markdown = true;
  }
  if (attachment) {
    body.media_b64 = attachment.data;
    body.media_type = attachment.type;
    body.file_name = attachment.name;
  }
  if (d.keyboard.trim() && !/^[A-Za-z0-9_-]{1,128}$/.test(d.keyboard.trim())) {
    d.expanded = true;
    return report(d, '按钮模板 ID 仅支持字母、数字、下划线和短横线，最长 128 位');
  }
  if (d.useCard) {
    if (attachment || body.content || body.mentions) {
      d.expanded = true;
      return report(d, '图文卡片需单独发送，请先清空正文、附件和 @，或取消勾选卡片');
    }
    const card = {};
    for (const { dataset } of cardFields) card[dataset.card] = (d.card[dataset.card] || '').trim();
    if (!card.title || !httpsLink(card.url) || !httpsLink(card.pic_url)) {
      d.expanded = true;
      return report(d, '请填写标题、HTTPS 链接和 HTTPS 配图地址');
    }
    body.card = card;
  }
  if (d.keyboard.trim()) body.keyboard_id = d.keyboard.trim();
  d.sending = true;
  d.status = '';
  renderComposer();
  try {
    const result = await request('send', body, true);
    if (d.revision === revision) {
      d.text = '';
      d.mentions.clear();
      d.reply = null;
      if (d.useCard) { d.card = {}; d.useCard = false; }
      d.keyboard = '';
      if (current?.draft === d) restoreFields(d);
    }
    if (d.quote === quote) d.quote = null;
    if (d.attachment === attachment) d.attachment = null;
    d.failed = false;
    const detail = asText(result.detail).replace(/^(QQ (平台)?已受理|已发送)[， ]*/, '');
    d.status = 'QQ 平台已受理' + (detail ? ` · ${detail}` : '');
    if (current?.draft === d) loadHistory(current);
    loadChats();
  } catch (e) {
    d.failed = true;
    d.status = failureText('发送', e);
  } finally {
    d.sending = false;
    if (current?.draft === d) renderComposer();
  }
}
$('btn-send').onclick = send;
input.onkeydown = e => {
  if (mentions.keydown(e)) return;
  if (!e.isComposing && !e.repeat && (e.ctrlKey || e.metaKey) && e.key === 'Enter') {
    e.preventDefault();
    send();
  }
};

$('search').oninput = renderList;
$('bot').onchange = () => {
  chats = [];
  openChat(null);
  loadChats();
};
for (const tab of document.querySelectorAll('[data-kind]')) {
  tab.onclick = () => {
    kind = tab.dataset.kind;
    for (const el of document.querySelectorAll('[data-kind]')) el.setAttribute('aria-pressed', String(el === tab));
    if (current && kind !== 'all' && current.chat.kind !== kind) openChat(null);
    else renderList();
  };
}
function setReplies(enabled) {
  repliesOnly = enabled;
  $('replies').setAttribute('aria-pressed', String(enabled));
  const c = current?.chat;
  openChat(c && (!enabled || c.last_reply || c.replies) ? c : null);
}
$('replies').onclick = () => setReplies(!repliesOnly);
$('full').onclick = () => setReplies(false);
$('back').onclick = () => openChat(null);
$('btn-history').onclick = () => loadHistory(current);
$('btn-takeover').onclick = () => toggleTakeover();

function poll() {
  if (!connected || document.hidden) return;
  if (!listing) loadChats();
  if (current && !current.loading && !current.around) loadHistory(current);
}
function showVersion() {
  $('sync').textContent = backendVersion ? `v${backendVersion} · 自动同步` : '自动同步';
  if (backendVersion && backendVersion !== '0.9.12') $('list-error').textContent = '当前后台仍在使用旧版，请在插件管理中重载「群聊控制台」。';
}
async function refresh() {
  if (!connected) {
    try {
      if (!bridge) throw new Error('请从 AstrBot 控制台打开此页面');
      await bridge.ready();
      connected = true;
    } catch (error) {
      list.replaceChildren(node('p', 'hint', '连接失败，请从 AstrBot 控制台打开此页面'));
      $('sync').textContent = '连接失败';
      return;
    }
  }
  request('runtime').then(({ data }) => { backendVersion = data.version; showVersion(); }).catch(() => {});
  loadBots();
  loadChats();
}
$('btn-refresh').onclick = refresh;
document.addEventListener('visibilitychange', poll);
setInterval(poll, 5000);
refresh();

function mentionFromDirectory(senderId, displayName) {
  return addMention(current, senderId, displayName);
}

import { setupDirectory } from './directory.js';
// 后续面板可在此接入，在 #composer-actions 挂载按钮。每次操作重新取当前会话。
const pageTools = { request, currentChat: () => current?.chat, mention: mentionFromDirectory };
setupDirectory(pageTools);

import { setupSearch } from './search.js';
const currentChat = () => current?.chat;
async function jumpTo(seq) {
  const view=current;
  if (!view || !Number.isSafeInteger(seq)) return false;
  const version=++view.version;
  view.loading=true;
  try {
    const {data} = await request('history',{...target(view.chat),around:seq,limit:100});
    if (view!==current || view.version!==version || !data.some(x=>x.seq===seq)) return false;
    view.around=seq;
    $('past').hidden=false;
    $('reply-info').hidden=true;
    renderMessages(view,data.slice().reverse());
    view.pinned=false;
    const row=area.querySelector(`[data-seq="${seq}"]`);
    row?.scrollIntoView({block:'center'});
    row?.classList.add('jumped');
    setTimeout(()=>row?.classList.remove('jumped'),1800);
    return !!row;
  } finally { if (view===current && view.version===version) {view.loading=false; $('btn-history').classList.remove('busy');} }
}
$('past').onclick=()=>{ if (current) openChat(current.chat); };
setupSearch({request,currentChat,jump:jumpTo});

import { setupWorkbench } from './workbench.js';
import { setupMaterials } from './materials.js';
setupWorkbench({request,currentChat,jump:jumpTo,refresh:loadChats});
setupMaterials({request,currentChat});

import {setupUploads} from './uploads.js';
setupUploads({request,currentChat,refresh:()=>{loadChats();loadHistory(current);}});

import { setupNotices } from './notices.js';
import { setupKeyboards } from './keyboards.js';
setupNotices({request,currentChat});
setupKeyboards({request,currentChat,refresh:()=>{loadChats();loadHistory(current);}});

// Query counts only on demand. Message bodies are never required for diagnostics.
$('storage-status').onclick = async () => {
  const dialog = node('dialog', 'gc-wb');
  const close = node('button', '', '关闭');
  close.onclick = () => dialog.close();
  const output = node('p', '', '正在读取插件本地存档…');
  dialog.append(close, node('h2', '', '存档状态 · 全部机器人'), output);
  dialog.onclose = () => dialog.remove();
  document.body.append(dialog); dialog.showModal();
  try {
    const {data:s} = await request('stats');
    const count = n => Number(n || 0).toLocaleString('zh-CN');
    const mib = n => (Number(n || 0) / 1048576).toFixed(1);
    output.textContent = `群聊 ${count(s.by_kind.group)} 条 · 私聊 ${count(s.by_kind.private)} 条`;
    dialog.append(node('p','',`接收 ${count(s.by_source.incoming)} · 手动 ${count(s.by_source.manual)} · 自动 ${count(s.by_source.auto)} · 插件直发 ${count(s.by_source.sdk)}`),
      node('h3','',`已存 ${count(s.total)} / ${count(s.message_limit)} 条`),
      node('p','',`媒体 ${mib(s.media_bytes)} / ${mib(s.media_limit)} MiB`),
      node('p','',`待补记 ${count(s.pending)} 条 · 待缓存 ${count(s.media_pending)} 个`),
      node('p','',`每 15 分钟检查一次。会话连续 ${s.idle_hours} 小时无人工互动时，清理已到期的新记录及附件。旧版受保护记录沿用原策略。`),
      node('p','', '仅统计控制台本地存档。待补记为零表示队列已清空，不保证 QQ 已推送所有消息。'));
  } catch { output.textContent='暂时无法读取存档状态，请确认插件已重载。'; }
};
