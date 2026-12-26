'use strict';

const viewLabels = {overview:'经营总览', query:'指标查询', agent:'智能分析', sources:'账套管理', reconcile:'退款对账',
                    users:'用户权限', audit:'操作审计'};

function openView(name) {
  const nav = Array.from(document.querySelectorAll('[data-nav]')).find(el => el.dataset.nav === name);
  if (!nav || nav.hidden || !token) return;
  document.querySelectorAll('[data-view]').forEach(el => { el.hidden = el.dataset.view !== name; });
  document.querySelectorAll('[data-nav]').forEach(el => {
    if (el === nav) el.setAttribute('aria-current', 'page');
    else el.removeAttribute('aria-current');
  });
  $('crumb').textContent = viewLabels[name];
  document.title = viewLabels[name] + ' · 电商指标工作台';
  $('notice').textContent = '';
  window.scrollTo(0, 0);
  if (typeof window.refreshCopilotContext === 'function') window.refreshCopilotContext();
}

function enterWorkspace(username, admin) {
  document.querySelectorAll('[data-admin]').forEach(el => { el.hidden = !admin; });
  $('account-name').textContent = username;
  $('account-role').textContent = admin ? '管理员' : '分析用户';
  $('avatar').textContent = Array.from(username)[0].toUpperCase();
  openView('overview');
}

function renderRecent(items) {
  const table = $('recent');
  table.replaceChildren();
  $('recent-empty').hidden = items.length > 0;
  for (const item of items.slice(0,4)) {
    const row = table.insertRow();
    const formatted = typeof formatMetricValue === 'function'
      ? formatMetricValue(item.metric, item.value)
      : item.value;
    const cells = [names[item.metric], item.start_date + ' → ' + item.end_date, formatted];
    cells.forEach((value, idx) => {
      const td = row.insertCell();
      if (idx === 2) td.className = 'num';
      td.textContent = value;
    });
  }
}

document.querySelectorAll('[data-nav],[data-go]').forEach(el => el.addEventListener('click', () => {
  openView(el.dataset.nav || el.dataset.go);
}));
