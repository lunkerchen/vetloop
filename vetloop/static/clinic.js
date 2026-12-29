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
    if (!res.ok) throw new Error(data?.error || `發生錯誤（${res.status}）`);
    if (!data) throw new Error('回應不完整，請先確認最新狀態。');
    return data;
  }

  function formError(form, message) {
    const box = $('.form-error', form);
    if (!box) { alert(message); return; }
    box.textContent = message;
    box.hidden = !message;
  }

  const orderForm = $('#order form');
  const orderValues = () => orderForm && new URLSearchParams(new FormData(orderForm)).toString();
  const originalOrder = orderValues();
  const orderEdited = () => orderValues() !== originalOrder;
  const editedReplies = () => [...document.querySelectorAll('#queue-page textarea')].filter(t => t.value !== t.defaultValue);
  const hasEdits = () => orderEdited() || editedReplies().length > 0;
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
  document.addEventListener('submit', async (e) => {
    const form = e.target.closest('form[data-async]');
    if (!form) return;
    e.preventDefault();
    if (pill.disabled || form.inert) return;
    if (form !== orderForm && orderEdited() &&
        !confirm('醫囑還有未儲存的修改。繼續會放棄修改並依原計畫操作，確定繼續？')) return;
    if (form.dataset.confirm && !confirm(form.dataset.confirm)) return;
    const button = $('button[type=submit]', form);
    const label = button.textContent;
    formError(form, '');
    pill.disabled = true;
    form.inert = true;
    if (orderForm) orderForm.inert = true;
    button.disabled = true;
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
        pill.disabled = false;
      } else {
        go(data.next);
      }
    } catch (err) {
      formError(form, err.name === 'TimeoutError' ? '等待逾時，請重新整理頁面確認結果' : err.message);
      pill.disabled = false;
      form.inert = false;
      if (orderForm) orderForm.inert = false;
      button.disabled = false;
      button.textContent = label;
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
      if (remove && meds.children.length > 1) remove.closest('.med-row').remove();
    });
  }

  // 補充欄位的語音輸入：瀏覽器有 Web Speech API 才顯示麥克風
  const mic = $('#mic');
  const Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (mic && Recognition) {
    const note = $('#note');
    let rec = null;
    mic.hidden = false;
    mic.addEventListener('click', () => {
      if (rec) { rec.stop(); return; }
      rec = new Recognition();
      rec.lang = 'zh-TW';
      rec.continuous = true;
      rec.interimResults = false;
      rec.onresult = (ev) => {
        let said = '';
        for (let i = ev.resultIndex; i < ev.results.length; i++) {
          if (ev.results[i].isFinal) said += ev.results[i][0].transcript;
        }
        if (said.trim() && !note.form.inert) note.value = (note.value ? note.value.trimEnd() + ' ' : '') + said.trim();
      };
      rec.onerror = (ev) => formError(note.form, `語音輸入失敗（${ev.error}），請改用鍵盤輸入`);
      rec.onend = () => { rec = null; mic.classList.remove('on'); };
      try { rec.start(); mic.classList.add('on'); } catch { rec = null; }
    });
  }

  // ---- 新動態提示 ----
  const pill = $('#update-pill');
  pill.addEventListener('click', async () => {
    if (orderEdited() && !confirm('更新頁面會放棄未儲存的醫囑。要繼續嗎？')) return;
    if (!queuePage || !editedReplies().length) return go(location.href);
    // 只在本頁保留人工輸入。醫囑更新後草稿會換 id，不能把舊回覆套到新的醫囑。
    pill.disabled = true;
    try {
      const res = await fetch(location.href, { signal: AbortSignal.timeout(5000) });
      if (!res.ok) throw new Error();
      const next = new DOMParser().parseFromString(await res.text(), 'text/html').getElementById('queue-page');
      if (!next) throw new Error();
      let stale = false;
      for (const editor of editedReplies()) {
        const replacement = $('#' + editor.closest('.draft').id + ' textarea', next);
        if (replacement) replacement.value = editor.value;
        else stale = true;
      }
      if (stale && !confirm('有已送出或作廢的草稿。確定會捨棄這些草稿的修改，取消可先複製文字。')) return;
      queuePage.replaceChildren(...next.childNodes);
      queuePage.dataset.count = next.dataset.count;
      queuePage.dataset.lastId = next.dataset.lastId;
      setPending(Number(next.dataset.count));
      pill.hidden = true;
    } catch {
      alert('待審佇列更新失敗，已保留輸入內容，請再試一次。');
    } finally {
      pill.disabled = false;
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
    if (!Number.isInteger(s.pending) || !Number.isInteger(s.last_pending_id) || !Array.isArray(s.cases)) {
      throw new Error('未收到完整案例狀態');
    }
    setPending(s.pending);
    if (queuePage && (String(s.pending) !== queuePage.dataset.count ||
        String(s.last_pending_id) !== queuePage.dataset.lastId)) pill.hidden = false;
    for (const c of s.cases) {
      if (casePage && String(c.id) === casePage.dataset.caseId && c.sig !== casePage.dataset.sig) pill.hidden = false;
      if (listPage) {
        const badge = $(`[data-status-for="${c.id}"]`);
        badge.textContent = c.status_label;
        badge.className = `badge s-${c.status}`;
        $(`[data-last-for="${c.id}"]`).textContent = c.last;
      }
    }
  }

  // ---- 案例列表與緊急通知 ----
  let refreshAlerts;
  if (listPage) {
    const box = $('#alerts'), listEl = $('#alert-list'), count = $('#alert-count');
    const baseTitle = document.title;
    let alertSig = null;

    function alertItem(a) {
      const item = el('div', `alert-item${a.seen ? '' : ' new'}`);
      const actions = el('div', 'alert-actions');
      const open = el('a', 'btn small', '開啟案例');
      open.href = `/clinic/case/${a.case_id}`;
      actions.append(open);
      if (!a.seen) {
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
    const results = await Promise.allSettled([refreshClinic(), refreshAlerts?.()]);
    pollError.hidden = results.every((r) => r.status === 'fulfilled');
    setTimeout(poll, POLL_MS);
  }
  setTimeout(poll, POLL_MS);
})();
