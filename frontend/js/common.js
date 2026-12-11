window.OS = {
  tokenKey: "objshard_token",
  getToken() {
    try { return sessionStorage.getItem(this.tokenKey) || ""; } catch (_) { return ""; }
  },
  setToken(token) {
    try {
      if (token) sessionStorage.setItem(this.tokenKey, token);
      else sessionStorage.removeItem(this.tokenKey);
    } catch (_) {}
  },
  headers(extra) {
    const h = Object.assign({}, extra || {});
    const token = this.getToken();
    if (token) h["X-Objshard-Token"] = token;
    return h;
  },
  wireChrome() {
    const btn = document.getElementById("btn-logout");
    if (btn && !btn.dataset.bound) {
      btn.dataset.bound = "1";
      btn.onclick = async () => {
        try { await this.post("/api/logout", {}); } catch (_) {}
        this.setToken("");
        location.href = "/login";
      };
    }
    document.querySelectorAll("nav.os-top a").forEach((a) => {
      const href = a.getAttribute("href") || "";
      if (location.pathname.endsWith(href)) a.classList.add("active");
    });
  },
  chipForStatus(st) {
    const s = String(st || "");
    if (["缺口", "摘要不符", "尺寸越界", "已中止", "已过期", "失败"].some((x) => s.indexOf(x) >= 0)) {
      return '<span class="chip warn">' + s + "</span>";
    }
    if (["已签发", "已合并", "已核对", "已完成", "策略生效", "待出站"].some((x) => s.indexOf(x) >= 0)) {
      return '<span class="chip ok">' + s + "</span>";
    }
    return '<span class="chip">' + s + "</span>";
  },
  // 合并期标称片长锁：三页共用同一块渲染，口径唯一。
  renderPartLock(el, payload, opts) {
    if (!el) return;
    const board = payload && payload.board ? payload.board : payload || {};
    const one = payload && payload.view ? payload.view : null;
    const views = (board && board.views) || [];
    const focused = one || views.find((v) => v.merge_in_progress) || views[0] || null;
    const parts = [];
    if (board.banner) {
      parts.push('<div class="partlock-banner chip warn">' + board.banner + "</div>");
    }
    if (focused) {
      const stateChip = focused.merge_in_progress
        ? '<span class="chip warn">合并进行中</span>'
        : (focused.new_size_effective ? '<span class="chip ok">新片长已生效</span>' : '<span class="chip">片长已锁定</span>');
      const rowsOut = [
        "<tr><th>合并号</th><td>" + (focused.merge_no || "—") + "</td></tr>",
        "<tr><th>会话号</th><td>" + (focused.session_no || "—") + "</td></tr>",
        "<tr><th>合并状态</th><td>" + stateChip + "</td></tr>",
        "<tr><th>现行标称片长</th><td><strong>" + (focused.display || "—") + "</strong></td></tr>",
        "<tr><th>启动时锁定片长</th><td>" + (focused.locked_size != null ? focused.locked_size + "MB" : "—") + "</td></tr>",
        "<tr><th>新片长生效</th><td>" + (focused.new_size_effective ? "是" : "否（合并未收口）") + "</td></tr>",
        "<tr><th>拒改提示</th><td>" + (focused.banner || "—") + "</td></tr>"
      ].join("");
      parts.push('<table class="partlock-table">' + rowsOut + "</table>");
      if (focused.note) parts.push('<p class="muted">' + focused.note + "</p>");
    }
    if (views.length > 1) {
      const list = views.map((v) =>
        '<div class="chip ' + (v.merge_in_progress ? "warn" : "ok") + '">' + (v.merge_no || "—") +
        " · " + (v.display || "—") + (v.merge_in_progress ? " · 运行中拒改" : "") + "</div>"
      ).join(" ");
      parts.push('<p class="muted">全链合并任务：</p>' + list);
    }
    if (!views.length && !focused) parts.push('<p class="muted">暂无合并任务锁记录</p>');
    if (opts && opts.allowForm && focused && focused.change_allowed) {
      parts.push(
        '<form id="partlock-form" class="grid-form">' +
        '<label>合并号<input name="merge_no" value="' + (focused.merge_no || "") + '" readonly /></label>' +
        '<label>新标称片长<input name="part_size" type="number" step="any" placeholder="MB" /></label>' +
        '<button type="submit">提交改参</button></form>'
      );
    }
    el.innerHTML = parts.join("");
    const form = document.getElementById("partlock-form");
    if (form) {
      form.onsubmit = async (ev) => {
        ev.preventDefault();
        try {
          const fd = new FormData(form);
          const body = { merge_no: fd.get("merge_no"), part_size: fd.get("part_size") };
          const base = (one || focused || {});
          if (base.effective_size != null) body.expected_size = base.effective_size;
          if (base.revision != null) body.expected_revision = base.revision;
          const out = await this.post("/api/partlock/change", body);
          this.flash("片长改参已生效：" + (out.display || ""), false);
          if (opts && opts.onChanged) await opts.onChanged();
        } catch (ex) { this.flash(ex.message || String(ex), true); }
      };
    }
    return focused;
  },
  async loadPartLock(el, opts) {
    if (!el) return null;
    try {
      const data = await this.get("/api/partlock/board");
      this.renderPartLock(el, data, opts);
      return data;
    } catch (ex) {
      el.innerHTML = '<p class="chip warn">片长锁加载失败：' + (ex.message || ex) + "</p>";
      return null;
    }
  },
  async boot(title) {
    this.wireChrome();
    let me = null;
    try { me = await this.get("/api/me"); } catch (_) { me = null; }
    if (!me || !me.user) { location.href = "/login"; return; }
    const banner = document.getElementById("session-banner");
    if (banner) banner.textContent = me.user.username + " · " + me.user.role + (title ? " · " + title : "");
    if (me.user.role !== "dispatcher") {
      document.querySelectorAll("[data-write-only]").forEach((el) => {
        el.style.opacity = "0.55";
        el.querySelectorAll("input,button,select,textarea").forEach((node) => { node.disabled = true; });
      });
    }
    this.renderChainHint();
  },
  renderChainHint() {
    const box = document.getElementById("triage-hint");
    if (!box) return;
    this.get("/api/gate/triage").then((data) => {
      if (!data.items || !data.items.length) {
        box.innerHTML = '<span class="chip ok">当前无阻断提示</span>';
        return;
      }
      box.innerHTML = "<p class=\"muted\">共 " + data.count + " 条</p><ul>" +
        data.items.slice(0, 12).map((item) => "<li>" + this.chipForStatus(item.kind) + " " + item.ref + " · " + item.text + "</li>").join("") +
        "</ul>";
    }).catch((err) => { box.textContent = err.message || String(err); });
  },
  renderReadiness(el, readiness) {
    if (!el || !readiness) return;
    el.innerHTML = "<p>" + (readiness.summary_zh || "") + "</p>" + (readiness.checks || []).map((item) =>
      '<div class="chip ' + (item.ok ? "ok" : "warn") + '">' + item.title + (item.ok ? " 可继续" : " 阻断") + "</div> <span class=\"muted\">" + item.detail + "</span><br/>"
    ).join("");
  },
  async get(url) {
    const r = await fetch(url, { credentials: "same-origin", headers: this.headers() });
    if (r.status === 401) { this.setToken(""); location.href = "/login"; throw new Error("未登录"); }
    return r.json();
  },
  async post(url, body) {
    const r = await fetch(url, {
      method: "POST",
      credentials: "same-origin",
      headers: this.headers({ "Content-Type": "application/json" }),
      body: JSON.stringify(body || {})
    });
    const data = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(data.error || data.reason || ("HTTP " + r.status));
    return data;
  },
  async api(method, url, body) {
    if (method === "GET") return this.get(url);
    const data = await this.post(url, body);
    if (data.token) this.setToken(data.token);
    return data;
  },
  renderTable(el, rows, prefer) {
    if (!el) return;
    if (!rows || !rows.length) { el.innerHTML = "<p class=\"muted\">暂无数据</p>"; return; }
    const keys = prefer && prefer.length ? [...new Set([...prefer, ...Object.keys(rows[0])])] : Object.keys(rows[0]);
    el.innerHTML = "<table><thead><tr>" + keys.map((key) => "<th>" + key + "</th>").join("") + "</tr></thead><tbody>" +
      rows.map((row) => "<tr>" + keys.map((key) => {
        if (key === "status") return "<td>" + OS.chipForStatus(row[key]) + "</td>";
        return "<td>" + (row[key] ?? "") + "</td>";
      }).join("") + "</tr>").join("") + "</tbody></table>";
  },
  flash(msg, err) {
    const bar = document.getElementById("flash-bar");
    if (!bar) { alert(msg); return; }
    bar.classList.remove("hidden");
    bar.classList.toggle("err", !!err);
    bar.textContent = String(msg && msg.message ? msg.message : msg);
  }
};
OS.wireChrome();
