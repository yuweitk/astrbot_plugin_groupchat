function element(tag, text = '') {
  const node = document.createElement(tag);
  node.textContent = text;
  if (tag === 'button') node.type = 'button';
  return node;
}

export function setupNotices({ request, currentChat }) {
  const extensions = document.getElementById('extensions');
  if (!extensions || document.getElementById('gc-notices')) return;
  const opener = element('button', '系统通知');
  opener.setAttribute('aria-haspopup', 'dialog');
  extensions.append(opener);
  const dialog = element('dialog');
  dialog.id = 'gc-notices';
  dialog.setAttribute('aria-labelledby', 'gc-notices-title');
  const title = element('h2', '系统通知');
  title.id = 'gc-notices-title';
  const refresh = element('button', '刷新记录');
  const close = element('button', '关闭');
  const bar = element('div');
  bar.append(title, refresh, close);
  const coverage = element('p', '仅在手动打开或刷新群资料时对比机器人角色、管理员权限、主动消息及接收范围。入群申请仅比较单页完整列表，不推断审批结果。');
  const hint = element('p', '首次查询建立基线。这里显示最近 72 小时内发现的变化，最多 100 条。时间为发现时间，刷新记录只读取本地数据，无实时推送。');
  const status = element('p');
  status.setAttribute('role', 'status');
  const list = element('ol');
  dialog.append(bar, coverage, hint, status, list);
  document.body.append(dialog);

  let version = 0;
  async function load() {
    const ticket = ++version;
    list.replaceChildren();
    const { bot, kind, openid } = currentChat() || {};
    refresh.hidden = kind !== 'group';
    if (kind !== 'group' || !bot || !openid) {
      status.textContent = '请选择群聊查看群资料变化。';
      return;
    }
    function active() {
      if (!dialog.open || ticket !== version) return false;
      const chat = currentChat();
      if (chat?.bot === bot && chat.kind === kind && chat.openid === openid) return true;
      dialog.close();
      return false;
    }
    status.textContent = '正在读取本群记录…';
    try {
      const { data } = await request('notices', { bot, kind, chat: openid });
      if (!active()) return;
      if (!Array.isArray(data)) throw new Error();
      status.textContent = data.length ? `本群近期变化 · ${data.length} 条` : '暂无变化记录。可打开群概况或入群申请，更新对应快照。';
      for (const item of data) {
        const row = element('li');
        const time = element('time', new Date(item.ts * 1000).toLocaleString());
        row.append(element('strong', item.label), time, element('div', item.message));
        list.append(row);
      }
    } catch {
      if (active()) status.textContent = '读取通知失败，请确认会话仍存在后重试。';
    }
  }
  opener.onclick = () => { dialog.showModal(); load(); };
  refresh.onclick = load;
  close.onclick = () => dialog.close();
  dialog.onclose = () => {
    if (dialog.open) return;
    version++;
    list.replaceChildren();
  };
}
