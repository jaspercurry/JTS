// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

// Hyperscript helper: h("div.foo", { onclick: fn }, "hello", child)
//   - tag may include `.class` and `#id` shortcuts.
//   - props: any DOM property, attr (via `attr:foo`), style object, or dataset object.
//   - children: strings, numbers, Nodes, arrays, null/undefined (skipped).
//
// Text children become text nodes, so untrusted values are escaped by the DOM. That is the
// "untrusted strings never reach innerHTML" argument of every page built with it, so it lives
// in one place and a conventions test forbids a page module from re-declaring h()/svg().

const ATTR_PREFIX = "attr:";

export function h(tag, props, ...children) {
  const { tagName, classes, id } = parseTag(tag);
  const el = document.createElement(tagName);
  if (id) el.id = id;
  if (classes.length) el.className = classes.join(" ");
  return fill(el, props, children, setProp);
}

// Same API, but an SVG element's own properties are read-only: every prop is an attribute.
export function svg(tag, props, ...children) {
  const { tagName, classes, id } = parseTag(tag);
  const el = document.createElementNS("http://www.w3.org/2000/svg", tagName);
  if (id) el.setAttribute("id", id);
  if (classes.length) el.setAttribute("class", classes.join(" "));
  return fill(el, props, children, (node, key, value) => node.setAttribute(key, value));
}

function fill(el, props, children, set) {
  if (props && typeof props === "object" && !isChildLike(props)) {
    for (const key in props) {
      const value = props[key];
      if (value == null || value === false) continue;
      if (key.startsWith("on") && typeof value === "function") {
        el.addEventListener(key.slice(2).toLowerCase(), value);
      } else {
        set(el, key, value);
      }
    }
  } else if (props !== undefined) {
    children.unshift(props);
  }
  appendChildren(el, children);
  return el;
}

function parseTag(tag) {
  let tagName = "div";
  const classes = [];
  let id = "";
  const match = tag.match(/^([a-zA-Z][\w-]*)?((?:[.#][\w-]+)*)$/);
  if (match) {
    if (match[1]) tagName = match[1];
    if (match[2]) {
      for (const part of match[2].match(/[.#][\w-]+/g) || []) {
        if (part[0] === ".") classes.push(part.slice(1));
        else id = part.slice(1);
      }
    }
  } else {
    tagName = tag;
  }
  return { tagName, classes, id };
}

function isChildLike(v) {
  return (
    v instanceof Node ||
    Array.isArray(v) ||
    typeof v === "string" ||
    typeof v === "number"
  );
}

function setProp(el, key, value) {
  if (key === "class" || key === "className") {
    el.className = el.className ? `${el.className} ${value}` : value;
  } else if (key === "style" && typeof value === "object") {
    for (const prop in value) {
      // Dashed names (custom props like --tone) must go through setProperty.
      if (prop.includes("-")) el.style.setProperty(prop, value[prop]);
      else el.style[prop] = value[prop];
    }
  } else if (key === "dataset" && typeof value === "object") {
    Object.assign(el.dataset, value);
  } else if (key.startsWith(ATTR_PREFIX)) {
    el.setAttribute(key.slice(ATTR_PREFIX.length), value);
  } else if (key in el) {
    try { el[key] = value; } catch { el.setAttribute(key, value); }
  } else {
    el.setAttribute(key, value);
  }
}

// Recurses into nested arrays, which native Element.append() stringifies.
export function appendChildren(el, children) {
  for (const c of children) {
    if (c == null || c === false) continue;
    if (Array.isArray(c)) appendChildren(el, c);
    else if (c instanceof Node) el.appendChild(c);
    else el.appendChild(document.createTextNode(String(c)));
  }
}

let held = null;  // the control that gets the focus back when holdInput() ends

// Runs `draw`, which replaces the content of `root`. The focused control keeps the focus and its
// place on the screen, and a <details> that a person opened or closed stays so.
export function redraw(root, draw, { keepOpen = true } = {}) {
  const table = (selector) => {
    const seen = new Map();
    return new Map([...root.querySelectorAll(selector)].map((el) => {
      const name = el.id || (Object.keys(el.dataset).length ? JSON.stringify(el.dataset)
        : (el.labels?.[0] || el.querySelector("summary") || el).firstChild?.textContent);
      seen.set(name, (seen.get(name) || 0) + 1);
      return [`${name} ${seen.get(name)}`, el];
    }));
  };
  const controls = () => table("a, button, input, select, textarea, summary");
  const open = [...table("details")].map(([name, el]) => [name, el.open]);
  const [name, was] = [...controls()].find(([, el]) => el === (held || document.activeElement)) || [];
  const top = was?.getBoundingClientRect().top;
  draw();
  const fold = table("details");
  if (keepOpen) for (const [title, shown] of open) if (fold.has(title)) fold.get(title).open = shown;
  const now = was && controls().get(name);
  if (held && now) held = now;
  now?.focus({ preventScroll: true });
  if (now && now === document.activeElement) window.scrollBy(0, now.getBoundingClientRect().top - top);
}

// Runs `work` while `root` takes no input. The focus comes back when the answer is there, unless a person moved it.
export async function holdInput(root, work) {
  held = document.activeElement;
  root.inert = true;
  try {
    return await work();
  } finally {
    root.inert = false;
    if (document.activeElement === document.body) held?.focus?.({ preventScroll: true });
    held = null;
  }
}
