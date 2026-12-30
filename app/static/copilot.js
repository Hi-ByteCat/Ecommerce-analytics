'use strict';

(() => {
  let copilotOpen = false;
  let copilotRunId = null;
  let copilotThreadId = null;
  let copilotApprovalId = null;
  let copilotLastSeq = 0;
  let copilotAbort = null;
  let copilotBusy = false;
  let copilotApprovalBusy = false;

  const PAGE_PROMPTS = {
    overview: [
      {label: '为什么最近两周营收下滑？', prompt: '对比 2026-12-14~2026-12-20 与上周 2026-12-07~2026-12-13 的支付金额变化，分别按地区和渠道拆解定位主要下降原因'},
      {label: '哪个渠道贡献最高？', prompt: '拉取近 6 个月经营总览，并拆解 2026-12 全月各渠道支付金额与占比贡献'},
      {label: '近期退款为什么升高？', prompt: '对比 2026-12-14~2026-12-20 与上周 2026-12-07~2026-12-13 的退款金额变化，定位退款激增主要来自哪个地区和渠道'},
    ],
    reconcile: [
      {label: '这批退款有哪些异常？', prompt: '查看 2026-12 月的退款对账报告，按异常类型汇总差额原因，并列出渠道多记和金额不符的关键订单编号'},
      {label: '渠道多记和漏单有哪些？', prompt: '核查最新退款对账报告中的渠道多记与渠道漏记差异订单及对应差额'},
      {label: '对比近两个月对账差额', prompt: '列出当前账套全部退款对账报告并比较各账期的系统总额、渠道总额与差额变化'},
    ],
    query: [
      {label: '留档 12 月支付金额统计', prompt: '为 2026-12-14 至 2026-12-20 的支付金额创建正式查询预览，等待我确认后执行留档'},
      {label: '本月各地区营收分布怎样？', prompt: '2026-12-01 至 2026-12-26 按地区分别统计支付金额及占比'},
      {label: '各渠道客单价差距大吗？', prompt: '2026-12-01 至 2026-12-26 按渠道分别统计客单价和支付订单数'},
    ],
    default: [
      {label: '为什么最近两周营收下滑？', prompt: '对比 2026-12-14~2026-12-20 与上周 2026-12-07~2026-12-13 的支付金额变化，分别按地区和渠道拆解定位主要下降原因'},
      {label: '哪个渠道贡献最高？', prompt: '拉取近 6 个月经营总览，并拆解 2026-12 全月各渠道支付金额与占比贡献'},
      {label: '这批退款有哪些异常？', prompt: '查看 2026-12 月的退款对账报告，按异常类型汇总差额原因，并列出渠道多记和金额不符的关键订单编号'},
    ],
  };

  function currentPageContext() {
    const activeNav = document.querySelector('[data-nav][aria-current="page"]');
    const view = activeNav ? activeNav.dataset.nav : 'overview';
    const viewName = (typeof viewLabels === 'object' && viewLabels[view]) ? viewLabels[view] : '经营总览';
    let selectEl = null;
    if (view === 'overview') selectEl = $('overview-source');
    else if (view === 'query') selectEl = $('source');
    else if (view === 'reconcile') selectEl = $('bill-source');
    else if (view === 'agent') selectEl = $('agent-source');
    if (!selectEl || !selectEl.value) selectEl = $('overview-source') || $('source');

    const sourceId = selectEl && selectEl.value ? Number(selectEl.value) : null;
    const sourceName = selectEl && selectEl.selectedOptions && selectEl.selectedOptions[0]
      ? selectEl.selectedOptions[0].textContent
      : '默认授权账套';

    let periodLabel = '';
    if (view === 'overview' && $('overview-months')) {
      const opt = $('overview-months').selectedOptions && $('overview-months').selectedOptions[0];
      periodLabel = opt ? opt.textContent : '近 6 个月';
    } else if (view === 'query' && $('query')) {
      const s = $('query').elements.start_date && $('query').elements.start_date.value;
      const e = $('query').elements.end_date && $('query').elements.end_date.value;
      if (s && e) periodLabel = s + ' 至 ' + e;
    } else if (view === 'reconcile' && $('reconcile')) {
      const s = $('reconcile').elements.start_date && $('reconcile').elements.start_date.value;
      const e = $('reconcile').elements.end_date && $('reconcile').elements.end_date.value;
      periodLabel = (s && e) ? (s + ' 至 ' + e) : '全部已对账账期';
    }
    return {view, viewName, sourceId, sourceName, periodLabel};
  }

  function syncFabVisibility(view) {
    const fab = $('copilot-fab');
    if (!fab) return;
    const activeView = view || currentPageContext().view;
    fab.hidden = copilotOpen || activeView === 'agent';
  }

  function renderCopilotContext() {
    const ctx = currentPageContext();
    syncFabVisibility(ctx.view);
    const bar = $('copilot-context');
    if (bar) {
      bar.replaceChildren();
      const pills = [
        '当前页面：' + ctx.viewName,
        '当前账套：' + ctx.sourceName,
      ];
      if (ctx.periodLabel) pills.push('统计周期：' + ctx.periodLabel);
      for (const label of pills) {
        const span = document.createElement('span');
        span.className = 'copilot-ctx-pill';
        span.textContent = label;
        span.title = label;
        bar.append(span);
      }
    }
    const chipsRoot = $('copilot-chips');
    if (chipsRoot) {
      chipsRoot.replaceChildren();
      const prompts = PAGE_PROMPTS[ctx.view] || PAGE_PROMPTS.default;
      for (const item of prompts) {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'copilot-chip';
        btn.textContent = item.label;
        btn.addEventListener('click', () => {
          const input = $('copilot-input');
          if (!input) return;
          input.value = item.prompt;
          input.focus();
        });
        chipsRoot.append(btn);
      }
    }
  }

  function ensureFeedContainer() {
    const feed = $('copilot-feed');
    if (!feed) return null;
    const empty = feed.querySelector('.copilot-empty');
    if (empty) empty.remove();
    return feed;
  }

  function scrollFeed() {
    const feed = $('copilot-feed');
    if (feed) feed.scrollTop = feed.scrollHeight;
  }

  function appendBadgeRow() {
    const feed = ensureFeedContainer();
    if (!feed) return null;
    let row = feed.lastElementChild;
    if (!row || !row.classList.contains('copilot-badges-row')) {
      row = document.createElement('div');
      row.className = 'copilot-badges-row';
      feed.append(row);
    }
    return row;
  }

  function appendStepBadge(text, tone) {
    const row = appendBadgeRow();
    if (!row) return;
    const pill = document.createElement('span');
    pill.className = 'copilot-step-pill ' + (tone || 'tone-plan');
    pill.textContent = sanitizeAgentText(text, '');
    row.append(pill);
    scrollFeed();
  }

  function appendSkillTags(skills) {
    if (!Array.isArray(skills) || !skills.length) return;
    const row = appendBadgeRow();
    if (!row) return;
    for (const s of skills) {
      const tag = document.createElement('span');
      tag.className = 'copilot-skill-tag';
      tag.textContent = '分析模板 · ' + sanitizeAgentText((s && s.title) || '经营归因', '经营归因');
      row.append(tag);
    }
    scrollFeed();
  }

  function appendSandboxBox(summary) {
    const feed = ensureFeedContainer();
    if (!feed || !summary) return;
    const box = document.createElement('pre');
    box.className = 'copilot-sandbox-box';
    const lines = ['交叉测算结果'];
    if (summary.result) lines.push(JSON.stringify(sanitizeAgentPayload(summary.result, 3), null, 2));
    if (summary.stdout) lines.push(sanitizeAgentText(summary.stdout, ''));
    box.textContent = lines.join('\n');
    feed.append(box);
    scrollFeed();
  }

  function appendAnswerCard(text, verified, unverifiedWarning) {
    const feed = ensureFeedContainer();
    if (!feed) return;
    const safeText = sanitizeAgentText(text || '', '');
    const hasWarn = Boolean(unverifiedWarning) || safeText.includes('[UNVERIFIED_WARNING]');
    if (hasWarn) {
      const warn = document.createElement('details');
      warn.className = 'agent-warning';
      const summary = document.createElement('summary');
      summary.textContent = '部分口径待人工复核（点击查看原因）';
      const detail = document.createElement('p');
      detail.className = 'agent-warning-detail';
      detail.textContent = '部分推算口径尚未与底层账目完全对应，建议结合原始查询记录复核。';
      warn.append(summary, detail);
      feed.append(warn);
    }
    const card = document.createElement('div');
    card.className = 'copilot-answer-card';
    const bodyWrap = document.createElement('div');
    if (typeof renderMarkdownSafe === 'function') {
      renderMarkdownSafe(bodyWrap, safeText);
    } else {
      const parts = safeText.split(/(\[R\d+\]|\[UNVERIFIED_WARNING\])/g);
      for (const part of parts) {
        if (/^\[R\d+\]$/.test(part)) {
          const chip = document.createElement('span');
          chip.className = 'agent-ref';
          chip.textContent = formatRefBadge(part);
          bodyWrap.append(chip);
        } else if (part === '[UNVERIFIED_WARNING]') {
          const chip = document.createElement('span');
          chip.className = 'agent-warn-tag';
          chip.textContent = '部分口径待人工复核';
          bodyWrap.append(chip);
        } else if (part) {
          bodyWrap.append(document.createTextNode(part));
        }
      }
    }
    const cleanCopyText = safeText
      .replace(/\[R(\d+)\]/g, '（依据 $1）')
      .replace(/\[UNVERIFIED_WARNING\]/g, '[部分口径待人工复核]')
      .trim();
    const foot = document.createElement('div');
    foot.className = 'copilot-answer-foot';
    const copyBtn = document.createElement('button');
    copyBtn.type = 'button';
    copyBtn.className = 'copilot-copy-btn';
    copyBtn.textContent = '复制结论';
    copyBtn.addEventListener('click', () => {
      if (typeof window.copyTextSafe === 'function') {
        window.copyTextSafe(cleanCopyText, copyBtn, '复制结论');
      }
    });
    foot.append(copyBtn);
    card.append(bodyWrap, foot);
    feed.append(card);
    appendStepBadge(verified && !hasWarn ? '账目复核一致' : '部分口径待复核', verified && !hasWarn ? 'tone-ok' : 'tone-warn');
    requestAnimationFrame(() => {
      const targetTop = Math.max(0, card.offsetTop - feed.offsetTop - 10);
      feed.scrollTo({top: targetTop, behavior: 'smooth'});
    });
  }

  function appendApprovalCard(payload) {
    const feed = ensureFeedContainer();
    if (!feed) return;
    const box = document.createElement('div');
    box.className = 'copilot-approval-box';
    const title = document.createElement('strong');
    title.textContent = '需要确认后执行';
    const pre = document.createElement('pre');
    pre.textContent = formatSafePreview(payload);
    const actions = document.createElement('div');
    actions.className = 'copilot-approval-actions';
    const approveBtn = document.createElement('button');
    approveBtn.type = 'button';
    approveBtn.textContent = '确认后继续';
    const rejectBtn = document.createElement('button');
    rejectBtn.type = 'button';
    rejectBtn.className = 'secondary agent-reject-btn';
    rejectBtn.textContent = '取消';

    const lockBtns = busy => {
      copilotApprovalBusy = busy;
      approveBtn.disabled = busy;
      rejectBtn.disabled = busy;
    };

    approveBtn.addEventListener('click', async () => {
      if (!copilotRunId || copilotApprovalBusy) return;
      lockBtns(true);
      approveBtn.textContent = '正在执行…';
      try {
        const resumed = await agentApi('/runs/' + encodeURIComponent(copilotRunId) + '/approve', {
          approval_id: copilotApprovalId,
        });
        box.remove();
        appendStepBadge('已确认执行', 'tone-ok');
        if (resumed.final_answer) {
          appendAnswerCard(
            resumed.final_answer,
            Boolean(resumed.verification && resumed.verification.passed),
            Boolean(resumed.verification && resumed.verification.unverified_warning),
          );
        }
        await refreshHistory();
        if (typeof window.refreshAgentRuns === 'function') window.refreshAgentRuns();
      } catch (err) {
        box.remove();
        const isConflictOrDenied = err && (err.status === 409 || err.status === 403);
        const label = err && err.status === 409
          ? '权限或范围已变更，操作已取消'
          : (err && err.status === 403 ? '当前账号无权查看该范围' : sanitizeAgentText(err.message, '未能继续执行'));
        appendStepBadge(label, isConflictOrDenied ? 'tone-danger' : 'tone-warn');
        $('notice').textContent = sanitizeAgentText(err.message, label);
      } finally {
        lockBtns(false);
      }
    });

    rejectBtn.addEventListener('click', async () => {
      if (!copilotRunId || copilotApprovalBusy) return;
      lockBtns(true);
      rejectBtn.textContent = '正在取消…';
      try {
        await agentApi('/runs/' + encodeURIComponent(copilotRunId) + '/reject', {
          approval_id: copilotApprovalId,
          reason: '用户已取消本次执行',
        });
        box.remove();
        appendStepBadge('已取消执行', 'tone-muted');
        if (typeof window.refreshAgentRuns === 'function') window.refreshAgentRuns();
      } catch (err) {
        box.remove();
        appendStepBadge(sanitizeAgentText(err.message, '取消未能完成'), 'tone-danger');
      } finally {
        lockBtns(false);
      }
    });

    actions.append(approveBtn, rejectBtn);
    box.append(title, pre, actions);
    feed.append(box);
    scrollFeed();
  }

  function handleCopilotEvent(ev) {
    if (ev.seq && ev.seq <= copilotLastSeq) return;
    if (ev.seq) copilotLastSeq = ev.seq;
    const p = ev.payload || {};
    if (ev.event_type === 'run_started') {
      if (p.thread_id) copilotThreadId = p.thread_id;
      appendStepBadge('梳理思路', 'tone-plan');
    } else if (ev.event_type === 'thread_context_loaded') {
      appendStepBadge('衔接上文 · ' + (p.prior_turns || 1) + ' 轮', 'tone-plan');
    } else if (ev.event_type === 'skill_loaded') {
      appendSkillTags(p.skills || []);
    } else if (ev.event_type === 'tool_start') {
      appendStepBadge(friendlyToolName(p.tool_name), 'tone-tool');
    } else if (ev.event_type === 'tool_result') {
      if (p.ok) {
        appendStepBadge((p.ref ? formatRefBadge(p.ref) + ' · ' : '') + friendlyToolName(p.tool_name), 'tone-ok');
        if (p.sandbox_summary) appendSandboxBox(p.sandbox_summary);
      } else {
        appendStepBadge('范围受限已跳过', 'tone-warn');
      }
    } else if (ev.event_type === 'verify') {
      appendStepBadge(p.passed ? '账目复核通过' : '口径自动校准中', p.passed ? 'tone-ok' : 'tone-warn');
    } else if (ev.event_type === 'approval_required') {
      copilotApprovalId = p.approval_id || null;
      appendStepBadge('需要确认后执行', 'tone-warn');
      appendApprovalCard(p);
    } else if (ev.event_type === 'done') {
      appendAnswerCard(p.final_answer || '', Boolean(p.verified), Boolean(p.unverified_warning));
      if (typeof window.refreshAgentRuns === 'function') window.refreshAgentRuns();
    } else if (ev.event_type === 'cancelled') {
      appendStepBadge('已取消', 'tone-muted');
      if (typeof window.refreshAgentRuns === 'function') window.refreshAgentRuns();
    } else if (ev.event_type === 'error') {
      const msg = sanitizeAgentText(p.message || '本次分析未能完成', '本次分析未能完成');
      appendStepBadge(msg, 'tone-danger');
      $('notice').textContent = msg;
      if (typeof window.refreshAgentRuns === 'function') window.refreshAgentRuns();
    }
  }

  async function streamCopilotRun(runId) {
    if (copilotAbort) copilotAbort.abort();
    copilotAbort = new AbortController();
    const isResume = copilotLastSeq > 0;
    const response = await fetch('/api/agent/runs/' + encodeURIComponent(runId) + '/stream?after_seq=' + copilotLastSeq, {
      method: 'GET',
      headers: {Authorization: 'Bearer ' + token},
      signal: copilotAbort.signal,
    });
    if (!response.ok) {
      const err = await parseErrorResponse(response, '获取实时分析进度失败');
      appendStepBadge(err.message, 'tone-danger');
      throw err;
    }
    if (isResume) {
      appendStepBadge('已自动接续最新进度', 'tone-plan');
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
          handleCopilotEvent(JSON.parse(dataLine.slice(5).trim()));
        } catch (_) {}
      }
    }
  }

  function resetCopilotView(keepOpen) {
    if (copilotAbort) {
      copilotAbort.abort();
      copilotAbort = null;
    }
    copilotRunId = null;
    copilotThreadId = null;
    copilotApprovalId = null;
    copilotLastSeq = 0;
    copilotBusy = false;
    if (!keepOpen) {
      copilotOpen = false;
      const panel = $('copilot-panel');
      if (panel) panel.hidden = true;
      const fab = $('copilot-fab');
      if (fab) {
        fab.setAttribute('aria-expanded', 'false');
      }
      syncFabVisibility();
    }
    const feed = $('copilot-feed');
    if (feed) {
      const empty = document.createElement('div');
      empty.className = 'copilot-empty';
      empty.textContent = '已自动同步当前页面与账套范围。支持多轮连续追问，点击上方快捷问题或直接提问即可开始。';
      feed.replaceChildren(empty);
    }
    const expandBtn = $('copilot-expand');
    if (expandBtn) expandBtn.disabled = true;
  }

  function toggleCopilot(forceState) {
    const panel = $('copilot-panel');
    const fab = $('copilot-fab');
    if (!panel || !fab || !token) return;
    copilotOpen = typeof forceState === 'boolean' ? forceState : !copilotOpen;
    panel.hidden = !copilotOpen;
    fab.setAttribute('aria-expanded', copilotOpen ? 'true' : 'false');
    syncFabVisibility();
    if (copilotOpen) {
      renderCopilotContext();
      if ($('copilot-input')) $('copilot-input').focus();
    }
  }

  function openCopilotWithPrompt(promptText, autoSend) {
    if (!token) return;
    toggleCopilot(true);
    const input = $('copilot-input');
    if (!input) return;
    input.value = String(promptText || '').trim();
    input.focus();
    if (autoSend && input.value && !copilotBusy && $('copilot-form')) {
      $('copilot-form').requestSubmit();
    }
  }

  if ($('copilot-fab')) {
    $('copilot-fab').addEventListener('click', () => toggleCopilot());
  }
  if ($('copilot-wide')) {
    $('copilot-wide').addEventListener('click', () => {
      const panel = $('copilot-panel');
      if (!panel) return;
      const wide = panel.classList.toggle('is-wide');
      $('copilot-wide').textContent = wide ? '标准' : '宽屏';
    });
  }
  if ($('copilot-close')) {
    $('copilot-close').addEventListener('click', () => toggleCopilot(false));
  }
  if ($('copilot-new')) {
    $('copilot-new').addEventListener('click', () => {
      resetCopilotView(true);
      if ($('copilot-input')) $('copilot-input').focus();
    });
  }
  if ($('copilot-expand')) {
    $('copilot-expand').addEventListener('click', async () => {
      const runToOpen = copilotRunId;
      const threadToOpen = copilotThreadId;
      toggleCopilot(false);
      openView('agent');
      if (runToOpen && typeof window.loadAgentRunInFullView === 'function') {
        await window.loadAgentRunInFullView(runToOpen, threadToOpen);
      }
    });
  }
  if ($('copilot-input')) {
    $('copilot-input').addEventListener('keydown', e => {
      if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') {
        e.preventDefault();
        if (!copilotBusy && $('copilot-form')) $('copilot-form').requestSubmit();
      }
    });
  }
  if ($('copilot-form')) {
    $('copilot-form').addEventListener('submit', async e => {
      e.preventDefault();
      if (copilotBusy || !token) return;
      const input = $('copilot-input');
      const submitBtn = $('copilot-send');
      const question = (input && input.value || '').trim();
      if (!question) return;
      copilotBusy = true;
      if (submitBtn) submitBtn.disabled = true;
      $('notice').textContent = '';

      const feed = ensureFeedContainer();
      if (feed) {
        const bubble = document.createElement('div');
        bubble.className = 'copilot-user-msg';
        bubble.textContent = question;
        feed.append(bubble);
        scrollFeed();
      }
      input.value = '';
      copilotLastSeq = 0;
      copilotApprovalId = null;

      const ctx = currentPageContext();
      try {
        const reqBody = {
          question,
          source_id: ctx.sourceId,
          routing_mode: 'chat_only',
        };
        if (copilotThreadId) reqBody.thread_id = copilotThreadId;
        const created = await agentApi('/runs', reqBody);
        copilotRunId = created.id;
        if (created.thread_id) copilotThreadId = created.thread_id;
        if ($('copilot-expand')) $('copilot-expand').disabled = false;
        await streamCopilotRun(copilotRunId);
      } catch (err) {
        $('notice').textContent = sanitizeAgentText(err && err.message, '发起分析失败，请稍后重试');
      } finally {
        copilotBusy = false;
        if (submitBtn) submitBtn.disabled = false;
      }
    });
  }

  for (const id of ['overview-source', 'overview-months', 'source', 'bill-source', 'agent-source']) {
    if ($(id)) $(id).addEventListener('change', () => { if (copilotOpen) renderCopilotContext(); });
  }

  window.openCopilotWithPrompt = openCopilotWithPrompt;
  window.refreshCopilotContext = renderCopilotContext;
  window.resetCopilotView = resetCopilotView;
  resetCopilotView();
})();
