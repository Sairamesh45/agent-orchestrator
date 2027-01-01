(() => {
  'use strict';

  const $ = (s) => document.querySelector(s);
  const pages = ['Overview', 'Board', 'To-Do', 'New Task', 'Providers', 'History', 'Settings'];
  const icons = [
    'M3 3h8v8H3zM13 3h8v5h-8zM13 11h8v10h-8zM3 14h8v7H3z',
    'M4 4h4v16H4zM10 4h4v10h-4zM16 4h4v13h-4z',
    'M9 11l3 3L22 4M21 12v7a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h11',
    'M12 5v14M5 12h14',
    'M13 2 4 14h7l-1 8 9-12h-7z',
    'M4 19V9M10 19V5M16 19v-7M22 19H2',
    'M4 7h10M18 7h2M4 17h2M10 17h10M14 4v6M8 14v6',
  ].map((d) => `<svg viewBox="0 0 24 24"><path d="${d}"/></svg>`);

  const PROFILES = {
    simple: { label: 'Simple', turns: 3, mins: 3, effort: 'Low' },
    standard: { label: 'Standard', turns: 5, mins: 10, effort: 'Medium' },
    complex: { label: 'Complex', turns: 15, mins: 30, effort: 'High' },
  };

  const state = {
    page: 'Overview',
    showEmptyStages: false,
    openId: null,
    openTodoId: null,
    pausedAll: false,
    board: { columns: [], issues: [] },
    liveState: { running: [], retrying: [], counts: { running: 0, retrying: 0 }, codex_totals: {} },
    providers: { providers: [], recommended_auto_provider: null },
    telegram: { enabled: false, connected: false },
    stats: null,
    runs: [],
    health: null,
    todos: { projects: [], items: [], summary: { total: 0, completed: 0, percent: 0, today_total: 0, today_completed: 0, today_percent: 0, by_project: {} }, loading: true, error: null },
    todoView: 'all',
    todoQuery: '',
    todoPriorityFilter: '',
    showNewProjectForm: false,
    editingProjectId: null,
    todoDraft: null,
  };

  const esc = (s) =>
    String(s ?? '').replace(/[&<>"]/g, (c) => `&#${c.charCodeAt(0)};`);

  const dotColor = (st) => {
    const s = String(st || '').toLowerCase();
    if (s === 'done') return 'var(--g)';
    if (s === 'in progress' || s === 'ready') return 'var(--a)';
    if (s === 'human review' || s === 'blocked') return 'var(--y)';
    if (s === 'failed' || s === 'cancelled') return 'var(--r)';
    return 'var(--m)';
  };

  const dot = (st) => `<span class="dot" style="background:${dotColor(st)}"></span>`;
  const box = (h, b) => `<div class="box"><h2>${esc(h)}</h2>${b}</div>`;
  const row = (a, b) => `<div class="row"><span>${esc(a)}</span><span class="mono">${b}</span></div>`;
  const bar = (l, p) => {
    const pct = Math.max(0, Math.min(100, Math.round(Number(p) || 0)));
    return `<div class="row" style="border:0;padding:0"><span>${esc(l)}</span><code>${pct}%</code></div><div class="bar"><u style="width:${pct}%"></u></div>`;
  };
  const table = (h, r) =>
    `<div class="scroll"><table><tr>${h.map((x) => `<th>${esc(x)}</th>`).join('')}</tr>${r
      .map((x) => `<tr>${x.map((y) => `<td>${y}</td>`).join('')}</tr>`)
      .join('')}</table></div>`;

  const fmtNum = (n) => (typeof n === 'number' && Number.isFinite(n) ? n.toLocaleString() : 'Unavailable');
  const fmtDur = (sec) => {
    if (typeof sec !== 'number' || !Number.isFinite(sec)) return '—';
    const s = Math.max(0, Math.round(sec));
    const m = Math.floor(s / 60);
    const rem = s % 60;
    return m > 0 ? `${m}m ${String(rem).padStart(2, '0')}s` : `${rem}s`;
  };
  const fmtCountdown = (iso) => {
    if (!iso) return '';
    const ms = Date.parse(iso) - Date.now();
    if (!Number.isFinite(ms)) return '';
    if (ms <= 0) return ' · resetting now';
    const mins = Math.floor(ms / 60000);
    const d = Math.floor(mins / 1440);
    const h = Math.floor((mins % 1440) / 60);
    const m = mins % 60;
    if (d > 0) return ` · resets in ${d}d ${h}h`;
    if (h > 0) return ` · resets in ${h}h ${m}m`;
    return ` · resets in ${Math.max(1, m)}m`;
  };

  function profileOf(issue) {
    for (const raw of issue.labels || []) {
      const s = String(raw || '').trim().toLowerCase();
      if (s.startsWith('profile:')) {
        const k = s.slice('profile:'.length);
        if (PROFILES[k]) return k;
      }
    }
    return 'standard';
  }

  function priorityLabel(p) {
    if (p === 0) return 'High';
    if (p === 1) return 'Medium';
    if (p === 2) return 'Low';
    return 'Medium';
  }

  function toast(msg) {
    const el = $('#toast');
    if (!el) return;
    el.textContent = msg;
    el.classList.add('show');
    clearTimeout(el._t);
    el._t = setTimeout(() => el.classList.remove('show'), 2800);
  }

  async function apiJson(url, opts = {}) {
    const res = await fetch(url, {
      headers: { 'Content-Type': 'application/json', Accept: 'application/json', ...(opts.headers || {}) },
      ...opts,
    });
    let body = {};
    try {
      body = await res.json();
    } catch (_) {}
    if (!res.ok) {
      const msg = (body && body.error && body.error.message) || body.message || `HTTP ${res.status}`;
      throw new Error(msg);
    }
    return body;
  }

  async function loadTodosOnly() {
    try {
      const data = await apiJson('/api/v1/todos');
      state.todos = {
        projects: data.projects || [],
        items: data.items || [],
        summary: data.summary || { total: 0, completed: 0, percent: 0, today_total: 0, today_completed: 0, today_percent: 0, by_project: {} },
        loading: false,
        error: null,
      };
    } catch (err) {
      state.todos.loading = false;
      state.todos.error = err.message || 'Failed to load To-Do workspace';
    }
  }

  async function loadAll() {
    try {
      const [health, board, liveState, providers, telegram, stats, runs, todosRes] = await Promise.all([
        apiJson('/api/v1/health').catch(() => null),
        apiJson('/api/v1/board').catch(() => ({ board: { columns: [] }, issues: [] })),
        apiJson('/api/v1/state').catch(() => ({ running: [], retrying: [], counts: { running: 0, retrying: 0 }, codex_totals: {} })),
        apiJson('/api/v1/providers').catch(() => ({ providers: [], recommended_auto_provider: null })),
        apiJson('/api/v1/telegram').catch(() => ({ enabled: false, connected: false })),
        apiJson('/api/v1/stats?days=7').catch(() => null),
        apiJson('/api/v1/runs?limit=25').catch(() => ({ runs: [] })),
        apiJson('/api/v1/todos').then((d) => ({ ok: true, data: d })).catch((e) => ({ ok: false, error: e.message })),
      ]);
      state.health = health;
      state.board = {
        columns: (board.columns || []).map(column => column.name),
        issues: board.issues || [],
      };
      state.liveState = liveState;
      state.providers = providers;
      state.telegram = telegram;
      state.stats = stats;
      state.runs = runs.runs || [];
      if (todosRes.ok) {
        const d = todosRes.data || {};
        state.todos = {
          projects: d.projects || [],
          items: d.items || [],
          summary: d.summary || { total: 0, completed: 0, percent: 0, today_total: 0, today_completed: 0, today_percent: 0, by_project: {} },
          loading: false,
          error: null,
        };
      } else {
        state.todos.loading = false;
        state.todos.error = todosRes.error || 'Failed to load To-Do workspace';
      }
      $('#conn-pill').textContent = health && health.status === 'ok' ? 'Live' : 'Degraded';
    } catch (_) {
      $('#conn-pill').textContent = 'Offline';
    }
    render();
    if (state.openId) openDetail(state.openId, { keepScroll: true });
    if (state.openTodoId && !$('#side').contains(document.activeElement)) {
      openTodoDetail(state.openTodoId);
    }
  }

  function primaryQuotaCard() {
    const list = state.providers.providers || [];
    const agy = list.find((p) => p.id === 'agy');
    const codex = list.find((p) => p.id === 'codex');
    let headline = 'Unavailable';
    let sub = 'No live quota reported yet';
    let pct = 0;

    if (agy && agy.rate_limits && Array.isArray(agy.rate_limits.windows)) {
      const fiveH = agy.rate_limits.windows.find((w) => String(w.label || '').toLowerCase().includes('five hour')) || agy.rate_limits.windows[0];
      if (fiveH && typeof fiveH.remaining_percent === 'number') {
        pct = Math.round(fiveH.remaining_percent);
        headline = `${pct}%`;
        const used = codex?.rate_limits?.primary?.usedPercent;
        const codexNote = Number.isFinite(used) ? ` · Codex used ${used}%` : '';
        sub = `Antigravity · ${fiveH.label || '5-hour window'}${fmtCountdown(fiveH.reset_at)}${codexNote}`;
      }
    } else if (codex && codex.rate_limits && codex.rate_limits.primary && typeof codex.rate_limits.primary.usedPercent === 'number') {
      pct = Math.max(0, 100 - Math.round(codex.rate_limits.primary.usedPercent));
      headline = `${pct}%`;
      sub = `Codex · 5-hour window${fmtCountdown(codex.rate_limits.primary.resetsAt)}`;
    }

    return `<div class="box quota"><h2>Provider quota left</h2><b>${esc(headline)}</b><div class="bar"><u style="width:${pct}%"></u></div><span>${esc(sub)}</span></div>`;
  }

  function execStatusClass(st) {
    const s = String(st || '').toLowerCase();
    if (s === 'completed') return 'exec-completed';
    if (s === 'failed') return 'exec-failed';
    if (s === 'awaiting approval') return 'exec-awaiting';
    if (s === 'review') return 'exec-review';
    if (s === 'executing') return 'exec-executing';
    if (s === 'planning') return 'exec-planning';
    if (s === 'added to board') return 'exec-added';
    return 'personal';
  }

  function todayIsoDate() {
    const d = new Date();
    const y = d.getFullYear();
    const m = String(d.getMonth() + 1).padStart(2, '0');
    const day = String(d.getDate()).padStart(2, '0');
    return `${y}-${m}-${day}`;
  }

  function filterTodoItem(item) {
    const today = (state.todos.summary && state.todos.summary.today_date) || todayIsoDate();
    const view = state.todoView || 'all';
    if (view === 'today') {
      if (item.due_date !== today) return false;
    } else if (view === 'upcoming') {
      if (item.completed || !item.due_date || item.due_date < today) return false;
    } else if (view === 'completed') {
      if (!item.completed) return false;
    }
    if (state.todoPriorityFilter !== '' && String(item.priority) !== String(state.todoPriorityFilter)) {
      return false;
    }
    const q = state.todoQuery.trim().toLowerCase();
    if (q) {
      const hay = `${item.title} ${item.description} ${item.execution_instructions} ${item.linked_issue_id || ''}`.toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  }

  function renderTodoRow(item, projMap) {
    const today = (state.todos.summary && state.todos.summary.today_date) || todayIsoDate();
    const pr = priorityLabel(item.priority);
    const subs = item.subtasks || [];
    const subDone = subs.filter((s) => s.completed).length;
    const isLinked = Boolean(item.linked_issue_id);
    const isFailed = item.execution_status === 'Failed';
    const isOverdue = Boolean(item.due_date && !item.completed && item.due_date < today);
    const proj = item.project_id ? projMap.get(item.project_id) : null;

    const statusBadge = isLinked
      ? `<button type="button" class="todo-pill ${execStatusClass(item.execution_status)}" data-open-issue="${esc(item.linked_issue_id)}" title="Open Kanban task ${esc(item.linked_issue_id)}"><code>${esc(item.linked_issue_id)}</code> · ${esc(item.execution_status)}</button>`
      : `<span class="todo-pill personal">Personal</span>`;

    const actionBtns = [];
    if (!isLinked && !item.completed) {
      actionBtns.push(`<button type="button" class="p" data-send-board="${esc(item.todo_id)}">Send to Board</button>`);
    } else if (isLinked && isFailed) {
      actionBtns.push(`<button type="button" class="p" data-retry-issue="${esc(item.linked_issue_id)}" data-todo-id="${esc(item.todo_id)}">Retry</button>`);
    }
    actionBtns.push(`<button type="button" data-open-todo="${esc(item.todo_id)}">Details</button>`);
    actionBtns.push(`<button type="button" class="d" data-delete-todo="${esc(item.todo_id)}" title="Delete to-do">×</button>`);

    return `<div class="todo-item${item.completed ? ' done' : ''}" draggable="true" data-todo-id="${esc(item.todo_id)}" data-project-id="${esc(item.project_id || '')}">
      <span class="todo-drag" title="Drag to reorder">⋮⋮</span>
      <input type="checkbox" class="todo-check" data-todo-toggle="${esc(item.todo_id)}" ${item.completed ? 'checked' : ''} aria-label="Mark ${esc(item.title)} completed" />
      <div class="todo-main" data-todo-click="${esc(item.todo_id)}" data-linked-issue="${esc(item.linked_issue_id || '')}">
        <div class="todo-title-row">
          <span class="todo-title">${esc(item.title)}</span>
          ${statusBadge}
        </div>
        <div class="todo-sub">
          <span class="${pr}">${pr}</span>
          ${proj && state.todoView !== 'all' ? `<span>${esc(proj.name)}</span>` : ''}
          ${item.due_date ? `<span class="todo-pill${isOverdue ? ' overdue' : ''}">${isOverdue ? 'Overdue · ' : 'Due '}${esc(item.due_date)}</span>` : ''}
          ${subs.length ? `<span>${subDone}/${subs.length} subtasks</span>` : ''}
          ${item.description ? `<span>${esc(item.description.split('\n')[0].slice(0, 72))}</span>` : ''}
        </div>
      </div>
      <div class="todo-item-actions">${actionBtns.join('')}</div>
    </div>`;
  }

  const Views = {
    Overview: () => {
      const issues = state.board.issues;
      const running = state.liveState.running || [];
      const needs = issues.filter((i) => ['human review', 'blocked', 'failed'].includes(String(i.state || '').toLowerCase()));
      const days = (state.stats && state.stats.by_day) || [];
      const maxDay = Math.max(1, ...days.map((d) => Number(d.done || 0) + Number(d.turns || 0)));
      let weeklyActivity = '<p class="m">No activity recorded yet.</p>';
      if (days.length === 1) {
        const day = days[0];
        const turns = Number(day.turns || 0);
        const done = Number(day.done || 0);
        weeklyActivity = `<p class="m"><time>${esc(day.date)}</time></p><p>${turns} agent ${turns === 1 ? 'turn' : 'turns'} · ${done} ${done === 1 ? 'ticket' : 'tickets'} completed</p>`;
      } else if (days.length > 1) {
        const bars = days.slice(-7).map((d) => {
            const val = Number(d.done || 0) + Number(d.turns || 0);
            const h = Math.round((val / maxDay) * 84);
            const label = String(d.date || '').slice(5);
            return `<div title="${Number(d.turns || 0)} agent turns · ${Number(d.done || 0)} tickets completed"><span>${val}</span><i style="height:${h}px"></i>${esc(label)}</div>`;
          }).join('');
        weeklyActivity = `<div class="cols" role="group" aria-label="Agent turns and ticket completions by date">${bars}</div>`;
      }

      const runningHtml = running.length
        ? running.map((r) => {
            const issue = issues.find((i) => i.identifier === r.issue_identifier) || {};
            const pf = PROFILES[profileOf(issue)] || PROFILES.standard;
            const turns = Number(r.turn_count || 0);
            const pct = Math.min(100, Math.round((turns / pf.turns) * 100));
            return `<div class="run" tabindex="0" data-id="${esc(r.issue_identifier)}">
              ${dot('In Progress')}<b>${esc(r.issue_identifier)}</b> ${esc(issue.title || '')}
              <br><span class="m">${esc(r.agent_kind || 'codex')} · ${turns} of ${pf.turns} turns · ${fmtNum(r.tokens && r.tokens.total_tokens)} tokens</span>
              <div class="bar"><u style="width:${pct}%"></u></div>
            </div>`;
          }).join('')
        : '<p class="m">No active agents running right now.</p>';

      const needsHtml = needs.length
        ? needs.map((i) => `<div class="run" tabindex="0" data-id="${esc(i.identifier)}">${dot(i.state)}<b>${esc(i.identifier)}</b> ${esc(i.title)}<br><span class="m">${esc(i.state)} · ${esc(i.agent_kind || 'default')}</span></div>`).join('')
        : '<p class="m">Nothing waiting for review.</p>';

      const tg = state.telegram || {};
      const tgHtml = row('Status', tg.connected ? '<span class="ok">Connected</span>' : esc(tg.enabled ? 'Reconnecting' : 'Not configured'))
        + row('Last poll', esc(tg.last_successful_poll_at || 'Unavailable'))
        + row('Last notification', esc(tg.last_notification_at || 'None yet'));

      return `<div class="overview">
        <section class="worklist">${box(`Needs you · ${needs.length}`, needsHtml)}
          ${box(`Working · ${running.length}`, runningHtml)}</section>
        <section class="insights">${primaryQuotaCard()}
          ${box('Activity this week', weeklyActivity)}
          ${box('Telegram', tgHtml)}</section>
      </div>`;
    },

    Board: () => {
      const cols = state.board.columns;
      const issues = state.board.issues;
      if (!cols.length) return '<p class="m">Board unavailable. Check the connection and select Refresh.</p>';
      const showEmpty = state.showEmptyStages || !issues.length;
      return `<div class="stage-index">
        <div class="board-tools"><input type="search" id="board-query" placeholder="Filter tickets…" aria-label="Filter board tickets">
        <output id="board-count"></output>
        <label><input type="checkbox" id="empty-stages" ${showEmpty ? 'checked' : ''} ${!issues.length ? 'disabled' : ''}> Show empty stages</label></div>
        <div class="lane-strip" tabindex="0" role="region" aria-label="Workflow lanes">${cols.map((colName) => {
        const colIssues = issues.filter((i) => String(i.state || '').toLowerCase() === String(colName).toLowerCase());
        if (!colIssues.length && !showEmpty) return '';
        return `<section class="col stage" data-c="${esc(colName)}">
          <h2>${dot(colName)}${esc(colName)} <small>${colIssues.length}</small></h2>
          <div class="stage-tasks">${colIssues.length ? '' : '<span class="empty-stage">No tasks</span>'}
          ${colIssues.map((i) => {
            const pr = priorityLabel(i.priority);
            const pf = PROFILES[profileOf(i)]?.label || 'Standard';
            const ai = i.agent_kind || 'default';
            return `<button class="card task-line" type="button" draggable="true" data-id="${esc(i.identifier)}">
              <span class="task-name"><code>${esc(i.identifier)}</code><strong>${esc(i.title)}</strong></span>
              ${i.description ? `<span class="task-summary">${esc(i.description.split('\n')[0])}</span>` : ''}
              <span class="task-agent">${esc(ai)} · ${esc(pf)}</span>
              <span class="task-priority ${pr}">${pr} priority</span>
            </button>`;
          }).join('')}
          </div></section>`;
      }).join('')}</div></div>`;
    },

    'To-Do': () => {
      const tState = state.todos;
      if (tState.loading) return '<p class="m">Loading To-Do workspace…</p>';
      if (tState.error) {
        return `<div class="box"><h2>To-Do workspace unavailable</h2><p class="d">${esc(tState.error)}</p><br><button type="button" id="todo-retry-load">Retry</button></div>`;
      }
      const projects = tState.projects || [];
      const items = tState.items || [];
      const summary = tState.summary || { total: 0, completed: 0, percent: 0, today_total: 0, today_completed: 0, today_percent: 0, by_project: {} };
      const projMap = new Map(projects.map((p) => [p.project_id, p]));
      const filtered = items
        .filter(filterTodoItem)
        .sort((a, b) => Number(Boolean(a.completed)) - Number(Boolean(b.completed)));

      const summaryHtml = `<div class="todo-summary">
        ${box('Daily progress (due today)', `${summary.today_total ? `${summary.today_completed} of ${summary.today_total} completed` : 'No tasks due today'}` + bar('Today', summary.today_percent))}
        ${box('Overall completion', `${summary.completed} of ${summary.total} completed` + bar('All tasks', summary.percent))}
      </div>`;

      const viewTabs = [
        ['today', 'Today'],
        ['upcoming', 'Upcoming'],
        ['all', 'All Tasks'],
        ['completed', 'Completed'],
      ].map(([k, label]) => `<button type="button" class="${state.todoView === k ? 'on' : ''}" data-todo-view="${k}">${label}</button>`).join('');

      const toolbarHtml = `<div class="todo-toolbar">
        <div class="todo-tabs" role="tablist" aria-label="To-Do views">${viewTabs}</div>
        <div class="todo-filters">
          <input type="search" id="todo-query" value="${esc(state.todoQuery)}" placeholder="Search to-dos…" aria-label="Search to-dos" />
          <select id="todo-prio-filter" aria-label="Filter by priority">
            <option value="" ${state.todoPriorityFilter === '' ? 'selected' : ''}>All priorities</option>
            <option value="0" ${state.todoPriorityFilter === '0' ? 'selected' : ''}>High</option>
            <option value="1" ${state.todoPriorityFilter === '1' ? 'selected' : ''}>Medium</option>
            <option value="2" ${state.todoPriorityFilter === '2' ? 'selected' : ''}>Low</option>
          </select>
          <button type="button" id="todo-new-proj-btn">${state.showNewProjectForm ? 'Cancel' : '＋ New Project'}</button>
        </div>
      </div>`;

      const newProjHtml = state.showNewProjectForm
        ? `<form id="todo-new-project-form" class="todo-inline-form">
            <input name="name" required placeholder="Project name (e.g. Build a Fitness Tracking App)" />
            <input name="description" placeholder="Optional project context / goal" />
            <button type="submit" class="p">Create project</button>
            <button type="button" id="todo-cancel-proj">Cancel</button>
          </form>`
        : '';

      const projOptions = `<option value="">Standalone (no project)</option>` + projects.map((p) => `<option value="${esc(p.project_id)}">${esc(p.name)}</option>`).join('');
      const quickAddHtml = `<form id="todo-quick-form" class="todo-quick">
        <input type="text" id="todo-quick-title" name="title" required placeholder="Add a to-do… (Press Enter to create)" />
        <select name="project_id" aria-label="Project">${projOptions}</select>
        <select name="priority" aria-label="Priority">
          <option value="0">High</option>
          <option value="1" selected>Medium</option>
          <option value="2">Low</option>
        </select>
        <input type="date" name="due_date" value="${esc(todayIsoDate())}" aria-label="Due date" />
        <button type="submit" class="p">Add</button>
      </form>`;

      const standalone = filtered.filter((i) => !i.project_id);
      let groupsHtml = '';

      for (const proj of projects) {
        const pItems = filtered.filter((i) => i.project_id === proj.project_id);
        const stats = (summary.by_project && summary.by_project[proj.project_id]) || { total: 0, completed: 0 };
        const pct = stats.total ? Math.round((stats.completed / stats.total) * 100) : 0;
        const isEditing = state.editingProjectId === proj.project_id;
        if (state.todoView !== 'all' && !pItems.length) continue;

        const headHtml = isEditing
          ? `<form class="todo-inline-form" data-edit-project-form="${esc(proj.project_id)}" style="margin:0;border:0;border-bottom:1px solid var(--l);border-radius:0">
              <input name="name" required value="${esc(proj.name)}" />
              <input name="description" value="${esc(proj.description || '')}" placeholder="Description" />
              <button type="submit" class="p">Save</button>
              <button type="button" data-cancel-edit-proj>Cancel</button>
            </form>`
          : `<div class="todo-group-head${proj.collapsed ? ' collapsed' : ''}">
              <button type="button" class="todo-group-toggle" data-toggle-proj="${esc(proj.project_id)}">
                <span>${proj.collapsed ? '▸' : '▾'}</span>
                <span>${esc(proj.name)}</span>
              </button>
              <div class="todo-group-meta">
                <span>${stats.completed}/${stats.total}</span>
                <div class="bar"><u style="width:${pct}%"></u></div>
                ${proj.description ? `<span>${esc(proj.description)}</span>` : ''}
              </div>
              <div class="todo-group-actions">
                <button type="button" data-edit-proj="${esc(proj.project_id)}">Edit</button>
                <button type="button" class="d" data-delete-proj="${esc(proj.project_id)}">Delete</button>
              </div>
            </div>`;

        const bodyHtml = proj.collapsed
          ? ''
          : `<div class="todo-list" data-drop-project="${esc(proj.project_id)}">
              ${pItems.length ? pItems.map((i) => renderTodoRow(i, projMap)).join('') : '<p class="m" style="padding:.75rem 1rem">No tasks in this project yet.</p>'}
            </div>
            <form class="todo-proj-quick" data-proj-quick-form="${esc(proj.project_id)}">
              <input type="text" name="title" placeholder="＋ Add item to ${esc(proj.name)} (Enter)" />
              <button type="submit">Add</button>
            </form>`;

        groupsHtml += `<section class="todo-group" data-project-group="${esc(proj.project_id)}">${headHtml}${bodyHtml}</section>`;
      }

      const standaloneHtml = `<section class="todo-group" data-project-group="">
        <div class="todo-group-head">
          <span style="font-weight:600">Standalone Tasks</span>
          <span class="todo-group-meta">${standalone.length} ${standalone.length === 1 ? 'item' : 'items'}</span>
        </div>
        <div class="todo-list" data-drop-project="">
          ${standalone.length ? standalone.map((i) => renderTodoRow(i, projMap)).join('') : `<p class="m" style="padding:.75rem 1rem">${items.length ? 'No matching tasks in this view.' : 'No standalone tasks yet. Type above and press Enter to add one.'}</p>`}
        </div>
      </section>`;

      return `${summaryHtml}${toolbarHtml}${newProjHtml}${quickAddHtml}${groupsHtml}${standaloneHtml}`;
    },

    'New Task': () => {
      const rec = state.providers.recommended_auto_provider || 'codex';
      const draft = state.todoDraft;
      const dTitle = draft ? draft.title : '';
      const dDesc = draft ? draft.description : '';
      const dPrio = draft ? Number(draft.priority ?? 1) : 1;
      const opts = state.board.issues.map((i) => `<option value="${esc(i.identifier)}">${esc(i.identifier)} — ${esc(i.title)}</option>`).join('');
      const states = state.board.columns.map((c) => `<option value="${esc(c)}" ${c === 'In Progress' ? 'selected' : ''}>${esc(c)}</option>`).join('');
      const banner = draft
        ? `<div class="todo-banner"><span>Sending personal To-Do to Kanban Board${draft.projectName ? ` · Project: <b>${esc(draft.projectName)}</b>` : ''}</span><button type="button" id="cancel-todo-draft">Clear link</button></div>`
        : '';
      return `<form id="new-task-form">
        ${banner}
        <label>Title<input name="title" required value="${esc(dTitle)}" placeholder="e.g. Build REST endpoint for invoices" /></label>
        <label>Prompt / Description<textarea name="description" required placeholder="Describe what to build, acceptance criteria, and any constraints.">${esc(dDesc)}</textarea></label>
        <label>AI provider
          <select name="agent_kind">
            <option value="auto">Automatic (currently recommends: ${esc(rec)})</option>
            <option value="codex">Codex CLI</option>
            <option value="agy">Antigravity CLI (agy)</option>
          </select>
        </label>
        <label>Initial lane<select name="state">${states}</select></label>
        <label>Priority
          <select name="priority">
            <option value="0" ${dPrio === 0 ? 'selected' : ''}>High</option>
            <option value="1" ${dPrio === 1 ? 'selected' : ''}>Medium</option>
            <option value="2" ${dPrio === 2 ? 'selected' : ''}>Low</option>
          </select>
        </label>
        <label>Depends on (optional)<select name="blocked_by"><option value="">None</option>${opts}</select></label>
        <label>Execution profile
          <select name="profile">
            <option value="simple">Simple: 3 turns, 3 min, Low reasoning</option>
            <option value="standard" selected>Standard (default): 5 turns, 10 min, Medium reasoning</option>
            <option value="complex">Complex: 15 turns, 30 min, High reasoning</option>
          </select>
        </label>
        <button class="p" type="submit">${draft ? 'Send to Board' : 'Create task'}</button>
      </form>`;
    },

    Providers: () => {
      const cards = (state.providers.providers || []).map((p) => {
        const tok = p.tokens || {};
        const rl = p.rate_limits;
        let barsHtml = '<p class="m">Quota: Unavailable (not reported yet)</p>';
        if (rl && Array.isArray(rl.windows) && rl.windows.length) {
          barsHtml = rl.windows.map((w) =>
            bar(`${w.label}${fmtCountdown(w.reset_at)}`, w.remaining_percent)
          ).join('');
        } else if (rl && rl.primary && typeof rl.primary.usedPercent === 'number') {
          barsHtml = bar(`5-hour quota left${fmtCountdown(rl.primary.resetsAt)}`, Math.max(0, 100 - rl.primary.usedPercent));
        }
        const badge = state.providers.recommended_auto_provider === p.id ? ' · Auto pick' : '';
        return box(
          `${p.name}${badge}`,
          row('Connection', esc(p.auth_status || 'Unavailable'))
            + row('Model', esc(p.model || 'Unavailable'))
            + row('Active sessions', String(p.active_sessions ?? 0))
            + row('Tokens (today / week / total)', `${fmtNum(tok.today)} / ${fmtNum(tok.this_week)} / ${fmtNum(tok.total)}`)
            + '<br>' + barsHtml
        );
      }).join('');
      const tg = state.telegram || {};
      const tgCard = box(
        'Telegram Remote Control',
        row('Status', tg.connected ? '<span class="ok">Connected</span>' : esc(tg.enabled ? 'Disconnected' : 'Not configured'))
          + row('Last successful poll', esc(tg.last_successful_poll_at || 'Unavailable'))
          + row('Last notification', esc(tg.last_notification_at || 'None yet'))
          + (tg.last_error ? row('Last error', `<span class="d">${esc(tg.last_error)}</span>`) : '')
      );
      return `<div class="g">${cards}${tgCard}</div>`;
    },

    History: () => {
      const s = state.stats || { totals: {}, cycle: {}, by_day: [] };
      const totals = s.totals || {};
      const runRows = (state.runs || []).slice(0, 25).map((r) => {
        const start = r.started_at ? Date.parse(r.started_at) : NaN;
        const end = r.completed_at ? Date.parse(r.completed_at) : NaN;
        const dur = Number.isFinite(start) && Number.isFinite(end) ? fmtDur((end - start) / 1000) : '—';
        const tok = r.total_tokens && r.total_tokens > 0 ? fmtNum(r.total_tokens) : 'Unavailable';
        return [
          `<code>${esc(r.identifier)}</code>`,
          esc(r.agent_kind || '—'),
          esc(r.status || '—'),
          dur,
          tok,
        ];
      });
      return `<div class="g">
        ${box('Totals (last 7 days)', row('Tickets completed', String(totals.done ?? 0)) + row('Runs', String(totals.runs ?? 0)) + row('Turns', String(totals.turns ?? 0)) + row('Total tokens', fmtNum(totals.total)))}
        ${box('Average cycle time', row('Avg duration', fmtDur(s.cycle && s.cycle.avg_seconds)) + row('Active running', String(state.liveState.counts?.running ?? 0)) + row('Retrying', String(state.liveState.counts?.retrying ?? 0)))}
      </div>${box('Recent runs', runRows.length ? table(['Task', 'Provider', 'Status', 'Duration', 'Tokens'], runRows) : '<p class="m">No runs recorded yet.</p>')}`;
    },

    Settings: () => {
      const h = state.health || {};
      return `<div class="g">
        ${box('Appearance', '<label>Theme<select id="theme"><option value="system">System</option><option value="light">Light</option><option value="dark">Dark</option></select></label>')}
        ${box('Orchestrator Configuration', row('Version', esc(h.version || '—')) + row('Workflow', esc(h.workflow_path || '—')) + row('Status', esc(h.status || '—')) + row('Max concurrency', '1') + row('Sandbox', 'workspace-write (network enabled for deps)') + row('Push on Done', 'Disabled (local only)'))}
        ${box('Execution Profiles (ceilings, not targets)', table(['Profile', 'Max turns', 'Timeout', 'Reasoning'], Object.values(PROFILES).map((p) => [p.label, String(p.turns), `${p.mins} min`, p.effort])))}
      </div>`;
    },
  };

  let boardMarkup = '';
  let boardQuery = '';
  function filterTickets() {
    const term = boardQuery.trim().toLowerCase();
    let total = 0;
    for (const lane of document.querySelectorAll('.stage')) {
      let count = 0;
      for (const ticket of lane.querySelectorAll('.task-line')) {
        ticket.hidden = !ticket.textContent.toLowerCase().includes(term);
        if (!ticket.hidden) count++;
      }
      lane.querySelector('small').textContent = count;
      total += count;
    }
    $('#board-count').textContent = total + (total === 1 ? ' ticket' : ' tickets');
  }
  document.addEventListener('input', event => {
    if (event.target.id !== 'board-query') return;
    boardQuery = event.target.value;
    filterTickets();
  });

  function render() {
    const nav = $('#nav');
    nav.innerHTML =
      `<button type="button" id="collapse-nav" aria-label="Collapse sidebar"><b>≡</b><span>Symphony</span></button>` +
      pages.map((p, i) => `<button type="button" class="${p === state.page ? 'on' : ''}" data-page="${p}" title="${p}">${icons[i]}<span>${p}</span></button>`).join('');
    $('#h').textContent = state.page === 'Overview' ? 'Workspace overview' : state.page;
    $('#new-task-btn').hidden = state.page === 'New Task';
    $('#ids').innerHTML = state.board.issues.map((i) => `<option value="${esc(i.identifier)}">${esc(i.title)}</option>`).join('');
    const view = $('#v');
    const changedPage = view.dataset.page !== state.page;
    if (state.page === 'Board') {
      const markup = Views.Board();
      if (changedPage || markup !== boardMarkup) {
        const scroll = $('.lane-strip')?.scrollLeft || 0;
        const searchFocused = document.activeElement.id === 'board-query';
        view.innerHTML = markup;
        boardMarkup = markup;
        if ($('#board-query')) {
          $('#board-query').value = boardQuery;
          filterTickets();
          $('.lane-strip').scrollLeft = scroll;
          if (searchFocused) $('#board-query').focus();
        }
      }
    } else if (changedPage || state.page !== 'New Task') {
      const active = document.activeElement;
      const skipTodoPollRender =
        state.page === 'To-Do' &&
        !changedPage &&
        active &&
        view.contains(active) &&
        active.matches('input:not([type=checkbox]):not([type=radio]),textarea,select');
      if (!skipTodoPollRender) view.innerHTML = Views[state.page]();
    }
    view.dataset.page = state.page;
    if (changedPage) {
      view.scrollTop = 0;
      if (!matchMedia('(prefers-reduced-motion: reduce)').matches)
        view.animate([{opacity: 0, transform: 'translateY(4px)'}, {opacity: 1, transform: 'none'}], {duration: 220, easing: 'ease-out'});
    }
    if ($('#theme')) $('#theme').value = document.documentElement.dataset.theme || 'system';
  }

  function closeSide() {
    state.openId = null;
    state.openTodoId = null;
    $('#side').classList.remove('open');
  }

  function startSendToBoard(todoId) {
    const item = (state.todos.items || []).find((i) => i.todo_id === todoId);
    if (!item) return;
    if (item.linked_issue_id) {
      openDetail(item.linked_issue_id);
      return;
    }
    const proj = item.project_id
      ? (state.todos.projects || []).find((p) => p.project_id === item.project_id)
      : null;
    const parts = [];
    if (proj) {
      parts.push(`Project: ${proj.name}${proj.description ? ` — ${proj.description}` : ''}`);
    }
    if (item.description && item.description.trim()) {
      parts.push(item.description.trim());
    }
    if (item.execution_instructions && item.execution_instructions.trim()) {
      parts.push(`## Execution Instructions\n${item.execution_instructions.trim()}`);
    }
    const subs = item.subtasks || [];
    if (subs.length) {
      parts.push(
        `## Checklist\n` + subs.map((s) => `- [${s.completed ? 'x' : ' '}] ${s.title}`).join('\n')
      );
    }
    state.todoDraft = {
      todo_id: item.todo_id,
      title: item.title,
      description: parts.join('\n\n'),
      priority: item.priority ?? 1,
      projectName: proj ? proj.name : '',
      idempotency_key: `todo-send-${item.todo_id}-${Date.now()}`,
    };
    state.page = 'New Task';
    closeSide();
    render();
  }

  function openTodoDetail(todoId) {
    const item = (state.todos.items || []).find((i) => i.todo_id === todoId);
    if (!item) return;
    state.openId = null;
    state.openTodoId = todoId;
    const side = $('#side');
    side.classList.add('open');
    const projects = state.todos.projects || [];
    const projOpts = `<option value="">Standalone</option>` + projects.map((p) => `<option value="${esc(p.project_id)}" ${item.project_id === p.project_id ? 'selected' : ''}>${esc(p.name)}</option>`).join('');
    const subs = item.subtasks || [];
    const subRows = subs.length
      ? subs.map((s) => `<div class="subtask-row${s.completed ? ' done' : ''}">
          <input type="checkbox" class="todo-check" data-sub-toggle="${esc(s.subtask_id)}" data-todo-id="${esc(todoId)}" ${s.completed ? 'checked' : ''} />
          <span>${esc(s.title)}</span>
          <button type="button" class="d" data-sub-del="${esc(s.subtask_id)}" data-todo-id="${esc(todoId)}">×</button>
        </div>`).join('')
      : '<p class="m">No subtasks yet.</p>';

    const linkBar = item.linked_issue_id
      ? `<div class="actions">
          <span class="todo-pill ${execStatusClass(item.execution_status)}"><code>${esc(item.linked_issue_id)}</code> · ${esc(item.execution_status)}</span>
          <button type="button" class="p" data-open-issue="${esc(item.linked_issue_id)}">View Kanban task</button>
          ${item.execution_status === 'Failed' ? `<button type="button" data-retry-issue="${esc(item.linked_issue_id)}" data-todo-id="${esc(todoId)}">Retry on Board</button>` : ''}
        </div>`
      : `<div class="actions">
          <span class="todo-pill personal">Personal To-Do</span>
          ${!item.completed ? `<button type="button" class="p" data-send-board="${esc(todoId)}">Send to Board</button>` : ''}
        </div>`;

    side.innerHTML = `
      <button type="button" id="close-side">Close</button>
      <h2>${esc(item.title)}</h2>
      ${linkBar}
      <form id="todo-detail-form" data-todo-id="${esc(todoId)}" style="grid-template-columns:1fr;margin-top:.75rem">
        <label>Title<input name="title" required value="${esc(item.title)}" /></label>
        <label>Description<textarea name="description" style="min-height:4.5rem" placeholder="Notes or context…">${esc(item.description || '')}</textarea></label>
        <label>Execution instructions<textarea name="execution_instructions" style="min-height:4.5rem" placeholder="Instructions transferred when sent to Kanban Board…">${esc(item.execution_instructions || '')}</textarea></label>
        <label>Project<select name="project_id">${projOpts}</select></label>
        <label>Priority<select name="priority">
          <option value="0" ${item.priority === 0 ? 'selected' : ''}>High</option>
          <option value="1" ${item.priority === 1 ? 'selected' : ''}>Medium</option>
          <option value="2" ${item.priority === 2 ? 'selected' : ''}>Low</option>
        </select></label>
        <label>Due date<input type="date" name="due_date" value="${esc(item.due_date || '')}" /></label>
        <button type="submit" class="p">Save changes</button>
      </form>
      <h2>Subtasks (${subs.filter((s) => s.completed).length}/${subs.length})</h2>
      <div class="subtask-list">${subRows}</div>
      <form id="subtask-add-form" data-todo-id="${esc(todoId)}" class="subtask-add">
        <input name="title" required placeholder="Add subtask (Enter)…" />
        <button type="submit">Add</button>
      </form>
    `;
  }

  async function openDetail(id) {
    state.openId = id;
    const side = $('#side');
    side.classList.add('open');
    side.innerHTML = '<p class="m">Loading…</p>';
    try {
      const d = await apiJson(`/api/v1/issues/${encodeURIComponent(id)}`);
      const pfKey = profileOf(d);
      const pf = PROFILES[pfKey] || PROFILES.standard;
      const stLower = String(d.state || '').toLowerCase();
      const acts = [];
      if (stLower === 'human review') {
        acts.push(`<button class="p" data-act="approve" data-id="${esc(id)}">Approve &amp; ship</button>`);
        acts.push(`<button data-act="changes" data-id="${esc(id)}">Request changes</button>`);
      }
      if (stLower === 'in progress') {
        acts.push(`<button class="d" data-act="pause" data-id="${esc(id)}">Pause</button>`);
      }
      if (stLower === 'blocked' || stLower === 'failed' || (d.live && d.live.paused)) {
        acts.push(`<button class="p" data-act="resume" data-id="${esc(id)}">Resume</button>`);
      }
      acts.push(`<button data-act="restore" data-id="${esc(id)}">Restore workspace</button>`);

      const runsForTask = (state.runs || []).filter((r) => r.identifier === id);
      const lastRun = runsForTask[0] || null;
      const tokText = lastRun && lastRun.total_tokens > 0 ? fmtNum(lastRun.total_tokens) : 'Unavailable';

      side.innerHTML = `
        <button type="button" id="close-side">Close</button>
        <h2><code>${esc(d.identifier)}</code> ${esc(d.title)}</h2>
        <p>${dot(d.state)}${esc(d.state)} · ${esc(d.agent_kind || 'default')} · ${esc(pf.label)} profile</p>
        <div class="actions">${acts.join('')}</div>
        <h2>Description</h2>
        <pre>${esc(d.description || 'No description.')}</pre>
        <h2>Budget &amp; Telemetry</h2>
        ${row('Profile ceiling', `${pf.turns} turns / ${pf.mins} min / ${pf.effort}`)}
        ${row('Last run status', esc(lastRun ? lastRun.status : 'Not started'))}
        ${row('Tokens', tokText)}
        <h2>Workspace &amp; Artifacts</h2>
        ${row('Workspace path', `~/symphony_workspaces/personal/${esc(d.identifier)}`)}
        ${row('Git branch', `symphony/${esc(d.identifier)}`)}
        ${lastRun && lastRun.commit_sha ? row('Commit', esc(lastRun.commit_sha.slice(0, 8))) : ''}
        ${lastRun && lastRun.failure_message ? `<h2>Last Error</h2><pre class="d">${esc(lastRun.failure_message)}</pre>` : ''}
      `;
    } catch (err) {
      side.innerHTML = `<button type="button" id="close-side">Close</button><p class="d">${esc(err.message)}</p>`;
    }
  }

  document.addEventListener('click', async (e) => {
    const navBtn = e.target.closest('#nav button[data-page]');
    if (navBtn) {
      state.page = navBtn.dataset.page;
      closeSide();
      render();
      return;
    }
    if (e.target.closest('#collapse-nav')) {
      $('#nav').classList.toggle('c');
      return;
    }
    if (e.target.closest('#new-task-btn')) {
      state.todoDraft = null;
      state.page = 'New Task';
      closeSide();
      render();
      return;
    }
    if (e.target.closest('#cancel-todo-draft')) {
      state.todoDraft = null;
      render();
      return;
    }
    if (e.target.closest('#todo-retry-load')) {
      state.todos.loading = true;
      state.todos.error = null;
      render();
      await loadTodosOnly();
      render();
      return;
    }
    const todoViewBtn = e.target.closest('button[data-todo-view]');
    if (todoViewBtn) {
      state.todoView = todoViewBtn.dataset.todoView;
      render();
      return;
    }
    if (e.target.closest('#todo-new-proj-btn') || e.target.closest('#todo-cancel-proj')) {
      state.showNewProjectForm = !state.showNewProjectForm;
      render();
      return;
    }
    const toggleProjBtn = e.target.closest('button[data-toggle-proj]');
    if (toggleProjBtn) {
      const pid = toggleProjBtn.dataset.toggleProj;
      const proj = (state.todos.projects || []).find((p) => p.project_id === pid);
      if (proj) {
        await apiJson(`/api/v1/todos/projects/${encodeURIComponent(pid)}`, {
          method: 'PATCH',
          body: JSON.stringify({ collapsed: !proj.collapsed }),
        }).catch((err) => toast(err.message));
        await loadTodosOnly();
        render();
      }
      return;
    }
    const editProjBtn = e.target.closest('button[data-edit-proj]');
    if (editProjBtn) {
      state.editingProjectId = editProjBtn.dataset.editProj;
      render();
      return;
    }
    if (e.target.closest('button[data-cancel-edit-proj]')) {
      state.editingProjectId = null;
      render();
      return;
    }
    const delProjBtn = e.target.closest('button[data-delete-proj]');
    if (delProjBtn) {
      const pid = delProjBtn.dataset.deleteProj;
      try {
        await apiJson(`/api/v1/todos/projects/${encodeURIComponent(pid)}`, { method: 'DELETE' });
        toast('Project deleted (tasks kept as standalone)');
        await loadTodosOnly();
        render();
      } catch (err) {
        toast(`Delete failed: ${err.message}`);
      }
      return;
    }
    const openIssueBtn = e.target.closest('[data-open-issue]');
    if (openIssueBtn) {
      state.openTodoId = null;
      openDetail(openIssueBtn.dataset.openIssue);
      return;
    }
    const sendBoardBtn = e.target.closest('[data-send-board]');
    if (sendBoardBtn) {
      startSendToBoard(sendBoardBtn.dataset.sendBoard);
      return;
    }
    const retryIssueBtn = e.target.closest('[data-retry-issue]');
    if (retryIssueBtn) {
      const issueId = retryIssueBtn.dataset.retryIssue;
      retryIssueBtn.disabled = true;
      try {
        await apiJson(`/api/v1/${encodeURIComponent(issueId)}/resume`, { method: 'POST' }).catch(async () => {
          const fallbackState = state.board.columns[0] || 'Todo';
          await apiJson(`/api/v1/issues/${encodeURIComponent(issueId)}`, {
            method: 'PATCH',
            body: JSON.stringify({ state: fallbackState }),
          });
        });
        await apiJson('/api/v1/refresh', { method: 'POST' }).catch(() => {});
        toast(`Retrying ${issueId}`);
        await loadAll();
      } catch (err) {
        toast(`Retry failed: ${err.message}`);
        retryIssueBtn.disabled = false;
      }
      return;
    }
    const openTodoBtn = e.target.closest('[data-open-todo]');
    if (openTodoBtn) {
      openTodoDetail(openTodoBtn.dataset.openTodo);
      return;
    }
    const delTodoBtn = e.target.closest('[data-delete-todo]');
    if (delTodoBtn) {
      const tid = delTodoBtn.dataset.deleteTodo;
      try {
        await apiJson(`/api/v1/todos/${encodeURIComponent(tid)}`, { method: 'DELETE' });
        if (state.openTodoId === tid) closeSide();
        toast('To-Do deleted');
        await loadTodosOnly();
        render();
      } catch (err) {
        toast(`Delete failed: ${err.message}`);
      }
      return;
    }
    const subDelBtn = e.target.closest('[data-sub-del]');
    if (subDelBtn) {
      const tid = subDelBtn.dataset.todoId;
      const sid = subDelBtn.dataset.subDel;
      try {
        await apiJson(`/api/v1/todos/${encodeURIComponent(tid)}/subtasks/${encodeURIComponent(sid)}`, { method: 'DELETE' });
        await loadTodosOnly();
        render();
        openTodoDetail(tid);
      } catch (err) {
        toast(`Delete subtask failed: ${err.message}`);
      }
      return;
    }
    const todoMain = e.target.closest('.todo-main');
    if (todoMain) {
      const linked = todoMain.dataset.linkedIssue;
      if (linked) openDetail(linked);
      else openTodoDetail(todoMain.dataset.todoClick);
      return;
    }
    if (e.target.closest('#close-side')) {
      closeSide();
      return;
    }
    const card = e.target.closest('.card, .run');
    if (card && card.dataset.id) {
      openDetail(card.dataset.id);
      return;
    }
    const actBtn = e.target.closest('#side button[data-act]');
    if (actBtn) {
      const id = actBtn.dataset.id;
      const act = actBtn.dataset.act;
      actBtn.disabled = true;
      try {
        if (act === 'approve') {
          await apiJson(`/api/v1/${encodeURIComponent(id)}/confirm-done`, { method: 'POST' });
          toast(`Approved ${id}`);
        } else if (act === 'changes') {
          await apiJson(`/api/v1/issues/${encodeURIComponent(id)}`, { method: 'PATCH', body: JSON.stringify({ state: 'In Progress' }) });
          toast(`Moved ${id} back to In Progress`);
        } else if (act === 'pause') {
          await apiJson(`/api/v1/${encodeURIComponent(id)}/pause`, { method: 'POST', body: JSON.stringify({ reason: 'Paused by operator' }) });
          toast(`Paused ${id}`);
        } else if (act === 'resume') {
          await apiJson(`/api/v1/${encodeURIComponent(id)}/resume`, { method: 'POST' });
          await apiJson('/api/v1/refresh', { method: 'POST' });
          toast(`Resumed ${id}`);
        } else if (act === 'restore') {
          const r = await apiJson(`/api/v1/${encodeURIComponent(id)}/restore-workspace`, { method: 'POST' });
          toast(r.restored ? `Restored workspace for ${id}` : `Workspace already present for ${id}`);
        }
        await loadAll();
      } catch (err) {
        toast(`Action failed: ${err.message}`);
        actBtn.disabled = false;
      }
    }
  });

  document.addEventListener('input', (event) => {
    if (event.target.id === 'todo-query') {
      state.todoQuery = event.target.value;
      const pos = event.target.selectionStart;
      render();
      const inp = $('#todo-query');
      if (inp) {
        inp.focus();
        if (typeof pos === 'number') inp.setSelectionRange(pos, pos);
      }
    }
  });

  document.addEventListener('submit', async (e) => {
    if (e.target.id === 'todo-new-project-form') {
      e.preventDefault();
      const fd = new FormData(e.target);
      try {
        await apiJson('/api/v1/todos/projects', {
          method: 'POST',
          body: JSON.stringify({
            name: String(fd.get('name') || '').trim(),
            description: String(fd.get('description') || '').trim(),
          }),
        });
        state.showNewProjectForm = false;
        toast('Project created');
        await loadTodosOnly();
        render();
      } catch (err) {
        toast(`Create project failed: ${err.message}`);
      }
      return;
    }
    const editProjForm = e.target.closest('form[data-edit-project-form]');
    if (editProjForm) {
      e.preventDefault();
      const pid = editProjForm.dataset.editProjectForm;
      const fd = new FormData(editProjForm);
      try {
        await apiJson(`/api/v1/todos/projects/${encodeURIComponent(pid)}`, {
          method: 'PATCH',
          body: JSON.stringify({
            name: String(fd.get('name') || '').trim(),
            description: String(fd.get('description') || '').trim(),
          }),
        });
        state.editingProjectId = null;
        toast('Project updated');
        await loadTodosOnly();
        render();
      } catch (err) {
        toast(`Update failed: ${err.message}`);
      }
      return;
    }
    if (e.target.id === 'todo-quick-form') {
      e.preventDefault();
      const fd = new FormData(e.target);
      const title = String(fd.get('title') || '').trim();
      if (!title) return;
      try {
        await apiJson('/api/v1/todos', {
          method: 'POST',
          body: JSON.stringify({
            title,
            project_id: String(fd.get('project_id') || '') || null,
            priority: Number(fd.get('priority') || 1),
            due_date: String(fd.get('due_date') || '') || null,
          }),
        });
        toast('To-Do added');
        await loadTodosOnly();
        render();
        $('#todo-quick-title')?.focus();
      } catch (err) {
        toast(`Add failed: ${err.message}`);
      }
      return;
    }
    const projQuickForm = e.target.closest('form[data-proj-quick-form]');
    if (projQuickForm) {
      e.preventDefault();
      const pid = projQuickForm.dataset.projQuickForm;
      const fd = new FormData(projQuickForm);
      const title = String(fd.get('title') || '').trim();
      if (!title) return;
      try {
        await apiJson('/api/v1/todos', {
          method: 'POST',
          body: JSON.stringify({ title, project_id: pid, due_date: todayIsoDate() }),
        });
        toast('To-Do added');
        await loadTodosOnly();
        render();
        document.querySelector(`form[data-proj-quick-form="${CSS.escape(pid)}"] input`)?.focus();
      } catch (err) {
        toast(`Add failed: ${err.message}`);
      }
      return;
    }
    if (e.target.id === 'todo-detail-form') {
      e.preventDefault();
      const tid = e.target.dataset.todoId;
      const fd = new FormData(e.target);
      try {
        await apiJson(`/api/v1/todos/${encodeURIComponent(tid)}`, {
          method: 'PATCH',
          body: JSON.stringify({
            title: String(fd.get('title') || '').trim(),
            description: String(fd.get('description') || ''),
            execution_instructions: String(fd.get('execution_instructions') || ''),
            project_id: String(fd.get('project_id') || '') || null,
            priority: Number(fd.get('priority') || 1),
            due_date: String(fd.get('due_date') || '') || null,
          }),
        });
        toast('Saved');
        await loadTodosOnly();
        render();
        openTodoDetail(tid);
      } catch (err) {
        toast(`Save failed: ${err.message}`);
      }
      return;
    }
    if (e.target.id === 'subtask-add-form') {
      e.preventDefault();
      const tid = e.target.dataset.todoId;
      const fd = new FormData(e.target);
      const title = String(fd.get('title') || '').trim();
      if (!title) return;
      try {
        await apiJson(`/api/v1/todos/${encodeURIComponent(tid)}/subtasks`, {
          method: 'POST',
          body: JSON.stringify({ title }),
        });
        await loadTodosOnly();
        render();
        openTodoDetail(tid);
        $('#subtask-add-form input[name="title"]')?.focus();
      } catch (err) {
        toast(`Add subtask failed: ${err.message}`);
      }
      return;
    }
    if (e.target.id !== 'new-task-form') return;
    e.preventDefault();
    const submitBtn = e.target.querySelector('button[type="submit"]');
    if (submitBtn) submitBtn.disabled = true;
    const fd = new FormData(e.target);
    let agentKind = String(fd.get('agent_kind') || 'codex');
    if (agentKind === 'auto') {
      agentKind = state.providers.recommended_auto_provider || 'codex';
    }
    const dep = String(fd.get('blocked_by') || '').trim();
    const payload = {
      title: String(fd.get('title') || '').trim(),
      description: String(fd.get('description') || ''),
      state: String(fd.get('state') || 'In Progress'),
      priority: Number(fd.get('priority') || 1),
      agent_kind: agentKind,
      labels: [`profile:${String(fd.get('profile') || 'standard')}`],
      blocked_by: dep ? [dep] : [],
    };
    try {
      if (state.todoDraft && state.todoDraft.todo_id) {
        payload.idempotency_key = state.todoDraft.idempotency_key;
        const res = await apiJson(
          `/api/v1/todos/${encodeURIComponent(state.todoDraft.todo_id)}/send-to-board`,
          { method: 'POST', body: JSON.stringify(payload) }
        );
        state.todoDraft = null;
        toast(`Sent to Board as ${res.issue.identifier}`);
        state.page = 'To-Do';
      } else {
        const created = await apiJson('/api/v1/issues', { method: 'POST', body: JSON.stringify(payload) });
        toast(`Created ${created.identifier}`);
        state.page = 'Board';
      }
      await loadAll();
    } catch (err) {
      toast(`Create failed: ${err.message}`);
      if (submitBtn) submitBtn.disabled = false;
    }
  });

  $('#v').ondragstart = (e) => {
    const c = e.target.closest('.card');
    if (c) {
      e.dataTransfer.setData('text/plain', c.dataset.id);
      return;
    }
    const t = e.target.closest('.todo-item');
    if (t) {
      e.dataTransfer.setData('application/x-symphony-todo', t.dataset.todoId);
    }
  };
  $('#v').ondragover = (e) => {
    const col = e.target.closest('.col');
    if (col) {
      e.preventDefault();
      col.classList.add('over');
      return;
    }
    const todoList = e.target.closest('.todo-list');
    if (todoList) {
      e.preventDefault();
      todoList.classList.add('over');
    }
  };
  $('#v').ondragleave = (e) => {
    e.target.closest('.col')?.classList.remove('over');
    e.target.closest('.todo-list')?.classList.remove('over');
  };
  $('#v').ondrop = async (e) => {
    const todoId = e.dataTransfer.getData('application/x-symphony-todo');
    const todoList = e.target.closest('.todo-list');
    if (todoId && todoList) {
      e.preventDefault();
      todoList.classList.remove('over');
      const targetProj = todoList.dataset.dropProject || null;
      const targetItem = e.target.closest('.todo-item');
      const ids = Array.from(todoList.querySelectorAll('.todo-item'))
        .map((el) => el.dataset.todoId)
        .filter((id) => id && id !== todoId);
      if (targetItem && targetItem.dataset.todoId !== todoId) {
        const idx = ids.indexOf(targetItem.dataset.todoId);
        if (idx >= 0) ids.splice(idx, 0, todoId);
        else ids.push(todoId);
      } else {
        ids.push(todoId);
      }
      try {
        await apiJson('/api/v1/todos/reorder', {
          method: 'POST',
          body: JSON.stringify({ ordered_ids: ids, project_id: targetProj }),
        });
        await loadTodosOnly();
        render();
      } catch (err) {
        toast(`Reorder failed: ${err.message}`);
      }
      return;
    }
    e.preventDefault();
    const col = e.target.closest('.col');
    if (!col) return;
    col.classList.remove('over');
    const id = e.dataTransfer.getData('text/plain');
    if (!id) return;
    try {
      await apiJson(`/api/v1/issues/${encodeURIComponent(id)}`, {
        method: 'PATCH',
        body: JSON.stringify({ state: col.dataset.c }),
      });
      toast(`Moved ${id} → ${col.dataset.c}`);
      await loadAll();
    } catch (err) {
      toast(`Move failed: ${err.message}`);
    }
  };

  document.addEventListener('change', async (event) => {
    if (event.target.id === 'todo-prio-filter') {
      state.todoPriorityFilter = event.target.value;
      render();
      return;
    }
    const todoToggle = event.target.closest('input[data-todo-toggle]');
    if (todoToggle) {
      const tid = todoToggle.dataset.todoToggle;
      try {
        await apiJson(`/api/v1/todos/${encodeURIComponent(tid)}`, {
          method: 'PATCH',
          body: JSON.stringify({ completed: todoToggle.checked }),
        });
        await loadTodosOnly();
        render();
      } catch (err) {
        toast(`Update failed: ${err.message}`);
        todoToggle.checked = !todoToggle.checked;
      }
      return;
    }
    const subToggle = event.target.closest('input[data-sub-toggle]');
    if (subToggle) {
      const tid = subToggle.dataset.todoId;
      const sid = subToggle.dataset.subToggle;
      try {
        await apiJson(`/api/v1/todos/${encodeURIComponent(tid)}/subtasks/${encodeURIComponent(sid)}`, {
          method: 'PATCH',
          body: JSON.stringify({ completed: subToggle.checked }),
        });
        await loadTodosOnly();
        render();
        openTodoDetail(tid);
      } catch (err) {
        toast(`Update failed: ${err.message}`);
        subToggle.checked = !subToggle.checked;
      }
      return;
    }
    if (event.target.id === 'empty-stages') {
      state.showEmptyStages = event.target.checked;
      render();
      $('#empty-stages').focus();
      return;
    }
    if (event.target.id !== 'theme') return;
    document.documentElement.dataset.theme = event.target.value;
    try { localStorage.setItem('symphony.theme', event.target.value); } catch (_) {}
  });
  $('#refresh-btn').onclick = async () => {
    await apiJson('/api/v1/refresh', { method: 'POST' }).catch(() => {});
    await loadAll();
    toast('Refreshed');
  };
  $('#pause').onclick = async () => {
    const running = state.liveState.running || [];
    for (const r of running) {
      await apiJson(`/api/v1/${encodeURIComponent(r.issue_identifier)}/pause`, { method: 'POST', body: JSON.stringify({ reason: 'Paused via header' }) }).catch(() => {});
    }
    toast(running.length ? `Paused ${running.length} active worker(s)` : 'No active workers to pause');
    await loadAll();
  };
  $('#stop').onclick = async () => {
    const b = $('#stop');
    if (b.textContent !== 'Confirm stop') {
      b.textContent = 'Confirm stop';
      setTimeout(() => { if (b.textContent === 'Confirm stop') b.textContent = 'Stop all agents'; }, 4000);
      return;
    }
    b.textContent = 'Stop all agents';
    const running = state.liveState.running || [];
    for (const r of running) {
      await apiJson(`/api/v1/${encodeURIComponent(r.issue_identifier)}/pause`, { method: 'POST', body: JSON.stringify({ reason: 'Emergency stop all' }) }).catch(() => {});
    }
    toast(`Stopped ${running.length} worker(s)`);
    await loadAll();
  };
  $('#q').onchange = (e) => {
    const id = e.target.value.trim();
    if (id && state.board.issues.some((i) => i.identifier === id)) {
      openDetail(id);
      e.target.value = '';
    }
  };
  document.addEventListener('keydown', (e) => {
    if (e.isComposing || e.keyCode === 229) return;
    if (e.key === 'Enter' && e.target.matches('.run')) e.target.click();
    if (e.key === 'Escape') {
      closeSide();
      const controls = document.querySelector('.controls[open]');
      if (controls) {
        controls.open = false;
        controls.querySelector('summary').focus();
      }
    }
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
      e.preventDefault();
      $('#q').focus();
    }
  });

  try {
    document.documentElement.dataset.theme = localStorage.getItem('symphony.theme') || 'system';
  } catch (_) {}

  loadAll();
  setInterval(loadAll, 5000);
})();
