// Injected into the Termius primary renderer. Installs window.__kc.
// Every function returns WHITELISTED fields only: the Redux entities hold
// decrypted secrets (identity.password, private keys), so nothing is ever
// passed through wholesale.
(() => {

  const findStore = () => {
    const root = document.getElementById('root');
    const key = root && Object.keys(root).find(k => k.startsWith('__reactContainer'));
    if (!key) return null;
    const seen = new WeakSet();
    let queue = [root[key]], depth = 0;
    while (queue.length && depth < 80) {
      const next = [];
      for (const f of queue) {
        if (!f || typeof f !== 'object' || seen.has(f)) continue;
        seen.add(f);
        const p = f.memoizedProps;
        try {
          if (p && p.store && typeof p.store.getState === 'function') return p.store;
          if (p && p.value && p.value.store && typeof p.value.store.getState === 'function') return p.value.store;
        } catch (e) {}
        if (f.child) next.push(f.child);
        if (f.sibling) next.push(f.sibling);
      }
      queue = next; depth++;
    }
    return null;
  };

  // Locate the terminalApi object (owns the xterm Terminal) behind one .xterm element.
  const apiFromElement = el => {
    const seeds = [];
    let node = el;
    for (let up = 0; node && up < 10; up++, node = node.parentElement)
      for (const k of Object.keys(node)) if (k.startsWith('__react')) seeds.push(node[k]);
    const seen = new WeakSet();
    let queue = seeds, depth = 0;
    while (queue.length && depth < 12) {
      const next = [];
      for (const obj of queue) {
        if (!obj || typeof obj !== 'object' || obj instanceof Node || seen.has(obj)) continue;
        seen.add(obj);
        try {
          if (obj.terminal && obj.terminal.buffer && typeof obj.terminal.cols === 'number' && obj.id) return obj;
        } catch (e) {}
        let keys; try { keys = Object.keys(obj); } catch (e) { continue; }
        if (keys.length > 300) continue;
        for (const k of keys) {
          let v; try { v = obj[k]; } catch (e) { continue; }
          if (v && typeof v === 'object') next.push(v);
        }
      }
      queue = next; depth++;
    }
    return null;
  };

  // Termius' mediator pool holds one mediator per live terminal, keyed by session
  // id, whether or not its tab is mounted in the DOM. It is passed down as
  // props.singletons.mediatorPool a few fiber levels below the root.
  let pool = null;
  const findPool = () => {
    if (pool && pool.mediatorMap instanceof Map) return pool;
    const root = document.getElementById('root');
    const key = root && Object.keys(root).find(k => k.startsWith('__reactContainer'));
    if (!key) return null;
    const queue = [root[key]];
    for (let visited = 0; queue.length && visited < 20000; visited++) {
      const f = queue.shift();
      if (!f) continue;
      try {
        const mp = f.memoizedProps && f.memoizedProps.singletons
          && f.memoizedProps.singletons.mediatorPool;
        if (mp && mp.mediatorMap instanceof Map) return (pool = mp);
      } catch (e) {}
      if (f.child) queue.push(f.child);
      if (f.sibling) queue.push(f.sibling);
    }
    return null;
  };

  // The same React context also carries connectionMap, which maps a tab id to the live
  // connection descriptor (host, delegate, abortController, ...). SFTP needs both.
  let services = null;
  const findServices = () => {
    if (services && services.connectionMap instanceof Map && services.mediatorPool) {
      return services;
    }
    const root = document.getElementById('root');
    const key = root && Object.keys(root).find(k => k.startsWith('__reactContainer'));
    if (!key) return null;
    const queue = [root[key]];
    const seen = new WeakSet();
    for (let visited = 0; queue.length && visited < 40000; visited++) {
      const f = queue.shift();
      if (!f || typeof f !== 'object' || seen.has(f)) continue;
      seen.add(f);
      try {
        const p = f.memoizedProps;
        const v = (p && p.value && p.value.connectionMap instanceof Map
          && p.value.mediatorPool) ? p.value
          : (p && p.singletons && p.singletons.connectionMap instanceof Map
            && p.singletons.mediatorPool) ? p.singletons : null;
        if (v) return (services = v);
      } catch (e) {}
      if (f.child) queue.push(f.child);
      if (f.sibling) queue.push(f.sibling);
    }
    return null;
  };

  // Termius' tab bar is the component that owns the close action; the Redux action needs
  // the tab PATH ("/tabs/terminals/<uuid>"), not the terminal/session uuid. The props are
  // the stable public surface here (onCloseTab + onActiveTabChange), so find every fiber
  // that carries them and try the path on each until the tab really disappears.
  const findCloseHandlers = () => {
    const root = document.getElementById('root');
    const key = root && Object.keys(root).find(k => k.startsWith('__reactContainer'));
    if (!key) return [];
    const queue = [root[key]];
    const seen = new WeakSet();
    const out = [];
    for (let visited = 0; queue.length && visited < 60000; visited++) {
      const f = queue[visited];
      if (!f || typeof f !== 'object' || seen.has(f)) continue;
      seen.add(f);
      try {
        const p = f.memoizedProps;
        if (p && typeof p.onCloseTab === 'function'
            && typeof p.onActiveTabChange === 'function') out.push(f);
      } catch (e) {}
      if (f.child) queue.push(f.child);
      if (f.sibling) queue.push(f.sibling);
    }
    return out;
  };

  // The tab id accepted by UPDATE_TAB_TITLE is the tab PATH, not the terminal/session
  // uuid. This is the same mapping closeTab needs.
  const terminalTabEntry = id => {
    const st = state();
    const all = st.terminal && st.terminal.all ? st.terminal.all : {};
    if (!all[id]) {
      throw new Error('tab ' + String(id).slice(0, 8) + ' is not open in Termius');
    }
    const rawTabs = st.terminal.tabs;
    const tabs = Array.isArray(rawTabs) ? rawTabs
      : (rawTabs && typeof rawTabs === 'object' ? Object.values(rawTabs) : []);
    const matches = tabs.filter(t => t && t.terminalId === id
      && (t.tabType === undefined || t.tabType === null || t.tabType === 'terminalTab'));
    if (matches.length === 0) {
      throw new Error('tab ' + String(id).slice(0, 8) + ' has no tab path in '
        + 'state.terminal.tabs; Termius may be mid-update');
    }
    if (matches.length > 1) {
      throw new Error('tab ' + String(id).slice(0, 8) + ' has ' + matches.length
        + ' tab paths; refusing to guess');
    }
    const path = matches[0].id;
    if (!path) throw new Error('the tab path for ' + String(id).slice(0, 8) + ' is empty');
    return { path, entry: matches[0], all: all[id] };
  };

  // ---- SFTP over the tab's EXISTING ssh2 connection ------------------------
  // Opening the subsystem on the same client keeps the tab itself untouched (we close
  // only the SFTP channel, never the client). c.end would close the whole SSH session.
  const nodeRequire = name => {
    if (typeof require !== 'function') {
      throw new Error('Termius renderer does not expose Node require; SFTP is unavailable');
    }
    return require(name);
  };

  const sftpClose = c => {
    try { if (c && c.fs && typeof c.fs.close === 'function') c.fs.close(); } catch (e) {}
  };

  const openSftp = (id, timeoutMs) => new Promise((resolve, reject) => {
    const svc = findServices();
    if (!svc) {
      return reject(new Error('Termius connection services were not found; open a '
        + 'terminal tab once and retry'));
    }
    let m = null;
    try { m = svc.mediatorPool.mediatorMap.get(id) || null; } catch (e) {}
    if (!m && svc.mediatorPool && typeof svc.mediatorPool.getOrCreateInstance === 'function') {
      try { m = svc.mediatorPool.getOrCreateInstance(id); }
      catch (e) { return reject(new Error('no terminal for tab ' + String(id).slice(0, 8)
        + ': ' + e.message)); }
    }
    let conn = null;
    try { conn = svc.connectionMap.get(id) || null; } catch (e) {}
    if (!m || !conn) {
      return reject(new Error('tab ' + String(id).slice(0, 8) + ' has no live connection '
        + '(connect it first)'));
    }
    if (conn.protocol !== 'ssh') {
      return reject(new Error('SFTP needs an SSH tab; this tab is '
        + (conn.protocol || 'unknown')));
    }
    let provider = null;
    try {
      provider = m._resolveShellProvider({
        connection: conn, multiplayerApi: m.multiplayerApi,
      });
    } catch (e) {
      return reject(new Error('could not resolve the SSH service: ' + e.message));
    }
    if (!provider || typeof provider.fs !== 'function') {
      return reject(new Error('this Termius build does not expose an SFTP provider'));
    }
    const ssh = provider.serviceProvider && provider.serviceProvider.ssh;
    if (ssh && ssh.clients instanceof Map && !ssh.clients.has(conn.id)) {
      return reject(new Error('tab ' + String(id).slice(0, 8) + ' is not connected over SSH'));
    }

    let sftpError = null;
    const base = conn.delegate || {};
    const delegate = new Proxy(base, {
      get(t, k) {
        if (k === 'onError') return e => { sftpError = e; };
        if (k === 'onLogMessage') return () => {};
        const v = t[k];
        return typeof v === 'function' ? v.bind(t) : v;
      },
    });
    const request = Object.create(conn);
    request.delegate = delegate;

    let settled = false;
    const timer = setTimeout(() => {
      if (settled) return;
      settled = true;
      reject(new Error('opening the SFTP subsystem timed out'));
    }, Math.max(5000, Math.min(30000, timeoutMs || 15000)));
    const finish = e => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      reject(e);
    };
    try {
      provider.fs(request, {
        onReady(c) {
          if (settled) { sftpClose(c); return; }
          settled = true;
          clearTimeout(timer);
          resolve(c);
        },
        onFinished() {
          const e = sftpError && (sftpError.message || sftpError.title);
          finish(new Error(e ? String(e) : 'SFTP subsystem is not available'));
        },
      });
    } catch (e) {
      finish(e);
    }
  });

  const runWithTimeout = (promise, timeoutMs, onTimeout) => {
    const p = Promise.resolve(promise);
    p.catch(() => {});        // the race may reject first; do not report an unhandled one
    let timer = null;
    const timeout = new Promise((_, reject) => {
      timer = setTimeout(() => {
        try { if (onTimeout) onTimeout(); } catch (e) {}
        reject(new Error('SFTP transfer timed out after '
          + Math.max(1, Math.round(timeoutMs / 1000)) + 's'));
      }, timeoutMs);
    });
    return Promise.race([p, timeout]).finally(() => { if (timer) clearTimeout(timer); });
  };

  // Per-transfer upload counters. pipeLocalToSftp bumps `bytes` as the local read stream
  // is consumed, so progress can be polled by reading a JS variable -- no SFTP request is
  // added while the write stream is still running on the tab's connection. The slot is
  // the transfer key when the caller supplies one (concurrent uploads on the same tab
  // must not overwrite each other), and the tab id otherwise (old callers).
  const xferStats = new Map();
  const xferSlot = (id, key) => (key == null ? id : key);

  const pipeLocalToSftp = (c, localPath, remotePath, mode, stats) => new Promise((resolve, reject) => {
    const fs = nodeRequire('fs');
    const rs = fs.createReadStream(localPath);
    let ws;
    try {
      ws = c.createWriteStream(remotePath, { mode: mode == null ? 0o600 : mode });
    } catch (e) {
      try { rs.destroy(); } catch (e2) {}
      return reject(e);
    }
    let done = false;
    const finish = err => {
      if (done) return;
      done = true;
      if (stats) {
        stats.done = !err;
        stats.error = err ? String(err.message || err) : null;
      }
      try { rs.destroy(); } catch (e) {}
      try { ws.destroy(); } catch (e) {}
      if (err) reject(err); else resolve();
    };
    if (stats) rs.on('data', chunk => { stats.bytes += chunk.length; });
    rs.on('error', finish);
    ws.on('error', finish);
    ws.on('finish', () => finish());
    ws.on('close', () => finish());
    rs.pipe(ws);
  });

  const hashSftpFile = (c, remotePath) => new Promise((resolve, reject) => {
    const crypto = nodeRequire('crypto');
    const rs = c.createReadStream(remotePath);
    const hash = crypto.createHash('md5');
    let n = 0, done = false;
    const finish = err => {
      if (done) return;
      done = true;
      try { rs.destroy(); } catch (e) {}
      if (err) reject(err);
      else resolve({ size: n, md5: hash.digest('hex') });
    };
    rs.on('data', d => { n += d.length; hash.update(d); });
    rs.on('end', () => finish());
    rs.on('close', () => finish());
    rs.on('error', finish);
  });

  // Read at most `expectedSize` bytes (a growing log must still checksum the first n
  // bytes that were sized), and hash exactly what reached the local file.
  const readSftpToFile = (c, remotePath, localPath, expectedSize) =>
    new Promise((resolve, reject) => {
      const fs = nodeRequire('fs');
      const crypto = nodeRequire('crypto');
      const rs = c.createReadStream(remotePath);
      const ws = fs.createWriteStream(localPath, { mode: 0o600 });
      const hash = crypto.createHash('md5');
      const limit = expectedSize == null ? Infinity : expectedSize;
      let n = 0, readDone = false, writeDone = false, failed = false, stopped = false;
      const fail = e => {
        if (failed || stopped) return;
        failed = true;
        try { rs.destroy(); } catch (e2) {}
        try { ws.destroy(); } catch (e2) {}
        reject(e);
      };
      const maybe = () => {
        if (!failed && readDone && writeDone) {
          resolve({ size: n, md5: hash.digest('hex') });
        }
      };
      rs.on('data', d => {
        if (failed || stopped) return;
        let chunk = d;
        if (n + chunk.length > limit) chunk = chunk.subarray(0, Math.max(0, limit - n));
        if (chunk.length) {
          hash.update(chunk);
          n += chunk.length;
          if (!ws.write(chunk)) rs.pause();
        }
        if (n >= limit) {
          readDone = true;
          stopped = true;
          try { rs.destroy(); } catch (e2) {}
          ws.end();
        }
      });
      rs.on('end', () => { if (!readDone) { readDone = true; ws.end(); } });
      rs.on('close', () => { if (!readDone) { readDone = true; ws.end(); } });
      rs.on('error', fail);
      ws.on('drain', () => { try { rs.resume(); } catch (e2) {} });
      ws.on('error', fail);
      ws.on('finish', () => { writeDone = true; maybe(); });
    });

  const usable = a => !!(a && a.terminal && a.terminal.buffer && typeof a.terminal.cols === 'number');

  const apiFromPool = id => {
    const p = findPool();
    if (!p) return null;
    let m = null;
    try { m = p.mediatorMap.get(id) || null; } catch (e) {}
    const a = m && m.terminalApi;
    return usable(a) && a.id === id ? a : null;
  };

  // Pool first (covers tabs that are not mounted); DOM scan as the fallback for
  // a Termius build where the pool is not where we expect it.
  const apis = new Map();
  const api = id => {
    const fromPool = apiFromPool(id);
    if (fromPool) return fromPool;
    const cached = apis.get(id);
    if (cached && cached.terminal && document.contains(cached.terminal.element)) return cached;
    for (const el of document.querySelectorAll('.xterm')) {
      const a = apiFromElement(el);
      if (a) apis.set(a.id, a);
    }
    return apis.get(id) || null;
  };

  let store = null;
  const state = () => {
    if (!store) store = findStore();
    if (!store) throw new Error('Termius state store not found');
    return store.getState();
  };

  // Join soft-wrapped rows back into one line. A row that continues on the next
  // keeps its trailing spaces (they are real text), except the single blank cell
  // xterm leaves when a double-width char did not fit at the end of the row.
  const logical = (b, start, end) => {
    const out = [];
    for (let i = start; i < end; i++) {
      const ln = b.getLine(i);
      if (!ln) { out.push(''); continue; }
      const next = i + 1 < end ? b.getLine(i + 1) : null;
      const cont = !!(next && next.isWrapped);
      let txt = ln.translateToString(!cont);
      const last = cont && ln.length ? ln.getCell(ln.length - 1) : null;
      // width 1 + no chars = the skipped cell; width 0 is the right half of a wide char.
      if (last && last.getWidth() === 1 && last.getChars() === ''
          && next.getCell(0) && next.getCell(0).getWidth() === 2) txt = txt.slice(0, -1);
      if (ln.isWrapped && out.length) out[out.length - 1] += txt;
      else out.push(txt);
    }
    return out;
  };

  const identityOf = cfg => (cfg && cfg.identity) || null;

  // The Hosts list component owns the code path behind "double-click a host":
  // connectToHostsImpl({hosts, protocol, newWindow, quick, connectionOrigin}) turns each
  // saved host into a connection and hands it to the app, which opens a tab. Calling
  // the live instance means the app's own logic picks identity, jump hosts and keys;
  // nothing secret is read or passed by us.
  const findHostsList = () => {
    const root = document.getElementById('root');
    const key = root && Object.keys(root).find(k => k.startsWith('__reactContainer'));
    if (!key) return null;
    const queue = [root[key]];
    for (let i = 0; i < queue.length && i < 60000; i++) {
      const f = queue[i];
      if (!f) continue;
      try {
        const n = f.stateNode;
        if (n && typeof n === 'object' && !(n instanceof Node)
            && typeof n.connectToHostsImpl === 'function') return n;
      } catch (e) {}
      if (f.child) queue.push(f.child);
      if (f.sibling) queue.push(f.sibling);
    }
    return null;
  };

  window.__kc = {
    version: 1,

    hosts() {
      return state().entities.hosts.map(h => {
        const cfg = h.ssh_config || {};
        const ident = identityOf(cfg);
        return {
          // Termius gives every saved host a unique local_id. It is omitted only when a
          // record has none (never in a real vault), keeping the whitelist exact.
          ...(h.local_id === undefined || h.local_id === null ? {} : { local_id: h.local_id }),
          label: h.label || null,
          address: h.address || null,
          port: cfg.port || null,
          group: h.group ? h.group.label : null,
          username: ident ? ident.username || null : null,
          identity: ident ? ident.label || null : null,
          auth: ident ? (ident.ssh_key ? 'key' : ident.password ? 'password' : 'none') : 'none',
          jump_hosts: (h.connectionPath || []).length > 1 ? (h.connectionPath.length - 1) : 0,
          os: h.os_name || null,
        };
      });
    },

    keychain() {
      const e = state().entities;
      const label = o => (o && o.label) || null;
      return {
        identities: (e.visibleIdentities || []).map(i => ({
          label: i.label || null,
          username: i.username || null,
          has_password: !!i.password,
          ssh_key: label(i.ssh_key),
        })),
        ssh_keys: (e.sshKeys || []).map(k => ({ label: label(k) })),
        hardware_keys: (e.hardwareKeys || []).map(k => ({ label: label(k) })),
        known_hosts: (e.knownHosts || []).map(k => ({
          hostnames: k.hostnames || null,
          key_type: k.key ? String(k.key).split(' ')[0] : null,
        })),
      };
    },

    sessions() {
      const t = state().terminal;
      return Object.values(t.all || {}).map(s => ({
        id: s.id,
        title: s.title || null,
        // Local tabs have no saved host; their tab title is the only name.
        name: (s.host && s.host.label) || s.title || s.id.slice(0, 8),
        protocol: s.connectionProtocol || null,
        host: s.host ? s.host.label || null : null,
        // The saved host's own id. It identifies a tab of a label-less host, where the
        // label is null and the address can be shared by several saved entries.
        host_local_id: s.host && s.host.local_id !== undefined ? s.host.local_id : null,
        address: s.host ? s.host.address || null : null,
        connected: !!s.connectionEstablished,
        active: !!s.isActive,
        // reachable = we hold its xterm (pool or DOM); mounted = its tab is in the DOM now.
        rendered: !!api(s.id),
        via: apiFromPool(s.id) ? 'pool' : (api(s.id) ? 'dom' : null),
        mounted: (() => { const a = api(s.id); return !!(a && a.terminal.element
          && document.contains(a.terminal.element)); })(),
      }));
    },

    // Logical lines (soft-wrapped rows joined) from absolute row `from`
    // (default: top of the visible screen) to the end. `prompt_row` / `prompt_line`
    // are the logical line holding the cursor. `raw_lines` keeps one entry per
    // physical row of the visible screen, so pane_top/pane_height from tmux index
    // it directly; joining soft wraps makes `lines` unusable for row cropping.
    read(id, from) {
      const a = api(id);
      if (!a) throw new Error('terminal not found in Termius (neither mediator pool nor DOM) — switch to its tab once');
      const b = a.terminal.buffer.active;
      let start = from == null ? b.baseY : Math.max(0, from);
      while (start > 0 && b.getLine(start) && b.getLine(start).isWrapped) start--;
      let pr = b.baseY + b.cursorY;
      while (pr > 0 && b.getLine(pr) && b.getLine(pr).isWrapped) pr--;
      // Text on the cursor row up to the cursor. A real shell prompt leaves the cursor
      // just after "<symbol> "; a program's progress line ("45%") does not.
      const curRow = b.getLine(b.baseY + b.cursorY);
      return {
        lines: logical(b, start, b.length),
        raw_lines: (() => {
          const out = [];
          for (let i = b.baseY; i < b.length; i++) {
            const ln = b.getLine(i);
            out.push(ln ? ln.translateToString(true) : '');
          }
          return out;
        })(),
        base_y: b.baseY,
        cursor_y: b.cursorY,
        prompt_row: pr,
        prompt_line: logical(b, pr, b.length)[0] || '',
        cursor_row: b.baseY + b.cursorY,
        cursor_x: b.cursorX,
        before_cursor: curRow ? curRow.translateToString(false, 0, b.cursorX) : '',
        cols: a.terminal.cols,
      };
    },

    scrollback(id) {
      const a = api(id);
      if (!a) throw new Error('terminal not found in Termius (neither mediator pool nor DOM) — switch to its tab once');
      const b = a.terminal.buffer.active;
      return { lines: logical(b, 0, b.length) };
    },

    // Open a SAVED host by '#<local_id>', exact label (case-insensitive, must be
    // unique), or exact address. Never a free-form address and never a new window: a
    // second main window would be invisible to this bridge. dryRun resolves everything
    // and connects to nothing.
    connectHost(ref, dryRun) {
      const raw = String(ref == null ? '' : ref).trim();
      const id = /^#(\d+)$/.exec(raw);
      const hosts = state().entities.hosts;
      let h;
      if (id) {
        const hits = hosts.filter(x => String(x.local_id) === id[1]);
        if (hits.length === 0) throw new Error(`no saved host has local_id ${id[1]} (see list_hosts)`);
        if (hits.length > 1) throw new Error(`${hits.length} saved hosts have local_id ${id[1]}; nothing was opened`);
        h = hits[0];
      } else {
        if (!raw) throw new Error('host label is empty');
        const want = raw.toLowerCase();
        const labelled = hosts.filter(x => String(x.label || '').toLowerCase() === want);
        if (labelled.length > 1) throw new Error(`${labelled.length} saved hosts are labelled ${JSON.stringify(ref)}; rename one in Termius or pass its #<local_id>`);
        if (labelled.length === 1) {
          h = labelled[0];
        } else {
          const byAddress = hosts.filter(x => String(x.address || '') === raw);
          if (byAddress.length === 0) throw new Error(`no saved host has address ${raw} (see list_hosts)`);
          if (byAddress.length > 1) {
            const candidates = byAddress.map(x => `#${x.local_id} (${x.address})`).join(', ');
            throw new Error(`${byAddress.length} saved hosts have address ${raw}: ${candidates}; pass the #<local_id> of the one you mean`);
          }
          h = byAddress[0];
        }
      }
      const list = findHostsList();
      if (!list) throw new Error('Termius hosts list not found — open the Hosts screen once, then retry');
      // The redux copy is a plain object. The app's connect code calls getters that only
      // exist on its own Host instances (getHostProtocol reads host.actions[0]), so the
      // live instance that the Hosts list itself renders is what must be passed in.
      const live = ((list.props && list.props.hosts) || []).filter(x => x.local_id === h.local_id);
      if (live.length !== 1) throw new Error(`Hosts list holds ${live.length} live entries for ${JSON.stringify(h.label)}; nothing was opened`);
      if (!dryRun) {
        // connectionOrigin is analytics metadata; reuse a value the app itself sends.
        list.connectToHostsImpl({ hosts: [live[0]], newWindow: false, connectionOrigin: 'Edit Host Screen' });
      }
      return { label: h.label || null, address: h.address || null, dry_run: !!dryRun };
    },

    // First-time host-key prompt ("The authenticity of <address> can not be established").
    // Answers ONLY that prompt, and only when exactly one such prompt names `address`.
    // A changed-key warning is a different dialog with different text: never matched.
    // mode 'add' presses "Add and continue" (remembers the key, so a later change is
    // caught); 'once' presses "Continue". Returns null when no prompt names the address.
    answerHostKey(address, mode) {
      const label = { add: 'Add and continue', once: 'Continue' }[mode];
      if (!label) throw new Error(`unknown host-key mode ${JSON.stringify(mode)}`);
      const want = String(address || '').trim();
      if (!want) throw new Error('address is empty');
      const prompts = [];
      for (const b of document.querySelectorAll('button')) {
        if ((b.textContent || '').trim() !== 'Add and continue') continue;
        let n = b;
        for (let i = 0; i < 12 && n.parentElement; i++) {
          n = n.parentElement;
          if (/can not be established/i.test(n.textContent || '')) break;
        }
        const t = n.textContent || '';
        const m = /authenticity of (\S+) can not be established/i.exec(t);
        if (!m || m[1] !== want) continue;
        const btn = [...n.querySelectorAll('button')].filter(x => (x.textContent || '').trim() === label);
        if (btn.length !== 1) throw new Error(`host-key prompt has ${btn.length} "${label}" buttons; nothing was pressed`);
        const fp = /SHA256:\s*([A-Za-z0-9+\/=]+?)\s*Do you want/i.exec(t);
        prompts.push({ btn: btn[0], fingerprint: fp ? 'SHA256:' + fp[1] : null });
      }
      if (prompts.length === 0) return null;
      if (prompts.length > 1) throw new Error(`${prompts.length} host-key prompts name ${want}; nothing was pressed (answer them in Termius)`);
      prompts[0].btn.click();
      return { address: want, fingerprint: prompts[0].fingerprint, pressed: label };
    },

    // Type this session's host password into its own terminal, for a sudo prompt the
    // server put there. The password is read and typed HERE, inside the renderer: it is
    // not in the return value, so it never crosses the CDP wire, never reaches the MCP
    // process and cannot reach the model. Same secret Termius already types to log in.
    typeHostPassword(id) {
      const sess = (state().terminal.all || {})[id];
      if (!sess) throw new Error('no such session');
      const host = sess.host;
      if (!host) throw new Error('this tab has no saved host (local tab?), so there is no saved password');
      // The session's host copy may be a plain redux object without the config getters,
      // so fall back to the Hosts entity -- but only to THE SAME record, matched on
      // local_id. A second saved host sharing a label and address is a different entry
      // with its own identity, and typing that one's password at this host's prompt
      // sends one machine's credential to another.
      const cands = [host];
      try {
        if (host.local_id) {
          for (const h of state().entities.hosts) {
            if (h !== host && h.local_id === host.local_id) cands.push(h);
          }
        }
      } catch (e) {}
      // The first candidate that carries an identity settles it. Looking past it for one
      // that happens to have a password is how a key-only host gets handed somebody
      // else's: refuse instead, and let the human deal with it.
      let ident = null;
      for (const c of cands) {
        const i = identityOf(c && c.ssh_config);
        if (i) { ident = i; break; }
      }
      if (!ident) throw new Error('no identity is attached to this host in Termius');
      if (!ident.password) throw new Error('Termius has no password saved for identity '
        + JSON.stringify(ident.label || ident.username || null) + ' (key-only login?)');
      const a = api(id);
      if (!a) throw new Error('terminal not found in Termius (neither mediator pool nor DOM) — switch to its tab once');
      a.terminal.input(ident.password + '\r');
      // Deliberately no password, and no length, in the result.
      return { typed: true, identity: ident.label || null };
    },

    // ---- SFTP file transfer ------------------------------------------------
    // These return metadata only (size / md5), never file bytes: the model must not pay
    // for the payload. The local staging path is read/written by Termius' own Node fs on
    // the same machine, so no large string crosses the CDP wire either.

    // Upload progress as a plain variable read: { bytes, done } or null. `key` selects one
    // concurrent transfer; without it the tab id is used, which is what single-transfer
    // callers and older servers expect. Never touches SFTP, so polling it while the
    // write stream is live cannot disturb the transfer.
    transferStat(id, key) {
      const now = Date.now();
      for (const [slot, s] of xferStats) {
        if (now - (s.at || 0) > 10 * 60 * 1000) xferStats.delete(slot);
      }
      const s = xferStats.get(xferSlot(id, key));
      if (!s) return null;
      s.at = now;
      return { bytes: s.bytes, done: s.done };
    },

    async sftpStat(id, remotePath, timeout) {
      const ms = Math.max(1000, (timeout || 60) * 1000);
      const c = await openSftp(id, ms);
      try {
        const att = await runWithTimeout(c.getAttrs(remotePath), ms, () => sftpClose(c));
        if (!att || att.size == null) throw new Error('stat returned no size for ' + remotePath);
        return { size: att.size, mode: att.mode };
      } finally { sftpClose(c); }
    },

    async sftpPut(id, localPath, remotePath, mode, expectedSize, timeout, transferKey) {
      const fs = nodeRequire('fs');
      const st = fs.statSync(localPath);
      if (!st.isFile()) throw new Error('local path is not a file: ' + localPath);
      if (expectedSize != null && st.size !== expectedSize) {
        throw new Error('local file is ' + st.size + ' bytes, expected ' + expectedSize);
      }
      const ms = Math.max(1000, (timeout || 60) * 1000);
      const stats = { bytes: 0, done: false, error: null, at: Date.now() };
      xferStats.set(xferSlot(id, transferKey), stats);
      const c = await openSftp(id, ms);
      try {
        await runWithTimeout(pipeLocalToSftp(c, localPath, remotePath, mode, stats), ms,
          () => sftpClose(c));
        if (mode != null) {
          await runWithTimeout(c.chmod(remotePath, mode), ms, () => sftpClose(c));
        }
        const att = await runWithTimeout(c.getAttrs(remotePath), ms, () => sftpClose(c));
        if (!att || att.size == null) {
          throw new Error('stat returned no size for ' + remotePath);
        }
        let remoteMd5 = null;
        // Read-back verification is cheap for ordinary files; for very large ones the
        // exact remote size is still checked, and the caller is told md5 was skipped.
        if (att.size <= 64 * 1024 * 1024) {
          remoteMd5 = (await runWithTimeout(hashSftpFile(c, remotePath), ms,
            () => sftpClose(c))).md5;
        }
        return { size: att.size, md5: remoteMd5 };
      } finally { sftpClose(c); }
    },

    async sftpGet(id, remotePath, localPath, expectedSize, maxBytes, timeout) {
      const ms = Math.max(1000, (timeout || 60) * 1000);
      const c = await openSftp(id, ms);
      try {
        const att = await runWithTimeout(c.getAttrs(remotePath), ms, () => sftpClose(c));
        if (!att || att.size == null) {
          throw new Error('stat returned no size for ' + remotePath);
        }
        if (maxBytes != null && att.size > maxBytes) {
          throw new Error('remote file is ' + att.size + ' bytes, over max_bytes='
            + maxBytes);
        }
        const want = expectedSize == null ? att.size : expectedSize;
        if (att.size < want) {
          throw new Error('remote file shrank from ' + want + ' to ' + att.size + ' bytes');
        }
        const got = await runWithTimeout(
          readSftpToFile(c, remotePath, localPath, want), ms, () => sftpClose(c));
        if (got.size !== want) {
          throw new Error('read ' + got.size + ' of ' + want + ' bytes');
        }
        return { size: got.size, md5: got.md5, remote_size: att.size };
      } finally { sftpClose(c); }
    },

    async sftpUnlink(id, remotePath, timeout) {
      const ms = Math.max(1000, (timeout || 60) * 1000);
      const c = await openSftp(id, ms);
      try {
        await runWithTimeout(c.unlink(remotePath), ms, () => sftpClose(c));
        return true;
      } finally { sftpClose(c); }
    },

    async closeTab(id) {
      const st = state();
      const all = st.terminal && st.terminal.all ? st.terminal.all : {};
      if (!all[id]) {
        throw new Error('tab ' + String(id).slice(0, 8) + ' is not open in Termius');
      }
      const rawTabs = st.terminal.tabs;
      const tabs = Array.isArray(rawTabs) ? rawTabs
        : (rawTabs && typeof rawTabs === 'object' ? Object.values(rawTabs) : []);
      const matches = tabs.filter(t => t && t.terminalId === id
        && (t.tabType === undefined || t.tabType === null || t.tabType === 'terminalTab'));
      if (matches.length === 0) {
        throw new Error('tab ' + String(id).slice(0, 8) + ' has no tab path in '
          + 'state.terminal.tabs; Termius may be mid-update');
      }
      if (matches.length > 1) {
        throw new Error('tab ' + String(id).slice(0, 8) + ' has ' + matches.length
          + ' tab paths; refusing to guess');
      }
      const path = matches[0].id;
      if (!path) throw new Error('the tab path for ' + String(id).slice(0, 8) + ' is empty');

      const handlers = findCloseHandlers();
      if (!handlers.length) {
        throw new Error('the Termius tab-bar close callback was not found; nothing was '
          + 'closed');
      }
      let lastErr = null;
      for (const f of handlers) {
        try {
          f.memoizedProps.onCloseTab(path);
        } catch (e) {
          lastErr = e;
          continue;
        }
        await new Promise(r => setTimeout(r, 200));
        const after = state();
        const stillOpen = !!(after.terminal && after.terminal.all
          && after.terminal.all[id]);
        const stillListed = !!(after.terminal && Array.isArray(after.terminal.tabs)
          && after.terminal.tabs.some(t => t && t.id === path));
        if (!stillOpen && !stillListed) return { id: id, path: path };
      }
      throw new Error('Termius did not close tab ' + String(id).slice(0, 8)
        + (lastErr ? ': ' + (lastErr.message || lastErr)
          : ' (onCloseTab returned without removing it)'));
    },

    // Bring one open tab to the front. The tab bar's own click path is the local action
    // OPEN_TAB: its saga dispatches SET_NAVIGATION_PATH and ACTIVATE_TAB together, so the
    // rendered route and state.terminal.activeTabId move as one. ACTIVATE_TAB alone only
    // changes the redux field and leaves the visible content where it was.
    async activateTab(id) {
      const { path, entry, all } = terminalTabEntry(id);
      const st = state();
      const rawTabs = st.terminal && st.terminal.tabs;
      const tabs = Array.isArray(rawTabs) ? rawTabs
        : (rawTabs && typeof rawTabs === 'object' ? Object.values(rawTabs) : []);
      // tabs in another main window are a different renderer this bridge cannot reach.
      const mine = (() => {
        const active = tabs.find(t => t && t.id === st.terminal.activeTabId);
        const sample = active || tabs.find(t => t && t.windowId != null);
        return sample && sample.windowId != null ? sample.windowId : null;
      })();
      const windowId = entry.windowId != null ? entry.windowId : all.windowId;
      if (mine != null && windowId != null && windowId !== mine) {
        throw new Error('tab ' + String(id).slice(0, 8) + ' belongs to another Termius main '
          + 'window; this server drives only one window');
      }
      const shown = st.navigation ? st.navigation.localPath : null;
      if (st.terminal.activeTabId === path && (shown == null || shown === path)) {
        return { id: id, path: path, title: entry.title || null, changed: false };
      }
      const store = findStore();
      if (!store || typeof store.dispatch !== 'function') {
        throw new Error('Termius Redux store is not reachable; cannot switch the tab');
      }
      store.dispatch({ type: 'OPEN_TAB', payload: path, meta: { scope: 'local' } });
      for (let i = 0; i < 20; i++) {
        await new Promise(r => setTimeout(r, 100));
        const after = state();
        const afterPath = after.navigation ? after.navigation.localPath : null;
        if (after.terminal.activeTabId === path
            && (afterPath == null || afterPath === path)) {
          return { id: id, path: path, title: entry.title || null, changed: true };
        }
      }
      throw new Error('Termius did not switch to tab ' + String(id).slice(0, 8)
        + ' (OPEN_TAB was dispatched but the window never showed it)');
    },

    // Open a new Local Terminal tab by dispatching the same Redux action the Hosts
    // toolbar's Terminal button dispatches. Captured from a real click:
    //   {type:"OPEN_LOCAL_TERMINAL", payload:{windowId}, meta:{windowId, scope:"local"}}
    // The tab appears in state.terminal.all as a new session uuid. Always a new tab;
    // nothing here reuses or touches an existing tab.
    async openLocalTab() {
      const st = state();
      const all = st.terminal && st.terminal.all ? st.terminal.all : {};
      const rawTabs = st.terminal && st.terminal.tabs;
      const tabs = Array.isArray(rawTabs) ? rawTabs
        : (rawTabs && typeof rawTabs === 'object' ? Object.values(rawTabs) : []);
      let windowId = null;
      const tabWithWindow = tabs.find(t => t && t.windowId != null);
      if (tabWithWindow) windowId = tabWithWindow.windowId;
      if (windowId == null) {
        const terminalWithWindow = Object.values(all).find(t => t && t.windowId != null);
        if (terminalWithWindow) windowId = terminalWithWindow.windowId;
      }
      if (windowId == null) {
        throw new Error('could not determine the Termius window id; open a terminal '
          + 'tab once and retry');
      }
      const store = findStore();
      if (!store || typeof store.dispatch !== 'function') {
        throw new Error('Termius Redux store is not reachable; cannot open a local tab');
      }
      const before = new Set(Object.keys(all));
      store.dispatch({
        type: 'OPEN_LOCAL_TERMINAL',
        payload: { windowId: windowId },
        meta: { windowId: windowId, scope: 'local' },
      });
      for (let i = 0; i < 60; i++) {
        await new Promise(r => setTimeout(r, 150));
        const afterState = state();
        const after = afterState.terminal && afterState.terminal.all
          ? afterState.terminal.all : {};
        const newIds = Object.keys(after).filter(id => !before.has(id));
        if (!newIds.length) continue;
        const locals = newIds.filter(id => {
          const t = after[id];
          return t && (t.connectionProtocol === 'local'
            || String(t.title || '').startsWith('Local Terminal'));
        });
        const pick = locals.length === 1 ? locals[0]
          : (newIds.length === 1 ? newIds[0] : null);
        if (!pick) {
          throw new Error('Termius opened ' + newIds.length
            + ' tabs at once; refusing to guess which one is the local terminal');
        }
        return { id: pick, name: after[pick].title || 'Local Terminal' };
      }
      throw new Error('Termius did not create a local terminal tab');
    },

    // Rename a tab with the action the real UI reducer listens to. PATCH_TERMINAL_TAB and
// UPDATE_TERMINAL_TITLE both look successful but leave the tab bar unchanged; this one
// needs the tab PATH and updates state.terminal.tabs[].title and terminal.title together.
    async renameTab(id, title) {
      const text = String(title == null ? '' : title);
      if (!text) throw new Error('the new tab title is empty');
      const { path, entry, all } = terminalTabEntry(id);
      const store = findStore();
      if (!store || typeof store.dispatch !== 'function') {
        throw new Error('Termius Redux store is not reachable; cannot rename the tab');
      }
      const windowId = entry.windowId != null ? entry.windowId : all.windowId;
      const meta = { scope: 'local' };
      if (windowId != null) meta.windowId = windowId;
      store.dispatch({ type: 'UPDATE_TAB_TITLE', payload: { tabId: path, title: text },
                       meta: meta });
      for (let i = 0; i < 15; i++) {
        await new Promise(r => setTimeout(r, 100));
        const after = state();
        const terminal = after.terminal && after.terminal.all
          ? after.terminal.all[id] : null;
        const rawTabs = after.terminal && after.terminal.tabs;
        const tabs = Array.isArray(rawTabs) ? rawTabs
          : (rawTabs && typeof rawTabs === 'object' ? Object.values(rawTabs) : []);
        const tab = tabs.find(t => t && t.id === path);
        if (terminal && terminal.title === text && tab && tab.title === text) {
          return { id: id, path: path, title: text };
        }
      }
      throw new Error('Termius did not change the title of tab '
        + String(id).slice(0, 8) + ' (UPDATE_TAB_TITLE was dispatched but the state '
        + 'still shows the old title)');
    },

    input(id, data) {
      const a = api(id);
      if (!a) throw new Error('terminal not found in Termius (neither mediator pool nor DOM) — switch to its tab once');
      a.terminal.input(data);
      return true;
    },
  };
  return true;
})()
