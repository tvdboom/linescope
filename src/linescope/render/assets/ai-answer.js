(() => {
  'use strict';

  const fencePattern = /^( {0,3})(`{3,}|~{3,})[ \t]*(.*)$/;
  const fenceEndPattern = /^ {0,3}(`{3,}|~{3,})[ \t]*$/;
  const headingPattern = /^ {0,3}(#{1,6})[ \t]+(.+)$/;
  const listPattern = /^( {0,3})([-+*]|\d{1,9}[.)])([ \t]+)(.*)$/;

  function appendInline(parent, text) {
    const tokens = /\\([\\`*_])|(`+)([^`]+)\2|\*\*([^*]+)\*\*|__([^_]+)__|\*([^*]+)\*/g;
    let end = 0;
    for (const match of text.matchAll(tokens)) {
      const [token, escaped, ticks, code, bold, underscored, italic] = match;
      parent.append(text.slice(end, match.index));
      if (escaped) {
        parent.append(escaped);
      } else {
        const element = document.createElement(ticks ? 'code' : italic ? 'em' : 'strong');
        if (ticks) element.textContent = code;
        else appendInline(element, bold ?? underscored ?? italic);
        parent.append(element);
      }
      end = match.index + token.length;
    }
    parent.append(text.slice(end));
  }

  function openingFence(line) {
    const match = fencePattern.exec(line);
    if (match?.[2].startsWith('`') && match[3].includes('`')) return null;
    return match;
  }

  function appendCode(parent, lines, start, fence, makeCodeBox) {
    const [, indent, marker, info] = fence;
    const code = [];
    let index = start + 1;
    while (index < lines.length) {
      const line = lines[index++];
      const end = fenceEndPattern.exec(line)?.[1];
      if (end?.[0] === marker[0] && end.length >= marker.length) break;
      const leadingSpaces = /^ */.exec(line)[0].length;
      code.push(line.slice(Math.min(indent.length, leadingSpaces)));
    }
    parent.append(makeCodeBox(code.join('\n'), info.trim().split(/\s+/, 1)[0]));
    return index;
  }

  function appendList(parent, lines, start, first, makeCodeBox, depth) {
    const ordered = /^\d/.test(first[2]);
    const list = document.createElement(ordered ? 'ol' : 'ul');
    if (ordered) list.start = Number.parseInt(first[2], 10);
    let index = start;
    while (index < lines.length) {
      const marker = listPattern.exec(lines[index]);
      if (!marker || marker[1] !== first[1] || /^\d/.test(marker[2]) !== ordered) break;
      const indent = ' '.repeat(marker[1].length + marker[2].length + marker[3].length);
      const content = [marker[4]];
      index += 1;
      while (index < lines.length) {
        const line = lines[index];
        if (line.startsWith(indent)) content.push(line.slice(indent.length));
        else if (!line.trim()) content.push('');
        else break;
        index += 1;
      }
      const item = document.createElement('li');
      appendBlocks(item, content, makeCodeBox, depth + 1);
      list.append(item);
    }
    parent.append(list);
    return index;
  }

  function appendBlocks(parent, lines, makeCodeBox, depth = 0) {
    let index = 0;
    while (index < lines.length) {
      const line = lines[index];
      if (!line.trim()) {
        index += 1;
        continue;
      }
      const fence = openingFence(line);
      if (fence) {
        index = appendCode(parent, lines, index, fence, makeCodeBox);
        continue;
      }
      const heading = headingPattern.exec(line);
      if (heading) {
        const element = document.createElement('h' + Math.min(heading[1].length + 3, 6));
        appendInline(element, heading[2].replace(/[ \t]+#+[ \t]*$/, '').trim());
        parent.append(element);
        index += 1;
        continue;
      }
      const marker = depth < 8 && listPattern.exec(line);
      if (marker) {
        index = appendList(parent, lines, index, marker, makeCodeBox, depth);
        continue;
      }
      const paragraph = [line.trim()];
      index += 1;
      while (index < lines.length) {
        const next = lines[index];
        if (!next.trim() || openingFence(next) || headingPattern.test(next) || listPattern.test(next)) break;
        paragraph.push(next.trim());
        index += 1;
      }
      const element = document.createElement('p');
      appendInline(element, paragraph.join(' '));
      parent.append(element);
    }
  }

  window.LineScopeAI = window.LineScopeAI || {};
  window.LineScopeAI.renderAnswer = (text, makeCodeBox) => {
    // Interpret only presentation markup. Model text never enters an HTML parser.
    const fragment = document.createDocumentFragment();
    appendBlocks(fragment, text.split(/\r\n?|\n/), makeCodeBox);
    return fragment;
  };
})();
