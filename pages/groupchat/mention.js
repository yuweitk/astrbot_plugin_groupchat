export const validMember = id => typeof id === 'string' && /^[a-zA-Z0-9_-]{1,128}$/.test(id) && !/^(all|everyone|0)$/i.test(id);

// 本群窗口即时展示，两个目录独立翻页。搜索词只用于本地过滤，不发往平台。
export function setupMentions({ $, node, request, target, currentView, addMention }) {
  const input = $('input');
  const menu = $('mention-menu');
  const list = $('mention-list');
  const pages = $('mention-pages');
  let source, token, choices = [], selected = 0, limit = 30;

  function close() {
    menu.hidden = true;
    input.removeAttribute('aria-activedescendant');
    token = null;
  }
  function query() {
    const end = input.selectionStart;
    if (end !== input.selectionEnd) return;
    const match = /(?:^|[^a-zA-Z0-9_.+@-])@([^@\s]{0,64})$/u.exec(input.value.slice(0, end));
    if (match) return { start: end - match[1].length - 1, end, text: match[1] };
  }
  function choose(item) {
    const now = query();
    if (!token || !now || now.start !== token.start || now.text !== token.text || currentView() !== source.view) return close();
    if (!addMention(source.view, item.id, item.name)) return close();
    // 只有明确选择时才移除查询串。正文永远不参与构造 mentions。
    input.setRangeText('', now.start, now.end, 'end');
    source.view.draft.text = input.value;
    close();
    input.focus();
  }
  function highlight(scroll) {
    for (const [i, el] of [...list.children].entries()) el.setAttribute('aria-selected', String(i === selected));
    const active = list.children[selected];
    if (!active) return input.removeAttribute('aria-activedescendant');
    input.setAttribute('aria-activedescendant', active.id);
    if (scroll) active.scrollIntoView({ block: 'nearest' });
  }
  function render() {
    if (!token || source.view !== currentView()) return;
    const { view, recent, members } = source;
    const people = new Map();
    function collect(row, local) {
      const id = row.member_openid || row.sender;
      if (!validMember(id) || view.draft.mentions.has(id)) return;
      const names = [row.card, row.group_card, row.member_card, row.nick, row.nickname, row.username, row.name]
        .filter(v => typeof v === 'string' && v.trim() && v !== id);
      if (!people.has(id)) people.set(id, { id, names: new Set(), local });
      const person = people.get(id);
      for (const name of names) person.names.add(name);
      if (!local) person.member = true;
    }
    for (const m of [...view.rows].reverse()) {
      if (!m.self && !m.recalled && (!m.source || m.source === 'incoming')) collect(m, true);
    }
    for (const row of recent.items) collect(row, true);
    for (const row of members.items) collect(row, false);
    const previous = choices[selected]?.id;
    const term = token.text.toLowerCase();
    const matches = [...people.values()].filter(p => [p.id, ...p.names].some(n => n.toLowerCase().includes(term)));
    choices = matches.slice(0, limit);
    selected = Math.max(0, choices.findIndex(p => p.id === previous));
    list.replaceChildren(...choices.map((person, i) => {
      const names = [...person.names];
      person.name = names[0] || `群成员 · ${person.id.slice(-6)}`;
      const option = node('button', 'mention-option');
      option.id = `mention-${i}`;
      option.tabIndex = -1;
      option.setAttribute('role', 'option');
      option.title = [...names, person.id].join(' · ');
      option.append(node('span', '', names.slice(0, 2).join(' / ') || person.name),
        node('small', '', `${person.local ? '最近发言' : ''}${person.member ? ' 群成员' : ''} · ${person.id.slice(-6)}`));
      option.onclick = () => choose(person);
      return option;
    }));
    highlight(false);
    const hint = matches.length ? '↑ ↓ 选择 · 回车确认 · Esc 关闭' : '没有匹配成员';
    const state = members.error || (members.busy || recent.busy ? '正在查询…' : '');
    $('mention-info').textContent = [hint, state].filter(Boolean).join(' · ');
    pages.replaceChildren();
    function more(label, action) {
      const button = node('button', '', label);
      button.onclick = () => { action(); input.focus(); };
      pages.append(button);
    }
    if (matches.length > limit) more('更多匹配', () => { limit += 30; render(); });
    for (const page of [recent, members]) {
      if (page.cursor && !page.busy) more(page === recent ? '更多最近发言' : '更多群成员', () => load(source, page));
    }
  }
  async function load(cache, page) {
    page.busy = true;
    render();
    try {
      const { data } = await request('directory', { ...target(cache.view.chat), tab: page.tab, cursor: page.cursor });
      if (!Array.isArray(data?.items) || !['ok', 'empty'].includes(data.status)) throw new Error();
      page.items.push(...data.items);
      page.cursor = data.next_cursor && data.next_cursor !== page.cursor ? data.next_cursor : '';
    } catch {
      page.error = '群成员列表不可用，可选最近发言者';
    } finally {
      page.busy = false;
      if (cache === source) render();
    }
  }
  function update(e) {
    const view = currentView();
    const next = query();
    if (!next || view?.chat.kind !== 'group' || e.isComposing || ['insertFromPaste', 'insertFromDrop'].includes(e.inputType)) return close();
    token = next;
    choices = [];
    limit = 30;
    list.scrollTop = 0;
    menu.hidden = false;
    if (source?.view !== view || Date.now() - source.created > 240000) {
      const page = tab => ({ tab, cursor: '', items: [] });
      source = { view, created: Date.now(), recent: page('recent'), members: page('members') };
      load(source, source.recent);
      load(source, source.members);
    } else render();
  }
  function keydown(e) {
    if (!token || e.isComposing || e.keyCode === 229) return false;
    if (e.key === 'Escape') close();
    else if (e.ctrlKey || e.metaKey || e.shiftKey || e.altKey || !choices.length) return false;
    else if (e.key === 'Enter') choose(choices[selected]);
    else if (['ArrowUp', 'ArrowDown'].includes(e.key)) {
      selected = (selected + (e.key === 'ArrowUp' ? -1 : 1) + choices.length) % choices.length;
      highlight(true);
    } else return false;
    e.preventDefault();
    return true;
  }
  $('mention-close').onclick = close;
  menu.onmousedown = e => e.preventDefault();
  document.addEventListener('pointerdown', e => { if (!menu.contains(e.target)) close(); });
  input.addEventListener('input', update);
  input.addEventListener('selectionchange', () => {
    if (token && (input.selectionStart !== token.end || input.selectionEnd !== token.end)) close();
  });
  input.addEventListener('compositionend', update);
  input.addEventListener('blur', e => { if (!menu.contains(e.relatedTarget)) close(); });
  return { close, keydown, refresh: render };
}
