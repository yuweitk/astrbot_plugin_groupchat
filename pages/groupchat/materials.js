const formats = { png: 'image/png', jpg: 'image/jpeg', jpeg: 'image/jpeg', gif: 'image/gif', webp: 'image/webp' };
const reference = /^qqbot-media:\/\/image\/v1\/[a-zA-Z0-9._~-]{1,4096}={0,2}$/;
const preview = /^https:\/\/[a-z0-9-]{1,63}\.cos\.[a-z0-9-]{1,63}\.myqcloud\.com\/[^\s\\#\x00-\x1f\x7f]+$/;

function element(tag, text = '', cls = '') {
  const node = document.createElement(tag);
  node.className = cls;
  node.textContent = text;
  return node;
}

function button(text, click, cls = '') {
  const node = element('button', text, cls);
  node.type = 'button';
  node.onclick = click;
  return node;
}

function encode(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result.split(',')[1]);
    reader.onerror = reader.onabort = () => reject(new Error('无法读取图片'));
    reader.readAsDataURL(file);
  });
}

export function setupMaterials({ request, currentChat }) {
  const slot = document.querySelector('#extensions');
  const input = document.querySelector('#input');
  if (!slot || !input || slot.querySelector('.materials-open')) return;
  slot.append(button('素材库', open, 'materials-open'));

  function open() {
    const { bot, kind, openid } = currentChat() || {};
    const dialog = element('dialog', '', 'materials-dialog');
    dialog.setAttribute('aria-label', '机器人素材库');
    const head = element('div', '', 'materials-bar');
    const quota = element('span');
    head.append(element('strong', `素材库 · ${bot || '未选择机器人'}`), quota, button('关闭', () => dialog.close()));
    const status = element('p');
    status.setAttribute('role', 'status');
    const file = element('input');
    file.type = 'file';
    file.accept = '.png,.jpg,.jpeg,.gif,.webp';
    file.hidden = true;
    const upload = button('上传图片', () => file.click(), 'materials-primary');
    const controls = element('fieldset');
    const grid = element('div', '', 'materials-grid');
    const more = button('加载更多', () => run('加载中…', () => load(next)));
    more.hidden = true;
    const bar = element('div', '', 'materials-bar');
    bar.append(upload, file, button('刷新', () => run('刷新中…', () => load())));
    controls.append(bar, grid, more);
    dialog.append(head, element('p', 'PNG、JPEG、GIF、WebP，单张 ≤ 10 MB。最后一次消息引用后 90 天失效。'), status, controls);
    document.body.append(dialog);
    dialog.onclose = () => dialog.remove();
    dialog.showModal();
    let next = '';
    const seen = new Set();

    function active() {
      const chat = currentChat();
      if (!dialog.open) return false;
      if (bot && chat?.bot === bot && chat.kind === kind && chat.openid === openid) return true;
      grid.replaceChildren();
      controls.hidden = true;
      status.textContent = bot ? '会话已切换，请重新打开素材库。' : '请先选择会话。';
      return false;
    }

    async function run(message, work) {
      if (!active() || controls.disabled) return;
      controls.disabled = true;
      status.textContent = message;
      try {
        await work();
      } catch (err) {
        if (active()) status.textContent = err.hint || err.message || '请求失败，请刷新核对。';
      } finally {
        controls.disabled = false;
      }
    }

    async function load(cursor = '', notice = '') {
      const response = await request('materials', cursor ? { bot, cursor } : { bot });
      if (!active()) return;
      const data = response.data ?? response;
      if (data.bot !== bot || !Array.isArray(data.images)) throw new Error('素材列表与当前机器人不匹配');
      if (!cursor) {
        seen.clear();
        grid.replaceChildren();
        grid.scrollTop = 0;
      }
      for (const image of data.images) {
        if (!seen.has(image.image_id)) grid.append(card(image, cursor));
        seen.add(image.image_id);
      }
      quota.textContent = `${data.total} / 100 张`;
      upload.disabled = data.total >= 100;
      next = data.next_cursor;
      more.hidden = !next || next === cursor;
      status.textContent = notice || (seen.size ? '插入后可继续编辑，图片不会自动发送。' : '暂无素材，上传一张图片试试。');
    }

    async function write(body, notice) {
      const response = await request('material', { bot, ...body }, true);
      if (!active()) return;
      if ((response.data ?? response).bot !== bot) throw new Error('机器人不匹配，请刷新核对。');
      grid.replaceChildren();
      more.hidden = true;
      await load('', notice);
    }

    file.onchange = () => {
      const item = file.files[0];
      file.value = '';
      if (!item) return;
      run('正在上传图片…', async () => {
        const mime = formats[item.name.split('.').pop().toLowerCase()];
        if (!mime || (item.type && item.type !== mime)) throw new Error('请检查图片类型和扩展名。');
        if (!item.size || item.size > 10 * 1024 * 1024) throw new Error('请选择非空且不超过 10 MB 的图片。');
        const base64 = await encode(item);
        if (active()) await write({ action: 'upload', file_name: item.name, content_type: mime, base64 }, '上传成功，可插入草稿。');
      });
    };

    function card(image, cursor) {
      const row = element('article');
      const name = image.file_name || image.image_id;
      const img = element('img');
      img.alt = '预览暂不可用';
      img.loading = 'lazy';
      img.referrerPolicy = 'no-referrer';
      if (preview.test(image.preview_url)) img.src = image.preview_url;
      const label = element('strong', name);
      label.title = name;
      row.append(img, label);
      if (image.expires_at) row.append(element('small', `${new Date(image.expires_at * 1000).toLocaleDateString()} 到期`));
      const actions = element('div', '', 'materials-bar');
      const expired = () => image.expires_at && image.expires_at * 1000 <= Date.now();
      const insert = button('插入', () => {
        if (!active()) return;
        if (expired()) { status.textContent = '图片已过期，请刷新。'; return; }
        const markdown = document.querySelector('#use-md');
        if (markdown && !markdown.checked) {
          markdown.checked = true;
          markdown.dispatchEvent(new Event('change', { bubbles: true }));
        }
        input.setRangeText(`![图片](${image.url})`, input.selectionStart, input.selectionEnd, 'end');
        input.dispatchEvent(new Event('input', { bubbles: true }));
        dialog.close();
        input.focus();
      }, 'materials-primary');
      insert.disabled = !reference.test(image.url) || !!expired();
      const remove = button('删除', () => {
        if (!active()) return;
        actions.replaceChildren(element('small', '删除后引用立即失效，已发消息不受影响。'),
          button('取消', () => actions.replaceChildren(insert, remove)),
          button('确认删除', () => run('正在删除…', () => write({
            action: 'delete', image_id: image.image_id, cursor, confirm: true,
          }, '素材已删除。')), 'materials-danger'));
      }, 'materials-danger');
      actions.append(insert, remove);
      row.append(actions);
      return row;
    }
    run('加载中…', () => load());
  }
}
