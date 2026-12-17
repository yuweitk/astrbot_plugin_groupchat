const mediaNames = { image: '图片', audio: '语音', video: '视频', file: '文件' };

function el(tag, cls, text) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text != null) node.textContent = text;
  return node;
}

function button(text, action) {
  const node = el('button', '', text);
  node.type = 'button';
  node.onclick = action;
  return node;
}

function field(label, type, placeholder) {
  const control = el(type === 'select' ? 'select' : 'input');
  if (type !== 'select') control.type = type;
  if (placeholder) control.placeholder = placeholder;
  const wrapper = el('label', '', label);
  wrapper.append(control);
  return { wrapper, control };
}

// Exclusive end is the next local midnight, including on a DST transition.
function midnight(value, tomorrow = false) {
  const date = new Date(`${value}T00:00:00`);
  if (tomorrow) date.setDate(date.getDate() + 1);
  return Math.max(0, Math.floor(date.getTime() / 1000));
}

function resultButton(item, open) {
  const row = button('', () => open(item.seq));
  row.className = 'gc-search-hit';
  row.title = '定位到聊天记录';
  const meta = el('span', 'gc-search-meta');
  const author = item.self ? '机器人' : item.name || item.sender || '未知成员';
  meta.append(el('bdi', '', author), el('time', '', new Date(item.ts * 1000).toLocaleString()));
  const tags = item.media.map(key => mediaNames[key]).filter(Boolean).join(' · ');
  if (tags) meta.append(el('span', 'gc-search-tags', tags));
  row.append(meta, el('span', 'gc-search-text', item.text || (tags ? '查看上下文' : '[消息]')));
  return row;
}

export function setupSearch({ request, currentChat, jump }) {
  const anchor = document.getElementById('btn-history');
  if (!anchor || document.getElementById('btn-history-search')) return;
  const opener = button('', show);
  opener.id = 'btn-history-search';
  opener.className = 'icon';
  opener.title = '搜索聊天记录';
  opener.setAttribute('aria-label', opener.title);
  opener.setAttribute('aria-haspopup', 'dialog');
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  const path = document.createElementNS(svg.namespaceURI, 'path');
  svg.setAttribute('viewBox', '0 0 24 24');
  path.setAttribute('d', 'M17 10a7 7 0 1 1-14 0a7 7 0 0 1 14 0M15 15l6 6');
  svg.append(path);
  opener.append(svg);
  anchor.before(opener);

  const dialog = el('dialog', 'gc-search');
  dialog.setAttribute('aria-label', opener.title);
  const head = el('div', 'gc-search-bar');
  head.append(el('h2', '', '搜索聊天记录'), button('关闭', () => dialog.close()));
  const form = el('form');
  form.autocomplete = 'off';
  const keyword = field('关键词', 'search', '搜索本会话正文');
  keyword.control.maxLength = 128;
  keyword.control.autofocus = true;
  const member = field('成员', 'text', '昵称或完整 OpenID');
  member.control.maxLength = 150;
  const media = field('媒体', 'select');
  for (const [value, label] of Object.entries({ '': '不限', any: '含媒体', ...mediaNames })) {
    media.control.add(new Option(label, value));
  }
  const start = field('开始日期', 'date');
  const end = field('结束日期（含）', 'date');
  for (const { control } of [start, end]) {
    control.min = '1970-01-01';
    control.max = '9999-12-30';
  }
  const submit = el('button', 'gc-search-submit', '搜索');
  submit.type = 'submit';
  const actions = el('div', 'gc-search-bar');
  actions.append(button('重置', () => { form.reset(); load(0); }), submit);
  form.append(keyword.wrapper, member.wrapper, media.wrapper, start.wrapper, end.wrapper, actions);
  const status = el('p', 'gc-search-status');
  status.setAttribute('role', 'status');
  const list = el('div', 'gc-search-list');
  const pager = el('div', 'gc-search-bar');
  const prev = button('上一页', () => load(page - 1));
  const next = button('下一页', () => load(page + 1));
  pager.append(prev, next);
  dialog.append(head, form, status, list, pager);
  document.body.append(dialog);

  let scope, version = 0, page = 0, cursors = [], watcher;
  function active() {
    if (!dialog.open) return false;
    const chat = currentChat();
    if (chat && chat.bot === scope.bot && chat.kind === scope.kind && chat.openid === scope.chat) return true;
    dialog.close();
    return false;
  }

  function show() {
    const chat = currentChat();
    if (!chat || dialog.open) return;
    scope = { bot: chat.bot, kind: chat.kind, chat: chat.openid };
    form.reset();
    dialog.showModal();
    clearInterval(watcher);
    watcher = setInterval(active, 200);
    load(0);
  }

  function clear() {
    version++;
    list.replaceChildren();
    pager.hidden = true;
    submit.disabled = false;
    status.textContent = '点击搜索或按回车应用筛选';
  }
  dialog.onclose = () => {
    if (dialog.open) return; // A queued close event may outlive the previous search.
    clearInterval(watcher);
    clear();
    form.reset();
  };
  form.oninput = clear;
  form.onsubmit = event => {
    event.preventDefault();
    load(0);
  };

  async function locate(seq) {
    if (!active()) return;
    const token = version;
    try {
      const found = await jump(seq);
      if (token !== version || !active()) return;
      if (found === false) status.textContent = '消息可能已过期或撤回，请重新搜索';
      else dialog.close();
    } catch {
      if (token === version && active()) status.textContent = '无法定位，消息可能已过期或撤回，请重新搜索';
    }
  }

  async function load(index) {
    if (!active()) return;
    const args = { ...scope, q: keyword.control.value.trim(), member: member.control.value.trim(), media: media.control.value };
    if (start.control.value) args.start = midnight(start.control.value);
    if (end.control.value) args.end = midnight(end.control.value, true);
    if (index) args.cursor = cursors[index];
    clear();
    if (args.start != null && args.end != null && args.start >= args.end) {
      status.textContent = '结束日期不能早于开始日期';
      return;
    }
    const token = version;
    submit.disabled = true;
    status.textContent = '正在搜索本地记录…';
    try {
      const response = await request('search', args);
      if (token !== version || !active()) return;
      const { items, next_cursor: cursor } = response.data ?? response;
      list.replaceChildren(...items.map(item => resultButton(item, locate)));
      list.scrollTop = 0;
      page = index;
      cursors.length = index + 1;
      cursors.push(cursor);
      prev.disabled = page === 0;
      next.disabled = !cursor;
      pager.hidden = !page && !cursor;
      status.textContent = items.length
        ? `第 ${page + 1} 页 · ${items.length} 条本地记录 · 点击查看上下文`
        : '本地没有符合条件的记录';
    } catch {
      if (token === version && active()) status.textContent = '搜索失败，请稍后重试';
    } finally {
      if (token === version) submit.disabled = false;
    }
  }
}
