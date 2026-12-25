// Assistant replies are rendered with DOM nodes so HTML in a reply stays text.
const INLINE = /(\x60+)([^\n]+?)\1|\[([^\]\n]+)\]\(([^)\s]+)\)|(\*\*)([^\n]+?)\5|(\*)([^\n]+?)\7/g;
const FENCE = /^\s{0,3}(\x60{3,}|~{3,})\s*([\w+-]{0,32})\s*$/;
const HEADING = /^\s{0,3}(#{1,6})\s+(.+)$/;
const LIST = /^ {0,3}(?:([-+*])|(\d+)[.)])\s+(.*)$/;
const QUOTE = /^\s{0,3}>\s?(.*)$/;
const RULE = /^\s{0,3}(?:-{3,}|\*{3,}|_{3,})\s*$/;

function appendInline(root, text) {
  let offset = 0;
  for (const match of text.matchAll(INLINE)) {
    root.append(text.slice(offset, match.index));
    offset = match.index + match[0].length;
    if (match[1]) {
      const code = document.createElement("code");
      code.textContent = match[2];
      root.append(code);
    } else if (match[3]) {
      let url;
      try { url = new URL(match[4]); } catch { /* Keep a malformed target as text. */ }
      if (url && (url.protocol === "https:" || url.protocol === "http:")) {
        const link = document.createElement("a");
        link.href = url.href;
        link.target = "_blank";
        link.rel = "noopener noreferrer";
        link.textContent = match[3];
        root.append(link);
      } else {
        root.append(match[0]);
      }
    } else {
      const item = document.createElement(match[5] ? "strong" : "em");
      item.textContent = match[6] || match[8];
      root.append(item);
    }
  }
  root.append(text.slice(offset));
}

function startsBlock(line) {
  return !line.trim() || FENCE.test(line) || HEADING.test(line) || LIST.test(line) || QUOTE.test(line) || RULE.test(line);
}

function appendBlocks(root, source) {
  const lines = source.replace(/\r\n?/g, "\n").split("\n");
  for (let index = 0; index < lines.length;) {
    const line = lines[index++];
    if (!line.trim()) continue;

    const fence = line.match(FENCE);
    if (fence) {
      const block = document.createElement("pre");
      const code = document.createElement("code");
      const end = new RegExp("^\\s{0,3}" + fence[1][0] + "{" + fence[1].length + ",}\\s*$");
      const content = [];
      while (index < lines.length && !end.test(lines[index])) content.push(lines[index++]);
      if (index < lines.length) index++;
      code.textContent = content.join("\n");
      if (fence[2]) block.dataset.language = fence[2];
      block.append(code);
      root.append(block);
      continue;
    }

    const heading = line.match(HEADING);
    if (heading) {
      const block = document.createElement("h" + Math.min(heading[1].length + 1, 6));
      appendInline(block, heading[2]);
      root.append(block);
      continue;
    }
    if (RULE.test(line)) {
      root.append(document.createElement("hr"));
      continue;
    }

    const listItem = line.match(LIST);
    if (listItem) {
      const ordered = Boolean(listItem[2]);
      const list = document.createElement(ordered ? "ol" : "ul");
      if (ordered) list.start = Number(listItem[2]);
      let entry = listItem;
      while (entry && Boolean(entry[2]) === ordered) {
        const item = document.createElement("li");
        appendInline(item, entry[3]);
        list.append(item);
        let next = index;
        while (next < lines.length && !lines[next].trim()) next++;
        entry = lines[next]?.match(LIST);
        if (entry && Boolean(entry[2]) === ordered) index = next + 1;
      }
      root.append(list);
      continue;
    }

    const quote = line.match(QUOTE);
    const block = document.createElement(quote ? "blockquote" : "p");
    const content = [quote ? quote[1] : line];
    if (quote) {
      let next;
      while ((next = lines[index]?.match(QUOTE))) {
        content.push(next[1]);
        index++;
      }
    } else {
      while (index < lines.length && !startsBlock(lines[index])) content.push(lines[index++]);
    }
    appendInline(block, content.join("\n"));
    root.append(block);
  }
}

function updateReplyNodes(root, next) {
  let current = root.firstChild;
  for (const incoming of [...next.childNodes]) {
    if (!current) {
      root.append(incoming);
      continue;
    }
    const following = current.nextSibling;
    if (!current.isEqualNode(incoming)) {
      if (current.nodeType === Node.TEXT_NODE && incoming.nodeType === Node.TEXT_NODE) {
        if (incoming.data.startsWith(current.data)) current.appendData(incoming.data.slice(current.length));
        else current.data = incoming.data;
      } else if (current.nodeName === incoming.nodeName && current.nodeType === Node.ELEMENT_NODE
        && current.attributes.length === incoming.attributes.length
        && [...incoming.attributes].every(({ name, value }) => current.getAttribute(name) === value)) {
        updateReplyNodes(current, incoming);
      } else {
        current.replaceWith(incoming);
      }
    }
    current = following;
  }
  while (current) {
    const following = current.nextSibling;
    current.remove();
    current = following;
  }
}

export function renderChatAnswer(root, source, { streaming = false } = {}) {
  const content = document.createDocumentFragment();
  appendBlocks(content, source);
  if (streaming) updateReplyNodes(root, content);
  else root.replaceChildren(content);
}
