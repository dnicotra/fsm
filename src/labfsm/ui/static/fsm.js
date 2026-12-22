/* labfsm browser client.
 *
 * One WebSocket per page (to the bridge, never to the bus), reference-counted
 * subscriptions per machine, and the <sm-*> custom elements used by generated panels,
 * per-machine Panel layouts and free HTML panels. No build step.
 */
(() => {
  "use strict";

  const FAULTS = new Set(["fault", "error", "tripped", "alarm", "interlock", "DEAD"]);
  const HISTORY_SECONDS = 3600;

  /* ---------------------------------------------------------------- helpers -- */

  function splitParam(ref) {
    // "PSU::PowerSupply.v_set" -> ["PSU::PowerSupply", "v_set"]
    const i = ref.indexOf("::");
    const dot = ref.indexOf(".", i < 0 ? 0 : i + 2);
    if (dot < 0) return [ref, null];
    return [ref.slice(0, dot), ref.slice(dot + 1)];
  }

  function fmt(value, format) {
    if (value === null || value === undefined) return "—";
    if (typeof value === "object" && value.__large__ !== undefined) {
      return `large value (${(value.__large__ / 1e6).toFixed(2)} MB, not shown)`;
    }
    if (typeof value === "object") {
      const text = JSON.stringify(value);
      return text.length > 120 ? text.slice(0, 117) + "..." : text;
    }
    if (format && typeof value === "number") {
      const m = /%(\d*)\.?(\d*)([dfegs])/.exec(format);
      if (m) {
        let text;
        if (m[3] === "d") text = Math.round(value).toString();
        else if (m[3] === "f") text = value.toFixed(m[2] === "" ? 6 : Number(m[2]));
        else if (m[3] === "e") text = value.toExponential(m[2] === "" ? 6 : Number(m[2]));
        else if (m[3] === "g") text = Number(value.toPrecision(m[2] === "" ? 6 : Number(m[2]) || 1)).toString();
        else text = String(value);
        return format.replace(m[0], text);
      }
    }
    if (typeof value === "number") return Number.isInteger(value) ? String(value) : Number(value.toPrecision(6)).toString();
    if (typeof value === "boolean") return value ? "on" : "off";
    return String(value);
  }

  function stateClasses(state) {
    const parts = (state || "UNKNOWN").split(",");
    const cls = ["sm-state-badge"];
    for (const p of parts) cls.push("state-" + p);
    if (parts.some((p) => FAULTS.has(p))) cls.push("fault");
    if (state === "DEAD" || state === "UNKNOWN") cls.push("dead");
    return cls.join(" ");
  }

  function el(tag, attrs = {}, ...children) {
    const node = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (v === null || v === undefined || v === false) continue;
      if (k === "class") node.className = v;
      else if (k === "text") node.textContent = v;
      else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
      else node.setAttribute(k, v === true ? "" : v);
    }
    for (const c of children) if (c !== null && c !== undefined) node.append(c);
    return node;
  }

  function paramMeta(machine, name) {
    const meta = machine && machine.meta;
    if (!meta) return null;
    return meta.params.find((p) => p.name === name) || null;
  }

  /* ----------------------------------------------------------------- client -- */

  class Client {
    constructor() {
      this.machines = new Map(); // name -> {name,state,owner,excluded,manual,allowed,params,meta}
      this.listeners = new Map(); // name -> Set(fn)
      this.allListeners = new Set();
      this.pending = new Map();
      this.queue = [];
      this.nextId = 1;
      this.wantAll = false;
      this.history = new Map(); // "machine.param" -> [[ts, v], ...]
      this.user = null;
      this.local = false;
      this.connect();
    }

    connect() {
      const proto = location.protocol === "https:" ? "wss" : "ws";
      const ws = new WebSocket(`${proto}://${location.host}/ws`);
      this.ws = ws;
      ws.onopen = () => {
        document.body.classList.remove("sm-offline");
        const stored = localStorage.getItem("fsm-user");
        if (stored) this.raw({ op: "user", user: stored });
        const names = [...this.listeners.keys()];
        if (names.length) this.raw({ op: "sub", names });
        if (this.wantAll) this.request("sub_all").then((log) => this.emitAll({ t: "log", entries: log }));
        const q = this.queue;
        this.queue = [];
        for (const m of q) this.raw(m);
      };
      ws.onmessage = (e) => this.onMessage(JSON.parse(e.data));
      ws.onclose = () => {
        document.body.classList.add("sm-offline");
        for (const [, p] of this.pending) p.reject(new Error("connection lost"));
        this.pending.clear();
        setTimeout(() => this.connect(), 1000);
      };
    }

    raw(msg) {
      if (this.ws && this.ws.readyState === 1) this.ws.send(JSON.stringify(msg));
      else this.queue.push(msg);
    }

    request(op, fields = {}) {
      const id = this.nextId++;
      return new Promise((resolve, reject) => {
        this.pending.set(id, { resolve, reject });
        this.raw({ op, id, ...fields });
      });
    }

    send(name, event, kwargs = {}) { return this.request("send", { name, event, kwargs }); }
    set(name, param, value) { return this.request("set", { name, param, value }); }
    control(name, action, kwargs = {}) { return this.request("control", { name, action, kwargs }); }

    subscribe(name, fn) {
      let set = this.listeners.get(name);
      if (!set) {
        set = new Set();
        this.listeners.set(name, set);
        this.raw({ op: "sub", names: [name] });
      }
      set.add(fn);
      const m = this.machines.get(name);
      if (m) fn(m, { t: "machine" });
    }

    unsubscribe(name, fn) {
      const set = this.listeners.get(name);
      if (!set) return;
      set.delete(fn);
      if (set.size === 0) {
        this.listeners.delete(name);
        this.raw({ op: "unsub", names: [name] });
      }
    }

    subscribeAll(fn) {
      this.allListeners.add(fn);
      if (!this.wantAll) {
        this.wantAll = true;
        if (this.ws && this.ws.readyState === 1) {
          this.request("sub_all").then((log) => this.emitAll({ t: "log", entries: log }));
        }
      }
      for (const m of this.machines.values()) fn(m, { t: "machine" });
    }

    emitAll(msg) { for (const fn of this.allListeners) fn(null, msg); }

    record(name, params) {
      for (const [p, pv] of Object.entries(params || {})) {
        if (typeof pv.v !== "number" || pv.q !== "ok") continue;
        const key = name + "." + p;
        let h = this.history.get(key);
        if (!h) { h = []; this.history.set(key, h); }
        const ts = pv.ts || Date.now() / 1000;
        if (h.length && h[h.length - 1][0] === ts) continue;
        h.push([ts, pv.v]);
        const cutoff = Date.now() / 1000 - HISTORY_SECONDS;
        while (h.length && h[0][0] < cutoff) h.shift();
        if (h.length > 20000) h.splice(0, h.length - 20000);
      }
    }

    onMessage(m) {
      switch (m.t) {
        case "hello":
          this.user = m.user;
          this.local = m.local;
          document.dispatchEvent(new CustomEvent("fsm-hello", { detail: m }));
          return;
        case "reply": {
          const p = this.pending.get(m.id);
          if (!p) return;
          this.pending.delete(m.id);
          if (m.ok) p.resolve(m.result);
          else {
            const err = new Error(m.error);
            err.type = m.error_type;
            p.reject(err);
          }
          return;
        }
        case "reload":
          document.dispatchEvent(new CustomEvent("fsm-reload", { detail: m }));
          return;
        case "machine": {
          const old = this.machines.get(m.name);
          const merged = { ...old, ...m };
          if (!m.meta && old && old.meta) merged.meta = old.meta;
          this.machines.set(m.name, merged);
          this.record(m.name, m.params);
          return this.dispatch(m.name, m);
        }
        case "state": {
          const cur = this.machines.get(m.name) || { name: m.name, params: {} };
          Object.assign(cur, {
            state: m.state, owner: m.owner, excluded: m.excluded, manual: m.manual, allowed: m.allowed,
          });
          this.machines.set(m.name, cur);
          return this.dispatch(m.name, m);
        }
        case "params": {
          const cur = this.machines.get(m.name) || { name: m.name };
          cur.params = m.params;
          this.machines.set(m.name, cur);
          this.record(m.name, m.params);
          return this.dispatch(m.name, m);
        }
      }
    }

    dispatch(name, msg) {
      const m = this.machines.get(name);
      for (const fn of this.listeners.get(name) || []) {
        try { fn(m, msg); } catch (e) { console.error(e); }
      }
      for (const fn of this.allListeners) {
        try { fn(m, msg); } catch (e) { console.error(e); }
      }
    }
  }

  const client = new Client();
  window.fsm = client;

  /* ------------------------------------------------------------- user field -- */

  document.addEventListener("fsm-hello", (e) => {
    document.body.classList.toggle("sm-read-only", !!e.detail.read_only);
    const input = document.getElementById("fsm-user");
    if (!input) return;
    input.value = e.detail.user;
    input.onchange = () => {
      localStorage.setItem("fsm-user", input.value);
      client.request("user", { user: input.value }).then((u) => { input.value = u; });
    };
  });

  /* Hot reload: reload when a panel used by this page changed. */
  document.addEventListener("fsm-reload", (e) => {
    const used = new Set([...document.querySelectorAll("[data-panel]")].map((n) => n.dataset.panel));
    for (const inc of document.querySelectorAll("sm-include")) used.add((inc.getAttribute("src") || "").replace(/\.html$/, ""));
    if (location.pathname === "/" ) used.add("overview");
    if (e.detail.panels.some((p) => used.has(p)) || document.querySelector("sm-machine")) {
      location.reload();
    }
  });

  /* ------------------------------------------------------------ base element -- */

  class SmElement extends HTMLElement {
    connectedCallback() {
      const at = this.getAttribute("at");
      if (at) {
        const [x, y] = at.split(",").map(Number);
        this.style.position = "absolute";
        this.style.left = x + "px";
        this.style.top = y + "px";
      }
      this.subs = [];
      this.setup();
    }

    disconnectedCallback() {
      for (const [name, fn] of this.subs) client.unsubscribe(name, fn);
      this.subs = [];
    }

    watch(name, fn) {
      this.subs.push([name, fn]);
      client.subscribe(name, fn);
    }

    setup() {}

    flash(error) {
      this.classList.toggle("sm-error", Boolean(error));
      this.title = error ? `${error.type || "Error"}: ${error.message}` : "";
      let tip = this.querySelector(":scope > .sm-err");
      if (error) {
        if (!tip) { tip = el("span", { class: "sm-err" }); this.append(tip); }
        tip.textContent = `${error.type || "Error"}: ${error.message}`;
      } else if (tip) tip.remove();
    }
  }

  /* <sm-panel title="..."> : a positioned canvas for synoptics */
  class SmPanel extends HTMLElement {
    connectedCallback() {
      this.classList.add("sm-panel");
      const title = this.getAttribute("title");
      if (title && !this.querySelector(":scope > .sm-panel-title")) {
        this.prepend(el("div", { class: "sm-panel-title", text: title }));
      }
    }
  }

  /* <sm-state machine="D::M"> */
  class SmState extends SmElement {
    setup() {
      const name = this.getAttribute("machine");
      this.badge = el("span", { class: stateClasses("UNKNOWN"), text: "UNKNOWN" });
      this.replaceChildren(this.badge);
      this.watch(name, (m) => {
        this.badge.className = stateClasses(m.state);
        this.badge.textContent = m.state;
        this.dataset.state = m.state;
      });
    }
  }

  /* <sm-value param="D::M.p" format="%.2f" label="..."> */
  class SmValue extends SmElement {
    setup() {
      const [name, param] = splitParam(this.getAttribute("param") || "");
      const format = this.getAttribute("format");
      const label = this.getAttribute("label");
      this.val = el("span", { class: "sm-v", text: "—" });
      this.unit = el("span", { class: "sm-unit" });
      this.replaceChildren(...(label ? [el("span", { class: "sm-label", text: label })] : []), this.val, this.unit);
      this.watch(name, (m) => {
        const pv = (m.params || {})[param];
        const meta = paramMeta(m, param);
        this.unit.textContent = meta && meta.unit ? " " + meta.unit : "";
        if (!pv) return;
        this.val.textContent = fmt(pv.v, format);
        const lim = meta && meta.limits;
        const out = lim && typeof pv.v === "number" && (pv.v < lim[0] || pv.v > lim[1]);
        this.className = "q-" + pv.q + (out ? " out-of-limits" : "");
        const polledIn = (meta && meta.polled_in) || [];
        this.title = pv.e ? pv.e : pv.q === "ok" ? ""
          : pv.q === "inactive" ? `not read in this state (read in: ${polledIn.join(", ")})` : pv.q;
        this.dataset.value = pv.v;
      });
    }
  }

  /* <sm-input param="D::M.setting"> : validated numeric/text input for a Setting */
  class SmInput extends SmElement {
    setup() {
      const [name, param] = splitParam(this.getAttribute("param") || "");
      this.input = el("input", { class: "sm-input-field", size: 8 });
      this.button = el("button", { text: "set" });
      this.cur = el("span", { class: "sm-cur" });
      const label = this.getAttribute("label") || param;
      this.replaceChildren(el("span", { class: "sm-label", text: label }), this.input, this.button, this.cur);
      const submit = async () => {
        const m = client.machines.get(name);
        const meta = paramMeta(m, param);
        let value = this.input.value;
        if (meta && (meta.type === "float" || meta.type === "int")) {
          if (value.trim() === "" || Number.isNaN(Number(value))) {
            return this.flash({ type: "SettingRejected", message: `${param}: not a number` });
          }
          value = Number(value);
          if (meta.range && (value < meta.range[0] || value > meta.range[1])) {
            return this.flash({ type: "SettingRejected", message: `${param}: ${value} is outside range [${meta.range[0]}, ${meta.range[1]}]` });
          }
        }
        try {
          await client.set(name, param, value);
          this.flash(null);
        } catch (err) { this.flash(err); }
      };
      this.button.addEventListener("click", submit);
      this.input.addEventListener("keydown", (e) => { if (e.key === "Enter") submit(); });
      this.watch(name, (m) => {
        const meta = paramMeta(m, param);
        if (meta && (meta.type === "float" || meta.type === "int")) {
          this.input.type = "number";
          this.input.step = "any";
          if (meta.range) { this.input.min = meta.range[0]; this.input.max = meta.range[1]; }
        }
        const pv = (m.params || {})[param];
        if (pv) this.cur.textContent = fmt(pv.v) + (meta && meta.unit ? " " + meta.unit : "");
        const allowed = !meta || !meta.allowed_in || (m.state || "").split(",").some((s) => meta.allowed_in.includes(s));
        this.input.disabled = this.button.disabled = !allowed;
      });
    }
  }

  /* <sm-select param="D::M.enum_setting"> */
  class SmSelect extends SmElement {
    setup() {
      const [name, param] = splitParam(this.getAttribute("param") || "");
      this.select = el("select");
      this.replaceChildren(el("span", { class: "sm-label", text: this.getAttribute("label") || param }), this.select);
      this.select.addEventListener("change", async () => {
        try { await client.set(name, param, this.select.value); this.flash(null); } catch (e) { this.flash(e); }
      });
      this.watch(name, (m) => {
        const meta = paramMeta(m, param);
        if (meta && meta.choices && this.select.options.length !== meta.choices.length) {
          this.select.replaceChildren(...meta.choices.map((c) => el("option", { value: c, text: c })));
        }
        const pv = (m.params || {})[param];
        if (pv && pv.v !== null && document.activeElement !== this.select) this.select.value = pv.v;
      });
    }
  }

  /* <sm-toggle param="D::M.bool_setting"> */
  class SmToggle extends SmElement {
    setup() {
      const [name, param] = splitParam(this.getAttribute("param") || "");
      this.box = el("input", { type: "checkbox" });
      this.replaceChildren(el("label", {}, this.box, " " + (this.getAttribute("label") || param)));
      this.box.addEventListener("change", async () => {
        try { await client.set(name, param, this.box.checked); this.flash(null); } catch (e) { this.flash(e); }
      });
      this.watch(name, (m) => {
        const pv = (m.params || {})[param];
        if (pv) this.box.checked = Boolean(pv.v);
      });
    }
  }

  /* ------------------------------------------------------- event arguments -- */

  function eventArgs(machine, event) {
    const meta = machine && machine.meta;
    return (meta && meta.event_args && meta.event_args[event]) || [];
  }

  /* One field of an event's form. `value()` returns undefined for "leave it out" and throws
   * an Error to show to the user. */
  function argField(arg) {
    const numeric = arg.type === "float" || arg.type === "int";
    const has = !arg.required && arg.default !== null && arg.default !== undefined;
    const fail = (text) => { throw new Error(`${arg.name}: ${text}`); };
    let input, value;
    const options = arg.choices || (arg.type === "bool" ? [true, false] : null);
    if (arg.type === "bool" && !arg.required && !arg.nullable) {
      input = el("input", { type: "checkbox" });
      input.checked = Boolean(arg.default);
      value = () => (input.checked === Boolean(arg.default) ? undefined : input.checked);
    } else if (options) {
      // the first, empty option: nothing chosen yet, or None
      const blank = arg.required || arg.nullable || !options.includes(arg.default);
      input = el("select", {},
        blank ? el("option", { value: "", text: "—" }) : null,
        ...options.map((c, i) => el("option", { value: i, text: arg.type === "bool" ? (c ? "yes" : "no") : c })));
      if (has && options.includes(arg.default)) input.value = String(options.indexOf(arg.default));
      const initial = input.value;
      value = () => {
        if (!arg.required && input.value === initial) return undefined;
        if (input.value !== "") return options[Number(input.value)];
        return arg.nullable ? null : arg.required ? fail("choose a value") : undefined;
      };
    } else {
      const text = numeric || arg.type === "str";
      const long = !text && arg.type !== "any";
      input = el(long ? "textarea" : "input", long ? { rows: 2, cols: 28 } : { size: arg.type === "str" ? 20 : 8 });
      if (!text) input.placeholder = "JSON";
      if (numeric) {
        input.type = "number";
        input.step = arg.type === "int" ? "1" : "any";
        if (arg.range) { input.min = arg.range[0]; input.max = arg.range[1]; }
      }
      const initial = !has ? "" : typeof arg.default === "string" ? arg.default : JSON.stringify(arg.default);
      input.value = initial;
      value = () => {
        const raw = input.value;
        if (numeric && input.validity.badInput) fail("not a number");
        if (!arg.required && raw === initial) return undefined;
        if (raw.trim() === "") {
          if (arg.nullable) return null;
          if (arg.required) fail("required");
          return arg.type === "str" ? raw : undefined;
        }
        if (arg.type === "str") return raw;
        if (numeric) {
          const n = Number(raw);
          if (arg.type === "int" && !Number.isInteger(n)) fail("not an integer");
          if (arg.range && (n < arg.range[0] || n > arg.range[1])) fail(`${n} is outside range [${arg.range[0]}, ${arg.range[1]}]`);
          return n;
        }
        try { return JSON.parse(raw); } catch (e) {
          if (/^(dict|list|tuple|set)/.test(arg.type) || /^\s*[[{"]/.test(raw)) fail("not valid JSON");
          return raw;
        }
      };
    }
    input.name = arg.name;
    const hints = [arg.description, arg.range ? `${arg.range[0]} … ${arg.range[1]}` : null].filter(Boolean);
    const node = el("label", { class: "sm-arg", title: hints.join(" — ") || null },
      el("span", { class: "sm-arg-name", text: arg.name + (arg.required ? " *" : "") }), input,
      arg.unit ? el("span", { class: "sm-unit", text: arg.unit }) : null);
    return { name: arg.name, node, input, value };
  }

  /* Buttons of one event, for <sm-button> and <sm-buttons>. A click sends the event; if some
   * argument must be given, it opens a form first ("start…"), and if all of them can be left
   * out, a second button (▾) opens it. `fixed` holds arguments the panel gives. */
  class EventControl {
    constructor(host, name, event, fixed = {}) {
      Object.assign(this, { host, name, event, fixed });
      this.args = [];
      this.allowed = false;
      this.button = el("button", { class: "sm-event", "data-event": event });
      this.dots = el("span", { class: "sm-dots", text: "…" });
      this.more = el("button", { class: "sm-more", "data-event": event, title: `${event} with arguments`, "aria-label": `${event} with arguments`, text: "▾" });
      this.button.addEventListener("click", () => (this.asks() ? this.toggle() : this.send(this.button)));
      this.more.addEventListener("click", () => this.toggle());
      this.nodes = [this.button];
    }

    asks() { return this.args.some((a) => a.required); }

    update(m) {
      this.allowed = ((m && m.allowed) || []).includes(this.event);
      this.button.disabled = this.more.disabled = !this.allowed;
      if (this.submit) this.submit.disabled = !this.allowed || this.sending;
      const args = eventArgs(m, this.event).filter((a) => !(a.name in this.fixed));
      const key = JSON.stringify(args);
      if (key === this.key) return false;
      this.key = key;
      this.args = args;
      if (this.asks()) this.button.append(this.dots); else this.dots.remove();
      // a panel that fixes some arguments has chosen what the click does: no ▾
      const more = args.length && !this.asks() && !Object.keys(this.fixed).length;
      this.nodes = more ? [this.button, this.more] : [this.button];
      return true;
    }

    /* Sends the event; the error, if any, is thrown to the form or shown on the element. */
    async send(button, kwargs = {}, inForm = false) {
      button.disabled = true;
      try {
        await client.send(this.name, this.event, { ...this.fixed, ...kwargs });
        this.host.flash(null);
      } catch (e) {
        if (inForm) throw e;
        this.host.flash(e);
      } finally {
        // a refused or failed event may not change the state, so no update would follow
        this.update(client.machines.get(this.name));
      }
    }

    toggle() {
      if (this.form) return this.close();
      this.host.flash(null);
      this.host.openForm(this);
      const fields = this.args.map(argField);
      const error = el("span", { class: "sm-err", role: "alert" });
      this.submit = el("button", { class: "sm-send", type: "submit", text: "send" });
      this.form = el("form", { class: "sm-argform", "data-event": this.event, novalidate: true },
        el("span", { class: "sm-argform-title", text: this.event.replace(/_/g, " ") }),
        ...fields.map((f) => f.node), this.submit,
        el("button", { type: "button", text: "cancel", onclick: () => this.close() }), error);
      const form = this.form;
      form.addEventListener("keydown", (e) => { if (e.key === "Escape") this.close(); });
      form.addEventListener("submit", async (e) => {
        e.preventDefault();
        if (this.submit.disabled) return;
        error.textContent = "";
        const kwargs = {};
        for (const f of fields) {
          f.node.classList.remove("sm-error");
          try {
            const v = f.value();
            if (v !== undefined) kwargs[f.name] = v;
          } catch (err) {
            f.node.classList.add("sm-error");
            error.textContent = err.message;
            f.input.focus();
            return;
          }
        }
        this.sending = true;
        try {
          await this.send(this.submit, kwargs, true);
          if (this.form === form) this.close();
        } catch (err) {
          if (form.isConnected) error.textContent = `${err.type || "Error"}: ${err.message}`;
          else this.host.flash(err); // closed meanwhile
        } finally {
          this.sending = false;
          this.update(client.machines.get(this.name));
        }
      });
      this.host.append(form);
      this.update(client.machines.get(this.name));
      if (fields.length) fields[0].input.focus();
    }

    close() {
      if (!this.form) return;
      this.form.remove();
      this.form = this.submit = null;
    }
  }

  /* <sm-button machine="D::M" event="start" args='{"run": 1}'>Start</sm-button> */
  class SmButton extends SmElement {
    setup() {
      const name = this.getAttribute("machine");
      const event = this.getAttribute("event");
      if (!this.control) {
        let fixed = {}, bad = null;
        try { fixed = JSON.parse(this.getAttribute("args") || "{}"); } catch (e) { bad = e; }
        if (!bad && (fixed === null || typeof fixed !== "object" || Array.isArray(fixed))) bad = new Error("not an object");
        this.control = new EventControl(this, name, event, bad ? {} : fixed);
        const button = this.control.button;
        button.append(...this.childNodes);
        if (!button.textContent.trim()) button.textContent = event;
        this.replaceChildren(button);
        if (bad) { // never send an event without the arguments the panel meant
          button.disabled = true;
          this.flash({ type: "args", message: `not a JSON object: ${this.getAttribute("args")}` });
          this.control = { broken: true };
        }
      }
      if (this.control.broken) return;
      this.watch(name, (m) => {
        if (!this.control.update(m)) return;
        this.control.more.remove();
        this.control.button.after(...this.control.nodes.slice(1));
      });
    }

    openForm() {}
  }

  /* <sm-buttons machine="D::M" only="a,b"> : the buttons of each allowed event */
  class SmButtons extends SmElement {
    setup() {
      const name = this.getAttribute("machine");
      const only = (this.getAttribute("only") || "").split(",").map((s) => s.trim()).filter(Boolean);
      this.classList.add("sm-buttons");
      this.controls = this.controls || new Map();
      this.watch(name, (m) => {
        const auto = new Set((m.meta && m.meta.automatic) || []);
        const events = (m.allowed || []).filter((e) => (only.length ? only.includes(e) : !auto.has(e)));
        const urgent = new Set((m.meta && m.meta.interrupting) || []);
        let changed = false;
        for (const ev of events) {
          if (this.controls.has(ev)) continue;
          const control = new EventControl(this, name, ev);
          control.button.textContent = ev.replace(/_/g, " ");
          this.controls.set(ev, control);
        }
        // the others too: a form that is open while its event is not allowed cannot be sent
        for (const control of this.controls.values()) changed = control.update(m) || changed;
        for (const ev of events) this.controls.get(ev).button.classList.toggle("sm-interrupting", urgent.has(ev));
        const key = events.join(",");
        if (!changed && key === this.dataset.events && this.children.length) return;
        this.dataset.events = key;
        const buttons = events.flatMap((ev) => this.controls.get(ev).nodes);
        if (!only.length) {
          // interrupts the running command and drops the waiting ones (decision D17)
          const abort = el("button", { class: "sm-abort", title: "interrupt the running command", text: "abort" });
          abort.addEventListener("click", async () => {
            try { await client.control(name, "abort"); this.flash(null); } catch (e) { this.flash(e); }
          });
          buttons.push(abort);
        }
        // an open form stays where it is: moving it would take the focus from its fields
        for (const node of [...this.children]) if (!node.matches(".sm-argform")) node.remove();
        this.prepend(...buttons);
      });
    }

    openForm(control) { // one at a time
      for (const other of this.controls.values()) if (other !== control) other.close();
    }
  }

  /* <sm-owner machine="D::M"> : owner + take/release */
  class SmOwner extends SmElement {
    setup() {
      const name = this.getAttribute("machine");
      this.text = el("span", { class: "sm-owner-name" });
      this.take = el("button", { text: "take" });
      this.release = el("button", { text: "release" });
      this.replaceChildren(this.text, this.take, this.release);
      this.take.addEventListener("click", async () => {
        try { await client.request("take", { name }); this.flash(null); } catch (e) { this.flash(e); }
      });
      this.release.addEventListener("click", async () => {
        try { await client.request("release", { name }); this.flash(null); } catch (e) { this.flash(e); }
      });
      this.watch(name, (m) => {
        this.text.textContent = m.owner ? `owner: ${m.owner}` : "unowned";
        this.release.hidden = !m.owner;
      });
    }
  }

  /* <sm-trend params="D::M.a,D::N.b" span="10m"> : in-browser ring-buffer trend */
  class SmTrend extends SmElement {
    setup() {
      const refs = (this.getAttribute("params") || "").split(",").map((s) => s.trim()).filter(Boolean);
      const span = this.getAttribute("span") || "5m";
      const m = /^(\d+(?:\.\d+)?)([smh]?)$/.exec(span) || [null, "300", "s"];
      this.seconds = Number(m[1]) * ({ "": 1, s: 1, m: 60, h: 3600 })[m[2]];
      this.canvas = el("canvas", { width: this.getAttribute("width") || 360, height: this.getAttribute("height") || 110 });
      this.legend = el("div", { class: "sm-legend" });
      this.replaceChildren(this.canvas, this.legend);
      this.keys = refs.map((r) => splitParam(r).join("."));
      this.colors = ["#2563eb", "#dc2626", "#16a34a", "#9333ea", "#ea580c", "#0891b2"];
      this.legend.replaceChildren(...refs.map((r, i) => el("span", { style: `color:${this.colors[i % 6]}`, text: "● " + splitParam(r)[1] + " " })));
      const names = new Set(refs.map((r) => splitParam(r)[0]));
      for (const n of names) this.watch(n, () => this.schedule());
      this.timer = setInterval(() => this.schedule(), 1000);
    }
    disconnectedCallback() { super.disconnectedCallback(); clearInterval(this.timer); }
    schedule() {
      if (this.raf) return;
      this.raf = requestAnimationFrame(() => { this.raf = null; this.draw(); });
    }
    draw() {
      const ctx = this.canvas.getContext("2d");
      const w = this.canvas.width, h = this.canvas.height;
      ctx.clearRect(0, 0, w, h);
      const now = Date.now() / 1000, t0 = now - this.seconds;
      const series = this.keys.map((k) => (client.history.get(k) || []).filter((p) => p[0] >= t0));
      if (!series.some((s) => s.length)) return;
      ctx.strokeStyle = "#ddd";
      ctx.strokeRect(0.5, 0.5, w - 1, h - 1);
      ctx.font = "10px sans-serif";
      // each series is scaled to its own range (units differ); labels on the left
      series.forEach((pts, i) => {
        if (!pts.length) return;
        const vals = pts.map((p) => p[1]);
        let lo = Math.min(...vals), hi = Math.max(...vals);
        if (lo === hi) { lo -= 1; hi += 1; }
        const color = this.colors[i % 6];
        ctx.fillStyle = color;
        ctx.fillText(fmt(hi), 3 + i * 48, 11);
        ctx.fillText(fmt(lo), 3 + i * 48, h - 3);
        const y = (v) => h - ((v - lo) / (hi - lo)) * (h - 24) - 12;
        ctx.strokeStyle = color;
        ctx.beginPath();
        pts.forEach(([t, v], j) => {
          const x = ((t - t0) / this.seconds) * w;
          if (j === 0) ctx.moveTo(x, y(v)); else ctx.lineTo(x, y(v));
        });
        ctx.lineTo(w, y(pts[pts.length - 1][1]));
        ctx.stroke();
      });
    }
  }

  /* <sm-diagram machine="D::M"> : diagram with the active state highlighted */
  class SmDiagram extends SmElement {
    setup() {
      const name = this.getAttribute("machine");
      this.loaded = false;
      const highlight = (m) => {
        const active = new Set((m.state || "").split(","));
        for (const g of this.querySelectorAll("g.sm-st")) g.classList.toggle("active", active.has(g.dataset.state));
      };
      this.watch(name, (m) => {
        if (!this.loaded && m.meta) {
          this.loaded = true;
          fetch(`/diagram/${encodeURIComponent(name)}.svg`).then((r) => (r.ok ? r.text() : "")).then((svg) => {
            this.innerHTML = svg;
            highlight(client.machines.get(name) || m);
          });
        }
        highlight(m);
      });
    }
  }

  /* <sm-include src="psu_row.html" machine="PSU::ps2"> : reusable symbols with $vars */
  class SmInclude extends HTMLElement {
    async connectedCallback() {
      if (this.dataset.loaded) return;
      this.dataset.loaded = "1";
      const src = this.getAttribute("src");
      const r = await fetch(`/panels/${src}`);
      if (!r.ok) { this.textContent = `missing panel ${src}`; return; }
      let text = await r.text();
      for (const attr of this.attributes) {
        if (attr.name === "src") continue;
        text = text.split("$" + attr.name).join(attr.value);
      }
      this.innerHTML = text;
    }
  }

  /* <sm-machine machine="D::M"> : the machine's Panel layout, or a generated panel */
  class SmMachine extends SmElement {
    setup() {
      const name = this.getAttribute("machine");
      this.classList.add("sm-machine-panel");
      this.built = false;
      this.watch(name, (m) => {
        if (this.built || !m.meta) return;
        this.built = true;
        this.build(name, m);
      });
    }

    build(name, m) {
      const meta = m.meta;
      const panel = meta.panel || {};
      const hide = new Set(panel.hide || []);
      const header = el("header", {},
        el("a", { class: "sm-name", href: `/m/${name}`, text: panel.title || name }),
        el("sm-state", { machine: name }),
        el("sm-owner", { machine: name }));
      if (panel.title) header.append(el("small", { class: "sm-sub", text: name }));
      const body = el("div", { class: "sm-body" });
      if (panel.layout) {
        for (const w of panel.layout) body.append(this.widget(name, w, meta));
      } else {
        body.append(this.generated(name, meta, hide));
      }
      this.replaceChildren(header, body);
    }

    paramWidget(name, p, kind, extra = {}) {
      const ref = `${name}.${p.name}`;
      const label = extra.label || p.name;
      if (kind === "big") return el("sm-value", { param: ref, label, format: extra.format, class: "big" });
      if (kind === "value") return el("sm-value", { param: ref, label, format: extra.format });
      if (kind === "toggle") return el("sm-toggle", { param: ref, label });
      if (kind === "select") return el("sm-select", { param: ref, label });
      return el("sm-input", { param: ref, label });
    }

    generated(name, meta, hide) {
      const box = el("div", { class: "sm-generated" });
      const rows = el("div", { class: "sm-params" });
      const numeric = [];
      for (const p of meta.params) {
        if (hide.has(p.name)) continue;
        let kind = "value";
        if (p.kind === "setting") kind = p.type === "bool" ? "toggle" : p.choices ? "select" : "input";
        rows.append(el("div", { class: "sm-row" }, this.paramWidget(name, p, kind)));
        if (p.kind === "monitored" && (p.type === "float" || p.type === "int")) numeric.push(`${name}.${p.name}`);
      }
      box.append(el("sm-buttons", { machine: name }), rows);
      if (numeric.length) box.append(el("sm-trend", { params: numeric.join(","), span: "5m" }));
      box.append(el("sm-diagram", { machine: name }));
      return box;
    }

    widget(name, w, meta) {
      const pmeta = (n) => meta.params.find((p) => p.name === n) || { name: n };
      switch (w.kind) {
        case "row": return el("div", { class: "sm-flex-row" }, ...w.children.map((c) => this.widget(name, c, meta)));
        case "col": return el("div", { class: "sm-flex-col" }, ...w.children.map((c) => this.widget(name, c, meta)));
        case "big": case "value": case "input": case "toggle": case "select":
          return this.paramWidget(name, pmeta(w.param), w.kind, w);
        case "buttons": return el("sm-buttons", { machine: name, only: w.only ? w.only.join(",") : null });
        case "trend": return el("sm-trend", { params: w.params.map((p) => `${name}.${p}`).join(","), span: w.span });
        case "state": return el("sm-state", { machine: name });
        case "diagram": return el("sm-diagram", { machine: name });
        case "html": {
          const d = el("div", { class: "sm-raw" });
          d.innerHTML = w.raw.split("$machine").join(name);
          return d;
        }
        default: return el("span", { text: `?${w.kind}` });
      }
    }
  }

  /* <sm-overview> : live machine list, faults pinned at the top */
  class SmOverview extends HTMLElement {
    connectedCallback() {
      this.rows = new Map();
      client.subscribeAll((m) => { if (m) { this.rows.set(m.name, m); this.schedule(); } });
    }
    schedule() {
      if (this.raf) return;
      this.raf = requestAnimationFrame(() => { this.raf = null; this.render(); });
    }
    render() {
      const list = [...this.rows.values()].sort((a, b) => {
        const fa = isFault(a), fb = isFault(b);
        return fa === fb ? a.name.localeCompare(b.name) : fa ? -1 : 1;
      });
      const body = el("tbody");
      for (const m of list) {
        const flags = [];
        if (m.manual) flags.push("MANUAL");
        if (m.excluded && m.excluded.length) flags.push(`excl: ${m.excluded.join(", ")}`);
        const link = el("a", { href: `/m/${m.name}`, "hx-get": `/fragment/machine/${m.name}`, "hx-target": "#detail", "hx-push-url": "false", text: m.name });
        body.append(el("tr", { class: `${isFault(m) ? "fault" : ""} ${m.state === "DEAD" || m.state === "UNKNOWN" ? "dead" : ""}`, "data-machine": m.name },
          el("td", {}, link),
          el("td", {}, el("span", { class: stateClasses(m.state), text: m.state })),
          el("td", { text: m.owner || "" }),
          el("td", { class: "sm-flags", text: flags.join(" ") })));
      }
      const table = el("table", { class: "sm-table" },
        el("thead", {}, el("tr", {}, el("th", { text: "machine" }), el("th", { text: "state" }), el("th", { text: "owner" }), el("th"))),
        body);
      this.replaceChildren(table);
      if (window.htmx) window.htmx.process(this);
    }
  }

  function isFault(m) {
    return (m.state || "").split(",").some((s) => FAULTS.has(s));
  }

  /* <sm-log> : live transition log */
  class SmLog extends HTMLElement {
    connectedCallback() {
      this.list = el("ol", { class: "sm-log", reversed: true });
      this.replaceChildren(this.list);
      client.subscribeAll((m, msg) => {
        if (msg.t === "log") for (const e of msg.entries) this.add(e);
        else if (msg.t === "state" && msg.event) this.add(msg);
      });
    }
    add(e) {
      const t = new Date((e.ts || Date.now() / 1000) * 1000).toLocaleTimeString();
      const li = el("li", { class: FAULTS.has(e.state) ? "fault" : "" },
        el("time", { text: t }), ` ${e.name} `, el("b", { text: e.state }),
        ` ← ${e.source || "?"} on ${e.event}${e.sender ? " by " + e.sender : ""}`);
      this.list.prepend(li);
      while (this.list.children.length > 200) this.list.lastChild.remove();
    }
  }

  const elements = {
    "sm-panel": SmPanel, "sm-state": SmState, "sm-value": SmValue, "sm-input": SmInput,
    "sm-select": SmSelect, "sm-toggle": SmToggle, "sm-button": SmButton, "sm-buttons": SmButtons,
    "sm-owner": SmOwner, "sm-trend": SmTrend, "sm-diagram": SmDiagram, "sm-include": SmInclude,
    "sm-machine": SmMachine, "sm-overview": SmOverview, "sm-log": SmLog,
  };
  for (const [tag, cls] of Object.entries(elements)) customElements.define(tag, cls);
})();
