const labels = {
  overview: '群概况', announces: '群公告', recent: '最近发言', members: '群成员',
  requests: '入群申请', mutes: '禁言规则', blacklist: '黑名单', invites: '机器人受邀',
};
const scopes = { all: '全部消息', only_mention: '仅 @ 机器人', mention_and_context: '@ 机器人及上下文' };
const grants = { remove_member: '移除成员', recall_others_message: '撤回他人消息', at_all_members: '@全体' };
const operations = { approve: '通过申请', decline: '拒绝申请', mute: '禁言', unmute: '解除禁言' };
const lookup = (map, key) => Object.hasOwn(map, key) ? map[key] : '未知';
const flag = (value, yes = '开启', no = '关闭') => value === true ? yes : value === false ? no : '未知';
const states = { unauthorized: '未授权', unavailable: '接口未提供或不可用', failed: '请求失败', unverified: '未通过校验' };
const roles = { admin: '管理员', owner: '群主', member: '普通成员' };

function el(tag, cls = '', text = '') {
  const node = document.createElement(tag);
  node.className = cls;
  node.textContent = text;
  return node;
}

function button(text, action) {
  const node = el('button', 'dir-action', text);
  node.type = 'button';
  node.onclick = action;
  return node;
}

function when(value) {
  if (!value) return '未知';
  const d = new Date(typeof value === 'number' ? value * 1000 : value);
  return Number.isNaN(d.getTime()) ? value : d.toLocaleString();
}

function section(title) {
  const row = el('article', 'dir-row');
  const info = el('div', 'dir-info');
  info.append(el('strong', '', title));
  row.append(info);
  const line = (text, cls = '') => info.append(el('p', cls, text));
  return { row, info, line };
}

function summary(key, data) {
  const group = key === 'info';
  const { row, line } = section(group ? '群基本信息' : '机器人群内状态');
  if (data.status !== 'ok') line(data.message, 'dir-warning');
  const item = data.items[0] || {};
  if (group) {
    if (data.status === 'ok') {
      line(`${item.group_name || '群名未知'} · 人数 ${item.group_member_num ?? '未知'}`);
      line(`群 OpenID  ${item.group_openid || '未知'}`, 'dir-id');
      line(`群主  ${item.owner_openid || '未知'}`, 'dir-id');
      line(`分类  ${item.group_class_text || '—'} · 标签  ${item.group_tags?.join(' / ') || '—'}`);
      line(`简介  ${item.group_finger_memo || '—'}`, 'dir-verification');
    }
  } else {
    line(`角色  ${lookup(roles, item.member_role)} · 入群时间  ${when(item.joined_at)}`);
    line(`机器人 OpenID  ${item.member_openid || '未知'}`, 'dir-id');
    line(`主动消息  ${flag(item.allow_proactive_msg)} · 接收范围  ${lookup(scopes, item.recv_msg_setting)}`);
    line('群主授权', 'dir-caption');
    for (const [key, label] of Object.entries(grants)) {
      line(`${label}  ·  ${flag(item.admin_permissions?.[key], '已授权', '未授权')}`);
    }
  }
  if (data.cached) line('使用近期查询结果（最长 15 秒）');
  return row;
}

function announcement(item) {
  const instruction = item.type === 'instruction';
  const { row, info, line } = section(instruction ? '入群须知' : item.pinned ? '置顶公告' : '群公告');
  line(`${item.publisher_name || '发布者'} · ${item.publisher_openid || '未知'} · ${when(item.publish_time)}`);
  if (item.content) line(item.content, 'dir-verification');
  for (const url of item.images || []) {
    if (!url.startsWith('https://')) continue;
    const image = el('img', 'dir-image');
    image.loading = 'lazy';
    image.referrerPolicy = 'no-referrer';
    image.alt = '公告图片';
    image.src = url;
    info.append(image);
  }
  if (!instruction && item.read_count != null) line(`已读 ${item.read_count} 人`);
  return row;
}

