'use strict';

let agentRunId = null;
let agentApprovalId = null;
let agentLastSeq = 0;
let agentAbort = null;
let agentStepCount = 0;
let agentApprovalBusy = false;

const AGENT_SENSITIVE_KEY_RE = /(api[_-]?key|secret|password|passwd|token|authorization|cookie|dsn|database_url|private_key)/i;
const AGENT_SECRET_TEXT_RE = /(Bearer\s+[A-Za-z0-9._\-~+/]+=*|sk-[A-Za-z0-9_\-]{6,}|sk-lf-[A-Za-z0-9_\-]{6,}|pk-lf-[A-Za-z0-9_\-]{6,}|postgres(?:ql)?:\/\/[^\s"']+)/gi;
const AGENT_TRACEBACK_RE = /(Traceback\s*\(most recent call last\)[\s\S]*|File\s+"[^"]+",\s+line\s+\d+[\s\S]*)/i;
const AGENT_ABS_PATH_RE = /(\/(?:home|root|etc|var|usr|opt|tmp)\/[^\s"'`]+)/g;

function sanitizeAgentText(value, fallback) {
  const raw = String(value == null ? '' : value).trim();
  if (!raw) return fallback || '';
  if (AGENT_TRACEBACK_RE.test(raw)) {
    return fallback || '服务处理异常，请稍后重试。';
  }
  return raw
    .replace(AGENT_SECRET_TEXT_RE, '[REDACTED]')
    .replace(AGENT_ABS_PATH_RE, '[PATH]');
}

function sanitizeAgentPayload(value, depth) {
  const d = typeof depth === 'number' ? depth : 4;
  if (d <= 0) return '[TRUNCATED]';
  if (Array.isArray(value)) {
    return value.slice(0, 20).map(item => sanitizeAgentPayload(item, d - 1));
  }
  if (value && typeof value === 'object') {
    const out = {};
    for (const [k, v] of Object.entries(value)) {
      out[k] = AGENT_SENSITIVE_KEY_RE.test(k) ? '[REDACTED]' : sanitizeAgentPayload(v, d - 1);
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
    return safeMsg || '权限不足：仅允许访问本人创建且在授权范围内的分析任务（403）。';
  }
  if (status === 409) {
    return safeMsg || '审批冲突（409）：账号权限、地区范围或数据源版本已变更，已自动终止执行。';
  }
  if (status === 503) {
    return safeMsg || '模型服务暂不可用，请检查服务端配置后重试（503）。';
  }
  if (status >= 500) {
    return '服务暂时不可用，请稍后重试。';
  }
  return safeMsg || defaultMsg || '请求失败';
}

function formatSafePreview(payload) {
  const preview = (payload && payload.preview && typeof payload.preview === 'object') ? payload.preview : payload;
  const labelMap = {
    source_name: '数据源名称',
    source_id: '数据源编号',
    metric: '查询指标',
    start_date: '开始日期',
    end_date: '结束日期',
    region_scope: '授权地区范围',
    channel: '渠道筛选',
    preview_id: '预览编号',
    expires_at: '有效期至',
  };
  const metricNames = (typeof names === 'object' && names) ? names : {};
  const lines = [];
  for (const [key, label] of Object.entries(labelMap)) {
    if (preview && preview[key] !== undefined && preview[key] !== null && preview[key] !== '') {
      let val = sanitizeAgentPayload(preview[key], 2);
      if (key === 'metric' && metricNames[val]) val = metricNames[val] + ' (' + val + ')';
      lines.push(label + '：' + String(val));
    }
  }
  if (lines.length) return lines.join('\n');
  return JSON.stringify(sanitizeAgentPayload(preview || {}, 2), null, 2);
}

function formatVerifyIssues(issues) {
  if (!Array.isArray(issues) || !issues.length) {
    return '检测到数值或引用与工具事实存在偏差，正在自动修正。';
  }
  return issues.slice(0, 10).map((issue, idx) => {
    const code = sanitizeAgentText(issue && issue.code, 'mismatch');
    const msg = sanitizeAgentText(issue && issue.message, '请核对原始工具结果');
    return (idx + 1) + '. [' + code + '] ' + msg;
  }).join('\n');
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

function resetAgentView() {
  if (agentAbort) {
    agentAbort.abort();
    agentAbort = null;
  }
  agentRunId = null;
  agentApprovalId = null;
  agentLastSeq = 0;
  agentStepCount = 0;
  setApprovalBusy(false, '等待确认');
  renderEmptyBox($('agent-steps'), '点击上方示例芯片或输入经营分析问题，系统将在此实时流式展示规划、受控工具调用与整数分核验步骤。');
  renderEmptyBox($('agent-answer'), '分析完成后将在此展示最终结论与 [R#] 证据引用；若存在未核验数字将自动展示高对比度告警条。');
  const count = $('agent-steps-count');
  if (count) count.textContent = '未开始';
  const warn = $('agent-warning');
  if (warn) {
    warn.hidden = true;
    warn.textContent = '';
  }
  const meta = $('agent-meta');
  if (meta) meta.textContent = '等待执行';
  const appr = $('agent-approval');
  if (appr) appr.hidden = true;
}

function appendAgentStep(label, detail, badge, tone) {
  const container = $('agent-steps');
  if (!container) return;
  if (agentStepCount === 0) container.replaceChildren();
  agentStepCount += 1;
  const count = $('agent-steps-count');
  if (count) count.textContent = '已执行 ' + agentStepCount + ' 步';
  const toneClass = tone || 'tone-plan';
  const item = document.createElement('div');
  item.className = 'agent-step ' + toneClass;
  const head = document.createElement('div');
  head.className = 'agent-step-head';
  const strong = document.createElement('strong');
  strong.textContent = sanitizeAgentText(label, '执行步骤');
  head.append(strong);
  if (badge) {
    const tag = document.createElement('span');
    tag.className = 'agent-badge ' + toneClass;
    tag.textContent = sanitizeAgentText(badge, '');
    head.append(tag);
  }
  const body = document.createElement('pre');
  body.className = 'agent-step-body';
  body.textContent = sanitizeAgentText(detail, '');
  item.append(head, body);
  container.append(item);
}

function renderAgentAnswer(text, verified, unverifiedWarning) {
  const ans = $('agent-answer');
  const warn = $('agent-warning');
  if (!ans) return;
  ans.replaceChildren();
  const safeText = sanitizeAgentText(text || '', '');
  const hasWarning = Boolean(unverifiedWarning) || safeText.includes('[UNVERIFIED_WARNING]');
  if (warn) {
    warn.hidden = !hasWarning;
    warn.textContent = hasWarning
      ? '警告：回答包含未通过确定性整数分核验的字段（[UNVERIFIED_WARNING]），请结合工具原始数据复核。'
      : '';
  }
  const parts = safeText.split(/(\[R\d+\]|\[UNVERIFIED_WARNING\])/g);
  for (const part of parts) {
    if (/^\[R\d+\]$/.test(part)) {
      const chip = document.createElement('span');
      chip.className = 'agent-ref';
      chip.textContent = part;
      ans.append(chip);
    } else if (part === '[UNVERIFIED_WARNING]') {
      const chip = document.createElement('span');
      chip.className = 'agent-warn-tag';
      chip.textContent = '[UNVERIFIED_WARNING]';
      ans.append(chip);
    } else if (part) {
      ans.append(document.createTextNode(part));
    }
  }
  if ($('agent-meta')) {
    $('agent-meta').textContent = (verified && !hasWarning)
      ? '确定性核验：通过'
      : '确定性核验：存在未核验告警（请复核）';
  }
}

function handleAgentEvent(ev) {
  if (ev.seq && ev.seq <= agentLastSeq) return;
  if (ev.seq) agentLastSeq = ev.seq;
  const p = ev.payload || {};
  if (ev.event_type === 'run_started' || ev.event_type === 'plan') {
    appendAgentStep('任务规划', p.message || '已注入服务端授权作用域，正在规划受控工具调用步骤…', 'PLAN', 'tone-plan');
  } else if (ev.event_type === 'tool_start') {
    appendAgentStep(
      '调用工具 · ' + sanitizeAgentText(p.tool_name, 'tool'),
      JSON.stringify(sanitizeAgentPayload(p.arguments || {}, 3), null, 2),
      'STEP ' + (p.step ?? 0),
      'tone-tool',
    );
  } else if (ev.event_type === 'tool_result') {
    const status = p.ok ? (p.ref ? '[' + p.ref + '] 成功' : '成功') : ('拦截: ' + sanitizeAgentText(p.error_code || 'error', 'error'));
    appendAgentStep(
      '工具返回 · ' + sanitizeAgentText(p.tool_name, 'tool'),
      '耗时 ' + (p.duration_ms ?? 0) + ' ms · execution_id=' + sanitizeAgentText(p.execution_id || '', ''),
      status,
      p.ok ? 'tone-ok' : 'tone-warn',
    );
  } else if (ev.event_type === 'verify') {
    const label = p.passed ? '核验通过' : ('打回自修 · 第 ' + ((p.repair_round ?? 0) + 1) + ' 轮');
    appendAgentStep(
      '确定性数字核验',
      p.passed ? '所有金额、笔数、账期与 [R#] 引用均匹配权威整数分事实。' : formatVerifyIssues(p.issues),
      label,
      p.passed ? 'tone-ok' : 'tone-warn',
    );
  } else if (ev.event_type === 'approval_required') {
    agentApprovalId = p.approval_id || null;
    $('agent-approval-plan').textContent = formatSafePreview(p);
    setApprovalBusy(false, '等待确认');
    $('agent-approval').hidden = false;
    appendAgentStep('等待人工审批（HITL）', '已生成 5 分钟一次性查询预览，请确认范围后批准或拒绝。', 'APPROVAL', 'tone-warn');
  } else if (ev.event_type === 'approval_resolved') {
    $('agent-approval').hidden = true;
    appendAgentStep('审批通过', '权限行锁重检通过，已记录正式查询历史 #' + (p.history_id ?? ''), 'APPROVED', 'tone-ok');
  } else if (ev.event_type === 'done') {
    $('agent-approval').hidden = true;
    appendAgentStep(
      '分析完成',
      Boolean(p.unverified_warning) ? '已输出结论，但包含未核验风险提示（请复核）。' : '已完成全部步骤并通过确定性整数分核验。',
      Boolean(p.unverified_warning) ? 'WARNING' : 'DONE',
      Boolean(p.unverified_warning) ? 'tone-warn' : 'tone-ok',
    );
    renderAgentAnswer(p.final_answer || '', Boolean(p.verified), Boolean(p.unverified_warning));
  } else if (ev.event_type === 'cancelled') {
    $('agent-approval').hidden = true;
    appendAgentStep('运行已取消', sanitizeAgentText(p.reason || '已终止', '已终止'), 'CANCELLED', 'tone-muted');
  } else if (ev.event_type === 'error') {
    $('agent-approval').hidden = true;
    const safeCode = sanitizeAgentText(p.code || 'error', 'error');
    const safeMsg = sanitizeAgentText(p.message || '智能分析失败', '智能分析失败');
    appendAgentStep('运行失败', safeCode + ': ' + safeMsg, 'ERROR', 'tone-danger');
    $('notice').textContent = safeMsg;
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
  const response = await fetch('/api/agent/runs/' + encodeURIComponent(runId) + '/stream?after_seq=' + agentLastSeq, {
    method: 'GET',
    headers: {Authorization: 'Bearer ' + token},
    signal: agentAbort.signal,
  });
  if (!response.ok) {
    const err = await parseErrorResponse(response, '流式订阅失败');
    if (response.status === 403) {
      appendAgentStep('访问被拒绝（403）', err.message, 'FORBIDDEN', 'tone-danger');
    }
    throw err;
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
    throw await parseErrorResponse(response, '请求失败');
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

if ($('agent-form')) {
  bind('agent-form', 'submit', async e => {
    resetAgentView();
    const d = formData(e.target);
    try {
      const created = await agentApi('/runs', {
        question: (d.question || '').trim(),
        source_id: d.source_id ? Number(d.source_id) : null,
        routing_mode: d.routing_mode || 'staged_router',
      });
      agentRunId = created.id;
      await streamAgentRun(agentRunId);
    } catch (err) {
      if (err && err.status === 403) {
        appendAgentStep('权限受限（403）', err.message, 'FORBIDDEN', 'tone-danger');
      }
      throw err;
    }
  });
}

if ($('agent-approve')) {
  bind('agent-approve', 'click', async () => {
    if (!agentRunId || agentApprovalBusy) return;
    setApprovalBusy(true, '权限重检并执行中…');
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
    } catch (err) {
      $('agent-approval').hidden = true;
      if (err && err.status === 409) {
        appendAgentStep('审批冲突终止（409）', err.message, 'CONFLICT', 'tone-danger');
      } else if (err && err.status === 403) {
        appendAgentStep('审批权限受限（403）', err.message, 'FORBIDDEN', 'tone-danger');
      }
      throw err;
    } finally {
      setApprovalBusy(false, '等待确认');
    }
  });
}

if ($('agent-reject')) {
  bind('agent-reject', 'click', async () => {
    if (!agentRunId || agentApprovalBusy) return;
    setApprovalBusy(true, '正在取消预览…');
    try {
      await agentApi('/runs/' + encodeURIComponent(agentRunId) + '/reject', {
        approval_id: agentApprovalId,
        reason: '用户在工作台拒绝执行',
      });
      $('agent-approval').hidden = true;
      appendAgentStep('已拒绝审批', '本次预览未执行，运行已取消。', 'REJECTED', 'tone-muted');
    } catch (err) {
      $('agent-approval').hidden = true;
      if (err && err.status === 409) {
        appendAgentStep('审批状态冲突（409）', err.message, 'CONFLICT', 'tone-danger');
      }
      throw err;
    } finally {
      setApprovalBusy(false, '等待确认');
    }
  });
}

resetAgentView();
