'use strict';

let agentRunId = null;
let agentThreadId = null;
let agentApprovalId = null;
let agentLastSeq = 0;
let agentAbort = null;
let agentStepCount = 0;
let agentApprovalBusy = false;
let agentToolNodes = new Map();
let agentLastAnswerText = '';
let agentTechMeta = {skills: [], verified: null, repairRounds: 0, toolCount: 0, usage: null, priorTurns: 0};

const AGENT_SENSITIVE_KEY_RE = /(api[_-]?key|secret|password|passwd|token|authorization|cookie|dsn|database_url|private_key)/i;
const AGENT_SECRET_TEXT_RE = /(Bearer\s+[A-Za-z0-9._\-~+/]+=*|sk-[A-Za-z0-9_\-]{6,}|sk-lf-[A-Za-z0-9_\-]{6,}|pk-lf-[A-Za-z0-9_\-]{6,}|postgres(?:ql)?:\/\/[^\s"']+)/gi;
const AGENT_TRACEBACK_RE = /(Traceback\s*\(most recent call last\)[\s\S]*|File\s+"[^"]+",\s+line\s+\d+[\s\S]*)/i;
const AGENT_ABS_PATH_RE = /(\/(?:home|root|etc|var|usr|opt|tmp)\/[^\s"'`]+)/g;

const FRIENDLY_TOOL_LABELS = {
  list_sources: '查看可用账套',
  query_metric: '统计核心指标',
  get_overview: '拉取经营趋势',
  breakdown_metric: '按维度拆解数据',
  list_reconciliations: '查找历史对账单',
  get_reconciliation_detail: '核查对账差异明细',
  create_query_preview: '生成待确认查询方案',
  run_sandbox_python: '交叉测算数据',
};

const FRIENDLY_DIM_LABELS = {channel: '渠道', region: '地区'};

function friendlyToolName(name) {
  return FRIENDLY_TOOL_LABELS[name] || '数据查询';
}

function sanitizeAgentText(value, fallback) {
  const raw = String(value == null ? '' : value).trim();
  if (!raw) return fallback || '';
  if (AGENT_TRACEBACK_RE.test(raw)) {
    return fallback || '服务处理异常，请稍后重试。';
  }
  return raw
    .replace(AGENT_SECRET_TEXT_RE, '[已脱敏]')
    .replace(AGENT_ABS_PATH_RE, '[已隐藏路径]');
}

function sanitizeAgentPayload(value, depth) {
  const d = typeof depth === 'number' ? depth : 4;
  if (d <= 0) return '[已省略]';
  if (Array.isArray(value)) {
    return value.slice(0, 20).map(item => sanitizeAgentPayload(item, d - 1));
  }
  if (value && typeof value === 'object') {
    const out = {};
    for (const [k, v] of Object.entries(value)) {
      out[k] = AGENT_SENSITIVE_KEY_RE.test(k) ? '[已脱敏]' : sanitizeAgentPayload(v, d - 1);
    }
    return out;
  }
  if (typeof value === 'string') {
    return sanitizeAgentText(value, '');
  }
  return value;
}

function formatHttpErrorMessage(status, detail, defaultMsg) {
  const rawMessage = detail && typeof detail === 'object'
    ? detail.message
    : (typeof detail === 'string' ? detail : '');
  const safeMsg = sanitizeAgentText(rawMessage, '');
  if (status === 401) {
    return '登录状态已失效，请重新登录。';
  }
  if (status === 403) {
    return '当前账号无权查看该范围。';
  }
  if (status === 409) {
    return '账号权限或数据范围已变更，本次操作已取消，请刷新后重试。';
  }
  if (status === 503) {
    return '智能分析服务暂时不可用，请稍后重试。';
  }
  if (status >= 500) {
    return '服务暂时繁忙，请稍后重试。';
  }
  return safeMsg || defaultMsg || '操作未能完成，请稍后重试。';
}

function formatToolArgsSummary(toolName, args) {
  const safe = sanitizeAgentPayload(args || {}, 2);
  if (!safe || typeof safe !== 'object') return '正在核查授权账目数据…';
  const metricNames = (typeof names === 'object' && names) ? names : {};
  const parts = [];
  if (safe.metric) parts.push('指标：' + (metricNames[safe.metric] || safe.metric));
  if (safe.dimension) parts.push('维度：' + (FRIENDLY_DIM_LABELS[safe.dimension] || safe.dimension));
  if (safe.start_date && safe.end_date) parts.push('账期：' + safe.start_date + ' 至 ' + safe.end_date);
  if (safe.months) parts.push('周期：近 ' + safe.months + ' 个月');
  if (safe.channel) parts.push('渠道：' + safe.channel);
  if (toolName === 'run_sandbox_python') parts.push('执行自定义交叉测算');
  if (parts.length) return parts.join(' · ');
  return '按当前账号授权范围拉取数据…';
}

function formatSafePreview(payload) {
  const preview = (payload && payload.preview && typeof payload.preview === 'object') ? payload.preview : payload;
  const labelMap = {
    source_name: '目标账套',
    metric: '统计指标',
    start_date: '开始日期',
    end_date: '结束日期',
    region_scope: '适用地区',
    channel: '渠道筛选',
  };
  const metricNames = (typeof names === 'object' && names) ? names : {};
  const lines = [];
  for (const [key, label] of Object.entries(labelMap)) {
    if (preview && preview[key] !== undefined && preview[key] !== null && preview[key] !== '') {
      let val = sanitizeAgentPayload(preview[key], 2);
      if (key === 'metric' && metricNames[val]) val = metricNames[val];
      lines.push(label + '：' + String(val));
    }
  }
  if (!lines.some(line => line.startsWith('适用地区：'))) {
    lines.push('适用地区：全部授权地区');
  }
  lines.push('影响说明：确认后将生成正式查询结果并留存记录（方案 5 分钟内有效）');
  return lines.join('\n');
}

function formatVerifyIssues(issues) {
  if (!Array.isArray(issues) || !issues.length) {
    return '发现个别数据口径与底层账目存在细微偏差，正在自动校准。';
  }
  const codeLabels = {
    unverified_amount: '金额数值口径校准',
    unverified_number: '数值与底层账目对齐',
    unverified_count: '订单笔数口径校准',
    missing_reference: '数据依据引用补齐',
    invalid_reference: '引用编号核对修正',
    period_mismatch: '统计账期范围对齐',
  };
  const counts = new Map();
  for (const issue of issues) {
    const code = (issue && issue.code) ? String(issue.code) : 'other';
    const label = codeLabels[code] || sanitizeAgentText(issue && issue.message, '账目口径与依据复核');
    counts.set(label, (counts.get(label) || 0) + 1);
  }
  const lines = [];
  let idx = 1;
  for (const [label, n] of counts.entries()) {
    lines.push(idx + '. ' + label + (n > 1 ? '（' + n + ' 处）' : ''));
    idx += 1;
    if (idx > 5) break;
  }
  return lines.join('\n') + '\n系统正在自动修正并重新复核…';
}

function copyTextSafe(text, buttonEl, defaultLabel) {
  if (!text) return;
  const markDone = () => {
    if (!buttonEl) return;
    buttonEl.textContent = '已复制';
    setTimeout(() => { buttonEl.textContent = defaultLabel || '复制'; }, 1800);
  };
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text).then(markDone).catch(() => {});
    return;
  }
  const ta = document.createElement('textarea');
  ta.value = text;
  ta.style.position = 'fixed';
  ta.style.opacity = '0';
  document.body.append(ta);
  ta.select();
  try { document.execCommand('copy'); markDone(); } catch (_) {}
  ta.remove();
}

function formatRefBadge(refToken) {
  const m = String(refToken || '').match(/^\[?R(\d+)\]?$/);
  return m ? ('依据 ' + m[1]) : '数据依据';
}

function appendInlineMarkdown(parent, text) {
  const tokenRe = /(\*\*[^*\n]+?\*\*|`[^`\n]+?`|\[R\d+\]|\[UNVERIFIED_WARNING\])/g;
  let lastIdx = 0;
  let match;
  while ((match = tokenRe.exec(text)) !== null) {
    if (match.index > lastIdx) {
      parent.append(document.createTextNode(text.slice(lastIdx, match.index)));
    }
    const tok = match[0];
    if (tok.startsWith('**') && tok.endsWith('**')) {
      const strong = document.createElement('strong');
      appendInlineMarkdown(strong, tok.slice(2, -2));
      parent.append(strong);
    } else if (tok.startsWith('`') && tok.endsWith('`')) {
      const code = document.createElement('code');
      code.className = 'md-code';
      code.textContent = tok.slice(1, -1);
      parent.append(code);
    } else if (/^\[R\d+\]$/.test(tok)) {
      const chip = document.createElement('span');
      chip.className = 'agent-ref';
      chip.textContent = formatRefBadge(tok);
      parent.append(chip);
    } else if (tok === '[UNVERIFIED_WARNING]') {
      const chip = document.createElement('span');
      chip.className = 'agent-warn-tag';
      chip.textContent = '部分口径待人工复核';
      parent.append(chip);
    }
    lastIdx = tokenRe.lastIndex;
  }
  if (lastIdx < text.length) {
    parent.append(document.createTextNode(text.slice(lastIdx)));
  }
}

function splitTableRow(line) {
  let trimmed = line.trim();
  if (trimmed.startsWith('|')) trimmed = trimmed.slice(1);
  if (trimmed.endsWith('|')) trimmed = trimmed.slice(0, -1);
  return trimmed.split('|').map(cell => cell.trim());
}

function isTableSeparator(line) {
  const cells = splitTableRow(line);
  return cells.length >= 2 && cells.every(c => /^:?-{2,}:?$/.test(c));
}

function renderMarkdownSafe(container, rawText) {
  container.replaceChildren();
  const lines = String(rawText || '').replace(/\r\n/g, '\n').split('\n');
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    const trimmed = line.trim();
    if (!trimmed) {
      i += 1;
      continue;
    }
    if (/^---+$/.test(trimmed)) {
      const hr = document.createElement('hr');
      hr.className = 'md-hr';
      container.append(hr);
      i += 1;
      continue;
    }
    const headingMatch = trimmed.match(/^(#{1,4})\s+(.+)$/);
    if (headingMatch) {
      const h = document.createElement(headingMatch[1].length <= 2 ? 'h4' : 'h5');
      h.className = 'md-h';
      appendInlineMarkdown(h, headingMatch[2]);
      container.append(h);
      i += 1;
      continue;
    }
    if (trimmed.includes('|') && i + 1 < lines.length && isTableSeparator(lines[i + 1])) {
      const headers = splitTableRow(trimmed);
      const wrap = document.createElement('div');
      wrap.className = 'md-table-wrap';
      const table = document.createElement('table');
      table.className = 'md-table';
      const thead = document.createElement('thead');
      const htr = document.createElement('tr');
      for (const cellText of headers) {
        const th = document.createElement('th');
        appendInlineMarkdown(th, cellText);
        htr.append(th);
      }
      thead.append(htr);
      const tbody = document.createElement('tbody');
      i += 2;
      while (i < lines.length && lines[i].trim().includes('|') && !/^---+$/.test(lines[i].trim())) {
        const rowCells = splitTableRow(lines[i]);
        const tr = document.createElement('tr');
        for (let c = 0; c < headers.length; c++) {
          const td = document.createElement('td');
          appendInlineMarkdown(td, rowCells[c] || '');
          tr.append(td);
        }
        tbody.append(tr);
        i += 1;
      }
      table.append(thead, tbody);
      wrap.append(table);
      container.append(wrap);
      continue;
    }
    if (trimmed.startsWith('>')) {
      const quote = document.createElement('blockquote');
      quote.className = 'md-quote';
      const qLines = [];
      while (i < lines.length && lines[i].trim().startsWith('>')) {
        qLines.push(lines[i].trim().replace(/^>\s?/, ''));
        i += 1;
      }
      qLines.forEach((ql, idx) => {
        if (idx > 0) quote.append(document.createElement('br'));
        appendInlineMarkdown(quote, ql);
      });
      container.append(quote);
      continue;
    }
    if (/^[-*•]\s+/.test(trimmed)) {
      const ul = document.createElement('ul');
      ul.className = 'md-list';
      while (i < lines.length && /^[-*•]\s+/.test(lines[i].trim())) {
        const li = document.createElement('li');
        appendInlineMarkdown(li, lines[i].trim().replace(/^[-*•]\s+/, ''));
        ul.append(li);
        i += 1;
      }
      container.append(ul);
      continue;
    }
    if (/^\d+\.\s+/.test(trimmed)) {
      const ol = document.createElement('ol');
      ol.className = 'md-list';
      while (i < lines.length && /^\d+\.\s+/.test(lines[i].trim())) {
        const li = document.createElement('li');
        appendInlineMarkdown(li, lines[i].trim().replace(/^\d+\.\s+/, ''));
        ol.append(li);
        i += 1;
      }
      container.append(ol);
      continue;
    }
    const p = document.createElement('p');
    p.className = 'md-p';
    const paraLines = [];
    while (
      i < lines.length &&
      lines[i].trim() &&
      !/^---+$/.test(lines[i].trim()) &&
      !/^#{1,4}\s+/.test(lines[i].trim()) &&
      !/^>/.test(lines[i].trim()) &&
      !/^[-*•]\s+/.test(lines[i].trim()) &&
      !/^\d+\.\s+/.test(lines[i].trim()) &&
      !(lines[i].trim().includes('|') && i + 1 < lines.length && isTableSeparator(lines[i + 1]))
    ) {
      paraLines.push(lines[i].trim());
      i += 1;
    }
    paraLines.forEach((pl, idx) => {
      if (idx > 0) p.append(document.createElement('br'));
      appendInlineMarkdown(p, pl);
    });
    container.append(p);
  }
}

function renderEmptyBox(container, text) {
  if (!container) return;
  const box = document.createElement('div');
  box.className = 'agent-empty';
  box.textContent = text;
  container.replaceChildren(box);
}

function setApprovalBusy(busy, statusText) {
  agentApprovalBusy = busy;
  const approveBtn = $('agent-approve');
  const rejectBtn = $('agent-reject');
  const statusTag = $('agent-approval-status');
  if (approveBtn) approveBtn.disabled = busy;
  if (rejectBtn) rejectBtn.disabled = busy;
  if (statusTag && statusText) {
    statusTag.textContent = statusText;
    statusTag.className = 'pill ' + (busy ? 'pill-info' : 'pill-warn');
  }
}

function resetAgentView(resetThread) {
  if (agentAbort) {
    agentAbort.abort();
    agentAbort = null;
  }
  agentRunId = null;
  if (resetThread !== false) agentThreadId = null;
  agentApprovalId = null;
  agentLastSeq = 0;
  agentStepCount = 0;
  agentToolNodes = new Map();
  agentLastAnswerText = '';
  agentTechMeta = {skills: [], verified: null, repairRounds: 0, toolCount: 0, usage: null, priorTurns: 0};
  setApprovalBusy(false, '待确认');
  if ($('agent-copy-btn')) {
    $('agent-copy-btn').disabled = true;
    $('agent-copy-btn').textContent = '复制结论';
  }
  renderEmptyBox($('agent-steps'), '点击上方示例问题或直接提问，这里将实时展示数据核查、交叉测算与账目复核进度。');
  renderEmptyBox($('agent-answer'), '分析完成后将在此呈现经营结论，每项关键数据都会附带可追溯的数据依据。');
  const count = $('agent-steps-count');
  if (count) count.textContent = '等待发起';
  const warn = $('agent-warning');
  if (warn) {
    warn.hidden = true;
    warn.open = false;
  }
  if ($('agent-warning-detail')) $('agent-warning-detail').textContent = '';
  const tech = $('agent-tech-details');
  if (tech) {
    tech.hidden = true;
    tech.open = false;
  }
  if ($('agent-tech-body')) $('agent-tech-body').textContent = '';
  const meta = $('agent-meta');
  if (meta) meta.textContent = '等待结果';
  const appr = $('agent-approval');
  if (appr) appr.hidden = true;
}

function renderTechDetails() {
  const box = $('agent-tech-details');
  const body = $('agent-tech-body');
  if (!box || !body) return;
  const lines = [];
  if (agentTechMeta.priorTurns > 0) lines.push('延续同会话历史轮次：' + agentTechMeta.priorTurns + ' 轮');
  if (agentTechMeta.skills.length) lines.push('命中分析模板：' + agentTechMeta.skills.join('、'));
  lines.push('核查工具调用：' + agentTechMeta.toolCount + ' 次');
  lines.push('自动口径校准：' + agentTechMeta.repairRounds + ' 轮');
  lines.push('账目复核结果：' + (agentTechMeta.verified ? '全部一致' : '存在待复核项'));
  if (agentTechMeta.usage && agentTechMeta.usage.total_tokens) {
    lines.push('累计 Token 消耗：' + new Intl.NumberFormat('zh-CN').format(agentTechMeta.usage.total_tokens));
  }
  body.textContent = lines.join('\n');
  box.hidden = false;
}

function appendAgentStep(label, detail, badge, tone) {
  const container = $('agent-steps');
  if (!container) return null;
  if (agentStepCount === 0) container.replaceChildren();
  agentStepCount += 1;
  const count = $('agent-steps-count');
  if (count) count.textContent = '共 ' + agentStepCount + ' 项进度';
  const toneClass = tone || 'tone-plan';
  const item = document.createElement('div');
  item.className = 'agent-step ' + toneClass;
  const head = document.createElement('div');
  head.className = 'agent-step-head';
  const strong = document.createElement('strong');
  strong.textContent = sanitizeAgentText(label, '分析步骤');
  head.append(strong);
  let tag = null;
  if (badge) {
    tag = document.createElement('span');
    tag.className = 'agent-badge ' + toneClass;
    tag.textContent = sanitizeAgentText(badge, '');
    head.append(tag);
  }
  const body = document.createElement('pre');
  body.className = 'agent-step-body';
  body.textContent = sanitizeAgentText(detail, '');
  item.append(head, body);
  container.append(item);
  container.scrollTop = container.scrollHeight;
  return {item, strong, tag, body};
}

function renderAgentAnswer(text, verified, unverifiedWarning) {
  const ans = $('agent-answer');
  const warn = $('agent-warning');
  const warnDetail = $('agent-warning-detail');
  if (!ans) return;
  ans.replaceChildren();
  const safeText = sanitizeAgentText(text || '', '');
  agentLastAnswerText = safeText
    .replace(/\[R(\d+)\]/g, '（依据 $1）')
    .replace(/\[UNVERIFIED_WARNING\]/g, '[部分口径待人工复核]')
    .trim();
  if ($('agent-copy-btn')) {
    $('agent-copy-btn').disabled = !agentLastAnswerText;
    $('agent-copy-btn').textContent = '复制结论';
  }
  const hasWarning = Boolean(unverifiedWarning) || safeText.includes('[UNVERIFIED_WARNING]');
  if (warn) {
    warn.hidden = !hasWarning;
    if (warnDetail) {
      warnDetail.textContent = hasWarning
        ? '系统在自动复核中发现部分表述或推算数值与原始账目尚未完全对应，建议结合左侧查得的原始数据进行人工确认。'
        : '';
    }
  }
  renderMarkdownSafe(ans, safeText);
  if ($('agent-meta')) {
    $('agent-meta').textContent = (verified && !hasWarning)
      ? '账目复核：全部一致'
      : '部分口径待人工复核';
  }
}

function handleAgentEvent(ev) {
  if (ev.seq && ev.seq <= agentLastSeq) return;
  if (ev.seq) agentLastSeq = ev.seq;
  const p = ev.payload || {};
  if (ev.event_type === 'run_started' || ev.event_type === 'plan') {
    if (p.thread_id) agentThreadId = p.thread_id;
    appendAgentStep('梳理分析思路', '已按当前账号权限范围启动分析，正在规划核查步骤…', '进行中', 'tone-plan');
  } else if (ev.event_type === 'thread_context_loaded') {
    agentTechMeta.priorTurns = Number(p.prior_turns || 0);
    appendAgentStep('衔接上文对话', '已关联本会话前 ' + agentTechMeta.priorTurns + ' 轮问答上下文，用于理解追问指代。', '连续追问', 'tone-plan');
  } else if (ev.event_type === 'skill_loaded') {
    const skillTitles = Array.isArray(p.skills)
      ? p.skills.map(s => s.title || '标准分析流程')
      : ['标准分析流程'];
    agentTechMeta.skills = skillTitles;
    appendAgentStep('匹配分析思路', '已启用业务分析模板：' + skillTitles.join('、'), '自动归因', 'tone-plan');
  } else if (ev.event_type === 'tool_start') {
    agentTechMeta.toolCount += 1;
    const argsSummary = formatToolArgsSummary(p.tool_name, p.arguments);
    const node = appendAgentStep(
      friendlyToolName(p.tool_name),
      argsSummary,
      '核查中',
      'tone-tool',
    );
    if (p.call_id && node) {
      agentToolNodes.set(p.call_id, {node, argsSummary});
    }
  } else if (ev.event_type === 'tool_result') {
    const status = p.ok ? (p.ref ? formatRefBadge(p.ref) : '已完成') : '已拦截';
    const nextTone = p.ok ? 'tone-ok' : 'tone-warn';
    let detail = p.ok
      ? ('已完成数据核查（耗时 ' + (p.duration_ms ?? 0) + ' ms）')
      : '当前范围不支持该项查询，已自动跳过。';
    if (p.sandbox_summary && p.ok) {
      const summaryLines = ['交叉测算结果：'];
      if (p.sandbox_summary.result) {
        summaryLines.push(JSON.stringify(sanitizeAgentPayload(p.sandbox_summary.result, 3), null, 2));
      }
      if (p.sandbox_summary.stdout) {
        summaryLines.push(sanitizeAgentText(p.sandbox_summary.stdout, ''));
      }
      detail = summaryLines.join('\n');
    }
    const existing = p.call_id && agentToolNodes.get(p.call_id);
    if (existing && existing.node) {
      agentToolNodes.delete(p.call_id);
      existing.node.item.className = 'agent-step ' + nextTone;
      if (existing.node.tag) {
        existing.node.tag.className = 'agent-badge ' + nextTone;
        existing.node.tag.textContent = status;
      }
      existing.node.body.textContent = existing.argsSummary + '\n' + detail;
    } else {
      appendAgentStep(
        friendlyToolName(p.tool_name),
        detail,
        status,
        nextTone,
      );
    }
  } else if (ev.event_type === 'verify') {
    if (!p.passed) agentTechMeta.repairRounds += 1;
    const label = p.passed ? '复核通过' : '自动校准中';
    appendAgentStep(
      '账目口径复核',
      p.passed ? '所有金额、单量与账期均已与底层账目核对一致。' : formatVerifyIssues(p.issues),
      label,
      p.passed ? 'tone-ok' : 'tone-warn',
    );
  } else if (ev.event_type === 'approval_required') {
    agentApprovalId = p.approval_id || null;
    $('agent-approval-plan').textContent = formatSafePreview(p);
    setApprovalBusy(false, '待确认');
    $('agent-approval').hidden = false;
    appendAgentStep('需要确认后执行', '已生成本次查询方案，请在上方核对影响范围后选择“确认后继续”或“取消”。', '待确认', 'tone-warn');
  } else if (ev.event_type === 'approval_resolved') {
    $('agent-approval').hidden = true;
    appendAgentStep('确认执行完成', '权限核验通过，本次统计结果已记入正式查询记录。', '已执行', 'tone-ok');
  } else if (ev.event_type === 'done') {
    $('agent-approval').hidden = true;
    const hasWarn = Boolean(p.unverified_warning);
    agentTechMeta.verified = Boolean(p.verified) && !hasWarn;
    agentTechMeta.usage = p.usage || null;
    appendAgentStep(
      '分析完成',
      hasWarn ? '已生成结论，其中部分口径建议人工复核。' : '已完成全部核查步骤，结论数据与底层账目一致。',
      hasWarn ? '待复核' : '已完成',
      hasWarn ? 'tone-warn' : 'tone-ok',
    );
    renderAgentAnswer(p.final_answer || '', Boolean(p.verified), hasWarn);
    renderTechDetails();
    refreshAgentRuns();
  } else if (ev.event_type === 'cancelled') {
    $('agent-approval').hidden = true;
    appendAgentStep('操作已取消', '本次分析已终止，未产生正式记录。', '已取消', 'tone-muted');
    refreshAgentRuns();
  } else if (ev.event_type === 'error') {
    $('agent-approval').hidden = true;
    const safeMsg = sanitizeAgentText(p.message || '本次分析未能完成，请稍后重试。', '本次分析未能完成，请稍后重试。');
    appendAgentStep('分析中断', safeMsg, '未完成', 'tone-danger');
    $('notice').textContent = safeMsg;
    refreshAgentRuns();
  }
}

async function parseErrorResponse(response, defaultMsg) {
  let detail = null;
  try {
    const parsed = await response.json();
    detail = parsed && parsed.detail;
  } catch (_) {
    detail = null;
  }
  const err = new Error(formatHttpErrorMessage(response.status, detail, defaultMsg));
  err.status = response.status;
  err.code = detail && typeof detail === 'object' ? detail.code : null;
  return err;
}

async function streamAgentRun(runId) {
  if (agentAbort) agentAbort.abort();
  agentAbort = new AbortController();
  const isResume = agentLastSeq > 0;
  const response = await fetch('/api/agent/runs/' + encodeURIComponent(runId) + '/stream?after_seq=' + agentLastSeq, {
    method: 'GET',
    headers: {Authorization: 'Bearer ' + token},
    signal: agentAbort.signal,
  });
  if (!response.ok) {
    const err = await parseErrorResponse(response, '获取实时分析进度失败');
    if (response.status === 403) {
      appendAgentStep('无法查看该记录', err.message, '无权限', 'tone-danger');
    }
    throw err;
  }
  if (isResume) {
    appendAgentStep('进度已接续', '已自动接续最新分析进度。', '已连接', 'tone-plan');
  }
  const reader = response.body.getReader();
  const decoder = new TextDecoder('utf-8');
  let buffer = '';
  while (true) {
    const {value, done} = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, {stream: true});
    const frames = buffer.split('\n\n');
    buffer = frames.pop() || '';
    for (const frame of frames) {
      const dataLine = frame.split('\n').find(line => line.startsWith('data:'));
      if (!dataLine) continue;
      try {
        const parsed = JSON.parse(dataLine.slice(5).trim());
        handleAgentEvent(parsed);
      } catch (_) {}
    }
  }
}

async function agentApi(path, body) {
  const response = await fetch('/api/agent' + path, {
    method: 'POST',
    headers: {'Content-Type': 'application/json', Authorization: 'Bearer ' + token},
    body: JSON.stringify(body || {}),
  });
  if (!response.ok) {
    throw await parseErrorResponse(response, '操作未能完成');
  }
  try {
    return await response.json();
  } catch (_) {
    throw new Error('服务返回格式异常，请稍后重试。');
  }
}

document.querySelectorAll('.agent-chip').forEach(chip => {
  chip.addEventListener('click', () => {
    const input = $('agent-question');
    if (!input) return;
    input.value = chip.dataset.prompt || chip.textContent || '';
    input.focus();
    input.setSelectionRange(input.value.length, input.value.length);
  });
});

if ($('agent-question')) {
  $('agent-question').addEventListener('keydown', e => {
    if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') {
      e.preventDefault();
      const submitBtn = $('agent-submit');
      if (submitBtn && !submitBtn.disabled) {
        $('agent-form').requestSubmit();
      }
    }
  });
}

if ($('agent-new-thread')) {
  $('agent-new-thread').addEventListener('click', () => {
    resetAgentView(true);
    if ($('agent-question')) {
      $('agent-question').value = '';
      $('agent-question').focus();
    }
    $('notice').textContent = '已开启新的分析对话';
  });
}

if ($('agent-form')) {
  bind('agent-form', 'submit', async e => {
    resetAgentView(false);
    const d = formData(e.target);
    try {
      const payload = {
        question: (d.question || '').trim(),
        source_id: d.source_id ? Number(d.source_id) : null,
        routing_mode: d.routing_mode || 'staged_router',
      };
      if (agentThreadId) payload.thread_id = agentThreadId;
      const created = await agentApi('/runs', payload);
      agentRunId = created.id;
      if (created.thread_id) agentThreadId = created.thread_id;
      await streamAgentRun(agentRunId);
    } catch (err) {
      if (err && err.status === 403) {
        appendAgentStep('权限受限', err.message, '无权限', 'tone-danger');
      }
      throw err;
    }
  });
}

if ($('agent-approve')) {
  bind('agent-approve', 'click', async () => {
    if (!agentRunId || agentApprovalBusy) return;
    setApprovalBusy(true, '正在核验并执行…');
    try {
      const resumed = await agentApi('/runs/' + encodeURIComponent(agentRunId) + '/approve', {
        approval_id: agentApprovalId,
      });
      $('agent-approval').hidden = true;
      if (resumed.final_answer) {
        renderAgentAnswer(
          resumed.final_answer,
          Boolean(resumed.verification && resumed.verification.passed),
          Boolean(resumed.verification && resumed.verification.unverified_warning),
        );
      }
      await refreshHistory();
      await refreshAgentRuns();
    } catch (err) {
      $('agent-approval').hidden = true;
      if (err && err.status === 409) {
        appendAgentStep('操作已自动取消', err.message, '范围已变更', 'tone-danger');
      } else if (err && err.status === 403) {
        appendAgentStep('无权继续执行', err.message, '无权限', 'tone-danger');
      }
      throw err;
    } finally {
      setApprovalBusy(false, '待确认');
    }
  });
}

if ($('agent-reject')) {
  bind('agent-reject', 'click', async () => {
    if (!agentRunId || agentApprovalBusy) return;
    setApprovalBusy(true, '正在取消…');
    try {
      await agentApi('/runs/' + encodeURIComponent(agentRunId) + '/reject', {
        approval_id: agentApprovalId,
        reason: '用户已取消本次执行',
      });
      $('agent-approval').hidden = true;
      appendAgentStep('已取消执行', '本次方案未执行，未写入正式记录。', '已取消', 'tone-muted');
      await refreshAgentRuns();
    } catch (err) {
      $('agent-approval').hidden = true;
      if (err && err.status === 409) {
        appendAgentStep('状态已变更', err.message, '已失效', 'tone-danger');
      }
      throw err;
    } finally {
      setApprovalBusy(false, '待确认');
    }
  });
}

async function loadAgentRunInFullView(runId, threadId) {
  if (!runId || !token) return;
  resetAgentView(true);
  agentRunId = runId;
  if (threadId) agentThreadId = threadId;
  try {
    const evResp = await fetch('/api/agent/runs/' + encodeURIComponent(runId) + '/events?after_seq=0', {
      method: 'GET',
      headers: {Authorization: 'Bearer ' + token},
    });
    if (!evResp.ok) throw await parseErrorResponse(evResp, '加载分析进度失败');
    const evData = await evResp.json();
    for (const item of (evData.items || [])) {
      handleAgentEvent(item);
    }
    const runResp = await fetch('/api/agent/runs/' + encodeURIComponent(runId), {
      method: 'GET',
      headers: {Authorization: 'Bearer ' + token},
    });
    if (runResp.ok) {
      const snap = await runResp.json();
      if (snap.question && $('agent-question')) $('agent-question').value = snap.question;
      if (snap.status === 'queued' || snap.status === 'running') {
        await streamAgentRun(runId);
      }
    }
    refreshAgentRuns();
  } catch (err) {
    $('notice').textContent = sanitizeAgentText(err && err.message, '打开完整分析视图失败');
  }
}

const AGENT_RUN_STATUS_LABELS = {
  completed: {text: '已完成', tone: 'pill-ok'},
  awaiting_approval: {text: '待确认', tone: 'pill-warn'},
  running: {text: '分析中', tone: 'pill-info'},
  queued: {text: '排队中', tone: 'pill-info'},
  cancelled: {text: '已取消', tone: 'pill-muted'},
  failed: {text: '未完成', tone: 'pill-danger'},
};

async function refreshAgentRuns() {
  const list = $('agent-history-list');
  if (!list || !token) return;
  try {
    const resp = await fetch('/api/agent/runs?limit=12', {
      method: 'GET',
      headers: {Authorization: 'Bearer ' + token},
    });
    if (!resp.ok) return;
    const data = await resp.json();
    const items = Array.isArray(data.items) ? data.items : [];
    if (!items.length) {
      renderEmptyBox(list, '暂无历史分析记录。发起首次经营分析后会自动留存，随时可点击回放步骤与结论。');
      return;
    }
    list.replaceChildren();
    for (const run of items) {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'agent-history-item' + (run.id === agentRunId ? ' is-active' : '');
      const top = document.createElement('div');
      top.className = 'agent-history-top';
      const title = document.createElement('strong');
      title.textContent = sanitizeAgentText(run.question || '经营分析记录', '经营分析记录');
      const statusMeta = AGENT_RUN_STATUS_LABELS[run.status] || {text: '已完成', tone: 'pill-muted'};
      const pill = createPill(statusMeta.text, statusMeta.tone);
      top.append(title, pill);

      const meta = document.createElement('div');
      meta.className = 'agent-history-meta';
      const timeSpan = document.createElement('span');
      timeSpan.textContent = run.created_at ? new Date(run.created_at).toLocaleString() : '刚刚';
      const rightSpan = document.createElement('span');
      const v = run.verification;
      if (run.status === 'completed' && v) {
        rightSpan.textContent = (v.passed && !v.unverified_warning) ? '账目复核一致 · 回放 →' : '部分口径待复核 · 回放 →';
      } else {
        rightSpan.textContent = '点击回放 →';
      }
      meta.append(timeSpan, rightSpan);
      btn.append(top, meta);
      btn.addEventListener('click', async () => {
        await loadAgentRunInFullView(run.id, run.thread_id);
        const grid = document.querySelector('.agent-results-grid');
        if (grid) grid.scrollIntoView({behavior: 'smooth', block: 'start'});
      });
      list.append(btn);
    }
  } catch (_) {}
}

if ($('agent-copy-btn')) {
  $('agent-copy-btn').addEventListener('click', () => {
    copyTextSafe(agentLastAnswerText, $('agent-copy-btn'), '复制结论');
  });
}
if ($('agent-history-refresh')) {
  $('agent-history-refresh').addEventListener('click', () => refreshAgentRuns());
}

window.copyTextSafe = copyTextSafe;
window.refreshAgentRuns = refreshAgentRuns;
window.loadAgentRunInFullView = loadAgentRunInFullView;
resetAgentView();