function muteRules(rule, count) {
  const modes = { none: '未开启', always: '始终禁言', schedule: '定时或周期禁言' };
  const { row, line } = section(`全员禁言 · ${lookup(modes, rule.mode)}`);
  for (const r of rule.schedule_rules) {
    line(`${flag(r.enabled, '启用', '停用')} · ${when(r.start_at)} 至 ${when(r.end_at)}`);
  }
  for (const r of rule.recurring_rules) {
    const days = r.weekdays.map(n => '一二三四五六日'[n - 1]).join('、');
    const tomorrow = r.end_time < r.start_time ? '次日 ' : '';
    line(`${flag(r.enabled, '启用', '停用')} · 周${days || '未知'} ${r.start_time || '—'} 至 ${tomorrow}${r.end_time || '—'}（北京时间）`);
  }
  line(`单独禁言的成员 · ${count} 人`, 'dir-caption');
  return row;
}

function describe(item, tab) {
  const info = el('div', 'dir-info');
  const line = (text, cls = '') => info.append(el('p', cls, text));
  const id = item.member_openid || item.user_openid;
  const name = item.username || `未记录昵称 · ${id.slice(-6)}`;
  info.append(el('strong', '', name));
  if (Object.hasOwn(roles, item.member_role)) info.append(el('span', 'dir-role', roles[item.member_role]));
  if (item.bot) info.append(el('span', 'dir-role', '机器人'));
  line(`OpenID  ${id}`, 'dir-id');
  if (item.joined_at) line(`入群于 ${when(item.joined_at)}`);
  if (item.count != null) line(`本地收到 ${item.count} 条` + (item.last_ts ? ` · 最近 ${when(item.last_ts)}` : ''));
  if (typeof item.allow_proactive_msg === 'boolean') line(`主动消息接收 · ${item.allow_proactive_msg ? '开启' : '关闭'}`);
  if (tab === 'blacklist') line(`拉黑时间  ${when(item.banned_at)}`);
  if (tab === 'mutes') line(`解除时间  ${when(item.mute_expire_at)}`);
  if (tab === 'requests') {
    line(item.request_ref ? `申请 ID 尾段  ${item.request_ref}` : '缺少有效申请 ID，仅供查看', 'dir-id');
    const invited = item.apply_source === 'invited';
    const source = invited ? '受邀入群' : item.apply_source === 'self_apply' ? '主动申请' : '来源未知';
    line(source + (item.apply_at ? ` · ${when(item.apply_at)}` : ''));
    if (invited && item.invited_by) line(`邀请人 ${item.invited_by}`);
    if (item.risk_tips) line(`QQ 安全提示 · ${item.risk_tips}`, 'dir-warning');
    if (item.verify_message) line(`验证消息 · ${item.verify_message}`, 'dir-verification');
    for (const qa of item.questions || []) line(`问 · ${qa.question || '—'}\n答 · ${qa.answer || '—'}`, 'dir-verification');
  }
  return info;
}

