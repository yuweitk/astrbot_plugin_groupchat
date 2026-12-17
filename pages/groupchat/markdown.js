// Minimal, allocation-safe Markdown renderer. Raw HTML is never emitted.
// Supported: headings, bold/italic/strike, inline code, code fence, lists,
// blockquote, table, hr, links, images with optional QQ size hints.

const ESCAPE = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ESCAPE[c]);
const SAFE_LINK = /^https?:\/\/[^\s<>"'\\]+$/i;
// Relative paths only: a single leading slash or ./ ../; never protocol-relative //host.
const SAFE_REL = /^(?:\.{1,2}\/|\/(?!\/))[^\s<>"'\\]*$/;
// QQ image syntax: ![alt #width #height](url) or ![#widthpx #heightpx](url)
const SIZE = /^(.*?)\s*#(\d{1,4})(?:px)?(?:\s+#(\d{1,4})(?:px)?)?\s*$/;

export function safeUrl(raw, { image = false } = {}) {
  const value = String(raw ?? '').trim();
  if (!value || value.length > 2048) return '';
  if (/^qqbot-media:\/\/image\/v1\/[\w.~=-]+$/i.test(value)) return value;
  if (SAFE_REL.test(value)) return value;
  if (!SAFE_LINK.test(value)) return '';
  try {
    const url = new URL(value);
    if (!/^https?:$/.test(url.protocol) || url.username || url.password) return '';
    if (image && !/\.(?:png|jpe?g|gif|webp|bmp)(?:[?#]|$)/i.test(url.pathname + url.search)) {
      // QQ hosts often omit an extension; still allow when the path is a known media route.
      if (!/(?:qpic|qlogo|myqcloud|multimedia)/i.test(url.hostname)) return '';
    }
    return url.href;
  } catch { return ''; }
}

function inline(text) {
  // Protect code spans first so their content is not styled.
  const slots = [];
  const hold = html => `\u0000${slots.push(html) - 1}\u0000`;
  let s = String(text ?? '');
  s = s.replace(/`([^`\n]{1,400})`/g, (_, code) => hold(`<code>${esc(code)}</code>`));
  s = esc(s);
  // Images: ![alt #w #h](url)
  s = s.replace(/!\[([^\]\n]{0,200})\]\(\s*([^)\s]{1,2048})\s*\)/g, (whole, alt, url) => {
    const target = safeUrl(url, { image: true });
    if (!target) return hold(esc(whole));
    let label = alt.trim();
    let w = 0, h = 0;
    const size = SIZE.exec(label);
    if (size) { label = size[1].trim(); w = Number(size[2]); h = Number(size[3] || 0); }
    const dims = `${w ? ` width="${w}"` : ''}${h ? ` height="${h}"` : ''}`;
    return hold(`<img src="${esc(target)}" alt="${esc(label)}"${dims} loading="lazy" decoding="async" referrerpolicy="no-referrer">`);
  });
  // Links: [text](url)
  s = s.replace(/\[([^\]\n]{1,300})\]\(\s*([^)\s]{1,2048})\s*\)/g, (whole, label, url) => {
    const target = safeUrl(url);
    if (!target) return whole;
    return hold(`<a href="${esc(target)}" target="_blank" rel="noopener noreferrer nofollow">${esc(label)}</a>`);
  });
  // Autolinks <https://...>
  s = s.replace(/<(https?:\/\/[^\s<>"']{1,2048})>/gi, (whole, url) => {
    const target = safeUrl(url);
    return target ? hold(`<a href="${esc(target)}" target="_blank" rel="noopener noreferrer nofollow">${esc(url)}</a>`) : whole;
  });
  s = s.replace(/\*\*([^*\n]{1,400})\*\*/g, '<strong>$1</strong>');
  s = s.replace(/(^|[^*])\*([^*\n]{1,400})\*(?!\*)/g, '$1<em>$2</em>');
  s = s.replace(/~~([^~\n]{1,400})~~/g, '<del>$1</del>');
  s = s.replace(/&lt;qqbot-at-user\s+id\s*=\s*(?:&quot;|')([^&"'\s]{1,128})(?:&quot;|')\s*\/?&gt;/g,
    '<span class="md-at">@$1</span>');
  return s.replace(/\u0000(\d+)\u0000/g, (_, i) => slots[Number(i)]);
}

export function renderMarkdown(source, { limit = 32000 } = {}) {
  const text = String(source ?? '').slice(0, limit).replace(/\r\n?/g, '\n');
  const lines = text.split('\n');
  const out = [];
  let i = 0;
  const listStack = [];
  const closeLists = (depth = 0) => {
    while (listStack.length > depth) out.push(listStack.pop() === 'ol' ? '</ol>' : '</ul>');
  };
  while (i < lines.length) {
    const line = lines[i];
    // Fenced code
    const fence = /^\s*(```|~~~)([\w+-]{0,20})\s*$/.exec(line);
    if (fence) {
      const body = [];
      i++;
      while (i < lines.length && !new RegExp(`^\\s*${fence[1]}`).test(lines[i])) { body.push(lines[i]); i++; }
      i++;
      closeLists();
      out.push(`<pre class="md-code"><code>${esc(body.join('\n'))}</code></pre>`);
      continue;
    }
    if (!line.trim()) { closeLists(); i++; continue; }
    const heading = /^(#{1,6})\s+(.*)$/.exec(line);
    if (heading) {
      closeLists();
      const level = heading[1].length;
      out.push(`<h${level}>${inline(heading[2])}</h${level}>`);
      i++; continue;
    }
    if (/^\s*(?:---+|\*\*\*+|___+)\s*$/.test(line)) { closeLists(); out.push('<hr>'); i++; continue; }
    // Table: header row + separator
    if (/\|/.test(line) && i + 1 < lines.length && /^\s*\|?[\s:|-]+\|[\s:|-]*$/.test(lines[i + 1])) {
      const cells = row => row.replace(/^\s*\|/, '').replace(/\|\s*$/, '').split('|').map(c => c.trim());
      const head = cells(line);
      closeLists();
      let html = '<table class="md-table"><thead><tr>' + head.map(c => `<th>${inline(c)}</th>`).join('') + '</tr></thead><tbody>';
      i += 2;
      while (i < lines.length && /\|/.test(lines[i]) && lines[i].trim()) {
        const row = cells(lines[i]);
        html += '<tr>' + head.map((_, n) => `<td>${inline(row[n] ?? '')}</td>`).join('') + '</tr>';
        i++;
      }
      out.push(html + '</tbody></table>');
      continue;
    }
    const quote = /^\s*>\s?(.*)$/.exec(line);
    if (quote) {
      closeLists();
      const body = [];
      while (i < lines.length && /^\s*>\s?/.test(lines[i])) { body.push(lines[i].replace(/^\s*>\s?/, '')); i++; }
      out.push(`<blockquote>${renderMarkdown(body.join('\n'), { limit })}</blockquote>`);
      continue;
    }
    const item = /^(\s*)([-*+]|\d{1,9}[.)])\s+(.*)$/.exec(line);
    if (item) {
      const depth = Math.min(Math.floor(item[1].replace(/\t/g, '  ').length / 2), 4);
      const ordered = /\d/.test(item[2]);
      while (listStack.length > depth + 1) out.push(listStack.pop() === 'ol' ? '</ol>' : '</ul>');
      if (listStack.length < depth + 1) { out.push(ordered ? '<ol>' : '<ul>'); listStack.push(ordered ? 'ol' : 'ul'); }
      out.push(`<li>${inline(item[3])}</li>`);
      i++; continue;
    }
    // Paragraph: merge consecutive plain lines
    const para = [line];
    i++;
    while (i < lines.length && lines[i].trim() && !/^(#{1,6}\s|\s*>|\s*(?:```|~~~)|\s*(?:[-*+]|\d{1,9}[.)])\s)/.test(lines[i])) {
      para.push(lines[i]); i++;
    }
    closeLists();
    out.push(`<p>${para.map(inline).join('<br>')}</p>`);
  }
  closeLists();
  return out.join('');
}

// Plain-text projection for summaries and copy actions.
export function markdownText(source, limit = 4000) {
  return String(source ?? '').slice(0, limit)
    .replace(/```[\s\S]*?```/g, m => m.replace(/```\w*\n?/g, ''))
    .replace(/!\[([^\]]*)\]\([^)]*\)/g, (_, alt) => alt || '[图片]')
    .replace(/\[([^\]]*)\]\([^)]*\)/g, '$1')
    .replace(/[*_~`#>]/g, '')
    .trim();
}
