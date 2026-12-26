'use strict';

let agentRunId = null;
let agentApprovalId = null;
let agentLastSeq = 0;
let agentAbort = null;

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
  const allowedKeys = ['preview_id', 'source_id', 'source_name', 'metric', 'start_date', 'end_date', 'channel', 'region_scope', 'expires_at'];
  const summary = {};
  for (const key of allowedKeys) {
    if (preview && preview[key] !== undefined && preview[key] !== null) {
      summary[key] = sanitizeAgentPayload(preview[key], 2);
    }
  }
  return JSON.stringify(Object.keys(summary).length ? summary : sanitizeAgentPayload(preview || {}, 2), null, 2);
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

function resetAgentView() {
  if (agentAbort) {
    agentAbort.abort();
    agentAbort = null;
  }
  agentRunId = null;
  agentApprovalId = null;
  agentLastSeq = 0;
  const steps = $('agent-steps');
  if (steps) steps.replaceChildren();
  const ans = $('agent-answer');
  if (ans) ans.replaceChildren();
  const warn = $('agent-warning');
  if (warn) {
    warn.hidden = true;
    warn.textContent = '';
  }
  const meta = $('agent-meta');
  if (meta) meta.textContent = '';
  const appr = $('agent-approval');
  if (appr) appr.hidden = true;
}

function appendAgentStep(label, detail, badge) {
  const container = $('agent-steps');
  if (!container) return;
  const item = document.createElement('div');
  item.className = 'agent-step';
  const head = document.createElement('div');
  head.className = 'agent-step-head';
  const strong = document.createElement('strong');
  strong.textContent = sanitizeAgentText(label, '执行步骤');
  head.append(strong);
  if (badge) {
    const tag = document.createElement('span');
    tag.className = 'agent-badge';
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
  if (ev.event_type === 'run_started') {
    appendAgentStep('开始分析', '正在规划工具调用步骤…', 'RUNNING');
  } else if (ev.event_type === 'tool_start') {
    appendAgentStep(
      '调用工具 · ' + sanitizeAgentText(p.tool_name, 'tool'),
      JSON.stringify(sanitizeAgentPayload(p.arguments || {}, 3), null, 2),
      'STEP ' + (p.step ?? 0),
    );
  } else if (ev.event_type === 'tool_result') {
    const status = p.ok ? (p.ref ? '[' + p.ref + '] 成功' : '成功') : ('拦截: ' + sanitizeAgentText(p.error_code || 'error', 'error'));
    appendAgentStep(
      '工具返回 · ' + sanitizeAgentText(p.tool_name, 'tool'),
      '耗时 ' + (p.duration_ms ?? 0) + ' ms · execution_id=' + sanitizeAgentText(p.execution_id || '', ''),
      status,
    );
  } else if (ev.event_type === 'verify') {
    const label = p.passed ? '通过' : ('待修正（第 ' + ((p.repair_round ?? 0) + 1) + ' 轮，问题数 ' + (p.issue_count ?? 0) + '）');
    appendAgentStep(
      '确定性数字核验',
      p.passed ? '所有金额、笔数、账期与 [R#] 引用均匹配权威整数分事实。' : formatVerifyIssues(p.issues),
      label,
    );
  } else if (ev.event_type === 'approval_required') {
    agentApprovalId = p.approval_id || null;
    $('agent-approval-plan').textContent = formatSafePreview(p);
    $('agent-approval').hidden = false;
    appendAgentStep('等待人工审批（HITL）', '已生成 5 分钟一次性查询预览，请确认后继续执行。', 'APPROVAL');
  } else if (ev.event_type === 'approval_resolved') {
    $('agent-approval').hidden = true;
    appendAgentStep('审批通过', '权限重检通过，已记录正式查询历史 #' + (p.history_id ?? ''), 'APPROVED');
  } else if (ev.event_type === 'done') {
    $('agent-approval').hidden = true;
    renderAgentAnswer(p.final_answer || '', Boolean(p.verified), Boolean(p.unverified_warning));
  } else if (ev.event_type === 'cancelled') {
    $('agent-approval').hidden = true;
    appendAgentStep('运行已取消', sanitizeAgentText(p.reason || '已终止', '已终止'), 'CANCELLED');
  } else if (ev.event_type === 'error') {
    $('agent-approval').hidden = true;
    const safeCode = sanitizeAgentText(p.code || 'error', 'error');
    const safeMsg = sanitizeAgentText(p.message || '智能分析失败', '智能分析失败');
    appendAgentStep('运行失败', safeCode + ': ' + safeMsg, 'ERROR');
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
      appendAgentStep('访问被拒绝（403）', err.message, 'FORBIDDEN');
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
        appendAgentStep('权限受限（403）', err.message, 'FORBIDDEN');
      }
      throw err;
    }
  });
}

if ($('agent-approve')) {
  bind('agent-approve', 'click', async () => {
    if (!agentRunId) return;
    $('agent-approval').hidden = true;
    try {
      const resumed = await agentApi('/runs/' + encodeURIComponent(agentRunId) + '/approve', {
        approval_id: agentApprovalId,
      });
      if (resumed.final_answer) {
        renderAgentAnswer(
          resumed.final_answer,
          Boolean(resumed.verification && resumed.verification.passed),
          Boolean(resumed.verification && resumed.verification.unverified_warning),
        );
      }
      await refreshHistory();
    } catch (err) {
      if (err && err.status === 409) {
        appendAgentStep('审批冲突终止（409）', err.message, 'CONFLICT');
      } else if (err && err.status === 403) {
        appendAgentStep('审批权限受限（403）', err.message, 'FORBIDDEN');
      }
      throw err;
    }
  });
}

if ($('agent-reject')) {
  bind('agent-reject', 'click', async () => {
    if (!agentRunId) return;
    $('agent-approval').hidden = true;
    try {
      await agentApi('/runs/' + encodeURIComponent(agentRunId) + '/reject', {
        approval_id: agentApprovalId,
        reason: '用户在工作台拒绝执行',
      });
      appendAgentStep('已拒绝审批', '本次预览未执行，运行已取消。', 'REJECTED');
    } catch (err) {
      if (err && err.status === 409) {
        appendAgentStep('审批状态冲突（409）', err.message, 'CONFLICT');
      }
      throw err;
    }
  });
}
