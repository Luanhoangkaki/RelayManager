(() => {
  const page = document.getElementById('ip-api-page');
  if (!page) return;
  const rows = [...page.querySelectorAll('.ip-api-row')];
  const search = page.querySelector('#ip-api-search');
  const filters = ['local', 'provider', 'state', 'auto'].map(name => page.querySelector('#ip-api-' + name));
  const kpis = [...page.querySelectorAll('[data-filter-kpi]')];
  let activeKpi = 'total';
  const pickAll = page.querySelector('#ip-api-pick-all');
  const selectedButton = page.querySelector('[data-assign="selected"]');
  const bulkAuto = page.querySelector('#ip-api-bulk-auto');
  const assignment = page.querySelector('#ip-api-assignment');
  const assignmentForm = assignment.querySelector('form');
  const assignments = page.querySelector('#ip-api-assignment-rows');
  const template = page.querySelector('#ip-api-assignment-template');
  const addRowButton = page.querySelector('#ip-api-add-row');
  const config = page.querySelector('#ip-api-config');
  const confirmation = page.querySelector('#ip-api-confirm');
  const rowLimit = 50;
  const resizeStorageKey = 'relay-manager.ip-api-config-size.v1';
  const autoLimit = Number(page.dataset.autoLimit);
  const serverStart = Date.parse(page.dataset.serverNow);
  const midnight = Date.parse(page.dataset.midnight);
  const clientStart = performance.now();
  const historyRequests = new WeakMap();
  const quotas = [...page.querySelectorAll('.ip-api-auto-usage')].map(cell => ({
    cell, lock: Date.parse(cell.dataset.lock), wait: Date.parse(cell.dataset.wait),
    expiries: JSON.parse(cell.dataset.expiries).map(Date.parse),
    count: cell.querySelector('.ip-api-auto-count'), note: cell.querySelector('.ip-api-auto-note'),
    today: cell.querySelector('.ip-api-auto-today b'),
  }));

  const checkedRows = () => rows.filter(row => !row.hidden && row.querySelector('.ip-api-pick').checked);
  const historyRow = row => row.nextElementSibling;

  function updateSelection() {
    const visibleCount = rows.filter(row => !row.hidden).length;
    const picked = checkedRows();
    page.querySelector('#ip-api-count').textContent = visibleCount + ' VPS';
    page.querySelector('#ip-api-selection').textContent = picked.length + ' VPS đã chọn';
    pickAll.disabled = visibleCount === 0;
    pickAll.checked = visibleCount > 0 && picked.length === visibleCount;
    pickAll.indeterminate = picked.length > 0 && picked.length < visibleCount;
    selectedButton.disabled = picked.length === 0 || picked.length > rowLimit;
    selectedButton.title = picked.length > rowLimit ? 'Chọn tối đa 50 VPS mỗi lần phân bổ' : '';
    for (const button of bulkAuto.querySelectorAll('button')) button.disabled = picked.length === 0;
  }

  function applyFilters() {
    const needle = search.value.trim().toLocaleLowerCase('vi');
    const [local, provider, state, auto] = filters.map(filter => filter.value);
    let matches = 0;
    for (const row of rows) {
      const data = row.dataset;
      const haystack = [data.name, data.ip, data.provider].join(' ').toLocaleLowerCase('vi');
      const show = (!local || data.local === local) && (!provider || (data.provider || '__none') === provider)
        && (!state || data.state === state) && (!auto || data.auto === auto) && haystack.includes(needle)
        && (activeKpi === 'total' || data.facets.split(' ').includes(activeKpi));
      row.hidden = !show;
      historyRow(row).hidden = !show || !historyRow(row).querySelector('details').open;
      if (show) matches++;
      else row.querySelector('.ip-api-pick').checked = false;
    }
    page.querySelector('#ip-api-empty').hidden = matches > 0;
    updateSelection();
  }

  function addAssignment(server = '') {
    if (assignments.childElementCount >= rowLimit) return;
    const entry = template.content.cloneNode(true);
    entry.querySelector('select').value = server;
    assignments.append(entry);
    updateAssignmentControls();
  }

  function updateAssignmentControls() {
    addRowButton.disabled = assignments.childElementCount >= rowLimit;
    for (const button of assignments.querySelectorAll('[data-remove-row]')) {
      button.disabled = assignments.childElementCount <= 1;
      button.hidden = addRowButton.hidden;
    }
  }

  function openAssignment(mode) {
    assignmentForm.reset();
    assignments.replaceChildren();
    assignment.classList.toggle('wide', mode !== 'single');
    assignment.querySelector('h2').textContent = {
      single: 'Thêm API Token', bulk: 'Nhập API Token hàng loạt', selected: 'Phân bổ API',
    }[mode];
    addRowButton.hidden = mode === 'single';
    if (mode === 'selected') {
      for (const row of checkedRows()) addAssignment(row.dataset.server);
    } else {
      addAssignment();
      if (mode === 'bulk' && rows.length > 1) addAssignment();
    }
    assignment.showModal();
  }

  function openRowDialog(dialog, row) {
    const form = dialog.querySelector('form');
    form.reset();
    dialog.querySelector('[data-target]').textContent = row.dataset.name + (row.dataset.ip ? ' · ' + row.dataset.ip : '');
    if (dialog === config) {
      form.action = row.dataset.configUrl;
      form.elements.ip_change_provider.value = row.dataset.provider;
      form.elements.ip_change_token.placeholder = row.dataset.tokenSaved === 'yes' ? 'Đã lưu · nhập để thay' : 'Nhập API Token';
      form.elements.ip_change_token.value = '';
      const tokenField = form.elements.ip_change_token;
      const action = form.action;
      fetch(row.dataset.configUrl.replace('/settings', '/token'), {cache: 'no-store', credentials: 'same-origin'})
        .then(response => response.ok ? response.json() : Promise.reject(new Error('token unavailable')))
        .then(data => { if (config.open && form.action === action && !tokenField.value) tokenField.value = data.token || ''; })
        .catch(() => {});
      form.elements.ip_change_auto_enabled.checked = row.dataset.auto === 'on';
      const dateNote = dialog.querySelector('[data-existing-date]');
      dateNote.hidden = !row.dataset.issued;
      dateNote.textContent = 'Ngày tạo đã lưu: ' + row.dataset.issued.split('-').reverse().join('/');
      dialog.querySelector('[data-forget-date]').hidden = !row.dataset.issued;
    } else {
      form.action = row.dataset.changeUrl;
    }
    if (dialog === config) restoreDialogSize();
    dialog.showModal();
    if (dialog === config) requestAnimationFrame(clampDialogSize);
  }

  function clampDialogSize() {
    const rect = config.getBoundingClientRect();
    const width = Math.min(Math.max(rect.width, 360), window.innerWidth - 24);
    const height = Math.min(Math.max(rect.height, 260), window.innerHeight - 24);
    config.style.width = width + 'px';
    config.style.height = height + 'px';
  }

  function restoreDialogSize() {
    try {
      const saved = JSON.parse(localStorage.getItem(resizeStorageKey) || 'null');
      if (saved && Number.isFinite(saved.width) && Number.isFinite(saved.height)) {
        config.style.width = saved.width + 'px';
        config.style.height = saved.height + 'px';
      }
    } catch (_) {}
  }

  let resizeFrame;
  const resizeObserver = new ResizeObserver(() => {
    cancelAnimationFrame(resizeFrame);
    resizeFrame = requestAnimationFrame(() => {
      if (!config.open) return;
      clampDialogSize();
      try {
        const rect = config.getBoundingClientRect();
        localStorage.setItem(resizeStorageKey, JSON.stringify({width: Math.round(rect.width), height: Math.round(rect.height)}));
      } catch (_) {}
    });
  });
  resizeObserver.observe(config);
  const resizeHandle = config.querySelector('[data-resize-handle]');
  let resizeStart;
  resizeHandle.addEventListener('pointerdown', event => {
    event.preventDefault();
    resizeStart = {x: event.clientX, y: event.clientY, width: config.offsetWidth, height: config.offsetHeight};
    resizeHandle.setPointerCapture(event.pointerId);
  });
  resizeHandle.addEventListener('pointermove', event => {
    if (!resizeStart) return;
    config.style.width = Math.min(Math.max(resizeStart.width + event.clientX - resizeStart.x, 360), window.innerWidth - 24) + 'px';
    config.style.height = Math.min(Math.max(resizeStart.height + event.clientY - resizeStart.y, 260), window.innerHeight - 24) + 'px';
  });
  resizeHandle.addEventListener('pointerup', () => { resizeStart = null; });
  resizeHandle.addEventListener('pointercancel', () => { resizeStart = null; });
  window.addEventListener('resize', () => { if (config.open) clampDialogSize(); });

  function updateQuotas() {
    const now = serverStart + performance.now() - clientStart;
    for (const {cell, lock, wait, expiries, count, note, today} of quotas) {
      const locked = now < lock;
      const used = locked ? autoLimit : Math.min(autoLimit, expiries.filter(expiry => expiry > now).length);
      cell.dataset.used = used;
      cell.toggleAttribute('data-locked', locked);
      count.textContent = used + '/' + autoLimit;
      today.textContent = now < midnight ? cell.dataset.today : '0';
      if (cell.dataset.assigned === 'no') note.textContent = 'Chưa gán API';
      else if (locked) {
        const seconds = Math.ceil((lock - now) / 1000);
        const h = Math.floor(seconds / 3600), m = Math.floor(seconds / 60) % 60, s = seconds % 60;
        note.textContent = h ? `Chờ ${h}h ${m}m` : `Chờ ${m}m ${s}s`;
        note.title = `Còn ${h}h ${m}m ${s}s · đến ` + new Date(lock).toLocaleString('vi-VN', {timeZone: 'Asia/Ho_Chi_Minh'});
      } else if (now < wait) note.textContent = 'Chờ cooldown';
      else if (Number.isFinite(lock) || cell.dataset.recheck === 'yes') note.textContent = 'Chờ kiểm tra lại IPv4';
      else if (used) note.textContent = `Còn ${autoLimit - used} lượt`;
      else note.textContent = page.dataset.mainlandProbe === 'yes' ? 'Sẵn sàng' : 'Chờ probe đại lục';
      if (!locked) note.title = 'Auto cần báo cáo đáng tin cậy cho IPv4 hiện tại từ Trung Quốc đại lục.';
    }
  }

  async function loadHistory(row, details) {
    const events = details.querySelector('.ip-api-history-events');
    const summary = details.querySelector('.ip-api-history-stats');
    const filter = details.querySelector('.ip-api-history-date');
    historyRequests.get(details)?.abort();
    const controller = new AbortController();
    historyRequests.set(details, controller);
    const url = new URL(row.dataset.historyUrl, location.href);
    if (filter.value) url.searchParams.set('day', filter.value);
    summary.textContent = '';
    events.textContent = 'Đang tải lịch sử…';
    try {
      const response = await fetch(url, {cache: 'no-store', signal: controller.signal});
      if (!response.ok) throw new Error('history unavailable');
      const {history, day, stats} = await response.json();
      if (controller.signal.aborted) return;
      const displayDay = day.split('-').reverse().join('/');
      summary.textContent = `${displayDay} (VN) · Auto ${stats.auto} · Thủ công ${stats.manual} · IPv4 khả dụng ${stats.verified}`;
      events.textContent = history.length ? '' : 'Chưa có tác vụ đổi IPv4.';
      for (const task of history) {
        const entry = document.createElement('div');
        const time = document.createElement('time');
        const message = document.createElement('div');
        const result = document.createElement('strong');
        entry.className = 'ip-api-event';
        time.textContent = new Date(task.created_at).toLocaleString('vi-VN', {timeZone: 'Asia/Ho_Chi_Minh'});
        result.className = 'ip-api-event-result';
        result.textContent = ({auto: 'Auto', manual: 'Thủ công', poll: 'Kiểm tra'}[task.mode] || 'Tác vụ') + ' · ' + task.status_label;
        message.append(result, document.createTextNode(task.message));
        if (task.old_ipv4 || task.new_ipv4) {
          const ips = document.createElement('small');
          ips.className = 'ip-api-event-ips';
          ips.textContent = [task.old_ipv4 && 'IP cũ ' + task.old_ipv4, task.new_ipv4 && 'IP mới ' + task.new_ipv4].filter(Boolean).join(' → ');
          message.append(ips);
        }
        entry.append(time, message);
        events.append(entry);
      }
    } catch (error) {
      if (error.name !== 'AbortError') events.textContent = 'Không tải được lịch sử đổi IPv4.';
    }
  }

  async function copyToken(value, button) {
    try {
      await navigator.clipboard.writeText(value);
      const old = button.title;
      button.title = 'Đã sao chép';
      setTimeout(() => { button.title = old; }, 1200);
    } catch (_) {
      button.title = 'Không thể sao chép';
    }
  }
  for (const button of page.querySelectorAll('[data-copy-token]')) {
    button.addEventListener('click', () => copyToken(button.dataset.copyToken, button));
  }
  page.addEventListener('click', event => {
    const button = event.target.closest('[data-copy-input]');
    if (button) copyToken(button.closest('.ip-api-token-field').querySelector('input').value, button);
  });

  for (const row of rows) {
    const details = historyRow(row).querySelector('details');
    const buttons = row.querySelectorAll('[data-history], [data-open-history]');
    for (const button of buttons) button.addEventListener('click', () => {
      if (!details.open) historyRow(row).hidden = false;
      details.open = !details.open;
    });
    details.addEventListener('toggle', () => {
      historyRow(row).hidden = row.hidden || !details.open;
      for (const button of buttons) button.setAttribute('aria-expanded', String(details.open));
      if (details.open && !row.hidden) loadHistory(row, details);
      else historyRequests.get(details)?.abort();
    });
    const date = details.querySelector('.ip-api-history-date');
    date.addEventListener('change', () => {
      if (date.validity.valid) loadHistory(row, details);
    });
    details.querySelector('[data-history-recent]').addEventListener('click', () => {
      date.value = '';
      loadHistory(row, details);
    });
    row.querySelector('[data-configure]').addEventListener('click', () => openRowDialog(config, row));
    row.querySelector('[data-change]').addEventListener('click', () => openRowDialog(confirmation, row));
    row.querySelector('.ip-api-pick').addEventListener('change', updateSelection);
  }

  search.addEventListener('input', applyFilters);
  for (const button of kpis) button.addEventListener('click', () => {
    activeKpi = button.dataset.filterKpi === activeKpi ? 'total' : button.dataset.filterKpi;
    for (const card of kpis) card.setAttribute('aria-pressed', String(card.dataset.filterKpi === activeKpi));
    applyFilters();
  });
  for (const filter of filters) filter.addEventListener('change', applyFilters);
  pickAll.addEventListener('change', () => {
    for (const row of rows) if (!row.hidden) row.querySelector('.ip-api-pick').checked = pickAll.checked;
    updateSelection();
  });
  for (const button of page.querySelectorAll('[data-assign]')) {
    button.addEventListener('click', () => openAssignment(button.dataset.assign));
  }
  for (const dialog of page.querySelectorAll('dialog')) {
    for (const button of dialog.querySelectorAll('[data-close]')) button.addEventListener('click', () => dialog.close());
    dialog.addEventListener('close', () => dialog.querySelector('form').reset());
  }
  addRowButton.addEventListener('click', () => addAssignment());
  assignments.addEventListener('click', event => {
    const button = event.target.closest('[data-remove-row]');
    if (!button) return;
    button.closest('.ip-api-assignment-row').remove();
    updateAssignmentControls();
  });

  applyFilters();
  updateQuotas();
  if (quotas.length) setInterval(updateQuotas, 1000);
  const focus = new URLSearchParams(location.search).get('server');
  const targeted = rows.find(row => row.dataset.server === focus);
  if (targeted) {
    targeted.classList.add('targeted');
    targeted.focus({preventScroll: true});
    targeted.scrollIntoView({block: 'nearest'});
  }
})();
