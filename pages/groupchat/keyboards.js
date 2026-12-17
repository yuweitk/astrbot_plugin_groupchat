const domain = /^https:\/\/((?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63})(?::443)?(?:[/?#].*)?$/i;
const unsafe = /[\s\\<>"`]|%(?![0-9a-f]{2})|%(?:0[0-9a-f]|1[0-9a-f]|7f|5c)/i;
const controls = /[\p{Cc}\p{Cf}\p{Cs}\p{Zl}\p{Zp}]/u;

function validLink(value) {
  const host = domain.exec(value)?.[1];
  return host && host.length <= 253 && value.length <= 2048 && !unsafe.test(value) &&
    !/\.(localhost|local|internal|lan|home\.arpa)$/i.test(host);
}

function node(tag, text = '', cls = '') {
  const el = document.createElement(tag);
  el.className = cls;
  el.textContent = text;
  return el;
}

function button(text, click, cls) {
  const el = node('button', text, cls);
  el.type = 'button';
  el.onclick = click;
  return el;
}

function field(tag, label, options) {
  const el = node(tag);
  el.setAttribute('aria-label', label);
  if (options) {
    for (const [value, text] of options) el.append(new Option(text, value));
  } else el.placeholder = label;
  return el;
}

function newButton() {
  return {
    label: field('input', '按钮文字（最多 10 字）'),
    style: field('select', '按钮样式', [[1, '蓝框'], [0, '灰框'], [3, '红字'], [4, '蓝底']]),
    type: field('select', '点击行为', [[2, '插入指令'], [0, 'HTTPS 链接']]),
    data: field('input', '指令内容，如 /帮助'),
  };
}

export function setupKeyboards({ request, currentChat, refresh }) {
  const slot = document.querySelector('#extensions');
  if (!slot || slot.querySelector('.kb-open')) return;
  slot.append(button('自定义按钮', open, 'kb-open'));

  function open() {
    const { bot, kind, openid, name } = currentChat() || {};
    const dialog = node('dialog', '', 'kb-dialog');
    dialog.setAttribute('aria-label', '自定义按钮');
    const close = button('关闭', () => dialog.close());
    const header = node('div', '', 'kb-bar');
    header.append(node('strong', '自定义按钮'), close);
    dialog.append(header);
    dialog.onclose = () => dialog.remove();
    document.body.append(dialog);
    if (!bot || !openid || !['group', 'private'].includes(kind)) {
      dialog.append(node('p', '请先选择群聊或单聊。'));
      dialog.showModal();
      return;
    }
    const target = `${kind === 'group' ? '群聊' : '单聊'} · ${name || ''} (${openid}) · 机器人 ${bot}`;
    const rows = [[newButton()]];
    const editor = node('section');
    const content = field('textarea', 'Markdown 正文');
    content.rows = 3;
    const layout = node('div');
    const add = button('＋ 添加一行', () => { rows.push([newButton()]); render(); });
    editor.append(content, layout, add);
    const preview = node('section', '', 'kb-preview');
    const status = node('p', '', 'kb-status');
    status.setAttribute('role', 'status');
    const footer = node('div', '', 'kb-bar');
    const review = button('核对消息', reviewMessage, 'kb-primary');
    const back = button('返回编辑', () => edit());
    const send = button('确认发送', submit, 'kb-primary');
    footer.append(status, review, back, send);
    dialog.append(node('p', target, 'kb-target'), editor, preview, footer);
    let pending = null;
    let busy = false;
    dialog.oncancel = event => { if (busy) event.preventDefault(); };
    editor.oninput = update;
    editor.onchange = update;
    render();
    edit();
    dialog.showModal();
    content.focus();

    function render() {
      layout.replaceChildren();
      rows.forEach((row, i) => {
        const box = node('fieldset');
        box.append(node('legend', `第 ${i + 1} 行`));
        row.forEach((item, j) => {
          const line = node('div', '', 'kb-item');
          const remove = button('移除', () => {
            row.splice(j, 1);
            if (!row.length) rows.splice(i, 1);
            render();
          });
          remove.disabled = rows.length === 1 && row.length === 1;
          item.type.onchange = () => {
            item.data.value = '';
            item.data.placeholder = item.type.value === '0' ? 'https://example.com' : '指令内容，如 /帮助';
            item.data.setAttribute('aria-label', item.data.placeholder);
          };
          line.append(item.label, item.style, item.type, item.data, remove);
          box.append(line);
        });
        const more = button('＋ 同行按钮', () => { row.push(newButton()); render(); });
        more.disabled = row.length >= 5;
        box.append(more);
        layout.append(box);
      });
      add.disabled = rows.length >= 5;
      update();
    }

    // Only text nodes in the preview. No navigation, markdown execution or resource loads.
    function update() {
      const text = content.value.trim();
      let error = '';
      if (!text || [...text].length > 4000) error = '请填写 1–4000 字的正文';
      else if (/<\s*(?:qqbot-|@)/i.test(text)) error = '正文不能包含原始 QQ 标签';
      preview.replaceChildren(node('strong', '预览 · Markdown 原文'), node('p', text || '消息正文', 'kb-text'));
      const details = node('div', '', 'kb-details');
      const result = rows.map((row, i) => {
        const strip = node('div', '', 'kb-strip');
        preview.append(strip);
        const buttons = row.map((item, j) => {
          const label = item.label.value.trim();
          const style = Number(item.style.value);
          const type = Number(item.type.value);
          const data = item.data.value.trim();
          const pos = `第 ${i + 1} 行第 ${j + 1} 个按钮`;
          if (!label || [...label].length > 10 || controls.test(label)) error ||= `${pos}需填写 1–10 字`;
          if (!data || controls.test(data) || (type === 0 ? !validLink(data) : /[<>]/.test(data) || [...data].length > 256)) {
            error ||= `${pos}需填写${type === 0 ? '有效的 HTTPS 域名链接' : '1–256 字的单行指令，不能包含尖括号'}`;
          }
          strip.append(node('span', label || '按钮', `kb-style-${style}`));
          details.append(node('p', `${i + 1}.${j + 1} ${label} · ${type === 0 ? '打开链接' : '仅插入'} → ${data}`));
          const action = { type, data, permission: { type: 2 } };
          if (type === 2) action.enter = false;
          return { id: `btn_${i + 1}_${j + 1}`, render_data: { label, style }, action };
        });
        return { buttons };
      });
      preview.append(details);
      status.textContent = error;
      review.disabled = !!error;
      if (!error) return { bot, kind, chat: openid, content: text, keyboard_content: { rows: result }, markdown: true };
    }

    function edit(message) {
      pending = null;
      editor.hidden = review.hidden = false;
      back.hidden = send.hidden = true;
      update();
      if (message) status.textContent = message;
    }

    function sameChat() {
      const chat = currentChat();
      return chat?.bot === bot && chat.kind === kind && chat.openid === openid;
    }

    function reviewMessage() {
      if (busy || pending) return;
      if (!sameChat()) return edit('会话已变化，请关闭后重新打开。');
      pending = update();
      if (!pending) return;
      editor.hidden = review.hidden = true;
      back.hidden = send.hidden = false;
      status.textContent = '请核对收件人、正文和每个按钮的操作。';
      back.focus();
    }

    async function submit() {
      if (busy || !pending) return;
      if (!sameChat()) return edit('会话已变化，未发送。请关闭后重新打开。');
      busy = close.disabled = back.disabled = send.disabled = true;
      status.textContent = '发送中…';
      try {
        await request('send', pending, true);
      } catch (error) {
        busy = close.disabled = back.disabled = send.disabled = false;
        edit(error?.hint && !error.unknown ? `发送失败 · ${error.hint}` : '发送结果未知，请先核对 QQ 会话，避免重复发送。');
        return;
      }
      pending = null;
      busy = close.disabled = false;
      back.hidden = send.hidden = true;
      status.textContent = '消息已受理';
      try { await refresh?.(); } catch { status.textContent = '消息已受理，会话刷新失败。'; }
    }
  }
}
