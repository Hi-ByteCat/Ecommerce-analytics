'use strict';

(() => {
  const el = id => document.getElementById(id);
  const money = new Intl.NumberFormat('zh-CN', {minimumFractionDigits: 2, maximumFractionDigits: 2});
  const integer = new Intl.NumberFormat('zh-CN');
  const yuan = value => '¥' + money.format(value);
  const accent = '#13896a';
  const coral = '#df896e';
  const palette = [accent, '#69b9a3', '#efbb79', '#809dc7', '#b4a1bd'];
  const metrics = ['kpi-payment', 'kpi-orders', 'kpi-average', 'kpi-refund'];
  let revision = 0;
  let observer;
  let redraw;

  function element(tag, className, label) {
    const node = document.createElement(tag);
    node.className = className;
    if (label !== undefined) node.textContent = label;
    return node;
  }

  function clearTrend() {
    observer?.disconnect();
    observer = null;
    if (redraw) window.removeEventListener('resize', redraw);
    redraw = null;
  }

  function showStatus(root, message, retry = false) {
    const box = element('div', 'ov-chart-status', message);
    if (retry) {
      const button = element('button', 'ov-retry', '重新加载');
      button.type = 'button';
      button.addEventListener('click', refreshOverview);
      box.append(button);
    }
    root.replaceChildren(box);
  }

  function metric(id, value, formatter) {
    el(id).textContent = value == null ? '—' : formatter(value);
  }

  function chartLimit(max) {
    if (!max) return 4;
    const scale = 10 ** Math.floor(Math.log10(max / 4));
    const tick = [1, 2, 2.5, 5, 10].find(n => n * scale * 4 >= max) || 10;
    return 4 * tick * scale;
  }

  function tickLabel(value) {
    if (value >= 100000000) return integer.format(value / 100000000) + '亿';
    if (value >= 10000) return integer.format(value / 10000) + '万';
    return new Intl.NumberFormat('zh-CN', {maximumFractionDigits: 4}).format(value);
  }

  function monthName(month) {
    const [year, number] = String(month).split('-');
    return year + '年' + Number(number) + '月';
  }

  function renderTrend(months, hasActivity) {
    clearTrend();
    const root = el('trend-chart');
    if (!months.length || !hasActivity) {
      showStatus(root, '所选期间暂无交易记录');
      return;
    }
    const stage = element('div', 'ov-trend-stage');
    const canvas = element('canvas', 'ov-trend-canvas');
    canvas.setAttribute('aria-hidden', 'true');
    const targets = element('div', 'ov-targets');
    targets.setAttribute('role', 'group');
    targets.setAttribute('aria-label', '逐月支付与退款金额');
    const tip = element('div', 'ov-chart-tip');
    tip.hidden = true;
    tip.setAttribute('aria-hidden', 'true');
    stage.append(canvas, targets, tip);
    root.replaceChildren(stage);

    const ctx = canvas.getContext('2d');
    const points = months.map(item => ({
      month: item.month, paid: item.paid_amount, refund: item.refund_amount
    }));
    const upper = chartLimit(Math.max(...points.map(point => Math.max(point.paid, point.refund))));
    const ticks = Array.from({length: 5}, (_, i) => upper * i / 4);
    let active = -1;
    let drawWidth = 0;

    function highlight(index) {
      if (active === index) return;
      active = index;
      if (index < 0) {
        tip.hidden = true;
      } else {
        const point = points[index];
        const title = element('strong', 'ov-tip-title', monthName(point.month));
        const row = (label, color, value) => {
          const line = element('div', 'ov-tip-line');
          const dot = element('i', 'ov-dot');
          dot.style.backgroundColor = color;
          line.append(dot, element('span', '', label), element('b', '', yuan(value)));
          return line;
        };
        tip.replaceChildren(title, row('支付金额', accent, point.paid), row('退款金额', coral, point.refund));
        tip.hidden = false;
      }
      draw();
    }

    const buttons = points.map((point, i) => {
      const button = element('button', 'ov-chart-hit');
      button.type = 'button';
      button.append(element('span', 'ov-sr-only', monthName(point.month) + '，支付金额' + yuan(point.paid) + '，退款金额' + yuan(point.refund)));
      button.addEventListener('pointerenter', () => highlight(i));
      button.addEventListener('focus', () => highlight(i));
      button.addEventListener('click', () => highlight(i));
      button.addEventListener('keydown', event => {
        if (event.key === 'Escape') highlight(-1);
        if (event.key === 'ArrowLeft' || event.key === 'ArrowRight') {
          event.preventDefault();
          buttons[Math.max(0, Math.min(buttons.length - 1, i + (event.key === 'ArrowRight' ? 1 : -1)))].focus();
        }
      });
      targets.append(button);
      return button;
    });

    stage.addEventListener('pointerleave', () => highlight(buttons.indexOf(document.activeElement)));
    targets.addEventListener('focusout', event => {
      if (!targets.contains(event.relatedTarget)) highlight(-1);
    });

    function draw() {
      const w = stage.clientWidth, h = stage.clientHeight;
      if (!w || !h || !ctx) return;
      const ratio = Math.min(window.devicePixelRatio || 1, 3);
      if (canvas.width !== Math.round(w * ratio) || canvas.height !== Math.round(h * ratio)) {
        canvas.width = Math.round(w * ratio);
        canvas.height = Math.round(h * ratio);
      }
      ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
      ctx.clearRect(0, 0, w, h);
      ctx.font = '11px system-ui, sans-serif';
      const left = Math.ceil(Math.max(...ticks.map(v => ctx.measureText(tickLabel(v)).width))) + 13;
      const right = Math.max(left + 1, w - 14), top = 13, bottom = h - 27;
      const y = value => bottom - value / upper * (bottom - top);
      const xs = points.map((_, i) => points.length === 1 ? (left + right) / 2 : left + (right - left) * i / (points.length - 1));
      ctx.textAlign = 'right';
      ctx.textBaseline = 'middle';
      for (const tick of ticks) {
        const lineY = y(tick);
        ctx.fillStyle = '#73827e';
        ctx.fillText(tickLabel(tick), left - 10, lineY);
        ctx.beginPath();
        ctx.setLineDash(tick === 0 ? [] : [3, 4]);
        ctx.strokeStyle = '#dfe7e3';
        ctx.lineWidth = 1;
        ctx.moveTo(left, lineY + 0.5);
        ctx.lineTo(right, lineY + 0.5);
        ctx.stroke();
      }
      ctx.setLineDash([]);
      ctx.textAlign = 'center';
      const stride = Math.max(1, Math.ceil((points.length - 1) * 37 / (right - left)));
      points.forEach((point, i) => {
        if (i === points.length - 1 || (i % stride === 0 && i <= points.length - 1 - stride)) {
          ctx.fillText(Number(point.month.slice(5, 7)) + '月', xs[i], h - 9);
        }
      });
      if (active !== -1) {
        ctx.beginPath();
        ctx.setLineDash([3, 4]);
        ctx.strokeStyle = '#8eb5a8';
        ctx.moveTo(xs[active], top);
        ctx.lineTo(xs[active], bottom);
        ctx.stroke();
        ctx.setLineDash([]);
      }
      function path(key) {
        ctx.beginPath();
        ctx.moveTo(xs[0], y(points[0][key]));
        for (let i = 1; i < points.length; i++) {
          const mid = (xs[i - 1] + xs[i]) / 2;
          ctx.bezierCurveTo(mid, y(points[i - 1][key]), mid, y(points[i][key]), xs[i], y(points[i][key]));
        }
      }
      if (points.length > 1) {
        const gradient = ctx.createLinearGradient(0, top, 0, bottom);
        gradient.addColorStop(0, 'rgba(32, 159, 121, .18)');
        gradient.addColorStop(1, 'rgba(32, 159, 121, .015)');
        path('paid');
        ctx.lineTo(xs.at(-1), bottom);
        ctx.lineTo(xs[0], bottom);
        ctx.closePath();
        ctx.fillStyle = gradient;
        ctx.fill();
      }
      for (const [key, color] of [['paid', accent], ['refund', coral]]) {
        path(key);
        ctx.strokeStyle = color;
        ctx.lineWidth = key === 'paid' ? 2.6 : 1.9;
        ctx.stroke();
        points.forEach((point, i) => {
          ctx.beginPath();
          ctx.arc(xs[i], y(point[key]), active === i ? 4.8 : 3, 0, Math.PI * 2);
          ctx.fillStyle = '#fff';
          ctx.fill();
          ctx.lineWidth = 1.8;
          ctx.stroke();
        });
      }
      if (drawWidth !== w) {
        buttons.forEach((button, i) => {
          const start = i ? (xs[i - 1] + xs[i]) / 2 : left - 6;
          const end = i < xs.length - 1 ? (xs[i] + xs[i + 1]) / 2 : right + 6;
          button.style.left = start + 'px';
          button.style.width = (end - start) + 'px';
        });
        drawWidth = w;
      }
      if (active >= 0) {
        const x = xs[active], tipWidth = tip.offsetWidth;
        const tipX = x + 12 + tipWidth < w ? x + 12 : x - 12 - tipWidth;
        tip.style.left = Math.max(0, Math.min(w - tipWidth, tipX)) + 'px';
      }
    }
    draw();
    if ('ResizeObserver' in window) {
      observer = new ResizeObserver(draw);
      observer.observe(stage);
    } else {
      redraw = draw;
      window.addEventListener('resize', redraw);
    }
  }

  function renderChannels(channels) {
    const root = el('channel-chart');
    const ranked = channels.map(item => {
      const [whole, fraction = ''] = String(item.paid_amount).split('.');
      const cents = BigInt(whole) * 100n + BigInt(fraction.padEnd(2, '0'));
      return {label: item.channel, cents};
    }).filter(item => item.cents > 0n).sort((a, b) => Number(b.cents - a.cents));
    if (!ranked.length) {
      showStatus(root, '所选期间暂无渠道支付金额');
      return;
    }
    const slices = ranked.length > 5 ? [...ranked.slice(0, 4), {
      label: '其他渠道（合计）', cents: ranked.slice(4).reduce((sum, item) => sum + item.cents, 0n)
    }] : ranked;
    const total = ranked.reduce((sum, item) => sum + item.cents, 0n);
    const donut = element('div', 'ov-donut');
    donut.setAttribute('aria-hidden', 'true');
    const center = element('div', 'ov-donut-center');
    center.append(element('strong', '', String(ranked.length)), element('span', '', '支付渠道'));
    donut.append(center);
    const legend = element('ul', 'ov-channel-list');
    const stops = [];
    let start = 0;
    slices.forEach((item, index) => {
      const percent = Number(item.cents) / Number(total) * 100;
      const end = index === slices.length - 1 ? 100 : start + percent;
      const gap = slices.length > 1 ? Math.min(0.55, percent / 5) : 0;
      stops.push(palette[index] + ' ' + start + '% ' + (end - gap) + '%', '#fff ' + (end - gap) + '% ' + end + '%');
      start = end;
      const line = element('li', 'ov-channel');
      const dot = element('i', 'ov-dot');
      dot.style.backgroundColor = palette[index];
      const label = element('span', 'ov-channel-name', item.label);
      label.title = item.label;
      const percentage = percent < 0.1 ? '<0.1%' : Number(percent.toFixed(1)) + '%';
      line.append(dot, label, element('span', 'ov-channel-value', yuan((item.cents / 100n) + '.' + String(item.cents % 100n).padStart(2, '0'))), element('strong', 'ov-channel-share', percentage));
      legend.append(line);
    });
    donut.style.background = 'conic-gradient(' + stops.join(', ') + ')';
    root.replaceChildren(donut, legend);
  }

  function setDelta(id, text, tone) {
    const node = el(id);
    if (!node) return;
    if (!text) {
      node.hidden = true;
      node.textContent = '';
      return;
    }
    node.hidden = false;
    node.className = 'kpi-delta ' + (tone || 'neutral');
    node.textContent = text;
  }

  function updateKpiDeltas(data) {
    const months = data.months || [];
    const paidTotal = Number(data.paid_amount || 0);
    const refundTotal = Number(data.refund_amount || 0);
    const activeMonths = months.filter(m => Number(m.paid_amount || 0) > 0 || Number(m.refund_amount || 0) > 0);
    if (activeMonths.length >= 2) {
      const prev = activeMonths[activeMonths.length - 2];
      const curr = activeMonths[activeMonths.length - 1];
      const prevPaid = Number(prev.paid_amount || 0);
      const currPaid = Number(curr.paid_amount || 0);
      if (prevPaid > 0) {
        const pct = ((currPaid - prevPaid) / prevPaid) * 100;
        const sign = pct > 0 ? '+' : '';
        setDelta('kpi-payment-delta', '最新月环比 ' + sign + pct.toFixed(1) + '%', pct >= 0 ? 'up' : 'down');
      } else {
        setDelta('kpi-payment-delta', '', 'neutral');
      }
      setDelta('kpi-orders-delta', '覆盖 ' + activeMonths.length + ' 个活跃月', 'neutral');
    } else {
      setDelta('kpi-payment-delta', '', 'neutral');
      setDelta('kpi-orders-delta', '', 'neutral');
    }
    setDelta('kpi-average-delta', data.channels && data.channels.length ? (data.channels.length + ' 个渠道合计') : '', 'neutral');
    if (paidTotal > 0) {
      const rate = (refundTotal / paidTotal) * 100;
      setDelta('kpi-refund-delta', '退款率 ' + rate.toFixed(1) + '%', rate >= 10 ? 'down' : 'neutral');
    } else {
      setDelta('kpi-refund-delta', '', 'neutral');
    }
  }

  async function refreshOverview() {
    const sourceSelect = el('overview-source'), rangeSelect = el('overview-months');
    if (!sourceSelect || !rangeSelect) return;
    const source = sourceSelect.value, range = rangeSelect.value, session = token;
    const request = ++revision;
    clearTrend();
    for (const id of metrics) el(id).textContent = '—';
    for (const id of ['kpi-payment-delta', 'kpi-orders-delta', 'kpi-average-delta', 'kpi-refund-delta']) setDelta(id, '', 'neutral');
    el('overview-start-end').textContent = '';
    for (const id of ['trend-chart', 'channel-chart']) {
      showStatus(el(id), source && session ? '正在加载…' : '暂无可用账套');
    }
    if (!source || !session) return;
    const current = () => request === revision && token === session && sourceSelect.value === source && rangeSelect.value === range;
    try {
      const data = await api('/sources/' + encodeURIComponent(source) + '/overview?months=' + encodeURIComponent(range));
      if (!current()) return;
      const dateLabel = data.start_date && data.end_date
        ? data.start_date.replaceAll('-', '.') + ' — ' + data.end_date.replaceAll('-', '.') : '';
      el('overview-start-end').textContent = dateLabel;
      metric('kpi-payment', data.paid_amount, yuan);
      metric('kpi-orders', data.paid_orders, value => integer.format(value));
      metric('kpi-average', data.average_order_value, yuan);
      metric('kpi-refund', data.refund_amount, yuan);
      updateKpiDeltas(data);
      renderTrend(data.months || [], Number(data.paid_orders) > 0 || Number(data.refund_amount) > 0 || Number(data.paid_amount) > 0);
      renderChannels(data.channels || []);
    } catch (error) {
      if (!current()) return;
      showStatus(el('trend-chart'), '概览加载失败', true);
      showStatus(el('channel-chart'), '渠道数据加载失败');
    }
  }

  window.refreshOverview = refreshOverview;
  el('overview-source')?.addEventListener('change', refreshOverview);
  el('overview-months')?.addEventListener('change', refreshOverview);
})();
