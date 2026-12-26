'use strict';

let agentRunId = null;
let agentApprovalId = null;
let agentLastSeq = 0;
let agentAbort = null;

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
  strong.textContent = label;
  head.append(strong);
  if (badge) {
    const tag = document.createElement('span');
    tag.className = 'agent-badge';
    tag.textContent = badge;
    head.append(tag);
  }
  const body = document.createElement('pre');
  body.className = 'agent-step-body';
  body.textContent = detail;
  item.append(head, body);
  container.append(item);
}

function renderAgentAnswer(text, verified, unverifiedWarning) {
  const ans = $('agent-answer');
  const warn = $('agent-warning');
  if (!ans) return;
  ans.replaceChildren();
  const hasWarning = Boolean(unverifiedWarning) || (text && text.includes('[UNVERIFIED_WARNING]'));
  if (warn) {
    warn.hidden = !hasWarning;
    warn.textContent = hasWarning
      ? '警告：回答包含未通过确定性整数分核验的字段（[UNVERIFIED_WARNING]），请结合工具原始数据复核。'
      : '';
  }
  const parts = String(text || '').split(/(\[R\d+\])/g);
  for (const part of parts) {
    if (/^\[R\d+\]$/.test(part)) {
      const chip = document.createElement('span');
      chip.className = 'agent-ref';
      chip.textContent = part;
      ans.append(chip);
    } else if (part) {
      ans.append(document.createTextNode(part));
    }
  }
  if ($('agent-meta')) {
    $('agent-meta').textContent = verified ? '确定性核验：通过' : '确定性核验：存在告警';
  }
}

function handleAgentEvent(ev) {
  if (ev.seq && ev.seq <= agentLastSeq) return;
  if (ev.seq) agentLastSeq = ev.seq;
  const p = ev.payload || {};
  if (ev.event_type === 'run_started') {
    appendAgentStep('开始分析', '正在规划工具调用步骤…', 'RUNNING');
  } else if (ev.event_type === 'tool_start') {
    appendAgentStep('调用工具 · ' + p.tool_name, JSON.stringify(p.arguments || {}, null, 2), 'STEP ' + (p.step ?? 0));
  } else if (ev.event_type === 'tool_result') {
    const status = p.ok ? (p.ref ? '[' + p.ref + '] 成功' : '成功') : ('拦截: ' + (p.error_code || 'error'));
    appendAgentStep('工具返回 · ' + p.tool_name, '耗时 ' + (p.duration_ms ?? 0) + ' ms · execution_id=' + (p.execution_id || ''), status);
  } else if (ev.event_type === 'verify') {
    const label = p.passed ? '通过' : ('待修正（第 ' + ((p.repair_round ?? 0) + 1) + ' 轮，问题数 ' + (p.issue_count ?? 0) + '）');
    appendAgentStep('确定性数字核验', p.passed ? '所有金额、笔数、账期与 [R#] 引用均匹配权威整数分事实。' : JSON.stringify(p.issues || [], null, 2), label);
  } else if (ev.event_type === 'approval_required') {
    agentApprovalId = p.approval_id || null;
    $('agent-approval-plan').textContent = JSON.stringify(p.preview || p, null, 2);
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
    appendAgentStep('运行已取消', p.reason || '已终止', 'CANCELLED');
  } else if (ev.event_type === 'error') {
    $('agent-approval').hidden = true;
    appendAgentStep('运行失败', (p.code || 'error') + ': ' + (p.message || ''), 'ERROR');
    $('notice').textContent = p.message || '智能分析失败';
  }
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
    let msg = '流式订阅失败';
    try {
      const err = await response.json();
      msg = (err.detail && err.detail.message) || err.detail || msg;
    } catch (_) {}
    throw new Error(msg);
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
  const data = await response.json();
  if (!response.ok) {
    const detail = data && data.detail;
    throw new Error((detail && detail.message) || (typeof detail === 'string' ? detail : '请求失败'));
  }
  return data;
}

if ($('agent-form')) {
  bind('agent-form', 'submit', async e => {
    resetAgentView();
    const d = formData(e.target);
    const created = await agentApi('/runs', {
      question: (d.question || '').trim(),
      source_id: d.source_id ? Number(d.source_id) : null,
      routing_mode: d.routing_mode || 'staged_router',
    });
    agentRunId = created.id;
    await streamAgentRun(agentRunId);
  });
}

if ($('agent-approve')) {
  bind('agent-approve', 'click', async () => {
    if (!agentRunId) return;
    $('agent-approval').hidden = true;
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
  });
}

if ($('agent-reject')) {
  bind('agent-reject', 'click', async () => {
    if (!agentRunId) return;
    $('agent-approval').hidden = true;
    await agentApi('/runs/' + encodeURIComponent(agentRunId) + '/reject', {
      approval_id: agentApprovalId,
      reason: '用户在工作台拒绝执行',
    });
    appendAgentStep('已拒绝审批', '本次预览未执行，运行已取消。', 'REJECTED');
  });
}
