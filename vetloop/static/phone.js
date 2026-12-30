// 飼主手機畫面：每 1.5 秒輪詢案例狀態。訊息是不可信的資料：一律用 textContent 組 DOM。
(() => {
  const app = document.getElementById('phone-app');
  const caseId = app.dataset.caseId;
  const $ = (id) => document.getElementById(id);
  const chat = $('chat'), list = $('messages'), typing = $('typing'), toast = $('toast');
  const sync = $('sync-status'), photoError = $('photo-error');
  const input = $('text'), sendBtn = $('send'), fileInput = $('file'), demoBtn = $('demo-photo');
  const POLL_MS = 1500;
  const POST_TIMEOUT_MS = 240000; // 後端同步呼叫 LLM，最壞情況照片加抽欄位各重試一次；POST 不自動重送，免得訊息重複

  let state = null;     // 最近一次的 /api/case/<id>
  let sending = false;  // 有 POST 在等 LLM：暫停輪詢，免得跟本地泡泡重複
  const pending = [];   // 送出中或已收件，讀到最新對話才移除
  let retry = null;
  const actionRetries = new Map();
  let checkingAction = false;
  let composerGen = app.dataset.caseGen;
  let attached = null;  // 選好、還沒送的照片 File
  let demoRequest = null;
  const demoLabel = demoBtn.textContent;
  let lastSig = '';
  let pollId = 0, appliedPoll = 0; // 慢回來的舊輪詢不能蓋掉較新的結果或本頁的送出
  let stick = true;     // 內容變長（例如照片載入）時是否維持捲在最底
  let toastTimer = 0;
  const seen = {};      // 問診欄位上一次的值，用來標出剛抽到的欄位

  const el = (tag, cls, text) => {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    return e;
  };

  async function api(url, opts = {}) {
    const post = opts.method === 'POST';
    if (post) opts.headers = { ...opts.headers, Prefer: 'return=minimal' };
    const res = await fetch(url, { ...opts, signal: opts.signal || AbortSignal.timeout(5000) });
    if (res.status === 304 && opts.headers?.['If-None-Match']) return null;
    const data = await res.json().catch(() => null);
    if (!res.ok) throw new Error(data?.error || `發生錯誤（${res.status}）`);
    if (post && data?.ok === true) return;
    // 收到成功狀態碼時，回應本文仍可能中途斷線。確認可顯示才替換舊對話、清除原稿。
    if (data?.case?.id !== Number(caseId) || !data.case.gen ||
        !['messages', 'fields', 'reminders', 'notes'].every(k => Array.isArray(data[k])) ||
        !data.messages.every(m => Array.isArray(m?.actions) && m.actions.every(a => a?.action)) ||
        !data.fields.every(f => f?.key) || !data.reminders.every(r => r?.id)) {
      throw new Error('回應不完整，請先確認對話是否更新，再試一次。');
    }
    if (!post) data.etag = res.headers.get('ETag');
    return data;
  }

  function showToast(message) {
    toast.textContent = message;
    toast.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { toast.hidden = true; }, 6000);
  }

  // ---- 按鈕是否還能按 ----
  function lastConfirmId() {
    for (let i = state.messages.length - 1; i >= 0; i--) {
      if (state.messages[i].actions.some((a) => a.action === 'confirm')) return state.messages[i].id;
    }
    return null;
  }
  function isLive(action, msg) {
    if (checkingAction) return false;
    if (action.action === 'confirm' || action.action === 'edit') {
      return state.case.status === 'awaiting_confirm' && msg.id === lastConfirmId();
    }
    const reminder = state.reminders.find((r) => r.id === action.reminder_id);
    return !!reminder && !reminder.acked_at;
  }

  // ---- 聊天 ----
  function textBlock(text) {
    const box = el('div', 'text');
    const note = state?.notes.find((n) => text.includes(n)); // 提示文字用小字，但完整顯示
    if (!note) { box.append(el('div', null, text)); return box; }
    const i = text.indexOf(note);
    const before = text.slice(0, i).replace(/\s+$/, ''), after = text.slice(i + note.length).trim();
    if (before) box.append(el('div', null, before));
    box.append(el('div', 'note', note));
    if (after) box.append(el('div', null, after));
    return box;
  }

  function whoLabel(sender) {
    return { ai: 'AI 問診助理', vet: state.case.vet_name, system: '系統' }[sender];
  }

  function bubble(m) {
    const row = el('div', `row ${m.sender}`);
    if (m.sender !== 'owner') row.append(el('div', 'who', whoLabel(m.sender)));
    const line = el('div', 'line');
    const b = el('div', 'bubble');
    if (m.image) {
      const img = el('img', 'photo');
      img.src = m.image;
      img.alt = '飼主上傳的照片';
      b.append(img);
    }
    if (m.text) b.append(textBlock(m.text));
    line.append(b, el('span', 'time', m.time || ''));
    row.append(line);
    if (m.actions.length) {
      const quick = el('div', 'quick');
      for (const a of m.actions) {
        const btn = el('button', `chip${a.action === 'confirm' || a.action === 'ack' ? ' primary' : ''}`, a.label);
        btn.type = 'button';
        btn.disabled = pending.length > 0 || !isLive(a, m);
        btn.addEventListener('click', () => act(a, m.id));
        quick.append(btn);
      }
      row.append(quick);
    }
    return row;
  }

  // 輸入區變高、視窗縮小和圖片載入都會改變底部位置。上滑閱讀時不把人拉回最新訊息。
  let followedTo = 0;
  chat.addEventListener('scroll', () => {
    // 照片載入和瀏覽器自動定位可能先把內容往下推，只有往上捲離底部時才停止跟隨。
    stick = (stick && chat.scrollTop >= followedTo) || chat.scrollHeight - chat.scrollTop - chat.clientHeight < 90;
    if (stick) followedTo = chat.scrollTop;
  }, { passive: true });
  function followLatest() {
    if (!stick) return;
    chat.scrollTop = chat.scrollHeight;
    followedTo = chat.scrollTop;
  }
  const resize = new ResizeObserver(followLatest);
  resize.observe(chat);
  resize.observe(list);

  function renderChat() {
    const messages = state?.messages || [];
    const sig = messages.map((m) => m.id + ':' + m.actions.map((a) => +isLive(a, m)).join('')).join('|')
      + '#' + pending.length + sending;
    if (sig === lastSig) return;
    lastSig = sig;
    const rows = [];
    let date;
    for (const m of messages) {
      if (m.date && m.date !== date) rows.push(el('div', 'day-pill', m.date));
      date = m.date;
      rows.push(bubble(m));
    }
    for (const { text, image } of pending) {
      const b = el('div', 'bubble');
      if (image) { const img = el('img', 'photo'); img.src = image; img.alt = '飼主上傳的照片'; b.append(img); }
      if (text) b.append(textBlock(text));
      const row = el('div', 'row owner');
      const line = el('div', 'line');
      line.append(b);
      row.append(line);
      rows.push(row);
    }
    list.replaceChildren(...rows);
    typing.hidden = !sending;
    if (sending) stick = true;
    followLatest();
  }

  // ---- 問診欄位面板 ----
  let panelSig = '';
  function renderPanel() {
    if (!state) return;
    const sig = JSON.stringify([state.fields, state.photo, state.case.status_label]);
    if (sig === panelSig) return; // 沒變就不重畫，剛抽到欄位的標示動畫才不會被打斷
    panelSig = sig;
    const required = state.fields.filter((f) => f.required);
    const done = required.filter((f) => f.value).length;
    $('count').textContent = `${done} / ${required.length}`;
    $('bar-fill').style.transform = `scaleX(${done / Math.max(required.length, 1)})`;
    $('phase').textContent = state.case.status_label;
    $('fields').replaceChildren(...state.fields.map((f) => {
      const li = el('li', f.value ? 'done' : '');
      if (f.value && seen[f.key] !== undefined && seen[f.key] !== f.value) li.classList.add('fresh');
      seen[f.key] = f.value;
      li.append(el('span', 'mark'), el('span', 'label', f.label), el('span', 'value', f.value || '尚未取得'));
      return li;
    }));
    const desc = $('photo-desc');
    desc.textContent = state.photo ? '已收到照片。AI 的照片描述只給醫院看。' : '尚未上傳照片';
    desc.classList.toggle('empty', !state.photo);
    const photo = $('panel-photo');
    photo.hidden = !state.photo;
    if (!state.photo) photo.removeAttribute('src');
    else if (photo.getAttribute('src') !== state.photo) photo.src = state.photo;
  }

  function removePending() {
    const { image } = pending.pop();
    if (image) URL.revokeObjectURL(image);
  }

  // 清空後重新輸入是新回報，不必等下一次完整輪詢。暫改幾個字再復原仍可重試。
  function syncEmptyComposer() {
    if (input.value || attached) return;
    retry = null;
    if (state && !demoRequest) composerGen = state.case.gen;
  }

  function update(next) {
    sync.hidden = true;
    checkingAction = false;
    if (state?.case.gen !== next.case.gen) actionRetries.clear();
    while (pending.length) removePending();
    state = next;
    syncEmptyComposer();
    renderPanel();
    renderChat();
  }

  async function poll() {
    if (sending) return;
    const mine = ++pollId;
    try {
      // 有收件回條但對話尚未同步時要重讀，即使這是重試同一則訊息。
      const tag = !pending.length && !checkingAction && state?.etag;
      const next = await api(`/api/case/${caseId}`, tag ? { headers: { 'If-None-Match': tag } } : {});
      if (mine <= appliedPoll) return;
      appliedPoll = mine;
      if (next) update(next);
      else sync.hidden = true;
    } catch {
      if (mine <= appliedPoll) return;
      appliedPoll = mine;
      if (pending.length || checkingAction) return;
      const message = state ? '對話未同步，正在重新連線…' : '無法載入對話，正在重新連線…';
      if (sync.textContent !== message) sync.textContent = message;
      sync.hidden = false;
    }
  }

  // ---- 送出 ----
  function updateControls() {
    input.disabled = $('attach-btn').disabled = sending;
    sendBtn.disabled = demoBtn.disabled = sending || !!demoRequest;
    demoBtn.textContent = demoRequest ? '載入照片中…' : demoLabel;
  }

  // 先把飼主泡泡畫上去並顯示「輸入中…」，等後端（同步呼叫 LLM）回來再換成真資料
  async function run(pendingMsg, request, onError) {
    toast.hidden = true;
    sending = true;
    updateControls();
    appliedPoll = pollId;
    pending.push(pendingMsg);
    lastSig = '';
    renderChat();
    const wait = new AbortController();
    const deadline = setTimeout(() => wait.abort(new DOMException('等待逾時', 'TimeoutError')), POST_TIMEOUT_MS);
    let stop;
    const slow = setTimeout(() => {
      sync.hidden = false;
      sync.textContent = '仍在等候回應。停止等待不會撤回訊息。';
      // 獨立按鈕，連點第二下不會變成送出尚未寫完的原稿。
      stop = el('button', 'chip', '停止等待');
      stop.type = 'button';
      stop.onclick = () => wait.abort();
      demoBtn.after(stop);
    }, 10000);
    let received = false;
    try {
      await request(wait.signal);
      received = true;
    } catch (e) {
      showToast(wait.signal.reason?.name === 'TimeoutError' ? '等太久了，請稍後再看看對話是否已更新'
        : wait.signal.aborted ? '已停止等待，請先確認對話是否已更新再重試。'
        : e instanceof TypeError ? '連線中斷，請確認對話是否已更新再重試。' : e.message);
      removePending();
      onError?.();
    } finally {
      clearTimeout(slow);
      clearTimeout(deadline);
      stop?.remove();
      sync.hidden = true;
    }
    let next;
    if (received || pendingMsg.action) {
      // POST 回程中可能已重設示範。重新讀取最新案例，失敗時也不能把收件成功誤判成待重送。
      try { next = await api(`/api/case/${caseId}`); }
      catch { /* 由輪詢繼續讀取，保留已收件的回報。 */ }
    }
    if (!received && pendingMsg.action) checkingAction = !next;
    if (!next && (pending.length || checkingAction)) {
      let status = checkingAction ? '操作結果尚未確認' : '已收件';
      if (checkingAction && pending.length) status = '後續回報已收件，前一操作結果尚未確認';
      sync.textContent = status + '，正在重新同步對話…';
      sync.hidden = false;
    }
    lastSig = '';
    sending = false;
    updateControls();
    if (next) update(next); else renderChat();
    // 在動作按鈕連按 Enter，不能把焦點帶回還沒寫完的原稿。
    if (received && !input.value && !attached) input.focus();
    return received;
  }

  function setAttachment(file) {
    demoRequest = null;
    photoError.hidden = true;
    updateControls();
    if (retry && retry.file !== file) retry = null;
    const thumb = $('attach-thumb');
    if (attached) URL.revokeObjectURL(thumb.src);
    attached = file;
    syncEmptyComposer();
    $('attach-chip').hidden = !file;
    if (file) thumb.src = URL.createObjectURL(file);
    else thumb.removeAttribute('src');
    $('attach-name').textContent = file?.name || '';
  }

  async function send(file = attached) {
    const text = input.value.trim();
    if (sending || demoRequest || (!text && !file)) return;
    const limit = Number(input.dataset.maxChars);
    if ([...text].length > limit) return showToast(`訊息不可超過 ${limit} 字，請縮短後再送出。`);
    if (state && composerGen !== state.case.gen) {
      if (!confirm('示範案例已重設，確定要將這則內容傳到目前的案例嗎？')) return;
      composerGen = state.case.gen;
      retry = null;
    }
    // 只有失敗後重送原文和同一附件才沿用識別碼。另打一則相同文字仍是新回報。
    const id = retry && retry.text === text && retry.file === file ? retry.id : crypto.randomUUID().replaceAll('-', '');
    retry = null;
    const form = new FormData();
    form.append('request_id', id);
    form.append('case_gen', composerGen);
    form.append('text', text);
    if (file) form.append('image', file, file.name);
    const preview = file ? URL.createObjectURL(file) : null;
    input.value = '';
    setAttachment(null);
    await run({ text, image: preview },
      signal => api(`/api/case/${caseId}/message`, { method: 'POST', body: form, signal }),
      () => { retry = { id, text, file }; input.value = text; setAttachment(file); });
  }

  async function act(action, messageId) {
    if (sending) return;
    // 回應遺失時按鈕可能已經生效。同一格按鈕只有收到回條後才換識別碼。
    const key = messageId + ':' + action.action;
    const id = actionRetries.get(key) || crypto.randomUUID().replaceAll('-', '');
    actionRetries.set(key, id);
    const received = await run({ text: action.label, action: true },
      signal => api(`/api/case/${caseId}/action`, {
        method: 'POST', signal, headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action: action.action, reminder_id: action.reminder_id ?? null,
          prompt_id: messageId, request_id: id, case_gen: state.case.gen }),
      }));
    if (received) actionRetries.delete(key);
  }

  $('composer').addEventListener('submit', (e) => { e.preventDefault(); send(); });
  input.addEventListener('input', syncEmptyComposer);
  addEventListener('beforeunload', e => {
    if (!sending && !input.value.trim() && !attached && !demoRequest) return;
    e.preventDefault();
    e.returnValue = true;
  });
  input.addEventListener('keydown', (e) => {
    // 注音／拼音選字時的 Enter 是選字，不是送出
    if (e.key === 'Enter' && (e.isComposing || e.keyCode === 229)) e.preventDefault();
  });
  $('attach-btn').addEventListener('click', () => fileInput.click());
  fileInput.addEventListener('change', () => {
    if (fileInput.files[0]) setAttachment(fileInput.files[0]);
    fileInput.value = '';
  });
  $('attach-remove').addEventListener('click', () => setAttachment(null));

  // 錄影用：不用從檔案選，直接把示範照片放進附件，再按送出
  demoBtn.addEventListener('click', async () => {
    if (sending || demoRequest) return;
    // 換圖期間不能送出前一張。手選或移除附件後，較晚完成的下載一律略過。
    const signal = AbortSignal.timeout(5000);
    demoRequest = signal;
    photoError.hidden = true;
    updateControls();
    try {
      const res = await fetch('/static/demo/vomit.png', { signal });
      if (!res.ok) throw new Error();
      const blob = await res.blob();
      if (demoRequest !== signal) return;
      setAttachment(new File([blob], 'vomit.png', { type: 'image/png' }));
    } catch {
      if (demoRequest !== signal) return;
      demoRequest = null;
      updateControls();
      syncEmptyComposer();
      photoError.textContent = attached ? '讀不到示範照片，已保留原本的附件，請確認後再送出。' : '讀不到示範照片';
      photoError.hidden = false;
    }
  });

  poll();
  setInterval(poll, POLL_MS);
})();
