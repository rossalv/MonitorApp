// Release notes from GitHub (markdown written by whoever published the release) as DOM
// nodes: headings, paragraphs, bullet and numbered lists, quotes, code blocks, **bold**,
// *italic*, `code` and links. Everything goes in as text through h(); HTML in the notes
// shows as the text it is. Only https://github.com/ links become links (they open
// outside the app); any other link shows its label as plain text.

import { append, h } from './ui.js';

const MAX_CHARS = 30_000;
const MAX_BLOCKS = 400;

/** The notes as an element (class "release-notes-text"). */
export function renderReleaseNotes(markdown) {
  const root = h('div', { class: 'release-notes-text' });
  const text = String(markdown ?? '')
    .replace(/\r\n?/g, '\n')
    .replace(/<!--[\s\S]*?-->/g, '') // comments are invisible on GitHub too
    .slice(0, MAX_CHARS);

  let blocks = 0;
  let para = []; // lines of the paragraph being read
  let quote = null; // lines of the quote being read
  let fence = null; // lines of the ``` block being read
  let lists = []; // open lists, outermost first: {indent, el, item}

  const add = (el) => {
    blocks += 1;
    if (blocks <= MAX_BLOCKS) root.append(el);
  };
  const endPara = () => {
    if (para.length) add(h('p', null, inline(para.join(' '))));
    para = [];
  };
  const endQuote = () => {
    if (quote) add(h('blockquote', null, h('p', null, inline(quote.join(' ')))));
    quote = null;
  };
  const endBlocks = () => {
    endPara();
    endQuote();
    lists = [];
  };

  for (const raw of text.split('\n')) {
    if (fence) {
      if (/^\s*(```|~~~)/.test(raw)) {
        add(h('pre', null, h('code', null, fence.join('\n'))));
        fence = null;
      } else {
        fence.push(raw);
      }
      continue;
    }
    const line = raw.replace(/\t/g, '    ');
    if (/^\s*(```|~~~)/.test(line)) {
      endBlocks();
      fence = [];
      continue;
    }
    if (!line.trim()) {
      endBlocks();
      continue;
    }
    const heading = line.match(/^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$/);
    if (heading) {
      endBlocks();
      add(h(heading[1].length <= 2 ? 'h3' : 'h4', null, inline(heading[2])));
      continue;
    }
    if (/^\s{0,3}([-*_])(\s*\1){2,}\s*$/.test(line)) {
      endBlocks();
      add(h('hr'));
      continue;
    }
    const quoted = line.match(/^\s{0,3}>\s?(.*)$/);
    if (quoted) {
      endPara();
      lists = [];
      (quote ||= []).push(quoted[1]);
      continue;
    }
    const item = line.match(/^(\s*)([-*+]|\d{1,4}[.)])\s+(.*)$/);
    if (item) {
      endPara();
      endQuote();
      addItem(item[1].length, /\d/.test(item[2]), item[3]);
      continue;
    }
    if (lists.length) { // a line that carries on the last list item
      const { item: last } = lists[lists.length - 1];
      if (last) append(last, [' ', inline(line.trim())]);
      continue;
    }
    if (quote) {
      quote.push(line.trim());
      continue;
    }
    para.push(line.trim());
  }
  if (fence) add(h('pre', null, h('code', null, fence.join('\n'))));
  endBlocks();
  if (text.length === MAX_CHARS || blocks > MAX_BLOCKS) root.append(h('p', { class: 'muted' }, '…'));
  return root;

  function addItem(indent, ordered, content) {
    blocks += 1;
    if (blocks > MAX_BLOCKS) return;
    while (lists.length && indent < lists[lists.length - 1].indent) lists.pop();
    let top = lists[lists.length - 1];
    const nested = top && indent >= top.indent + 2 && lists.length < 4;
    if (top && !nested && top.ordered !== ordered) { // "1." after "-": a new list at the same level
      lists.pop();
      top = null;
    }
    if (!top || nested) {
      const list = h(ordered ? 'ol' : 'ul');
      const parent = lists[lists.length - 1];
      if (parent) parent.item.append(list);
      else root.append(list);
      top = { indent, ordered, el: list, item: null };
      lists.push(top);
    }
    top.item = h('li', null, inline(content));
    top.el.append(top.item);
  }
}

// --- inline: links, code, bold, italic, struck --------------------------------------------------

const INLINE = new RegExp([
  String.raw`!\[([^\]]*)\]\([^)]*\)`, // 1 image: its alt text only, never loaded
  String.raw`\[((?:\\.|[^\]\\])+)\]\(\s*<?((?:[^\s()<>]|\([^\s()<>]*\))+)>?(?:\s+"[^"]*")?\s*\)`, // 2 label, 3 url
  String.raw`<(https?:\/\/[^\s>]+)>`, // 4 <url>
  String.raw`(https?:\/\/[^\s<>()\[\]]*[^\s<>()\[\].,;:!?'"*_~])`, // 5 bare url
  '`([^`]+)`', // 6 code
  String.raw`\*\*(.+?)\*\*|__(.+?)__`, // 7, 8 bold
  String.raw`~~(.+?)~~`, // 9 struck
  String.raw`(?<![\w*])\*(?![\s*])(.+?)(?<![\s*])\*(?![\w*])|(?<![\w_])_(?![\s_])(.+?)(?<![\s_])_(?![\w_])`, // 10, 11 italic
].join('|'), 'g');

function unescape(text) {
  return text.replace(/\\([\\`*_{}[\]()#+\-.!<>~|])/g, '$1');
}

/** Only https://github.com/... (no user name, password or port) becomes a link. */
export function githubUrl(url) {
  try {
    const parsed = new URL(url);
    if (parsed.protocol === 'https:' && parsed.hostname === 'github.com' && !parsed.port && !parsed.username && !parsed.password) {
      return parsed.href;
    }
  } catch {
    // not a URL
  }
  return '';
}

function link(url, label) {
  const href = githubUrl(url);
  if (!href) return label;
  return h('a', { href, target: '_blank', rel: 'noopener noreferrer' }, label);
}

function inline(text, depth = 0) {
  const out = [];
  let last = 0;
  for (const m of text.matchAll(INLINE)) {
    if (m.index > last) out.push(unescape(text.slice(last, m.index)));
    last = m.index + m[0].length;
    const [, alt, label, url, angled, bare, code, bold1, bold2, struck, em1, em2] = m;
    const inner = (part) => (depth < 3 ? inline(part, depth + 1) : unescape(part));
    if (alt !== undefined) out.push(unescape(alt));
    else if (label !== undefined) out.push(link(url, inner(label)));
    else if (angled !== undefined) out.push(link(angled, angled));
    else if (bare !== undefined) out.push(link(bare, bare));
    else if (code !== undefined) out.push(h('code', null, code));
    else if (bold1 !== undefined || bold2 !== undefined) out.push(h('strong', null, inner(bold1 ?? bold2)));
    else if (struck !== undefined) out.push(h('s', null, inner(struck)));
    else out.push(h('em', null, inner(em1 ?? em2)));
  }
  if (last < text.length) out.push(unescape(text.slice(last)));
  return out;
}
