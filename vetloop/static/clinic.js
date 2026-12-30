// 醫院後台：表單用 fetch 送出（錯誤就地顯示）、醫囑表單互動、新動態與緊急通知輪詢。
(() => {
  const $ = (sel, root = document) => root.querySelector(sel);
  const POLL_MS = 2000;
  const POST_TIMEOUT_MS = 240000; // 後端同步呼叫 LLM；POST 不自動重送，免得重複核可

  const el = (tag, cls, text) => {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    return e;
  };

  async function request(url, opts = {}, timeout = 5000) {
    const res = await fetch(url, { ...opts, signal: AbortSignal.timeout(timeout) });
    const data = await res.json().catch(() => null);
    if (!res.ok) {
      const error = new Error(data?.error || `發生錯誤（${res.status}）`);
      error.rejected = res.status >= 400 && res.status < 500 && !!data?.error;
      error.stale = data?.stale === true;
      throw error;
    }
    if (!data) throw new Error('回應不完整，請先確認最新狀態。');
    return data;
  }

  function formError(form, message) {
    const box = $('.form-error', form);
    if (!box) { alert(message); return; }
    const hints = box.querySelectorAll('.voice-hint, .length-hint');
    box.textContent = message;
    if (message) box.append(...hints);
    box.hidden = !message;
  }

  const orderForm = $('#order form');
  let rec = null;
  // 輸入提示與送達狀態各自清除，避免蓋掉仍需核對的回條。
  function inputHint(form, kind, message) {
    const box = $('.form-error', form);
    if (!box) return alert(message);
    $('.' + kind, box)?.remove();
    box.append(el('span', kind, message));
    box.hidden = false;
  }
  function clearHints(selector) {
    for (const hint of document.querySelectorAll(selector)) {
      const box = hint.parentElement;
      hint.remove();
      box.hidden = !box.textContent;
    }
  }
  function voiceHint(form, message = '請先結束語音輸入，等文字顯示並核對後再操作。') {
    inputHint(form, 'voice-hint', message);
  }
  const orderValues = () => orderForm && new URLSearchParams(new FormData(orderForm)).toString();
  const originalOrder = orderValues();
  const orderEdited = () => orderValues() !== originalOrder;
  const replyEditors = () => [...document.querySelectorAll('#queue-page textarea')];
  const edited = t => t.value !== t.defaultValue;
  const hasEdits = () => !!rec || orderEdited() || replyEditors().some(edited);
  let leaving = false;
  addEventListener('beforeunload', e => {
    if (!leaving && hasEdits()) {
      e.preventDefault();
      e.returnValue = true;
    }
  });

  // 目標是同一頁（例如只差 #plan）時瀏覽器不會重新載入，要自己 reload
  function go(next) {
    leaving = true;
    const url = new URL(next, location.href);
    if (url.pathname === location.pathname) {
      history.replaceState(null, '', url.pathname + url.search + url.hash);
      location.reload();
    } else {
      location.href = url.href;
    }
  }

  // 送出醫囑後以 #plan reload：瀏覽器會還原舊的捲動位置，要自己捲到錨點
  if (location.hash) {
    history.scrollRestoration = 'manual';
    addEventListener('load', () => document.getElementById(location.hash.slice(1))?.scrollIntoView({ block: 'start' }));
  }

  // ---- data-async 表單 ----
  const locked = form => form.matches('[data-stale], [data-unconfirmed=""]');
  function markUnconfirmed(form) {
    form.dataset.unconfirmed = '';
    $('button[type=submit]', form).disabled = true;
    formError(form, '沒有收到送出結果，正在核對最新狀態。請勿重送。');
  }

  function markStale(form) {
    form.removeAttribute('data-unconfirmed');
    form.setAttribute('data-stale', '');
    if (form === orderForm && mic) mic.disabled = true;
    pill.hidden = false;
  }

  function setBusy(busy) {
    pill.disabled = busy;
    // 只恢復這次停用的按鈕，不能打開原本就沒有下一則提醒的快轉。
    const selector = 'form[data-async] button[type=submit]' + (busy ? ':enabled' : '[data-paused]');
    for (const button of document.querySelectorAll(selector)) {
      button.toggleAttribute('data-paused', busy);
      button.disabled = busy || locked(button.form);
    }
  }

  document.addEventListener('submit', async (e) => {
    const form = e.target.closest('form[data-async]');
    if (!form) return;
    e.preventDefault();
    if (pill.disabled || form.inert || locked(form)) return;
    if (rec) return voiceHint(form);
    // maxlength 會在貼上時截斷醫囑，也會把部分字元算兩次。
    for (const field of form.querySelectorAll('[data-max-chars]')) {
      const limit = Number(field.dataset.maxChars);
      if ([...field.value.trim()].length <= limit) continue;
      const label = field.labels[0].firstChild.textContent.trim();
      const message = `${label}不可超過 ${limit} 字，請縮短後再送出。`;
      inputHint(form, 'length-hint', message);
      field.setCustomValidity(message);
      field.addEventListener('input', () => {
        field.setCustomValidity('');
        clearHints('.length-hint');
      }, { once: true });
      field.reportValidity();
      return;
    }
    if (form !== orderForm && orderEdited() &&
        !confirm('醫囑還有未儲存的修改。繼續會放棄修改並依原計畫操作，確定繼續？')) return;
    if (form.dataset.confirm && !confirm(form.dataset.confirm)) return;
    const button = $('button[type=submit]', form);
    const label = button.textContent;
    formError(form, '');
    setBusy(true);
    form.inert = true;
    if (orderForm) orderForm.inert = true;
    button.textContent = form.dataset.busy || '處理中…';
    try {
      const data = await request(form.action, { method: 'POST', body: new FormData(form) }, POST_TIMEOUT_MS);
      if (!data.ok || !data.next) throw new Error('沒有收到送出結果，請先確認狀態。');
      if (queuePage && queuePage.querySelectorAll('.draft').length > 1) {
        form.closest('.draft').remove();
        const drafts = queuePage.querySelectorAll('.draft');
        queuePage.dataset.count = drafts.length;
        queuePage.dataset.lastId = drafts[drafts.length - 1].id.slice('draft-'.length);
        setPending(drafts.length);
        setBusy(false);
      } else {
        go(data.next);
      }
    } catch (err) {
      if (err.rejected) {
        if (err.stale) markStale(form);
        formError(form, err.message);
      } else markUnconfirmed(form);
      setBusy(false);
      form.inert = false;
      if (orderForm) orderForm.inert = false;
      button.textContent = label;
      // 錯誤訊息會把按鈕往下推，窄螢幕容易被浮動的更新提示蓋住。
      if (queuePage || err.stale) $('.form-error', form).scrollIntoView({ block: 'center' });
    }
  });
  // 從上一頁回來時，別讓按鈕卡在「處理中」
  addEventListener('pageshow', (e) => {
    leaving = false;
    if (e.persisted && !hasEdits()) location.reload();
  });

  // ---- 醫囑表單 ----
  const meds = $('#meds');
  if (meds) {
    $('#add-med').addEventListener('click', () => {
      meds.append($('#med-tpl').content.cloneNode(true));
      meds.lastElementChild.querySelector('input').focus();
    });
    meds.addEventListener('click', (e) => {
      const remove = e.target.closest('[data-remove]');
      if (remove && meds.children.length > 1) {
        const row = remove.closest('.med-row');
        if ($('[data-max-chars]:invalid', row)) clearHints('.length-hint');
        row.remove();
      }
    });
  }

  // 補充欄位的語音輸入：瀏覽器有 Web Speech API 才顯示麥克風
  const mic = $('#mic');
  const Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (mic && Recognition) {
    const note = $('#note');
    let stopTimer;
    const finish = () => {
      clearTimeout(stopTimer);
      if (rec) rec.onresult = rec.onerror = rec.onend = null;
      rec = null;
      mic.disabled = false;
      mic.classList.remove('on');
      mic.setAttribute('aria-pressed', 'false');
      clearHints('.voice-hint');
    };
    const failed = () => {
      finish();
      voiceHint(note.form, '語音輸入失敗，請核對補充內容並改用鍵盤輸入。');
    };
    const interrupt = () => {
      const interrupted = rec;
      failed();
      try { interrupted?.abort?.(); } catch { /* 辨識服務已中斷，畫面已恢復。 */ }
    };
    mic.hidden = false;
    mic.addEventListener('click', () => {
      if (rec) {
        mic.disabled = true; // stop 後仍可能送來最後一段文字，等 end 才開放送出。
        // 有些辨識服務中斷後不再送 end，不能讓所有表單一直無法送出。
        stopTimer = setTimeout(interrupt, 10000);
        try { rec.stop(); } catch { interrupt(); }
        return;
      }
      try {
        clearHints('.voice-hint');
        rec = new Recognition();
        rec.lang = 'zh-TW';
        rec.continuous = true;
        rec.interimResults = false;
        rec.onresult = (ev) => {
          let said = '';
          for (let i = ev.resultIndex; i < ev.results.length; i++) {
            if (ev.results[i].isFinal) said += ev.results[i][0].transcript;
          }
          if (said.trim()) note.value += (/\S$/.test(note.value) ? ' ' : '') + said.trim();
        };
        rec.onerror = failed;
        rec.onend = finish;
        rec.start();
        mic.classList.add('on');
        mic.setAttribute('aria-pressed', 'true');
      } catch {
        failed();
      }
    });
  }

  // ---- 新動態提示 ----
  const pill = $('#update-pill');
  function matchesQueue(page, s) {
    const drafts = page.querySelectorAll('.draft');
    return drafts.length === s.pending && s.pending_ids.every((id, i) => {
      const progress = $('input[name=med_progress]', drafts[i]);
      return drafts[i].id === 'draft-' + id && progress && progress.value === (s.med_progress[progress.dataset.caseId] ?? '');
    });
  }

  async function loadPage() {
    const page = queuePage || casePage || listPage;
    const res = await fetch(location.href, { cache: 'no-store', signal: AbortSignal.timeout(5000) });
    if (!res.ok) throw new Error();
    const doc = new DOMParser().parseFromString(await res.text(), 'text/html');
    const next = doc.getElementById(page.id);
    // 截斷的 HTML 也能解析，頁尾的更新按鈕要在表單之後出現才可採用。
    if (!next || next.dataset.caseId !== page.dataset.caseId || !doc.getElementById('update-pill')) throw new Error();
    return next;
  }

  async function checkUnconfirmed(state) {
    const waiting = document.querySelectorAll('form[data-unconfirmed]');
    if (!waiting.length || pill.disabled || rec) return;
    // 原請求可能晚於第一次核對才寫入。版本不變時開放重試，不重複下載整頁。
    const version = JSON.stringify(queuePage ? [state.pending_ids, state.med_progress] : state.cases.map(c => c.sig));
    if ([...waiting].every(f => f.dataset.unconfirmed === version)) return;
    for (const form of waiting) markUnconfirmed(form);
    const page = await loadPage();
    if (pill.disabled || rec) return; // 錄音結束前，不能把停止錄音的按鈕鎖住。
    for (const form of waiting) {
      if (!form.isConnected || form.hasAttribute('data-stale')) continue;
      // 核對送出對象及隱藏欄位，包含用藥進度、醫囑版本、提醒編號或示範世代。
      const current = [...page.querySelectorAll('form[data-async]')].find(f =>
        f.getAttribute('action') === form.getAttribute('action'));
      const valid = current && [...form.querySelectorAll('input[type=hidden]')].every(f =>
        current.elements.namedItem(f.name)?.value === f.value);
      if (!valid) {
        markStale(form);
        formError(form, '資料已更新，這份表單已失效。請先複製需要保留的文字，再按「有新動態」核對。');
      } else {
        form.dataset.unconfirmed = version;
        $('button[type=submit]', form).disabled = false;
        formError(form, '未確認送達，原操作可能仍在處理。請先核對資料再重試。');
      }
    }
  }

  async function loadQueue() {
    // 下載途中可能有其他視窗核可，先核對待審狀態，過期時只重讀一次。
    for (let attempt = 0; attempt < 2; attempt++) {
      const next = await loadPage();
      if (matchesQueue(next, await refreshClinic())) return next;
    }
    throw new Error();
  }

  pill.addEventListener('click', async () => {
    if (rec) return voiceHint(orderForm);
    if (orderEdited() && !confirm('更新頁面會放棄未儲存的醫囑。要繼續嗎？')) return;
    if (!queuePage) return go(location.href);
    // 只在本頁保留人工輸入。醫囑更新後草稿會換 id，不能把舊回覆套到新的醫囑。
    const label = pill.textContent;
    setBusy(true);
    pill.textContent = '佇列更新中…';
    try {
      const next = await loadQueue();
      let stale = false;
      let resumeEditing;
      for (const editor of replyEditors()) {
        const replacement = $('#' + editor.closest('.draft').id + ' textarea', next);
        if (replacement) {
          if (edited(editor)) replacement.value = editor.value;
          if (editor.form.hasAttribute('data-unconfirmed')) markUnconfirmed(replacement.form);
          if (editor === document.activeElement) {
            const { selectionStart, selectionEnd, selectionDirection, scrollTop } = editor;
            resumeEditing = () => {
              replacement.focus({ preventScroll: true });
              replacement.setSelectionRange(selectionStart, selectionEnd, selectionDirection);
              replacement.scrollTop = scrollTop;
            };
          }
        } else {
          if (edited(editor)) stale = true;
          markStale(editor.form);
          formError(editor.form, '這份草稿已送出或作廢。可先複製文字，再更新佇列。');
        }
      }
      if (stale && !confirm('有已送出或作廢的草稿。確定會捨棄這些草稿的修改，取消可先複製文字。')) return;
      queuePage.replaceChildren(...next.childNodes);
      resumeEditing?.();
      queuePage.dataset.count = next.dataset.count;
      queuePage.dataset.lastId = next.dataset.lastId;
      setPending(Number(next.dataset.count));
      pill.hidden = true;
    } catch {
      alert('待審佇列更新失敗，已保留輸入內容，請再試一次。');
    } finally {
      pill.textContent = label;
      setBusy(false);
    }
  });

  const navBadge = $('[data-pending]');
  const setPending = (n) => {
    navBadge.textContent = n;
    navBadge.hidden = !n;
    for (const e of document.querySelectorAll('[data-pending-num]')) e.textContent = n;
  };

  const casePage = $('#case-page');
  const queuePage = $('#queue-page');
  const listPage = $('#clinic-list');
  const pollError = $('#poll-error');

  async function refreshClinic() {
    const s = await request('/api/clinic');
    if (!Array.isArray(s.pending_ids) || s.pending_ids.length !== s.pending || !Array.isArray(s.cases) || !s.med_progress) {
      throw new Error('未收到完整案例狀態');
    }
    setPending(s.pending);
    if (queuePage && !matchesQueue(queuePage, s)) pill.hidden = false;
    for (const c of s.cases) {
      if (casePage && String(c.id) === casePage.dataset.caseId && c.sig !== casePage.dataset.sig) pill.hidden = false;
      if (listPage) {
        const badge = $(`[data-status-for="${c.id}"]`);
        badge.textContent = c.status_label;
        badge.className = `badge s-${c.status}`;
        $(`[data-last-for="${c.id}"]`).textContent = c.last;
      }
    }
    return s;
  }

  // ---- 案例列表與緊急通知 ----
  let refreshAlerts;
  if (listPage) {
    const box = $('#alerts'), listEl = $('#alert-list'), count = $('#alert-count');
    const baseTitle = document.title;
    let alertSig = null;

    function alertItem(a) {
      // 未讀通知的編號不重用。保留同一列，讓新通知插入時不會清掉送出中或重試的狀態。
      const id = 'unseen-alert-' + a.id;
      const current = document.getElementById(id);
      if (!a.seen && current) return current;
      const item = el('div', `alert-item${a.seen ? '' : ' new'}`);
      const actions = el('div', 'alert-actions');
      const open = el('a', 'btn small', '開啟案例');
      open.href = `/clinic/case/${a.case_id}`;
      actions.append(open);
      if (!a.seen) {
        item.id = id;
        const ok = el('button', 'btn small', '知道了');
        ok.type = 'button';
        ok.addEventListener('click', async () => {
          ok.disabled = true;
          try {
            const before = alertSig;
            const data = await request(`/api/alerts/${a.id}/seen`, { method: 'POST' });
            // 已讀回應若比新通知晚到，重新取得最新清單，不能蓋掉畫面上的新通知。
            if (before === alertSig) renderAlerts(data);
            else await refreshAlerts();
          } catch {
            ok.disabled = false;
            ok.textContent = '標記失敗，重試';
          }
        });
        actions.append(ok);
      }
      item.append(el('strong', null, a.seen ? '已讀' : '緊急'), el('time', null, a.time), el('div', 'alert-text', a.text), actions);
      return item;
    }

    function renderAlerts(data) {
      if (!Number.isInteger(data.unseen) || !Array.isArray(data.alerts)) throw new Error('未收到完整通知');
      const sig = JSON.stringify(data.alerts.map((a) => [a.id, a.seen]));
      if (sig === alertSig) return;
      alertSig = sig;
      box.classList.toggle('has-new', data.unseen > 0);
      count.hidden = !data.unseen;
      count.textContent = `${data.unseen} 則未讀`;
      document.title = (data.unseen ? '(!) 緊急通知　' : '') + baseTitle;
      listEl.replaceChildren(...(data.alerts.length
        ? data.alerts.map(alertItem)
        : [el('p', 'alert-empty', '目前沒有緊急通知')]));
    }

    renderAlerts(JSON.parse($('#boot').textContent));
    refreshAlerts = async () => {
      const before = alertSig;
      const data = await request('/api/alerts');
      if (before === alertSig) renderAlerts(data);
    };
  }

  async function poll() {
    const results = await Promise.allSettled([refreshClinic().then(checkUnconfirmed), refreshAlerts?.()]);
    pollError.hidden = results.every((r) => r.status === 'fulfilled');
    setTimeout(poll, POLL_MS);
  }
  setTimeout(poll, POLL_MS);
})();