export function setupDirectory({ request, currentChat, mention }) {
  const history = document.getElementById('btn-history');
  if (!history || document.getElementById('btn-directory')) return;
  const opener = button('资料', open);
  opener.id = 'btn-directory';
  opener.title = '成员与入群申请 / 联系人资料';
  opener.setAttribute('aria-haspopup', 'dialog');
  history.before(opener);

  const dialog = el('dialog', 'directory');
  dialog.setAttribute('aria-labelledby', 'dir-heading');
  const heading = el('h2');
  heading.id = 'dir-heading';
  const sub = el('p', 'dir-sub');
  const title = el('div', 'dir-title');
  title.append(heading, sub);
  const head = el('div', 'dir-head');
  head.append(title, button('刷新', () => load(tab)), button('关闭', () => dialog.close()));
  const tabs = el('div', 'dir-tabs');
  for (const [key, label] of Object.entries(labels)) {
    const choice = button(label, () => load(key));
    choice.dataset.tab = key;
    tabs.append(choice);
  }
  const status = el('div', 'dir-status');
  status.setAttribute('role', 'status');
  const list = el('div', 'dir-list');
  const more = button('加载更多', () => load(tab, next));
  more.classList.add('dir-more');
  const outcome = el('div', 'dir-outcome');
  outcome.setAttribute('role', 'status');
  const confirm = el('dialog', 'directory dir-confirm');
  confirm.setAttribute('aria-label', '确认群管理操作');
  dialog.append(head, tabs, outcome, status, list, more, confirm);
  document.body.append(dialog);
  let scope, tab, next, version = 0, submitting = false;

  function open() {
    const c = currentChat();
    if (!c) return;
    scope = { bot: c.bot, kind: c.kind, chat: c.openid };
    const group = c.kind === 'group';
    heading.textContent = group ? '群资料' : '联系人资料';
    sub.textContent = `${c.name || c.openid} · ${c.bot}`;
    tabs.hidden = !group;
    outcome.textContent = '';
    dialog.showModal();
    load(group ? 'overview' : 'contact');
  }

  function active(token) {
    if (!dialog.open || token !== version) return false;
    const c = currentChat();
    if (!c || c.bot !== scope.bot || c.kind !== scope.kind || c.openid !== scope.chat) {
      if (confirm.open) confirm.close();
      dialog.close();
      return false;
    }
    return true;
  }

  async function query(token, params) {
    if (!active(token)) return;
    try {
      const res = await request('directory', { ...scope, ...params });
      if (!res?.success || !res.data) throw new Error(res?.error || '未取得资料');
      if (active(token)) return res.data;
    } catch (e) {
      if (active(token)) return { status: 'failed', message: e.message || '请检查连接后重试。', items: [] };
    }
  }

  function notice(node, data) {
    const label = states[data.status];
    node.classList.toggle('dir-warning', !!label);
    node.textContent = (label ? `${label} · ` : '') + data.message;
  }

  function review(item, action, token) {
    if (!active(token) || submitting || confirm.open) return;
    const title = operations[action];
    const member = item.member_openid;
    const body = { ...scope, member, action, moderation_token: item.moderation_token };
    confirm.replaceChildren(el('h3', '', `确认${title}？`),
      el('p', '', `机器人  ${scope.bot}`), el('p', '', `群  ${scope.chat}`),
      el('p', '', `目标  ${item.username || '昵称未知'} · ${member}`));
    if (item.request_ref) confirm.append(el('p', '', `申请 ID 尾段  ${item.request_ref}`));
    if (item.risk_tips) confirm.append(el('p', 'dir-warning', item.risk_tips));
    const input = el('input');
    if (action === 'decline' || action === 'mute') {
      const label = el('label', '', action === 'mute' ? '禁言秒数（1 至 2592000，最长 30 天）' : '拒绝理由（选填）');
      if (action === 'mute') Object.assign(input, { type: 'number', min: '1', max: '2592000', step: '1', required: true });
      else input.maxLength = 200;
      label.append(input);
      confirm.append(label);
    }
    const note = el('p', 'dir-warning', '将重新核实管理员身份并提交到 QQ。');
    const controls = el('div', 'dir-actions');
    const cancel = button('取消', () => confirm.close());
    const submit = button(`确认${title}`, async event => {
      if (!event.isTrusted || !confirm.open || !active(token) || submitting) return;
      if (action === 'mute') {
        if (!input.reportValidity()) return;
        body.seconds = input.valueAsNumber;
      }
      if (action === 'decline') body.reject_reason = input.value.trim();
      submitting = submit.disabled = cancel.disabled = input.disabled = true;
      note.textContent = '正在重新核实权限并提交，请勿重复操作…';
      let message, success = false;
      try {
        const result = await request('moderate', { ...body, confirmed: true }, true);
        success = result?.success === true;
        message = success ? result.message || 'QQ 已受理' : '未确认操作结果，请核实列表。';
      } catch (error) {
        message = error.hint || '未确认操作结果，请刷新核实，勿重复提交。';
      } finally {
        submitting = false;
        confirm.close();
      }
      if (!active(token)) return;
      load(success && action === 'mute' ? 'mutes' : tab);
      outcome.classList.toggle('dir-warning', !success);
      outcome.textContent = message;
    });
    controls.append(cancel, submit);
    confirm.append(note, controls);
    confirm.oncancel = event => { if (submitting) event.preventDefault(); };
    confirm.showModal();
    cancel.focus();
  }

  function card(item, token) {
    const row = el('article', 'dir-row');
    const info = describe(item, tab);
    row.append(info);
    const actions = el('div', 'dir-actions');
    if (item.moderation_token) {
      const options = { requests: ['approve', 'decline'], members: ['mute'], mutes: ['unmute'] };
      for (const action of options[tab] || []) {
        const choice = button(operations[action], event => {
          if (event.isTrusted) review(item, action, token);
        });
        if (action === 'mute') choice.classList.add('dir-mute');
        actions.append(choice);
      }
      row.append(actions);
    }
    if (tab !== 'members' && tab !== 'recent') return row;
    const member = item.member_openid;
    const detail = el('div', 'dir-detail');
    detail.setAttribute('role', 'status');
    const profile = button('资料', async () => {
      profile.disabled = true;
      detail.textContent = '正在查询群成员资料…';
      const data = await query(token, { tab: 'member', member });
      profile.disabled = false;
      if (!data) return;
      if (data.status !== 'ok') return notice(detail, data);
      const fresh = data.items[0];
      if (fresh.member_role !== 'member' || fresh.bot !== false) {
        actions.querySelector('.dir-mute')?.remove();
      }
      Object.assign(item, fresh);
      info.replaceChildren(...describe(item, tab).childNodes);
      detail.textContent = '';
    });
    const at = button('@ 提及', async () => {
      at.disabled = true;
      const data = await query(token, { tab: 'check', member });
      at.disabled = false;
      if (!data) return;
      if (!data.allowed) return notice(detail, data);
      dialog.close();
      mention(member, item.username || member);
    });
    actions.append(profile, at);
    row.append(actions, detail);
    return row;
  }

  async function load(key, cursor = '') {
    if (!active(version)) return;
    if (key !== tab) outcome.textContent = '';
    tab = key;
    if (!cursor) {
      version++;
      list.replaceChildren();
      list.scrollTop = 0;
      for (const b of tabs.children) b.setAttribute('aria-pressed', String(b.dataset.tab === key));
    }
    const token = version;
    more.hidden = true;
    notice(status, { status: 'ok', message: '正在读取…' });
    if (key === 'overview') {
      const keys = ['info', 'bot_state'];
      const parts = await Promise.all(keys.map(tab => query(token, { tab })));
      if (!active(token)) return;
      status.textContent = '权限以 QQ 返回为准。未知时仍可查看最近发言和本地历史。';
      keys.forEach((key, i) => list.append(summary(key, parts[i])));
      return;
    }
    const manage = ['requests', 'members', 'mutes'].includes(key);
    const [data, state] = await Promise.all([
      query(token, { tab, cursor }),
      manage ? query(token, { tab: 'bot_state' }) : null,
    ]);
    if (!data || !active(token)) return;
    notice(status, data);
    if (manage && data.items.some(item => item.moderation_token)) {
      const robot = state?.items[0];
      const admin = robot?.member_openid && ['admin', 'owner'].includes(robot.member_role);
      if (!admin) status.textContent += ' 未核实机器人管理员身份，仅供查看。';
      for (const item of data.items) {
        if (!admin || item.member_openid === robot.member_openid) delete item.moderation_token;
      }
    }
    if (data.status === 'empty') {
      const empty = { recent: '本地暂无发言成员', members: 'QQ 返回了空成员列表', requests: '暂无待处理的入群申请', announces: '暂无公告或入群须知', blacklist: '暂无黑名单记录' };
      list.append(el('p', 'dir-empty', cursor ? '已到末页' : empty[key]));
    }
    if (data.global_rule) list.append(muteRules(data.global_rule, data.items.length));
    for (const item of data.items) list.append(key === 'announces' ? announcement(item) : card(item, token));
    next = data.next_cursor || (states[data.status] && cursor);
    more.hidden = !next;
    more.textContent = next && next === cursor ? '重试本页' : '加载更多';
  }
}
