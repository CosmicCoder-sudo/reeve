/* Просмотр файла как в редакторе: нумерация строк и лёгкая подсветка
   синтаксиса. Подключается перед app.js и выставляет window.renderCodeView.
   Токенизация построчная с переносом состояния (блочные комментарии,
   тройные кавычки Python) — без внешних зависимостей, только DOM:
   каждая часть строки вставляется через textContent, XSS невозможен. */
(() => {
  "use strict";

  // Расширение → язык подсветки
  const LANG_BY_EXT = {
    py: "py", pyw: "py",
    js: "js", mjs: "js", cjs: "js", ts: "js", jsx: "js", tsx: "js",
    json: "json", jsonc: "json",
    toml: "toml", ini: "toml", cfg: "toml", conf: "toml",
    sh: "sh", bash: "sh", zsh: "sh",
    yml: "yaml", yaml: "yaml",
    css: "css",
    html: "html", htm: "html", xml: "html", svg: "html",
    md: "md", markdown: "md",
    c: "c", h: "c", cpp: "c", hpp: "c", cc: "c", hh: "c",
    go: "go", rs: "rust", rb: "ruby", lua: "lua",
    java: "java", kt: "java", cs: "java", php: "php",
    sql: "sql",
    service: "toml", desktop: "toml",
  };

  const kw = (list) => new Set(list.split(" "));

  const KEYWORDS = {
    py: kw("False None True and as assert async await break class continue def del elif else except finally for from global if import in is lambda match case nonlocal not or pass raise return try while with yield"),
    js: kw("as async await break case catch class const continue debugger default delete do else export extends finally for from function get if import in instanceof let new of return set static super switch this throw try typeof var void while with yield true false null undefined NaN Infinity"),
    c: kw("auto bool break case char const continue default do double else enum extern false float for goto if inline int long NULL register return short signed sizeof static struct switch true typedef union unsigned void volatile while class namespace template typename using public private protected virtual override new delete this nullptr"),
    go: kw("break case chan const continue default defer else fallthrough for func go goto if import interface map package range return select struct switch type var nil true false"),
    rust: kw("as async await break const continue crate dyn else enum extern false fn for if impl in let loop match mod move mut pub ref return self Self static struct super trait true type unsafe use where while"),
    java: kw("abstract boolean break byte case catch char class const continue default do double else enum extends final finally float for if implements import instanceof int interface long native new package private protected public return short static super switch synchronized this throw throws try void volatile while true false null"),
    sh: kw("if then else elif fi for while until do done case esac function return in local export readonly set unset trap exit break continue source"),
    ruby: kw("def end class module if elsif else unless while until for do begin rescue ensure raise return yield case when then require attr_accessor attr_reader attr_writer self nil true false"),
    lua: kw("and break do else elseif end false for function goto if in local nil not or repeat return then true until while self"),
    php: kw("abstract and array as break callable case catch class clone const continue declare default do echo else elseif empty enddeclare endfor endforeach endif endswitch endwhile extends final finally fn for foreach function global if implements include include_once instanceof insteadof interface isset list match namespace new or print private protected public readonly require require_once return static switch throw trait try unset use var while xor yield true false null"),
    sql: kw("select from where insert into values update set delete create table drop alter join left right inner outer on group by order limit offset as and or not null primary key distinct union having exists between like in is"),
    json: kw("true false null"),
    toml: kw("true false"),
    yaml: kw("true false null yes no on off"),
  };

  const defNames = kw("def class function fn func interface struct enum trait impl");

  // Именованные части регулярок
  const ID = "[A-Za-z_][A-Za-z0-9_]*";
  const NUM = "\\b(?:0[xXbBoO][0-9a-fA-F_]+|\\d[\\d_]*(?:\\.\\d[\\d_]*)?(?:[eE][+-]?\\d+)?)\\b";
  const STR = "\"(?:[^\"\\\\\\n]|\\\\.)*\"?|'(?:[^'\\\\\\n]|\\\\.)*'?";

  // Профиль: одна мастер-регулярка на строку. Классификация совпадения —
  // по содержимому (см. classify), порядок альтернатив задаёт приоритет:
  // сначала тройные кавычки/комментарии, потом строки, ключи, числа.
  const PROFILES = {
    py: {
      re: new RegExp(`("""|''')|#.*$|@[\\w.]+|(${STR})|\\b(?:self|cls)\\b|${ID}|${NUM}`, "g"),
      kw: KEYWORDS.py, triple: true,
    },
    js: {
      re: new RegExp(`//.*$|@\\w+|(${STR}|\`(?:[^\`\\\\\\n]|\\\\.)*\`?)|/\\*|\\*/|${ID}|${NUM}`, "g"),
      kw: KEYWORDS.js, block: true,
    },
    c: {
      re: new RegExp(`//.*$|(${STR})|/\\*|\\*/|${ID}|${NUM}`, "g"),
      kw: KEYWORDS.c, block: true,
    },
    go: {
      re: new RegExp(`//.*$|(${STR}|\`(?:[^\`\\\\\\n])*\`?)|/\\*|\\*/|${ID}|${NUM}`, "g"),
      kw: KEYWORDS.go, block: true,
    },
    rust: {
      re: new RegExp(`//.*$|(${STR})|/\\*|\\*/|${ID}|${NUM}`, "g"),
      kw: KEYWORDS.rust, block: true,
    },
    java: {
      re: new RegExp(`//.*$|(${STR})|/\\*|\\*/|${ID}|${NUM}`, "g"),
      kw: KEYWORDS.java, block: true,
    },
    php: {
      re: new RegExp(`//.*$|#.*$|@[\\w]+|(${STR})|/\\*|\\*/|${ID}|${NUM}`, "g"),
      kw: KEYWORDS.php, block: true,
    },
    sql: {
      re: new RegExp(`--.*$|(${STR})|/\\*|\\*/|${ID}|${NUM}`, "g"),
      kw: KEYWORDS.sql, block: true, comPrefix: "--",
    },
    lua: {
      re: new RegExp(`--.*$|(${STR})|${ID}|${NUM}`, "g"),
      kw: KEYWORDS.lua, comPrefix: "--",
    },
    ruby: {
      re: new RegExp(`#.*$|(${STR})|${ID}|${NUM}`, "g"),
      kw: KEYWORDS.ruby,
    },
    sh: {
      re: new RegExp(`#.*$|(?<=\\s)--?[\\w][\\w-]*|(${STR})|\\$\\{[^}]*\\}|\\$[\\w]+|${ID}|${NUM}`, "g"),
      kw: KEYWORDS.sh, flags: true,
    },
    json: {
      re: new RegExp(`("(?:[^"\\\\\\n]|\\\\.)*"?\\s*:)|("(?:[^"\\\\\\n]|\\\\.)*"?)|${ID}|${NUM}`, "g"),
      kw: KEYWORDS.json,
    },
    toml: {
      re: new RegExp(`#.*$|;.*$|(?<=^|\\s)\\[[\\w .\\-]+\\]|(${STR})|[\\w.\\-]+(?=\\s*=)|${NUM}|${ID}`, "g"),
      kw: KEYWORDS.toml, sections: true,
    },
    yaml: {
      re: new RegExp(`#.*$|(${STR})|[\\w.\\-/]+(?=\\s*:(?:\\s|$))|(?<=^|\\s)-(?=\\s)|${NUM}|${ID}`, "g"),
      kw: KEYWORDS.yaml,
    },
    css: {
      re: new RegExp(`@[-\\w]+|([-\\w]+)(?=\\s*:(?!:))|#[0-9a-fA-F]{3,8}\\b|(${STR})|/\\*|\\*/|${NUM}|${ID}`, "g"),
      kw: new Set(), block: true,
    },
  };

  function langOf(name) {
    const dot = name.lastIndexOf(".");
    if (dot === -1) return "plain";
    return LANG_BY_EXT[name.slice(dot + 1).toLowerCase()] || "plain";
  }

  // Класс совпадения по содержимому совпавшего текста
  function classify(t, profile) {
    if (profile.triple && (t === '"""' || t === "'''")) return "triple";
    if (t === "/*") return "block-open";
    if (t === "*/") return "block-close";
    if (/^#[0-9a-fA-F]+$/.test(t)) return "num";  // hex-цвет в css
    if (t.startsWith("#") || t.startsWith("//") || t.startsWith(";")) return "com";
    if (profile.comPrefix && t.startsWith(profile.comPrefix)) return "com";
    if (t.startsWith("@")) return "deco";
    if (profile.flags && /^-{1,2}[\w][\w-]*$/.test(t)) return "deco";
    if (t.startsWith('"') || t.startsWith("'") || t.startsWith("`")) {
      return t.endsWith(":") ? "prop" : "str";
    }
    if (profile.sections && t.startsWith("[")) return "tag"; // секция TOML
    if (t.startsWith("$")) return "num";          // shell-переменная
    if (t === "-") return "num";                  // маркер списка yaml
    if (/^0[xXbBoO]/.test(t) || /^\d/.test(t)) return "num";
    return "ident";
  }

  // Разобрать строку → [{cls, text}]. st переносит состояние между строками:
  // block="com" (внутри /* */) или block="str"+marker (внутри тройных кавычек).
  function tokenize(line, st, lang) {
    const out = [];
    const push = (cls, from, to) => {
      if (to > from) out.push({ cls, text: line.slice(from, to) });
    };
    const profile = PROFILES[lang];

    // Хвост многострочного блока из прошлой строки
    if (st.block === "com" || st.block === "str") {
      const endMark = st.block === "com" ? "*/" : st.marker;
      const cls = st.block === "com" ? "cv-com" : "cv-str";
      const end = line.indexOf(endMark);
      if (end === -1) {
        // Закрытия нет — блок продолжается на следующих строках
        out.push({ cls, text: line });
        return out;
      }
      st.block = null;
      push(cls, 0, end + endMark.length);
      for (const tok of tokenize(line.slice(end + endMark.length), st, lang)) out.push(tok);
      return out;
    }

    if (!profile) { out.push({ cls: null, text: line }); return out; }

    const re = profile.re;
    re.lastIndex = 0;
    let last = 0;
    let expectName = false;
    let m;
    while ((m = re.exec(line))) {
      if (m.index > last) push(null, last, m.index);
      const t = m[0];
      let consumed = t.length;

      const kind = classify(t, profile);
      if (kind === "triple") {
        const close = line.indexOf(t, m.index + 3);
        if (close !== -1) {
          consumed = close + 3 - m.index;
          push("cv-str", m.index, m.index + consumed);
        } else {
          push("cv-str", m.index, line.length);
          st.block = "str"; st.marker = t;
          return out;
        }
      } else if (kind === "block-open") {
        const end = line.indexOf("*/", m.index + 2);
        if (end !== -1) {
          consumed = end + 2 - m.index;
          push("cv-com", m.index, m.index + consumed);
        } else {
          push("cv-com", m.index, line.length);
          st.block = "com";
          return out;
        }
      } else if (kind === "block-close") {
        push("cv-com", m.index, m.index + t.length);
      } else if (kind === "com") {
        push("cv-com", m.index, line.length);
        return out;
      } else {
        const cls = {
          deco: "cv-deco", prop: "cv-prop", str: "cv-str",
          tag: "cv-tag", num: "cv-num",
        }[kind];
        if (cls) {
          push(cls, m.index, m.index + t.length);
        } else if (expectName) {
          push("cv-fn", m.index, m.index + t.length);
          expectName = false;
        } else if (defNames.has(t)) {
          push("cv-kw", m.index, m.index + t.length);
          expectName = true;
        } else if (profile.kw.has(t)) {
          push("cv-kw", m.index, m.index + t.length);
        } else if (t === "self" || t === "this") {
          push("cv-self", m.index, m.index + t.length);
        } else if (/^\s*(?::|=(?!=))/.test(line.slice(m.index + t.length))) {
          // Ключ перед ":" или "=" (toml/yaml/json/css-свойство) — светлый
          push("cv-prop", m.index, m.index + t.length);
        } else {
          push(null, m.index, m.index + t.length);
        }
      }
      last = m.index + consumed;
      re.lastIndex = last;
    }
    push(null, last, line.length);
    return out;
  }

  // HTML/XML: теги, атрибуты, строки, комментарии
  function tokenizeHtml(line, st) {
    const out = [];
    const push = (cls, from, to) => {
      if (to > from) out.push({ cls, text: line.slice(from, to) });
    };
    let i = 0;
    while (i < line.length) {
      if (st.block === "com") {
        const end = line.indexOf("-->", i);
        if (end === -1) { push("cv-com", i, line.length); return out; }
        push("cv-com", i, end + 3);
        i = end + 3;
        st.block = null;
        continue;
      }
      if (line.startsWith("<!--", i)) {
        const end = line.indexOf("-->", i + 4);
        if (end === -1) { push("cv-com", i, line.length); st.block = "com"; return out; }
        push("cv-com", i, end + 3);
        i = end + 3;
        continue;
      }
      const ch = line[i];
      if (ch === "<") {
        const m = /^<\/?[A-Za-z][\w:-]*/.exec(line.slice(i));
        if (m) {
          push("cv-tag", i, i + m[0].length);
          i += m[0].length;
          st.inTag = true;
          continue;
        }
        push(null, i, i + 1);
        i += 1;
        continue;
      }
      if (ch === ">") {
        push("cv-tag", i, i + 1);
        i += 1;
        st.inTag = false;
        continue;
      }
      if (st.inTag) {
        const rest = line.slice(i);
        let m = /^[A-Za-z_:@][\w:.-]*(?==)/.exec(rest);
        if (m) { push("cv-attr", i, i + m[0].length); i += m[0].length; continue; }
        m = /^"[^"]*"?|^'[^']*'?/.exec(rest);
        if (m) { push("cv-str", i, i + m[0].length); i += m[0].length; continue; }
        m = /^[A-Za-z_:@][\w:.-]*/.exec(rest);
        if (m) { push(null, i, i + m[0].length); i += m[0].length; continue; }
        push(null, i, i + 1);
        i += 1;
        continue;
      }
      const next = line.indexOf("<", i);
      if (next === -1) { push(null, i, line.length); return out; }
      push(null, i, next);
      i = next;
    }
    return out;
  }

  // Markdown: заголовки, инлайн-код, fenced-блоки (без подсветки внутри)
  function tokenizeMd(line, st) {
    const out = [];
    const push = (cls, from, to) => {
      if (to > from) out.push({ cls, text: line.slice(from, to) });
    };
    if (/^\s*(```|~~~)/.test(line)) {
      st.fence = !st.fence;
      push("cv-com", 0, line.length);
      return out;
    }
    if (st.fence) { push(null, 0, line.length); return out; }
    if (/^#{1,6}\s.*$/.test(line)) { push("cv-kw", 0, line.length); return out; }
    const re = /(`[^`]+`)|(\*\*[^*]+\*\*|__[^_]+__)|(\[[^\]]*\]\([^)]*\))/g;
    let last = 0;
    let m;
    while ((m = re.exec(line))) {
      if (m.index > last) push(null, last, m.index);
      const cls = m[1] ? "cv-str" : m[2] ? "cv-fn" : "cv-prop";
      push(cls, m.index, m.index + m[0].length);
      last = m.index + m[0].length;
    }
    push(null, last, line.length);
    return out;
  }

  function fillCode(code, line, st, lang) {
    let tokens;
    if (lang === "html") tokens = tokenizeHtml(line, st);
    else if (lang === "md") tokens = tokenizeMd(line, st);
    else tokens = tokenize(line, st, lang);
    for (const tok of tokens) {
      if (tok.cls) {
        const span = document.createElement("span");
        span.className = tok.cls;
        span.textContent = tok.text;
        code.appendChild(span);
      } else {
        code.appendChild(document.createTextNode(tok.text));
      }
    }
  }

  const LINE_LIMIT = 4000;

  // Экспортируемая точка: (контейнер, текст, имя файла, обрезан-ли-сервером)
  window.renderCodeView = function (box, text, name, truncated) {
    box.innerHTML = "";
    const lang = langOf(name);
    const lines = text.split("\n");
    if (lines.length && lines[lines.length - 1] === "") lines.pop();
    const st = { block: null, marker: null, fence: false, inTag: false };

    const view = document.createElement("div");
    view.className = "code-view";
    const frag = document.createDocumentFragment();
    const shown = Math.min(lines.length, LINE_LIMIT);
    for (let idx = 0; idx < shown; idx += 1) {
      const row = document.createElement("div");
      row.className = "code-view__row";
      const num = document.createElement("span");
      num.className = "code-view__num";
      num.textContent = String(idx + 1);
      const code = document.createElement("code");
      code.className = "code-view__code";
      fillCode(code, lines[idx], st, lang);
      row.append(num, code);
      frag.appendChild(row);
    }
    view.appendChild(frag);
    box.appendChild(view);

    if (lines.length > LINE_LIMIT || Boolean(truncated)) {
      const note = document.createElement("div");
      note.className = "code-view__note";
      note.textContent = lines.length > LINE_LIMIT
        ? `Показаны первые ${LINE_LIMIT} строк из ${lines.length}`
        : "Файл обрезан сервером — показана часть содержимого";
      box.appendChild(note);
    }
  };
})();
