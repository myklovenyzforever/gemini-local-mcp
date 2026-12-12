const hudTitle = document.title;
const hudToken = document.querySelector('meta[name="hud-token"]').content;
const store = {
  conversations: [],
  items: [],
  jobs: [],
  settings: { tool_profile: 'all', desktop_enabled: false, active_workspace: null, science_available: false },
  dock: { docked: false, magnetic_follow: false, auto_companion: true, preset: 'left_75', ratio: .75, gemini_side: 'left' },
  dockBusy: false,
  composers: new Map(),
  progress_by_conv: {},
  progress: { focus: '', steps: [], conv_id: null, updated_at: null },
  checkpoints: [],
  artifacts: [],
  plans: [],
  browser: [],
  subagents: [],
  inspectorOpen: window.innerWidth >= 1080,
  inspectorTab: 'artifacts',
  selectedArtifactId: null,
  selectedCheckpointId: null,
  checkpointDetail: null,
  diffMode: window.localStorage?.getItem('hud-diff-mode') || (window.innerWidth <= 520 ? 'unified' : 'side'),
  selectedConvId: '__auto_follow__',
  filter: 'all',
  notifications: false,
  badgeCount: 0,
  routing: { mode: 'auto', target_conv_id: null, force_next_new: false, hide_verify: true },
  online: false,
  state_rev: -1,
  instance_id: null,
  views: new Set(),
};

function fmtMs(ms) {
  if (ms == null) return '';
  return ms < 1000 ? `${ms}ms` : `${(ms / 1000).toFixed(1)}s`;
}

function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

const privacyRules = JSON.parse(document.querySelector('meta[name="hud-redaction"]')?.content || '[]')
  .map(pattern => new RegExp(pattern, 'gim'));
function redact(value) {
  let text = String(value ?? '');
  for (const rule of privacyRules) text = text.replace(rule, '$1[已隐藏]');
  return text;
}

function setMarkup(el, value) {
  if (el._markup !== value) {
    el.innerHTML = value;
    el._markup = value;
  }
}

function setText(el, value) {
  const text = String(value ?? '');
  if (el.textContent !== text) el.textContent = text;
}

// Keep unchanged nodes attached. Inputs and open details retain native browser state.
function syncKeyed(parent, rows, keyOf, create, update) {
  const nodes = parent._nodes ??= new Map();
  const keep = new Set(rows.map(keyOf));
  for (const [key, node] of nodes) {
    if (!keep.has(key)) { node.remove(); nodes.delete(key); }
  }
  let cursor = parent.firstElementChild;
  for (const row of rows) {
    const key = keyOf(row);
    let node = nodes.get(key);
    if (!node) { node = create(row); nodes.set(key, node); }
    if (node !== cursor) {
      if (node.parentNode === parent && parent.moveBefore) parent.moveBefore(node, cursor);
      else parent.insertBefore(node, cursor);
    }
    update(node, row);
    cursor = node.nextElementSibling;
  }
}

function composerFor(convId) {
  if (!convId) return null;
  if (!store.composers.has(convId)) store.composers.set(convId, { promptClips: [], promptNote: '', planId: null });
  return store.composers.get(convId);
}

function composedText(draft) {
  if (!draft) return '';
  const snippets = draft.promptClips.map(clip => [
    '### ' + clip.label.replace(/[\r\n]+/g, ' '), '来源对话 · ' + clip.source, clip.detail,
    clip.text && clip.text.split('\n').map(line => '    ' + line).join('\n'),
  ].filter(Boolean).join('\n\n'));
  return redact([draft.promptNote.trim() || (snippets.length ? '请参考以下工作区上下文。' : ''), ...snippets].filter(Boolean).join('\n\n'));
}

function mergeComposers(source, target) {
  const old = store.composers.get(source);
  if (!old) return;
  const dest = composerFor(target);
  dest.promptClips.push(...old.promptClips);
  dest.promptNote = [dest.promptNote, old.promptNote].filter(Boolean).join('\n');
  dest.planId ||= old.planId;
  store.composers.delete(source);
}

const progressLabels = {pending: '待办', in_progress: '进行中', done: '完成', skipped: '跳过', failed: '失败'};
const UI_ICONS = {
  file: '<path d="M6 3h8l4 4v14H6zM14 3v5h5"/>',
  refresh: '<path d="M20 8a8 8 0 1 0 0 8m0-13v5h-5"/>',
  clip: '<path d="m9 15 7-7a3 3 0 0 0-4-4l-8 8a5 5 0 0 0 7 7l8-8"/>',
  more: '<path d="M5 12h.1m6.9 0h.1m6.9 0h.1" stroke-width="3.6"/>',
  up: '<path d="M12 20V4m-6 6 6-6 6 6"/>',
  close: '<path d="m6 6 12 12M6 18 18 6"/>',
  edit: '<path d="m4 16 11-11 4 4L8 20H4Zm9-9 4 4"/>',
  pin: '<path d="m8 4 9 0-2 4 3 5H6l3-5Zm4 9v7"/>',
  trash: '<path d="M4 6h16m-13 0 1 14h8l1-14M9 6V3h6v3"/>',
  pause: '<path d="M8 5v14m8-14v14"/>',
  plus: '<path d="M12 5v14M5 12h14"/>',
  pip: '<rect x="3" y="5" width="18" height="14" rx="2"/><rect x="11" y="11" width="7" height="5" rx="1"/>',
  prefs: '<path d="M4 7h16M4 17h16"/><circle cx="9" cy="7" r="2.5" fill="var(--surface)"/><circle cx="15" cy="17" r="2.5" fill="var(--surface)"/>',
  split: '<rect x="3" y="5" width="18" height="14" rx="2"/><path d="M15 5v14"/>',
  link: '<path d="m10 14 4-4m-6 7-1 1a3 3 0 0 1-4-4l4-4a3 3 0 0 1 4 0m2 4a3 3 0 0 0 4 0l4-4a3 3 0 0 0-4-4l-1 1"/>',
  swap: '<path d="M4 8h15m-4-4 4 4-4 4M20 16H5m4-4-4 4 4 4"/>',
  feed: '<path d="m13 2-8 12h6l-1 8 9-12h-6l1-8Z"/>',
  files: '<path d="M3 7a2 2 0 0 1 2-2h5l2 2h7a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2Z"/>',
  terminal: '<rect x="3" y="5" width="18" height="14" rx="2"/><path d="m7 9 3 3-3 3m6 0h4"/>',
  inspect: '<path d="M5 4h14v16H5zM9 8h6m-6 4h6m-6 4h4"/>',
  route: '<path d="M6 18h3a3 3 0 0 0 3-3V6m-3 3 3-3 3 3m-3 6a3 3 0 0 0 3 3h3"/>',
  shield: '<path d="M12 3 5 6v5c0 4 3 7 7 10 4-3 7-6 7-10V6Z"/>',
  bell: '<path d="M5 17h14l-2-3v-3a5 5 0 0 0-10 0v3Zm5 3h4"/>',
  check: '<path d="M5 12l4 4L19 6"/>',
  browser: '<rect x="3" y="5" width="18" height="14" rx="2"/><path d="M3 9h18m-13 5h5"/>',
  agents: '<circle cx="12" cy="7" r="3"/><path d="M6 19v-2a6 6 0 0 1 12 0v2M3 16h2m14 0h2"/>',
};

function uiIcon(name) {
  return `<svg class="mono-icon" aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round">${UI_ICONS[name]}</svg>`;
}

function formatRatioLabel(pct, side) {
  const left = side === 'right' ? 100 - pct : pct;
  const right = 100 - left;
  const ratios = { 20: '1:4', 25: '1:3', 33: '1:2', 34: '1:2', 50: '1:1', 66: '2:1', 67: '2:1', 75: '3:1', 80: '4:1' };
  return ratios[left] ? `${ratios[left]} · ${left}/${right}` : `左${left}:右${right}`;
}

async function apiPost(path, body = {}) {
  const r = await fetch(path, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-HUD-Token': hudToken },
    body: JSON.stringify(body),
  });
  const result = await r.json();
  if (!r.ok || result.ok !== true) throw new Error(result.error || '操作失败，请刷新后重试。');
  return result;
}

function safeUrl(value) {
  if (!value) return '';
  try {
    const parsed = new URL(value);
    return `${parsed.origin}${parsed.pathname}`;
  } catch {
    return '无效网址';
  }
}

function pathKey(value) {
  return String(value || '').replace(/\\/g, '/').replace(/\/+$/, '').toLowerCase();
}

function artifactForStep(step) {
  if (step.artifact_id) {
    const direct = store.artifacts.find(item => item.artifact_id === step.artifact_id);
    if (direct) return direct;
  }
  const key = pathKey(step.target_path);
  return key ? store.artifacts.find(item => pathKey(item.abs_path) === key || pathKey(item.path) === key) : null;
}

function checkpointForStep(step) {
  if (step.checkpoint_id) {
    const direct = store.checkpoints.find(item => item.checkpoint_id === step.checkpoint_id);
    if (direct) return direct;
  }
  const byCall = store.checkpoints.find(item => String(item.call_id) === String(step.id));
  if (byCall) return byCall;
  return store.checkpoints.find(item => item.conv_id === step.conv_id
    && Number(item.turn_index) === Number(step.turn_index)
    && item.tool_name === step.tool
    && (step.category === 'write' || step.category === 'cmd')) || null;
}

function upsertArtifact(artifact) {
  if (!artifact?.artifact_id) return;
  const index = store.artifacts.findIndex(item => item.artifact_id === artifact.artifact_id);
  if (index < 0) store.artifacts.push(artifact);
  else if (store.artifacts[index].version <= artifact.version) store.artifacts[index] = { ...store.artifacts[index], ...artifact };
}

function applyRuntimeEvent(msg) {
  if (msg.type === 'settings') {
    store.settings = msg.settings || msg.payload?.settings || store.settings;
  } else if (msg.type === 'dock') {
    store.dock = msg.dock || store.dock;
  } else if (msg.type === 'progress') {
    store.progress = msg.progress || store.progress;
    store.progress_by_conv = msg.progress_by_conv || store.progress_by_conv;
  } else if (msg.type === 'checkpoints') {
    store.checkpoints = msg.checkpoints || [];
    if (msg.call_id != null) {
      const item = store.items.find(entry => String(entry.id) === String(msg.call_id));
      if (item && msg.checkpoint_id) item.checkpoint_id = msg.checkpoint_id;
    }
  } else if (msg.type === 'plans') {
    store.plans = msg.plans || [];
  } else if (['artifact', 'artifact_ready', 'artifact_focus'].includes(msg.type)) {
    if (msg.artifacts) store.artifacts = msg.artifacts;
    upsertArtifact(msg.artifact);
    if (msg.type === 'artifact_focus') {
      const artifact = msg.artifact || store.artifacts[0];
      if (artifact?.artifact_id) {
        store.selectedArtifactId = artifact.artifact_id;
        store.inspectorOpen = true;
        store.inspectorTab = 'artifacts';
      }
    }
  } else if (msg.type === 'browser') {
    store.browser = msg.browser || [];
  } else if (msg.type === 'subagents') {
    store.subagents = msg.subagents || [];
    if (msg.subagent?.subagent_id) {
      const index = store.subagents.findIndex(item => item.subagent_id === msg.subagent.subagent_id);
      if (index < 0) store.subagents.push(msg.subagent);
      else store.subagents[index] = { ...store.subagents[index], ...msg.subagent };
    }
  }
}

async function refreshState() {
  const epoch = store.instance_id;
  const response = await fetch('/api/state', {headers: {'X-HUD-Token': hudToken}, cache: 'no-store'});
  if (!response.ok) throw new Error('state refresh failed');
  const state = await response.json();
  if (epoch !== store.instance_id && state.instance_id !== store.instance_id) return;
  if (state.instance_id !== store.instance_id || state.state_rev >= store.state_rev) applyState(state);
  requestRender();
}

function selectConversation(id) {
  if (id !== store.selectedConvId) {
    for (const view of store.views) { view.inlineMode = null; view.editingConv = null; }
    store.selectedConvId = id;
  }
}

function jobIsActive(job) {
  return job.status === 'running' || job.status === 'stopping';
}

function sortJobs(a, b) {
  return Number(jobIsActive(b)) - Number(jobIsActive(a))
    || (b.finished_at ?? b.started_at) - (a.finished_at ?? a.started_at);
}

let audioContext;
function updateTitles() {
  const title = store.badgeCount ? '(' + store.badgeCount + ') ' + hudTitle : hudTitle;
  for (const view of store.views) view.doc.title = view.isPip ? '工作台置顶小窗' : title;
}

function clearNotifications() {
  if (!store.badgeCount) return;
  store.badgeCount = 0;
  updateTitles();
}

function toggleNotifications() {
  store.notifications = !store.notifications;
  if (!store.notifications) {
    clearNotifications();
    for (const timeout of turnAlerts.values()) clearTimeout(timeout);
    turnAlerts.clear();
  } else if (window.AudioContext) {
    try {
      audioContext ??= new AudioContext();
      audioContext.resume().catch(() => {});
    } catch {}
  }
  renderAllViews();
}

function signalCompletion(error) {
  if (!store.notifications) return;
  store.badgeCount++;
  updateTitles();
  if (audioContext?.state !== 'running') return;
  const tone = audioContext.createOscillator();
  const volume = audioContext.createGain();
  const now = audioContext.currentTime;
  tone.frequency.setValueAtTime(error ? 440 : 660, now);
  tone.frequency.setValueAtTime(error ? 280 : 880, now + 0.10);
  volume.gain.setValueAtTime(0.10, now);
  volume.gain.exponentialRampToValueAtTime(0.001, now + 0.24);
  tone.connect(volume).connect(audioContext.destination);
  tone.start(now);
  tone.stop(now + 0.24);
}

const turnAlerts = new Map();
function trackTurn(item, previous) {
  if (!store.notifications || (store.routing.hide_verify && item.conv_id === 'conv_system_verify')) return;
  const key = item.conv_id + ':' + item.turn_index;
  clearTimeout(turnAlerts.get(key));
  turnAlerts.delete(key);
  if (item.status === 'running' || previous?.status !== 'running') return;
  const steps = store.items.filter(step => step.conv_id === item.conv_id && step.turn_index === item.turn_index);
  if (steps.length < 2) return;
  if (item.status === 'error') {
    signalCompletion(true);
  } else if (!steps.some(step => step.status === 'running' || step.status === 'error')) {
    turnAlerts.set(key, setTimeout(() => {
      turnAlerts.delete(key);
      if (store.conversations.some(conv => conv.id === item.conv_id)) signalCompletion(false);
    }, 2000));
  }
}

function summarizeTurn(steps) {
  const reads = steps.filter(s => s.category === 'read').length;
  const writes = steps.filter(s => s.category === 'write');
  const cmds = steps.filter(s => s.category === 'cmd');
  const errs = steps.filter(s => s.status === 'error').length;
  const running = steps.find(s => s.status === 'running');
  if (running) {
    return `正在执行第 ${steps.length} 步：${running.title}`;
  }
  const parts = [`共 ${steps.length} 步`];
  if (reads) parts.push(`探索/读取 ${reads} 次`);
  if (writes.length) parts.push(`修改/文件操作 ${writes.length} 次`);
  if (cmds.length) {
    const lastCmd = cmds[cmds.length - 1];
    parts.push(`终端 ${cmds.length} 次 (${lastCmd.result_summary})`);
  }
  if (errs) parts.push(`异常 ${errs} 处`);
  return parts.join(' · ');
}

function buildMarkdownReport(conv, items) {
  const lines = [`# 执行摘要：${conv ? conv.title : '全部对话'}`, ''];
  if (conv?.workspace_hint) lines.push(`- 工作目录：\`${conv.workspace_hint}\``);
  lines.push(`- 导出时间：${new Date().toLocaleString('zh-CN')}`, '');
  const byTurn = new Map();
  items.slice().sort((a, b) => a.id - b.id).forEach(it => {
    const k = `${it.conv_id}#${it.turn_index || 1}`;
    if (!byTurn.has(k)) byTurn.set(k, []);
    byTurn.get(k).push(it);
  });
  let idx = 1;
  for (const steps of byTurn.values()) {
    lines.push(`## 第 ${idx++} 轮（${summarizeTurn(steps)}）`);
    for (const s of steps) {
      lines.push(`- **${s.title}** — ${s.result_summary} (${fmtMs(s.duration_ms)})`);
    }
    lines.push('');
  }
  return redact(lines.join('\n'));
}

class HudView {
  constructor(doc, isPip = false) {
    this.doc = doc;
    this.isPip = isPip;
    this.search = '';
    this.inlineMode = null; // null | 'rename' | 'merge' | 'confirm_delete'
    this.collapsedTurns = new Set();
    this.openSteps = new Set();
    this.jobCards = new Map();
    this.progressCollapsed = true;
    this.pageTrail = [];
    this.preparingArtifacts = new Set();
    this.artifactPreviewAttempts = new Set();
    this.revertConfirm = null;
    this.inspectorSignature = '';
    this.mode = 'feed';
    this.narrow = doc.defaultView.innerWidth < 1080;
    this.draggingRatio = null;
    this.ideCurrentDir = null;
    this.termHistory = [];
    this.termHistoryIndex = 0;
    this.mountShell();
    this.doc.defaultView.addEventListener('focus', clearNotifications);
    this.doc.defaultView.addEventListener('resize', () => {
      const narrow = this.doc.defaultView.innerWidth < 1080;
      if (!this.isPip && narrow !== this.narrow) {
        this.narrow = narrow;
        if (narrow) store.inspectorOpen = false;
        this.render();
      }
    });
  }

  effectiveConvId(visibleConvs) {
    if (this.editingConv && visibleConvs.some(conv => conv.id === this.editingConv)) return this.editingConv;
    if (store.selectedConvId === '__all__') return '__all__';
    if (store.selectedConvId === '__auto_follow__') {
      const visibleIds = new Set(visibleConvs.map(conv => conv.id));
      const runningItem = store.items.findLast(x => x.status === 'running' && visibleIds.has(x.conv_id));
      if (runningItem) return runningItem.conv_id;
      if (visibleIds.has(store.routing.target_conv_id)) {
        return store.routing.target_conv_id;
      }
      return visibleConvs[0]?.id || '__all__';
    }
    if (visibleConvs.some(c => c.id === store.selectedConvId)) return store.selectedConvId;
    return visibleConvs[0]?.id || '__all__';
  }

  toast(msg, type = '') {
    if (type === 'error') { this.showError(msg); return; }
    const el = this.doc.getElementById('hudToast');
    if (!el) return;
    el.textContent = msg;
    el.className = 'toast show' + (type ? ' ' + type : '');
    clearTimeout(this._toastTimer);
    this._toastTimer = setTimeout(() => el.classList.remove('show'), 2200);
  }

  showError(message, key = 'action') {
    const host = this.doc.getElementById('hudErrors');
    let bar = Array.from(host.children).find(row => row.dataset.error === key);
    if (!bar) {
      bar = this.doc.createElement('div');
      bar.className = 'error-bar';
      bar.dataset.error = key;
      bar.innerHTML = '<span></span><button data-act="dismiss-error" aria-label="关闭提示">' + uiIcon('close') + '</button>';
      host.appendChild(bar);
    }
    setText(bar.firstElementChild, message);
  }

  mountShell() {
    const root = this.doc.getElementById('appRoot');
    root.appendChild(this.doc.importNode(document.getElementById('hudShell').content, true));
    if (this.isPip) root.querySelectorAll('[data-full]').forEach(el => el.remove());
    for (const icon of root.querySelectorAll('[data-icon]')) icon.outerHTML = uiIcon(icon.dataset.icon);
    for (const button of root.querySelectorAll('button:not([aria-label])')) button.setAttribute('aria-label', button.textContent.trim() || button.title);

    root.addEventListener('click', ev => {
      if (!ev.target.closest('.prefs-popover')) root.querySelector('.prefs-popover').open = false;
      if (!ev.target.closest('.project-menu')) root.querySelector('.project-menu').open = false;
      if (!ev.target.closest('.conv-actions summary')) root.querySelector('.conv-actions').open = false;
      this.handleClick(ev).catch(error => this.showError(error.message));
    });
    root.addEventListener('toggle', ev => {
      if (ev.target.matches('details.diff-file')) { this.fillDiffFile(ev.target); return; }
      if (!ev.target.matches('details.step')) return;
      const id = Number(ev.target.dataset.id);
      if (ev.target.open) this.openSteps.add(id);
      else this.openSteps.delete(id);
      this.fillStep(ev.target);
    }, true);
    root.addEventListener('input', ev => {
      if (ev.target.id === 'searchBox') {
        this.search = ev.target.value;
        this.renderFeedOnly();
      } else if (ev.target.id === 'dockRatioSlider') {
        this.draggingRatio = Number(ev.target.value);
        this.renderDockRatio();
      } else if (ev.target.id === 'ideEditorArea') {
        this.renderEditor();
      } else if (ev.target.id === 'promptNoteInput') {
        const draft = composerFor(this.currentConversation()?.id);
        if (draft) draft.promptNote = ev.target.value;
        for (const view of store.views) view.renderPromptBasket();
      }
    });
    root.addEventListener('compositionstart', () => { this.editingConv = this.currentConversation()?.id; });
    root.addEventListener('compositionend', () => { if (!this.inlineMode) this.editingConv = null; });
    root.addEventListener('keydown', ev => {
      if (ev.isComposing || ev.keyCode === 229) return;
      if (ev.target.id === 'renameInput' && ev.key === 'Enter') {
        this.submitRename().catch(error => this.showError(error.message));
      } else if (ev.target.id === 'renameInput' && ev.key === 'Escape') {
        this.inlineMode = this.editingConv = null;
        this.render();
      } else if (ev.target.id === 'idePathInput' && ev.key === 'Enter') {
        ev.preventDefault();
        this.runWorkbenchAction('ide-go');
      } else if (ev.target.id === 'ideEditorArea' && ev.ctrlKey && ev.key.toLowerCase() === 's') {
        ev.preventDefault();
        this.runWorkbenchAction('ide-save');
      } else if (ev.target.id === 'termCmdInput' && !ev.isComposing) {
        this.handleTerminalKey(ev);
      } else if (ev.key === 'Escape' && root.querySelector('.prefs-popover').open) {
        root.querySelector('.prefs-popover').open = false;
        root.querySelector('.prefs-popover summary').focus();
      }
    });
    root.addEventListener('change', ev => this.handleChange(ev).catch(error => this.showError(error.message)));
  }

  async handleChange(ev) {
      if (ev.target.id === 'historyRetention') {
        try {
          const res = await apiPost('/api/settings', {history_retention_days: Number(ev.target.value)});
          store.settings = res.settings;
        } finally { this.render(); }
        return;
      }
      if (ev.target.dataset.act === 'set-theme') {
        localStorage.setItem('hud-theme', ev.target.value);
        applyHudTheme();
        return;
      }
      if (ev.target.id === 'dockRatioSlider') {
        const ratio = Number(ev.target.value) / 100;
        this.draggingRatio = null;
        await this.applyDockRatio(ratio);
        return;
      }
      const profile = ev.target.closest('select[data-act="set-profile"]');
      if (profile) {
        try {
          const res = await apiPost('/api/settings', { tool_profile: profile.value });
          if (res.ok) store.settings = res.settings || store.settings;
          this.toast(res.ok ? '场景档位已切换；可在 Gemini 点击 Sync schema 或下次列表刷新生效' : (res.error || '切换失败'), res.ok ? 'success' : 'error');
        } catch {
          this.toast('场景档位切换失败', 'error');
        }
        return;
      }
      const artifact = ev.target.closest('select[data-act="select-artifact"]');
      if (artifact) {
        store.selectedArtifactId = artifact.value || null;
        this.renderInspector();
        this.prepareSelectedArtifact();
        return;
      }
      const sel = ev.target.closest('select[data-act="move-turn"]');
      if (sel && sel.value) {
        const cid = sel.dataset.cid;
        const tidx = Number(sel.dataset.tidx);
        const dst = sel.value;
        sel.value = '';
        try {
          await apiPost('/api/turns/move', { conv_id: cid, turn_index: tidx, target_conv_id: dst });
          this.toast('已移动该轮操作', 'success');
        } catch (error) { this.showError('移动轮次失败 · ' + error.message); }
      }
  }

  renderDockRatio() {
    const slider = this.doc.getElementById('dockRatioSlider');
    if (!slider) return;
    const pct = this.draggingRatio ?? Math.round(100 * (this.pendingRatio ?? store.dock.ratio));
    const side = this.pendingSide ?? store.dock.gemini_side;
    slider.disabled = store.dockBusy;
    if (this.draggingRatio == null) slider.value = pct;
    const actual = this.draggingRatio == null && this.pendingRatio == null && store.dock.effective_ratio != null
      ? Math.round(store.dock.effective_ratio * 100) : pct;
    const clamped = store.dock.clamped && this.draggingRatio == null && this.pendingRatio == null;
    const label = clamped ? (store.dock.hud_width_px ? 'HUD ' + store.dock.hud_width_px + ' px' : '实际 ' + actual + '%')
      : formatRatioLabel(pct, side).split(' · ')[0];
    slider.setAttribute('aria-valuetext', 'Gemini ' + pct + '%' + (clamped ? '，实际 ' + actual + '%' : ''));
    const badge = this.doc.getElementById('dockRatioBadge');
    setText(badge, label);
    badge.title = (clamped ? '已按最小窗宽调整 · ' : '') + '实际 Gemini 宽度 ' + actual + '%，点击复位 3:1';
  }

  applyDockRatio(ratio, geminiSide) {
    return this.updateDock({
      action: store.dock.docked ? 'snap' : 'set_ratio', ratio, gemini_side: geminiSide, auto_launch: false,
      magnetic_follow: store.dock.magnetic_follow,
    });
  }

  async updateDock(body) {
    if (store.dockBusy) return;
    store.dockBusy = true;
    this.pendingRatio = body.ratio;
    this.pendingSide = body.gemini_side;
    renderAllViews();
    try {
      const res = await apiPost('/api/dock', body);
      if (!res.ok) {
        this.toast(res.error || '双窗贴靠操作失败', 'error');
        return;
      }
      store.dock = res.dock;
      const messages = {
        snap: body.ratio != null ? '双窗比例已调整' : 'Gemini 与工作台已并排',
        set_ratio: store.dock.docked ? '双窗比例已调整' : '双窗比例已保存',
        swap_side: '已互换 Gemini 与工作台位置',
        set_auto_companion: store.dock.auto_companion ? '已开启随 Gemini 自动弹出' : '已关闭随 Gemini 自动弹出',
        set_follow: store.dock.docked ? '已开启双窗磁吸联动' : '磁吸联动已启用，打开两扇窗口后可并排合体',
        resume_follow: '已恢复双窗联动',
        undock: '已解除双窗磁吸联动',
      };
      this.toast(messages[body.action], 'success');
    } catch {
      this.toast('无法连接工作台，双窗贴靠操作失败', 'error');
    } finally {
      store.dockBusy = false;
      this.pendingRatio = this.pendingSide = null;
      renderAllViews();
    }
  }

  currentConversation() {
    const id = this.effectiveConvId(this.getVisibleConvs());
    return store.conversations.find(conv => conv.id === id);
  }

  async ideRequest(action, body = {}) {
    const result = await apiPost('/api/ide/' + action, { conv_id: this.currentConversation()?.id, ...body });
    if (!result.ok) throw new Error(result.error || '本地工作台操作失败');
    return result;
  }

  async changeMode(mode) {
    if (mode === 'inspector') {
      store.inspectorOpen = this.narrow || !store.inspectorOpen;
      this.render();
      return;
    }
    this.mode = mode;
    if (this.narrow) store.inspectorOpen = false;
    this.render();
    if (mode === 'files' && this.ideCurrentDir == null) {
      const roots = await this.ideRequest('roots');
      this.doc.getElementById('ideRoots').innerHTML = roots.roots.map(path => `<option value="${esc(path)}"></option>`).join('');
      if (this.mode === 'files' && this.ideCurrentDir == null) {
        await this.loadIdeDirectory(roots.workspace_hint || roots.default_path);
      }
    } else if (mode === 'terminal') {
      const input = this.doc.getElementById('termCwdInput');
      if (input.value && input.value !== this.termDefaultCwd) return;
      const roots = this.ideCurrentDir ? null : await this.ideRequest('roots');
      if (input.value && input.value !== this.termDefaultCwd) return;
      this.termDefaultCwd = this.ideCurrentDir || roots?.workspace_hint || roots?.default_path || '';
      input.value = this.termDefaultCwd;
    }
  }

  async loadIdeDirectory(path, offset = 0) {
    const entries = this.doc.getElementById('ideEntries');
    const request = (this.ideListRequest || 0) + 1;
    this.ideListRequest = request;
    entries.setAttribute('aria-busy', 'true');
    try {
      const data = await this.ideRequest('list', { path, offset });
      if (this.ideListRequest !== request) return;
      this.ideEntries = offset ? [...this.ideEntries, ...data.entries] : data.entries;
      this.ideCurrentDir = data.absolute_path;
      this.ideParent = data.parent;
      this.ideNextOffset = data.next_offset;
      this.doc.getElementById('idePathInput').value = data.absolute_path;
      this.renderWorkspaceScope();
      this.renderIdeEntries();
    } catch (error) {
      if (this.ideListRequest === request) throw error;
    } finally {
      if (this.ideListRequest === request) entries.removeAttribute('aria-busy');
    }
  }

  renderIdeEntries() {
    this.doc.getElementById('ideParentBtn').disabled = this.ideParent == null;
    const entries = [...this.ideEntries].sort((a, b) =>
      Number(!['directory', 'drive'].includes(a.kind)) - Number(!['directory', 'drive'].includes(b.kind))
      || a.name.localeCompare(b.name, 'zh-CN', { sensitivity: 'base', numeric: true }));
    const rows = entries.map(entry => {
      if (!entry.path) return `<div class="ide-entry ide-meta">${esc(entry.name)} · 不可访问</div>`;
      const isFile = entry.kind === 'file';
      const selected = this.ideFile?.path === entry.path;
      const size = entry.size < 1024 ? `${entry.size} B` : entry.size < 1048576
        ? `${(entry.size / 1024).toFixed(1)} KB` : `${(entry.size / 1048576).toFixed(1)} MB`;
      return `<div class="ide-entry">
        <button class="ghost ide-name${selected ? ' active-lock' : ''}" data-act="${isFile ? 'ide-open-file' : 'ide-open-dir'}"
          data-path="${esc(entry.path)}" title="${esc(entry.name)}">${uiIcon(isFile ? 'file' : 'files')} <span>${esc(entry.name)}</span></button>
        ${isFile ? `<span class="ide-meta">${size}</span>` : ''}
        <button class="ghost" data-act="clip-path" data-path="${esc(entry.path)}" title="加入提示词">引用</button>
      </div>`;
    }).join('');
    this.doc.getElementById('ideEntries').innerHTML = (rows || '<div class="ide-empty">此目录为空 ' +
      (this.ideParent == null ? '' : '<button data-act="ide-parent">上一级</button>') + '</div>')
      + (this.ideNextOffset == null ? '' : '<button class="ghost" data-act="ide-more">加载更多</button>');
  }

  canReplaceEditor() {
    if (this.ideSaving || this.ideReading) return false;
    return !this.ideFile || this.doc.getElementById('ideEditorArea').value === this.ideFile.baseline
      || this.doc.defaultView.confirm('此文件有未保存的改动。放弃改动？');
  }

  async openIdeFile(path, startLine = null, column = 0, back = false, reload = false) {
    if (!this.canReplaceEditor()) return;
    const editor = this.doc.getElementById('ideEditorArea');
    this.ideReading = true;
    editor.disabled = true;
    this.renderEditor();
    try {
      const data = await this.ideRequest('read', { path, start_line: startLine, start_column: column });
      if (this.ideFile?.path !== path) this.pageTrail = [];
      else if (back) this.pageTrail.pop();
      else if (!reload && startLine != null) this.pageTrail.push([this.ideFile.start_line, this.ideFile.start_column || 0]);
      const newline = data.text.includes('\r\n') && !data.text.replaceAll('\r\n', '').includes('\n') ? '\r\n' : '\n';
      editor.value = data.text;
      this.ideFile = { ...data, baseline: editor.value, newline, sourceConv: this.ideFile?.path === path ? this.ideFile.sourceConv : this.currentConversation() };
      this.renderIdeEntries();
    } finally {
      this.ideReading = false;
      editor.disabled = false;
      this.renderEditor();
    }
    if (this.mode === 'files') editor.focus();
  }

  renderEditor() {
    const file = this.ideFile;
    const editor = this.doc.getElementById('ideEditorArea');
    this.doc.getElementById('ideEditor').hidden = !file;
    this.doc.getElementById('filesView').classList.toggle('editor-open', Boolean(file));
    if (!file) return;
    const dirty = editor.value !== file.baseline;
    const name = this.doc.getElementById('ideFileName');
    name.textContent = (file.path.split(/[\\/]/).pop() || file.path) + (dirty ? ' *' : '') + (file.truncated ? ' · 只读' : '');
    name.title = file.path;
    editor.readOnly = file.truncated;
    this.doc.getElementById('idePaging').hidden = !file.read_only;
    this.doc.getElementById('ideClip').textContent = file.read_only ? '引用当前片段' : '引用内容';
    if (file.read_only) {
      setText(this.doc.getElementById('ideRange'), '只读 · L' + file.start_line + '–' + file.end_line + ' / ' + file.total_lines + ' 行'
        + (file.start_column ? ' · 起始列 ' + (file.start_column + 1) : ''));
      this.doc.querySelector('[data-act="ide-next"]').disabled = file.next_start_line == null;
      this.doc.querySelector('[data-act="ide-prev"]').disabled = !this.pageTrail.length && file.start_line <= 1;
    }
    this.doc.getElementById('ideSaveBtn').disabled = !dirty || file.truncated || Boolean(this.ideReading || this.ideSaving);
    const reloadBtn = this.doc.getElementById('ideReloadBtn');
    if (reloadBtn) reloadBtn.disabled = Boolean(this.ideReading || this.ideSaving);
  }

  async saveIdeFile() {
    const file = this.ideFile;
    const value = this.doc.getElementById('ideEditorArea').value;
    if (!file || file.truncated || value === file.baseline || this.ideSaving || this.ideReading) return;
    this.ideSaving = true;
    this.renderEditor();
    try {
      const saved = await this.ideRequest('write', {
        path: file.path, text: value.replaceAll('\n', file.newline), expected_sha256: file.sha256,
      });
      file.sha256 = saved.sha256;
      file.baseline = value;
      this.toast('文件已保存', 'success');
    } finally {
      this.ideSaving = false;
      this.renderEditor();
    }
  }

  handleTerminalKey(ev) {
    if (ev.key === 'Enter') {
      ev.preventDefault();
      this.runWorkbenchAction('ide-run-cmd');
    } else if ((ev.key === 'ArrowUp' || ev.key === 'ArrowDown') && this.termHistory.length) {
      ev.preventDefault();
      if (this.termHistoryIndex === this.termHistory.length && ev.key === 'ArrowUp') this.termDraft = ev.target.value;
      const delta = ev.key === 'ArrowUp' ? -1 : 1;
      this.termHistoryIndex = Math.max(0, Math.min(this.termHistory.length, this.termHistoryIndex + delta));
      ev.target.value = this.termHistory[this.termHistoryIndex] ?? this.termDraft ?? '';
    }
  }

  async runTerminal() {
    const input = this.doc.getElementById('termCmdInput');
    const cwd = this.doc.getElementById('termCwdInput');
    const run = this.doc.getElementById('termRunBtn');
    const command = input.value.trim();
    if (run.disabled) return;
    if (!command) throw new Error('请输入要执行的命令。');
    run.disabled = true;
    try {
      const result = await this.ideRequest('terminal', { command, cwd: cwd.value.trim() });
      applyJob(result.job);
      if (this.termHistory.at(-1) !== command) this.termHistory = [...this.termHistory, command].slice(-100);
      this.termHistoryIndex = this.termHistory.length;
      this.termDraft = '';
      if (!cwd.value) cwd.value = result.cwd;
      if (input.value.trim() === command) input.value = '';
    } finally {
      run.disabled = false;
    }
  }

  addPromptClip(label, detail = '', text = '', conv = this.currentConversation(), source = conv) {
    if (!conv) throw new Error('请先选择一个对话。');
    const draft = composerFor(conv.id);
    const clip = {label: redact(label), detail: redact(detail), text: redact(text), source: source?.title || conv.title, conv_id: source?.id || conv.id};
    if (!draft.promptClips.some(old => old.label === clip.label && old.detail === clip.detail && old.text === clip.text && old.conv_id === clip.conv_id)) {
      draft.promptClips.push(clip);
    }
    for (const view of store.views) view.renderPromptBasket();
  }

  renderPromptBasket() {
    const conv = this.currentConversation();
    const draft = composerFor(conv?.id);
    const basket = this.doc.getElementById('promptBasket');
    basket.hidden = !draft;
    if (!draft) return;
    const text = composedText(draft);
    setText(this.doc.getElementById('clipCount'), '引用篮 · ' + conv.title + ' · ' + draft.promptClips.length + ' 项 · ' + [...text].length + ' 字');
    const chips = this.doc.getElementById('promptChips');
    setMarkup(chips, draft.promptClips.map((clip, index) => `<button data-act="clip-remove" data-index="${index}"
      aria-label="移除 ${esc(clip.label)}" title="${esc(clip.detail)}">${esc(clip.source)} · ${esc(clip.label)} ×</button>`).join(''));
    const note = this.doc.getElementById('promptNoteInput');
    if (note.value !== draft.promptNote) note.value = draft.promptNote;
    const preview = this.doc.getElementById('promptPreview');
    if (!preview.hidden) setText(preview, text);
    this.doc.querySelector('[data-act="clip-copy"]').disabled = !text;
  }

  reviewContext(conv) {
    const items = store.items.filter(it => it.conv_id === conv.id);
    const failed = items.flatMap(it => (it.failed_checks || []).map(check =>
      check.name + ' · 退出码 ' + (check.exit_code ?? '未启动') + (check.output ? '\n' + check.output : '')));
    const candidates = store.checkpoints.filter(cp => cp.conv_id === conv.id || items.some(it => it.id === cp.call_id));
    const checkpoint = candidates.find(cp => cp.checkpoint_id === store.selectedCheckpointId) || candidates[0];
    const detail = store.checkpointDetail?.checkpoint?.checkpoint_id === checkpoint?.checkpoint_id ? store.checkpointDetail : null;
    const files = detail?.files || checkpoint?.files || [];
    const diffs = files.map(f => f.path + ' (+' + (f.added_lines || 0) + '/-' + (f.removed_lines || 0) + ')'
      + (f.diff ? '\n' + f.diff.slice(0, 800) : ''));
    if (!diffs.length) {
      const diff = items.findLast(it => ['git_status_diff', 'compare_files', 'apply_edits', 'edit_text', 'plan_changes'].includes(it.tool) && it.preview);
      if (diff) diffs.push(diff.preview);
    }
    const plans = store.plans.filter(p => p.conv_id === conv.id);
    const plan = plans.find(p => p.plan_id === composerFor(conv.id).planId) || plans[0];
    const progress = store.progress_by_conv[conv.id];
    const steps = (progress?.steps || []).map(step => (progressLabels[step.status] || step.status) + ' · ' + step.title);
    const artifacts = store.artifacts.filter(a => a.conv_id === conv.id || items.some(it => it.artifact_id === a.artifact_id));
    return {failed, diffs, checkpoint, plan, steps, progress, artifacts};
  }

  async addReviewClip(action) {
    const conv = this.currentConversation();
    if (!conv) throw new Error('请先选择对话。');
    let context = this.reviewContext(conv);
    if (action === 'clip-diff' && context.checkpoint && store.checkpointDetail?.checkpoint?.checkpoint_id !== context.checkpoint.checkpoint_id) {
      const detail = await apiPost('/api/checkpoints/show', {checkpoint_id: context.checkpoint.checkpoint_id});
      context.diffs = (detail.files || []).map(f => f.path + ' (+' + f.added_lines + '/-' + f.removed_lines + ')\n' + (f.diff || ''));
    }
    const {failed, diffs, plan, progress, steps, artifacts} = context;
    if (action === 'clip-checks') {
      if (!failed.length) throw new Error('此对话暂无失败检查。');
      this.addPromptClip('失败检查', '', failed.join('\n\n'), conv);
    } else if (action === 'clip-diff') {
      if (!diffs.length) throw new Error('此对话暂无可引用差异。');
      this.addPromptClip('当前差异', context.checkpoint?.checkpoint_id || '', diffs.join('\n\n'), conv);
    } else {
      const sections = [
        ['计划状态', [plan && (plan.title || plan.plan_id) + ' · ' + (plan.applied ? '已执行' : '待确认'), progress?.focus, ...steps].filter(Boolean)],
        ['失败检查', failed], ['关键差异', diffs], ['交付物', artifacts.map(a => (a.title || a.kind) + ' · ' + a.path)],
      ];
      this.addPromptClip('交接摘要', conv.workspace_hint || '', sections.map(([heading, rows]) => heading + '\n' + (rows.join('\n') || '暂无记录')).join('\n\n'), conv);
      this.doc.getElementById('promptPreview').hidden = false;
      this.doc.querySelector('[data-act="clip-preview"]').setAttribute('aria-expanded', 'true');
      this.renderPromptBasket();
    }
  }

  async setActiveWorkspace(path) {
    const res = await apiPost('/api/settings', {active_workspace: path});
    if (!res.ok) throw new Error(res.error || '工作区切换失败');
    store.settings = res.settings || store.settings;
    this.renderWorkspaceScope();
    renderAllViews();
    this.toast(path ? '工作区沙箱已锁定（0ms 生效）' : '已解除锁定，恢复默认授权范围', 'success');
  }

  renderWorkspaceScope() {
    const active = store.settings.active_workspace || null;
    const status = this.doc.getElementById('workspaceScopeStatus');
    if (status) status.textContent = active ? '已锁定工作区沙箱' : '默认授权范围';
    const tag = this.doc.getElementById('workspaceLockTag');
    if (tag) {
      tag.hidden = !active;
      tag.textContent = '沙箱';
      tag.title = active || '';
    }
    const input = this.doc.getElementById('workspacePathInput');
    if (input && this.doc.activeElement !== input) input.value = active || this.currentConversation()?.workspace_hint || this.ideCurrentDir || '';
    const hints = this.doc.getElementById('workspaceHints');
    if (hints) {
      const paths = [...new Set([
        ...store.conversations.map(conv => conv.workspace_hint),
        ...Array.from(this.doc.getElementById('ideRoots')?.options || [], option => option.value),
        this.ideCurrentDir, this.doc.getElementById('idePathInput')?.value,
      ].filter(path => typeof path === 'string' && path.trim()))];
      hints.innerHTML = paths.map(path => `<option value="${esc(path)}"></option>`).join('');
    }
  }

  async runWorkbenchAction(action, button, stepEl) {
    try {
      switch (action) {
        case 'ide-mode': await this.changeMode(button.dataset.mode); break;
        case 'ide-go': await this.loadIdeDirectory(this.doc.getElementById('idePathInput').value.trim()); break;
        case 'ide-parent': if (this.ideParent != null) await this.loadIdeDirectory(this.ideParent); break;
        case 'ide-refresh': await this.loadIdeDirectory(this.ideCurrentDir ?? ''); break;
        case 'ide-more': if (this.ideNextOffset != null) await this.loadIdeDirectory(this.ideCurrentDir, this.ideNextOffset); break;
        case 'ide-use-conv-ws': {
          const path = this.currentConversation()?.workspace_hint;
          if (!path) throw new Error('当前对话暂无工作目录。');
          await this.loadIdeDirectory(path);
          break;
        }
        case 'pin-workspace': {
          const path = this.doc.getElementById('workspacePathInput').value.trim();
          if (!path) throw new Error('请输入基线授权内的工作区目录。');
          await this.setActiveWorkspace(path);
          break;
        }
        case 'clear-workspace': await this.setActiveWorkspace(null); break;
        case 'ide-pin-workspace': {
          const path = this.ideCurrentDir || this.doc.getElementById('idePathInput').value.trim();
          if (!path) throw new Error('请先浏览一个目录。');
          await this.setActiveWorkspace(path);
          break;
        }
        case 'ide-open-dir': await this.loadIdeDirectory(button.dataset.path); break;
        case 'ide-open-file': await this.openIdeFile(button.dataset.path); break;
        case 'ide-next': {
          const file = this.ideFile;
          if (file?.next_start_line) await this.openIdeFile(file.path, file.next_start_line, file.next_start_column);
          break;
        }
        case 'ide-prev': {
          const file = this.ideFile;
          const [line, column] = this.pageTrail.at(-1) || [Math.max(1, file.start_line - 400), 0];
          await this.openIdeFile(file.path, line, column, true);
          break;
        }
        case 'ide-jump': {
          const line = Number(this.doc.getElementById('ideLineInput').value);
          if (!Number.isSafeInteger(line) || line < 1 || line > this.ideFile.total_lines) throw new Error('请输入范围内的行号。');
          await this.openIdeFile(this.ideFile.path, line);
          break;
        }
        case 'ide-save': await this.saveIdeFile(); break;
        case 'ide-reload-file':
          if (this.ideFile) {
            await this.openIdeFile(
              this.ideFile.path,
              this.ideFile.read_only ? this.ideFile.start_line : null,
              this.ideFile.start_column || 0,
              false,
              true,
            );
            this.toast('已重新载入文件', 'success');
          }
          break;
        case 'ide-close-file':
          if (this.canReplaceEditor()) {
            this.ideFile = null;
            this.doc.getElementById('ideEditorArea').value = '';
            this.renderEditor();
            this.renderIdeEntries();
          }
          break;
        case 'ide-clip-selection': {
          const editor = this.doc.getElementById('ideEditorArea');
          const path = this.ideFile.path;
          const hasSelection = editor.selectionStart !== editor.selectionEnd;
          const start = hasSelection ? editor.selectionStart : 0;
          const end = hasSelection ? editor.selectionEnd : editor.value.length;
          const text = editor.value.slice(start, end);
          const offset = Math.max(0, (this.ideFile.start_line || 1) - 1);
          const first = offset + editor.value.slice(0, start).split('\n').length;
          const last = Math.max(first, offset + editor.value.slice(0, Math.max(start, end - 1)).split('\n').length);
          const range = `L${first}-L${last}` + (this.ideFile.start_column ? ` (起始列 ${this.ideFile.start_column + 1})` : '');
          this.addPromptClip(`${path.split(/[\\/]/).pop()} ${range}`, `${path} (${range})`, text, this.currentConversation(), this.ideFile.sourceConv);
          break;
        }
        case 'ide-quick-cmd': {
          const input = this.doc.getElementById('termCmdInput');
          input.value = button.dataset.command;
          input.focus();
          break;
        }
        case 'ide-run-cmd': await this.runTerminal(); break;
        case 'clip-path': {
          const path = button.dataset.path;
          const step = stepEl && store.items.find(item => item.id === Number(stepEl.dataset.id));
          const source = step && store.conversations.find(c => c.id === step.conv_id);
          this.addPromptClip(path.split(/[\\/]/).filter(Boolean).pop() || path, path, step?.preview || '', this.currentConversation() || source, source);
          break;
        }
        case 'clip-job': {
          const job = store.jobs.find(item => item.job_id === button.dataset.job);
          if (job) this.addPromptClip(job.command, `目录：${job.cwd}`, this.jobOutput(job));
          break;
        }
        case 'clip-checks': case 'clip-diff': case 'clip-handoff': await this.addReviewClip(action); break;
        case 'clip-preview': {
          const preview = this.doc.getElementById('promptPreview');
          preview.hidden = !preview.hidden;
          button.setAttribute('aria-expanded', String(!preview.hidden));
          this.renderPromptBasket();
          break;
        }
        case 'clip-remove': case 'clip-clear': {
          const draft = composerFor(this.currentConversation()?.id);
          if (!draft) break;
          if (action === 'clip-remove') draft.promptClips.splice(Number(button.dataset.index), 1);
          else { draft.promptClips = []; draft.promptNote = ''; }
          for (const view of store.views) view.renderPromptBasket();
          break;
        }
        case 'clip-copy': {
          const prompt = composedText(composerFor(this.currentConversation()?.id));
          if (!prompt) break;
          await this.doc.defaultView.navigator.clipboard.writeText(prompt);
          this.toast('已复制，可在 Gemini 中按 Ctrl+V 粘贴', 'success');
          break;
        }
      }
    } catch (error) {
      this.toast(error.message || '本地工作台操作失败', 'error');
    }
  }

  async submitRename() {
    const inp = this.doc.getElementById('renameInput');
    const cid = inp?.dataset.cid;
    const val = inp?.value?.trim();
    if (cid && val) {
      await apiPost('/api/conversations/rename', { conv_id: cid, title: val });
      this.inlineMode = this.editingConv = null;
      this.toast('已重命名对话');
      this.render();
    }
  }

  async handleClick(ev) {
    clearNotifications();
    const btn = ev.target.closest('[data-act]');
    const stepEl = ev.target.closest('details.step');

    if (!btn) {
      const turnHead = ev.target.closest('.turn-head');
      if (turnHead && !ev.target.closest('select')) {
        const key = turnHead.dataset.tkey;
        if (this.collapsedTurns.has(key)) this.collapsedTurns.delete(key);
        else this.collapsedTurns.add(key);
        this.renderFeedOnly();
      }
      return;
    }

    const act = btn.dataset.act;
    if (stepEl && btn) ev.preventDefault();
    if (act.startsWith('ide-') || act.startsWith('clip-') || act === 'pin-workspace' || act === 'clear-workspace') {
      await this.runWorkbenchAction(act, btn, stepEl);
      return;
    }
    if (act === 'toggle-turn') {
      const key = btn.closest('.turn-head').dataset.tkey;
      if (this.collapsedTurns.has(key)) this.collapsedTurns.delete(key);
      else this.collapsedTurns.add(key);
      this.renderFeedOnly();
    } else if (act === 'dismiss-error') {
      btn.closest('.error-bar').remove();
    } else if (act === 'copy-project') {
      await this.doc.defaultView.navigator.clipboard.writeText(this.currentConversation().workspace_hint);
      this.toast('已复制项目路径', 'success');
    } else if (act === 'refresh-state') {
      await (triggerReconnect ? triggerReconnect() : refreshState());
    } else if (act === 'clear-history') {
      await apiPost('/api/clear', {scope: 'history'});
      store.composers.clear();
      selectConversation('__auto_follow__');
      await refreshState();
      this.toast('已清理活动历史', 'success');
    } else if (act === 'select-plan') {
      composerFor(btn.dataset.conv).planId = btn.dataset.plan;
      this.inspectorSignature = '';
      this.renderInspector();
    } else if (act === 'open-pip') {
      await openPipWindow();
    } else if (act === 'toggle-notify') {
      toggleNotifications();
    } else if (act === 'toggle-auto-companion') {
      await this.updateDock({ action: 'set_auto_companion', auto_companion: store.dock.auto_companion === false });
    } else if (act === 'dock-swap') {
      await this.updateDock({ action: 'swap_side', auto_launch: false });
    } else if (act === 'dock-reset-31') {
      await this.applyDockRatio(.75, 'left');
    } else if (act === 'dock-follow') {
      await this.updateDock(store.dock.follow_paused ? { action: 'resume_follow' } : store.dock.magnetic_follow
        ? { action: 'undock' }
        : { action: 'set_follow', magnetic_follow: true });
    } else if (act === 'toggle-desktop') {
      try {
        const enabled = !store.settings.desktop_enabled;
        const res = await apiPost('/api/settings', { desktop_enabled: enabled });
        if (res.ok) store.settings = res.settings || store.settings;
        this.toast(res.ok ? (enabled ? '已恢复桌面无障碍操控' : '已暂停桌面无障碍操控') : (res.error || '切换失败'), res.ok ? 'success' : 'error');
        renderAllViews();
      } catch {
        this.toast('UIA 状态切换失败', 'error');
      }
    } else if (act === 'toggle-inspector') {
      store.inspectorOpen = !store.inspectorOpen;
      renderAllViews();
    } else if (act === 'inspector-tab') {
      store.inspectorTab = btn.dataset.tab || 'artifacts';
      store.inspectorOpen = true;
      renderAllViews();
    } else if (act === 'toggle-progress') {
      this.progressCollapsed = !this.progressCollapsed;
      this.renderProgressPanel();
    } else if (act === 'refresh-artifact') {
      await this.prepareSelectedArtifact(true);
    } else if (act === 'artifact-path') {
      try {
        const res = await apiPost('/api/path/action', { path: btn.dataset.path, action: btn.dataset.action });
        this.toast(res.ok ? (btn.dataset.action === 'reveal' ? '已定位交付物' : '已用系统应用打开') : (res.error || '路径操作失败'), res.ok ? 'success' : 'error');
      } catch {
        this.toast('交付物路径操作失败', 'error');
      }
    } else if (act === 'show-checkpoint') {
      await this.loadCheckpoint(btn.dataset.cid);
    } else if (act === 'diff-mode') {
      store.diffMode = btn.dataset.mode === 'unified' ? 'unified' : 'side';
      localStorage.setItem('hud-diff-mode', store.diffMode);
      this.renderInspector();
    } else if (act === 'ask-revert') {
      this.revertConfirm = { checkpoint_id: btn.dataset.cid, path: btn.dataset.path || '' };
      this.renderInspector();
    } else if (act === 'cancel-revert') {
      this.revertConfirm = null;
      this.renderInspector();
    } else if (act === 'confirm-revert') {
      btn.disabled = true;
      try {
        const force = !!this.doc.getElementById('revertForce')?.checked;
        const res = await apiPost('/api/checkpoints/revert', {
          checkpoint_id: btn.dataset.cid,
          paths: btn.dataset.path ? [btn.dataset.path] : undefined,
          force,
        });
        if (res.ok) {
          this.revertConfirm = null;
          this.toast(force ? '已强制撤回快照' : '已安全撤回快照', 'success');
          await refreshState();
          await this.loadCheckpoint(btn.dataset.cid);
        } else {
          this.toast(res.error || '撤回失败', 'error');
        }
      } catch (error) {
        this.showError('撤回失败 · ' + error.message);
      } finally {
        btn.disabled = false;
      }
    } else if (act === 'close-browser') {
      try {
        const res = await apiPost('/api/browser/close', { session_id: btn.dataset.session });
        if (res.ok) {
          store.browser = store.browser.filter(item => item.session_id !== btn.dataset.session);
          this.toast('浏览器会话已关闭', 'success');
          renderAllViews();
        } else {
          this.toast(res.error || '关闭会话失败', 'error');
        }
      } catch {
        this.toast('关闭浏览器会话失败', 'error');
      }
    } else if (act === 'cancel-subagent') {
      try {
        const res = await apiPost('/api/subagents/cancel', { subagent_id: btn.dataset.agent });
        if (res.ok) {
          const index = store.subagents.findIndex(item => item.subagent_id === btn.dataset.agent);
          if (index >= 0) store.subagents[index] = { ...store.subagents[index], ...res.subagent };
          this.toast('已请求终止子智能体', 'success');
          renderAllViews();
        } else {
          this.toast(res.error || '终止失败', 'error');
        }
      } catch {
        this.toast('终止子智能体失败', 'error');
      }
    } else if (act === 'step-diff') {
      store.inspectorOpen = true;
      store.inspectorTab = 'checkpoints';
      renderAllViews();
      await this.loadCheckpoint(btn.dataset.cid);
    } else if (act === 'step-revert') {
      store.inspectorOpen = true;
      store.inspectorTab = 'checkpoints';
      renderAllViews();
      await this.loadCheckpoint(btn.dataset.cid);
      this.revertConfirm = { checkpoint_id: btn.dataset.cid, path: btn.dataset.path || '' };
      this.renderInspector();
    } else if (act === 'step-preview') {
      store.inspectorOpen = true;
      store.inspectorTab = 'artifacts';
      store.selectedArtifactId = btn.dataset.artifact || null;
      renderAllViews();
      this.prepareSelectedArtifact();
    } else if (act === 'path-action') {
      ev.preventDefault();
      try {
        const action = btn.dataset.action;
        const res = await apiPost('/api/path/action', { path: stepEl.dataset.path, action });
        this.toast(res.ok ? { open: '已打开', reveal: '已定位', copy: '已复制路径' }[action] : (res.error || '路径操作失败'));
      } catch {
        this.toast('路径操作失败');
      }
    } else if (act === 'stop-job') {
      btn.disabled = true;
      try {
        const res = await apiPost('/api/jobs/stop', { job_id: btn.dataset.job });
        if (res.ok) applyJob(res.job);
        else this.toast(res.error || '终止任务失败');
      } catch {
        this.toast('终止任务失败');
      } finally {
        btn.disabled = false;
      }
    } else if (act === 'select-conv') {
      selectConversation(btn.dataset.cid);
      renderAllViews();
      if (store.selectedConvId !== '__all__') {
        await apiPost('/api/conversations/routing', { target_conv_id: store.selectedConvId });
      }
    } else if (act === 'new-conv') {
      const res = await apiPost('/api/conversations/new', { lock: store.routing.mode === 'locked' });
      if (res.conversation?.id) {
        selectConversation(res.conversation.id);
        this.inlineMode = 'rename';
      }
      this.toast('已新建对话分组，后续调用将归入此处');
      renderAllViews();
    } else if (act === 'toggle-lock') {
      const visible = this.getVisibleConvs();
      const curId = this.effectiveConvId(visible);
      if (store.routing.mode === 'locked') {
        await apiPost('/api/conversations/routing', { mode: 'auto' });
        this.toast('已切换为：智能按项目/时间自动分流');
      } else {
        let targetId = curId !== '__all__' ? curId : (visible[0]?.id || null);
        if (!targetId) {
          const created = await apiPost('/api/conversations/new', { lock: true });
          targetId = created.conversation?.id;
        } else {
          await apiPost('/api/conversations/routing', { mode: 'locked', target_conv_id: targetId });
        }
        selectConversation(targetId || '__auto_follow__');
        this.toast('已锁定：后续所有调用固定归入当前对话');
      }
      renderAllViews();
    } else if (act === 'toggle-verify') {
      await apiPost('/api/conversations/routing', { hide_verify: !store.routing.hide_verify });
      this.toast(store.routing.hide_verify ? '已显示系统自检记录' : '已隐藏系统自检记录');
    } else if (act === 'filter') {
      store.filter = btn.dataset.val;
      renderAllViews();
    } else if (act === 'pin-conv') {
      const cid = btn.dataset.cid;
      const conv = store.conversations.find(c => c.id === cid);
      if (conv) {
        await apiPost('/api/conversations/pin', { conv_id: cid, pinned: !conv.pinned });
      }
    } else if (act === 'start-rename') {
      this.inlineMode = this.inlineMode === 'rename' ? null : 'rename';
      this.editingConv = this.inlineMode ? this.currentConversation()?.id : null;
      this.render();
      const inp = this.doc.getElementById('renameInput');
      if (inp) { inp.focus(); inp.select(); }
    } else if (act === 'save-rename') {
      await this.submitRename();
    } else if (act === 'start-merge') {
      this.inlineMode = this.inlineMode === 'merge' ? null : 'merge';
      this.editingConv = this.inlineMode ? this.currentConversation()?.id : null;
      this.render();
    } else if (act === 'confirm-merge') {
      const sel = this.doc.getElementById('mergeTargetSelect');
      const src = btn.dataset.cid;
      const dst = sel?.value;
      if (src && dst) {
        await apiPost('/api/conversations/merge', { source_conv_id: src, target_conv_id: dst });
        mergeComposers(src, dst);
        selectConversation(dst);
        this.inlineMode = null;
        this.toast('已合并对话记录');
        renderAllViews();
      }
    } else if (act === 'ask-delete') {
      this.inlineMode = this.inlineMode === 'confirm_delete' ? null : 'confirm_delete';
      this.render();
    } else if (act === 'do-delete') {
      const cid = btn.dataset.cid;
      this.inlineMode = null;
      if (cid === '__all__') {
        await apiPost('/api/clear', { scope: 'all' });
        selectConversation('__auto_follow__');
        this.toast('已清空未置顶历史');
      } else if (cid) {
        await apiPost('/api/conversations/delete', { conv_id: cid });
        store.composers.delete(cid);
        selectConversation('__auto_follow__');
        this.toast('已删除该对话');
      }
      renderAllViews();
    } else if (act === 'cancel-inline') {
      this.inlineMode = this.editingConv = null;
      this.render();
    } else if (act === 'copy-md') {
      const cid = btn.dataset.cid;
      const conv = store.conversations.find(c => c.id === cid) || null;
      const list = cid === '__all__' ? store.items : store.items.filter(i => i.conv_id === cid);
      const md = buildMarkdownReport(conv, list);
      try {
        await this.doc.defaultView.navigator.clipboard.writeText(md);
        this.toast('已复制 Markdown 执行摘要');
      } catch {
        this.toast('复制失败，请聚焦窗口后重试');
      }
    }
  }

  getVisibleConvs() {
    return store.conversations.filter(c => !(store.routing.hide_verify && c.kind === 'verify'));
  }

  render() {
    const dot = this.doc.getElementById('connDot');
    dot.classList.toggle('offline', !store.online);
    dot.title = store.online ? '已连接' : '离线';
    dot.setAttribute('aria-label', dot.title);

    const visibleConvs = this.getVisibleConvs();
    const curId = this.effectiveConvId(visibleConvs);
    const conv = visibleConvs.find(c => c.id === curId);
    const path = conv?.workspace_hint || '';
    const project = this.doc.getElementById('projectName');
    setText(project, path.split(/[\\/]/).filter(Boolean).pop() || conv?.title || '工作台');
    project.title = path || '暂无项目路径';
    setText(this.doc.getElementById('projectPath'), project.title);
    this.doc.querySelector('[data-act="copy-project"]').disabled = !path;
    this.doc.getElementById('historyRetention').value = String(store.settings.history_retention_days || 0);

    // Lock button & Verify button state
    const lockBtn = this.doc.getElementById('lockModeBtn');
    if (lockBtn) {
      const locked = store.routing.mode === 'locked' && store.routing.target_conv_id;
      lockBtn.classList.toggle('active-lock', Boolean(locked));
      setMarkup(lockBtn, uiIcon('route') + (locked ? '已锁定当前对话' : '智能自动分流'));
    }
    const vBtn = this.doc.getElementById('toggleVerifyBtn');
    if (vBtn) {
      const verifyCount = store.conversations.find(c => c.id === 'conv_system_verify')?.stats?.total || 0;
      setMarkup(vBtn, uiIcon('check') + (verifyCount > 0 ? `连接自检 ${verifyCount}` : '连接自检'));
      vBtn.hidden = verifyCount === 0 && store.routing.hide_verify;
      vBtn.style.opacity = store.routing.hide_verify ? '0.45' : '1';
      vBtn.title = store.routing.hide_verify ? '当前已隐藏系统自检（点击显示）' : '正在显示系统自检（点击隐藏）';
    }
    const notify = this.doc.getElementById('notifyBtn');
    notify.setAttribute('aria-pressed', String(store.notifications));
    notify.title = store.notifications ? '关闭声音与标题提醒' : '开启声音与标题提醒';
    notify.style.opacity = store.notifications ? '1' : '0.55';
    this.renderWorkspaceScope();
    const profile = this.doc.getElementById('profileSelect');
    if (profile) profile.value = store.settings.tool_profile || 'all';
    const desktop = this.doc.getElementById('desktopToggleBtn');
    if (desktop) {
      const enabled = store.settings.desktop_enabled === true;
      setMarkup(desktop, uiIcon('shield') + (enabled ? '桌面控制已开启' : '桌面控制已暂停'));
      desktop.classList.toggle('warning', !enabled);
      desktop.setAttribute('aria-pressed', String(enabled));
    }
    const followButton = this.doc.getElementById('dockFollowBtn');
    if (followButton) {
      setMarkup(followButton, uiIcon(store.dock.follow_paused ? 'pause' : 'link') + (store.dock.follow_paused ? '已暂停 · 恢复' : '联动'));
      followButton.title = store.dock.follow_paused ? '窗口已手动调整，点击恢复并排' : '同步双窗最小化与恢复';
    }
    for (const [id, pressed] of [['autoCompanionBtn', store.dock.auto_companion !== false], ['dockFollowBtn', store.dock.magnetic_follow && !store.dock.follow_paused]]) {
      const button = this.doc.getElementById(id);
      if (button) {
        button.disabled = store.dockBusy;
        button.classList.toggle('active-lock', pressed);
        button.setAttribute('aria-pressed', String(pressed));
      }
    }
    for (const id of ['dockSwapBtn', 'dockRatioBadge']) {
      const button = this.doc.getElementById(id);
      if (button) button.disabled = store.dockBusy;
    }
    this.renderDockRatio();
    const inspectorToggle = this.doc.getElementById('inspectorToggleBtn');
    if (inspectorToggle) {
      inspectorToggle.classList.toggle('active-lock', store.inspectorOpen);
      inspectorToggle.setAttribute('aria-pressed', String(store.inspectorOpen));
    }
    const workspace = this.doc.querySelector('.workspace');
    if (workspace) workspace.classList.toggle('inspector-closed', !store.inspectorOpen);

    this.renderModes();
    this.renderFocusBanner();
    this.renderProgressPanel();
    this.renderConvStrip(visibleConvs, curId);
    this.renderSidebar(visibleConvs, curId);
    if (this.mode === 'feed') {
      this.renderConvToolbar(visibleConvs, curId);
      this.renderFeedOnly(visibleConvs, curId);
    }
    this.renderJobs();
    this.renderInspector();
    this.renderPromptBasket();
  }

  renderModes() {
    if (this.isPip) return;
    this.doc.querySelector('.app-shell').dataset.mode = this.mode;
    for (const button of this.doc.querySelectorAll('.mode-tabs button')) {
      const mode = button.dataset.mode;
      const active = mode === 'inspector' ? store.inspectorOpen
        : mode === this.mode && !(this.narrow && store.inspectorOpen);
      button.setAttribute('aria-pressed', String(active));
    }
    const activity = this.doc.getElementById('activityView');
    const terminal = this.doc.getElementById('terminalView');
    activity.hidden = this.doc.getElementById('convToolbar').hidden = this.mode !== 'feed';
    this.doc.getElementById('filesView').hidden = this.mode !== 'files';
    terminal.hidden = this.mode !== 'terminal';
    const host = terminal.hidden ? activity : this.doc.getElementById('terminalJobsHost');
    const jobSection = this.doc.getElementById('jobSection');
    if (jobSection.parentNode !== host) host.prepend(jobSection);
  }

  jobOutput(job) {
    return [job.stdout && 'stdout\n' + job.stdout, job.stderr && 'stderr\n' + job.stderr]
      .filter(Boolean).join('\n\n') || '暂无输出';
  }

  renderJobs() {
    const section = this.doc.getElementById('jobSection');
    const list = this.doc.getElementById('jobList');
    section.hidden = store.jobs.length === 0;
    const terminal = this.mode === 'terminal';
    const terminalEmpty = this.doc.getElementById('terminalEmpty');
    if (terminalEmpty) terminalEmpty.hidden = !section.hidden;
    const activeCount = store.jobs.filter(jobIsActive).length;
    this.doc.getElementById('jobTitle').textContent = activeCount ? '后台长任务 · ' + activeCount + ' 个运行中' : '后台长任务';
    const retained = new Set(store.jobs.map(job => job.job_id));
    for (const [id, card] of this.jobCards) {
      if (!retained.has(id)) {
        card.remove();
        this.jobCards.delete(id);
      }
    }
    const labels = { running: '运行中', stopping: '正在终止', completed: '已完成', failed: '失败', stopped: '已停止' };
    const colors = { running: 'running', stopping: 'running', completed: 'done', failed: 'error' };
    const jobs = store.jobs.slice().sort(terminal ? (a, b) => b.started_at - a.started_at : sortJobs);
    for (const [index, job] of jobs.entries()) {
      let card = this.jobCards.get(job.job_id);
      if (!card) {
        card = this.doc.createElement('article');
        card.className = 'job-card';
        card.innerHTML = `
          <div class="job-head">
            <span class="job-command"></span><span class="badge"></span><span class="job-time"></span>
            <button class="ghost danger" data-act="stop-job">${uiIcon('pause')}终止任务</button>
            <button class="ghost" data-act="clip-job" hidden>引用输出</button>
          </div>
          <details class="job-console"><summary>stdout / stderr</summary><pre></pre></details>
        `;
        for (const button of card.querySelectorAll('button')) button.dataset.job = job.job_id;
        this.jobCards.set(job.job_id, card);
      }
      if (list.children[index] !== card) list.insertBefore(card, list.children[index] || null);
      const command = card.querySelector('.job-command');
      command.textContent = job.command;
      command.title = (job.cwd || '') + '\n' + job.command;
      const badge = card.querySelector('.badge');
      badge.textContent = labels[job.status] || job.status;
      badge.className = 'badge ' + (colors[job.status] || '');
      card.querySelector('button').hidden = job.status !== 'running';
      card.querySelector('[data-act="clip-job"]').hidden = !terminal;
      if (terminal) card.querySelector('.job-console').open = true;
      const consoleOutput = card.querySelector('pre');
      const output = this.jobOutput(job);
      if (consoleOutput.textContent !== output) {
        const follow = consoleOutput.scrollHeight - consoleOutput.scrollTop - consoleOutput.clientHeight < 8;
        consoleOutput.textContent = output;
        if (follow) consoleOutput.scrollTop = consoleOutput.scrollHeight;
      }
      if (!jobIsActive(job)) card.querySelector('.job-time').textContent = fmtMs(1000 * job.elapsed_seconds);
    }
    this.renderJobTimers();
  }

  renderJobTimers() {
    for (const job of store.jobs) {
      if (!jobIsActive(job)) continue;
      const timer = this.jobCards.get(job.job_id)?.querySelector('.job-time');
      if (timer) timer.textContent = fmtMs(Math.max(0, Date.now() - job.started_at * 1000));
    }
  }

  renderFocusBanner() {
    const banner = this.doc.getElementById('focusBanner');
    const textEl = this.doc.getElementById('focusText');
    const timerEl = this.doc.getElementById('focusTimer');
    if (!banner) return;

    const visibleItems = store.routing.hide_verify
      ? store.items.filter(x => x.conv_id !== 'conv_system_verify')
      : store.items;
    const running = visibleItems.slice().reverse().find(x => x.status === 'running');
    const last = visibleItems[visibleItems.length - 1];
    banner.classList.toggle('error', !running && last?.status === 'error');
    if (running) {
      const conv = store.conversations.find(c => c.id === running.conv_id);
      const prefix = conv ? `[${conv.title}] ` : '';
      banner.classList.add('running');
      textEl.innerHTML = `<span class="pulse"></span>${esc(prefix + running.title)}`;
      timerEl.textContent = fmtMs(Math.max(0, Date.now() - Math.round(running.started_at * 1000)));
    } else {
      banner.classList.remove('running');
      if (last) {
        const conv = store.conversations.find(c => c.id === last.conv_id);
        const prefix = conv ? `[${conv.title}] ` : '';
        const label = last.status === 'error' ? '最近异常：' : '最近完成：';
        textEl.textContent = `${label}${prefix}${last.title}`;
        timerEl.textContent = fmtMs(last.duration_ms);
      } else {
        textEl.textContent = '空闲待命 · 等待 Gemini Desktop 调用工具…';
        timerEl.textContent = '';
      }
    }
  }

  renderProgressPanel() {
    const panel = this.doc.getElementById('progressPanel');
    const id = this.currentConversation()?.id;
    const progress = store.progress_by_conv[id] || (id && store.progress?.conv_id === id ? store.progress : null);
    const steps = progress?.steps || [];
    panel.hidden = !progress?.focus && !steps.length;
    if (panel.hidden) { this.progressKey = null; return; }
    const failed = steps.filter(step => step.status === 'failed').map(step => step.id).join(',');
    if (id !== this.progressConv || (failed && failed !== this.failedSteps)) this.progressCollapsed = !failed;
    this.progressConv = id;
    this.failedSteps = failed;
    const current = steps.find(step => step.status === 'failed') || steps.find(step => step.status === 'in_progress') || steps.find(step => step.status === 'pending') || steps.at(-1);
    const label = current?.title || progress.focus;
    const number = current ? (steps.indexOf(current) + 1) + '/' + steps.length : '';
    setMarkup(panel, `<div class="progress-panel"><div class="progress-head">
      <span class="progress-focus" title="${esc(progress.focus)}">当前步骤 · ${esc(label)}</span>
      <span class="progress-count">${number}</span><button data-act="toggle-progress" aria-label="展开或收起步骤" aria-expanded="${!this.progressCollapsed}">${this.progressCollapsed ? '展开' : '收起'}</button></div>
      ${this.progressCollapsed ? '' : '<div class="progress-steps">' + steps.map(s =>
        `<div class="progress-step ${esc(s.status)}" title="${esc(s.detail)}"><span>${progressLabels[s.status]} · ${esc(s.title)}</span></div>`).join('') + '</div>'}</div>`);
  }

  renderInspector() {
    if (this.isPip) return;
    const panel = this.doc.getElementById('inspectorPanel');
    const body = this.doc.getElementById('inspectorBody');
    if (!panel || !body) return;
    const counts = {
      artifacts: store.artifacts.length,
      checkpoints: store.checkpoints.length,
      browser: store.browser.length,
      subagents: store.subagents.filter(item => item.status === 'running').length,
    };
    for (const button of panel.querySelectorAll('[data-act="inspector-tab"]')) {
      const tab = button.dataset.tab;
      button.classList.toggle('active', store.inspectorTab === tab);
      button.setAttribute('aria-selected', String(store.inspectorTab === tab));
    }
    this.doc.getElementById('artifactTabCount').textContent = counts.artifacts;
    this.doc.getElementById('checkpointTabCount').textContent = counts.checkpoints;
    this.doc.getElementById('browserTabCount').textContent = counts.browser;
    this.doc.getElementById('subagentTabCount').textContent = counts.subagents;
    const selectedArtifact = store.artifacts.find(item => item.artifact_id === store.selectedArtifactId) || store.artifacts[0];
    const signature = JSON.stringify([
      store.inspectorTab, store.inspectorOpen, store.diffMode, this.revertConfirm, this.currentConversation()?.id,
      this.artifactReloadSeq || 0,
      selectedArtifact && [selectedArtifact.artifact_id, selectedArtifact.version, selectedArtifact.render_mode, selectedArtifact.preview_url],
      store.artifacts.map(item => [item.artifact_id, item.title, item.version]),
      store.inspectorTab === 'checkpoints' && [store.checkpoints, store.plans, store.checkpointDetail],
      store.inspectorTab === 'browser' && store.browser,
      store.inspectorTab === 'subagents' && store.subagents,
    ]);
    if (signature === this.inspectorSignature) return;
    this.inspectorSignature = signature;
    if (!store.inspectorOpen) {
      body.replaceChildren();
      return;
    }
    if (store.inspectorTab === 'artifacts') body.innerHTML = this.renderArtifactsInspector();
    else if (store.inspectorTab === 'checkpoints') {
      body.innerHTML = this.renderCheckpointsInspector();
      for (const openDiff of body.querySelectorAll('details.diff-file[open]')) this.fillDiffFile(openDiff);
    }
    else if (store.inspectorTab === 'browser') body.innerHTML = this.renderBrowserInspector();
    else body.innerHTML = this.renderSubagentsInspector();
    if (store.inspectorTab === 'artifacts') queueMicrotask(() => this.prepareSelectedArtifact());
    if (store.inspectorTab === 'subagents') {
      queueMicrotask(() => {
        for (const output of body.querySelectorAll('.subagent-output')) output.scrollTop = output.scrollHeight;
      });
    }
  }

  emptyReview(message) {
    return '<div class="inspector-empty">' + esc(message) + '<div><button data-act="ide-mode" data-mode="files">' + uiIcon('files') + '浏览文件</button></div></div>';
  }

  renderArtifactsInspector() {
    if (!store.artifacts.length) return this.emptyReview('当前没有交付物。');
    const selected = store.artifacts.find(item => item.artifact_id === store.selectedArtifactId) || store.artifacts[0];
    store.selectedArtifactId = selected.artifact_id;
    const path = selected.abs_path || selected.path || '';
    return `
      <div class="inspector-section artifact-preview">
        <div class="section-head"><span>${uiIcon('file')} ${esc(selected.title || '交付物预览')}</span><span class="badge">${esc(selected.kind)} · v${esc(selected.version)}</span></div>
        <div class="section-body">
          <div class="artifact-toolbar">
            <select data-act="select-artifact" aria-label="选择交付物">
              ${store.artifacts.map(item => `<option value="${esc(item.artifact_id)}" ${item.artifact_id === selected.artifact_id ? 'selected' : ''}>${esc(item.title || item.path)} · ${esc(item.kind)} · v${esc(item.version)}</option>`).join('')}
            </select>
            <button data-act="refresh-artifact" title="刷新或生成高保真预览">${uiIcon('refresh')}刷新预览</button>
            <button data-act="artifact-path" data-action="reveal" data-path="${esc(path)}" title="在资源管理器中定位">${uiIcon('files')}定位</button>
            <button data-act="artifact-path" data-action="open" data-path="${esc(path)}" title="用系统默认应用打开">${uiIcon('file')}系统打开</button>
          </div>
          <div class="card-meta"><span>${esc(selected.bytes || 0)} 字节</span><span>${esc(selected.render_mode || 'raw')}</span><span>${esc(selected.updated_at || '')}</span></div>
          ${selected.render_mode === 'pending' ? '<div class="inspector-empty">正在准备 Office 预览…</div>' :
            selected.preview_url ? `<iframe class="preview-frame" ${selected.kind === 'html' ? 'sandbox="allow-scripts"' : selected.kind === 'pdf' || selected.render_mode === 'pdf' ? '' : 'sandbox=""'} src="${esc(selected.preview_url)}" title="${esc(selected.title || '交付物预览')}" referrerpolicy="no-referrer"></iframe>` : ''}
        </div>
      </div>`;
  }

  async prepareSelectedArtifact(force = false) {
    if (!store.inspectorOpen || store.inspectorTab !== 'artifacts' || this.isPip) return;
    const selected = store.artifacts.find(item => item.artifact_id === store.selectedArtifactId) || store.artifacts[0];
    if (!selected) return;
    if (!force && !(selected.kind === 'office' && selected.render_mode === 'pending')) return;
    const key = `${selected.artifact_id}:${selected.version}`;
    if (!force && this.artifactPreviewAttempts.has(key)) return;
    if (this.preparingArtifacts.has(key)) return;
    if (!force) this.artifactPreviewAttempts.add(key);
    this.preparingArtifacts.add(key);
    try {
      const res = await apiPost('/api/artifacts/preview', { artifact_id: selected.artifact_id, force: Boolean(force) });
      if (res.ok && res.artifact) {
        upsertArtifact(res.artifact);
        if (force) this.artifactReloadSeq = (this.artifactReloadSeq || 0) + 1;
        this.inspectorSignature = '';
        this.renderInspector();
        if (force) this.toast('预览已刷新', 'success');
      } else if (force) {
        this.toast(res.error || '预览生成失败', 'error');
      }
    } catch {
      if (force) this.toast('预览生成失败', 'error');
    } finally {
      this.preparingArtifacts.delete(key);
    }
  }

  renderCheckpointsInspector() {
    const detail = store.checkpointDetail;
    const checkpoint = detail?.checkpoint;
    const snapshots = store.checkpoints || [];
    const convId = this.currentConversation()?.id;
    const plans = store.plans.filter(p => !convId || p.conv_id === convId);
    const selectedPlan = composerFor(convId)?.planId || plans[0]?.plan_id;
    const snapshotHtml = snapshots.length ? snapshots.map(item => `
      <button class="checkpoint-item ${checkpoint?.checkpoint_id === item.checkpoint_id ? 'selected' : ''}" data-act="show-checkpoint" data-cid="${esc(item.checkpoint_id)}">
        <span class="checkpoint-main">
          <span class="checkpoint-title">${esc(item.tool_name || '文件变更')} · ${esc(item.file_count || 0)} 个文件</span>
          <span class="checkpoint-meta">${esc(item.created_at || '')} · ${esc(item.conv_id || '')}</span>
        </span>
        <span class="diff-stat"><span class="added">+${esc(item.added_lines || 0)}</span> / <span class="removed">-${esc(item.removed_lines || 0)}</span></span>
      </button>`).join('') : '<div class="inspector-empty">尚无时光机快照。</div>';
    const planHtml = plans.length ? plans.map(item => `
      <button class="plan-item ${selectedPlan === item.plan_id ? 'selected' : ''}" data-act="select-plan" data-plan="${esc(item.plan_id)}" data-conv="${esc(item.conv_id)}" ${item.conv_id ? '' : 'disabled'}>
        <span class="plan-main">
          <span class="plan-title">${esc(item.title || item.plan_id || '变更计划')}</span>
          <span class="plan-meta">${esc(item.file_count || 0)} 文件 · ${esc(item.operations_count || 0)} 操作 · ${esc(item.plan_id || '')}</span>
        </span>
        <span class="diff-stat"><span class="added">+${esc(item.added_lines || 0)}</span> / <span class="removed">-${esc(item.removed_lines || 0)}</span></span>
      </button>`).join('') : '<div class="inspector-empty">尚无变更预演。</div>';
    let detailHtml = '<div class="inspector-empty">选择快照查看变更块。</div>';
    if (detail && checkpoint) {
      const files = detail.files || [];
      const confirm = this.revertConfirm;
      const confirmHtml = confirm && confirm.checkpoint_id === checkpoint.checkpoint_id ? `
        <div class="revert-confirm">
          <span>${confirm.path ? `确认撤回「${esc(confirm.path)}」？` : '确认撤回此快照中的全部文件？'}</span>
          <label><input id="revertForce" type="checkbox"> 强制覆盖冲突</label>
          <button class="danger" data-act="confirm-revert" data-cid="${esc(checkpoint.checkpoint_id)}" data-path="${esc(confirm.path || '')}">确认撤回</button>
          <button data-act="cancel-revert">取消</button>
        </div>` : '';
      const recovery = {full: '完整可撤回', partial: '部分可恢复', none: '不可撤回'};
      const filesHtml = files.map((file, index) => {
        const state = Object.hasOwn(recovery, file.recoverable) ? file.recoverable : 'none';
        const reason = file.reason || (state === 'full' ? '已保存变更前的内容' : '缺少可用的恢复信息');
        const key = checkpoint.checkpoint_id + ':' + index;
        const open = this.diffExpanded?.get(key) ?? index === 0;
        return `<details class="diff-file" data-index="${index}" data-key="${esc(key)}"${open ? ' open' : ''}>
          <summary class="diff-file-head"><span class="diff-file-path" title="${esc(file.abs_path || file.path)}">${esc(file.path)}</span>
            <span class="diff-stat">+${esc(file.added_lines || 0)}/-${esc(file.removed_lines || 0)}</span>
            <span class="recovery ${state}" title="${esc(reason)}">${recovery[state]}</span>
            <button class="ghost danger" data-act="ask-revert" data-cid="${esc(checkpoint.checkpoint_id)}" data-path="${esc(file.path)}"
              title="${esc(reason)}" ${state === 'none' ? 'disabled' : ''}>撤回此文件</button>
            ${state === 'none' ? '<small>' + esc(reason) + '</small>' : ''}</summary><div class="diff-content"></div></details>`;
      }).join('');
      detailHtml = `
        <div class="inspector-section">
          <div class="section-head"><span>${uiIcon('route')} ${esc(checkpoint.checkpoint_id)}</span><span class="badge">${esc(checkpoint.tool_name || '')}</span></div>
          <div class="section-body">
            <div class="diff-toolbar">
              <div class="segmented">
                <button class="${store.diffMode === 'side' ? 'active' : ''}" data-act="diff-mode" data-mode="side">双栏红绿对比</button>
                <button class="${store.diffMode === 'unified' ? 'active' : ''}" data-act="diff-mode" data-mode="unified">统一 Diff</button>
              </div>
              <button class="danger" data-act="ask-revert" data-cid="${esc(checkpoint.checkpoint_id)}" ${checkpoint.recoverable === 'none' ? 'disabled' : ''} title="${esc(checkpoint.reason)}">撤回此快照</button>
            </div>
            ${confirmHtml}
            ${detail.diff_truncated ? '<div class="card-meta">Diff 已截断以避免界面过大。</div>' : ''}
            ${filesHtml || '<div class="inspector-empty">此快照没有文件详情。</div>'}
          </div>
        </div>`;
    }
    return `${detail && checkpoint ? detailHtml : ''}
      <div class="inspector-section">
        <div class="section-head"><span>${uiIcon('route')} 时光机快照</span><span class="badge">${snapshots.length}</span></div>
        <div class="section-body"><div class="checkpoint-list">${snapshotHtml}</div></div>
      </div>
      <div class="inspector-section">
        <div class="section-head"><span>${uiIcon('inspect')}最近变更预演</span><span class="badge">${plans.length}</span></div>
        <div class="section-body"><div class="plan-list">${planHtml}</div></div>
      </div>
      ${!detail || !checkpoint ? this.emptyReview('可打开文件查看内容或选择已有快照。') : ''}`;
  }

  fillDiffFile(node) {
    if (!node.isConnected) return;
    this.diffExpanded ??= new Map();
    this.diffExpanded.set(node.dataset.key, node.open);
    const body = node.querySelector('.diff-content');
    if (!node.open) { setMarkup(body, ''); return; }
    const file = store.checkpointDetail?.files?.[Number(node.dataset.index)];
    if (!file) return;
    if (store.diffMode === 'unified') {
      const lines = (file.diff || '').split('\n');
      const hunk = lines.findIndex(line => line.startsWith('@@'));
      const html = lines.slice(Math.max(0, hunk)).map(line =>
        '<span class="' + (line.startsWith('+') ? 'added' : line.startsWith('-') ? 'removed' : 'context') + '">' + esc(line) + '</span>').join('\n');
      setMarkup(body, file.diff ? '<pre class="unified-diff">' + html + '</pre>' : '<div class="ide-empty">无文本变更块</div>');
    } else {
      const rows = (file.side_by_side || []).map(row => {
        const left = row.kind === 'removed' || row.kind === 'modified' ? 'removed' : '';
        const right = row.kind === 'added' || row.kind === 'modified' ? 'added' : '';
        return `<div class="diff-row"><div class="diff-cell ${left}"><span class="diff-line-no">${esc(row.left_line)}</span><span class="diff-code">${esc(row.left)}</span></div>
          <div class="diff-cell ${right}"><span class="diff-line-no">${esc(row.right_line)}</span><span class="diff-code">${esc(row.right)}</span></div></div>`;
      });
      setMarkup(body, rows.length ? '<div class="diff-side-head"><span>原文件</span><span>变更后</span></div>' + rows.join('') : '<div class="ide-empty">无文本变更块</div>');
    }
  }

  async loadCheckpoint(checkpointId) {
    if (!checkpointId) return;
    try {
      const res = await apiPost('/api/checkpoints/show', { checkpoint_id: checkpointId });
      if (!res.ok) {
        this.toast(res.error || '快照加载失败', 'error');
        return;
      }
      store.checkpointDetail = res;
      store.selectedCheckpointId = checkpointId;
      store.inspectorOpen = true;
      store.inspectorTab = 'checkpoints';
      this.inspectorSignature = '';
      renderAllViews();
    } catch {
      this.toast('快照加载失败', 'error');
    }
  }

  renderBrowserInspector() {
    if (!store.browser.length) return this.emptyReview('当前没有活动浏览器会话。');
    return store.browser.map(item => {
      const errors = item.recent_errors || item.errors || [];
      const elementCount = item.element_count ?? (Array.isArray(item.elements) ? item.elements.length : 0);
      return `
        <div class="browser-card">
          <div class="card-head">
            <span class="card-title">${esc(item.title || item.session_id || '浏览器会话')}</span>
            <span class="badge ${item.status === 'running' ? 'running' : item.status === 'exited' ? 'error' : ''}">${esc(item.status || 'unknown')}</span>
            <button class="ghost danger" data-act="close-browser" data-session="${esc(item.session_id)}">${uiIcon('close')}关闭会话</button>
          </div>
          <div class="card-meta"><span>会话 ${esc(item.session_id || 'default')}</span><span>元素 ${esc(elementCount)}</span><span>Console ${esc(item.console_error_count || 0)}</span><span>Network ${esc(item.network_error_count || 0)}</span></div>
          ${item.url ? `<div class="card-url">${esc(safeUrl(item.url))}</div>` : ''}
          ${errors.length ? `<ul class="error-list">${errors.slice(-10).map(error => `<li>${esc(typeof error === 'string' ? error : JSON.stringify(error))}</li>`).join('')}</ul>` : ''}
        </div>`;
    }).join('');
  }

  renderSubagentsInspector() {
    if (!store.subagents.length) return this.emptyReview('暂无子智能体任务。');
    const labels = { running: '运行中', completed: '已完成', failed: '失败', cancelled: '已终止', stopping: '终止中' };
    const colors = { running: 'running', completed: 'done', failed: 'error', cancelled: '', stopping: 'running' };
    return store.subagents.map(item => {
      const output = [item.stdout_tail && `stdout\n${item.stdout_tail}`, item.stderr_tail && `stderr\n${item.stderr_tail}`].filter(Boolean).join('\n\n') || '暂无输出';
      return `
        <div class="subagent-card">
          <div class="card-head">
            <span class="card-title">${esc(item.agent || 'subagent')} · ${esc(item.mode || 'ask')}</span>
            <span class="badge ${colors[item.status] || ''}">${esc(labels[item.status] || item.status || 'unknown')}</span>
            <span class="job-time">${fmtMs(Number(item.elapsed_seconds || 0) * 1000)}</span>
            ${item.status === 'running' ? `<button class="ghost danger" data-act="cancel-subagent" data-agent="${esc(item.subagent_id)}">${uiIcon('pause')}终止</button>` : ''}
          </div>
          <div class="card-meta"><span>${esc(item.subagent_id || '')}</span>${item.exit_code != null ? `<span>exit ${esc(item.exit_code)}</span>` : ''}${item.error ? `<span style="color:var(--err)">${esc(item.error)}</span>` : ''}</div>
          <pre class="subagent-output">${esc(output)}</pre>
        </div>`;
    }).join('');
  }

  renderConvStrip(visibleConvs, curId) {
    const all = {id: '__all__', title: '全部', stats: {total: visibleConvs.reduce((n, c) => n + (c.stats?.total || 0), 0)}};
    this.syncConvList(this.doc.getElementById('convStrip'), [all, ...visibleConvs], curId, 'conv-pill');
  }

  renderSidebar(visibleConvs, curId) {
    this.syncConvList(this.doc.getElementById('sideConvList'), visibleConvs, curId, 'conv-item');
  }

  syncConvList(host, conversations, curId, className) {
    syncKeyed(host, conversations, conv => conv.id, conv => {
      const button = this.doc.createElement('button');
      button.className = className;
      button.dataset.act = 'select-conv';
      button.dataset.cid = conv.id;
      button.innerHTML = '<span class="name"></span><span class="cnt"></span>';
      return button;
    }, (btn, conv) => {
      btn.classList.toggle('selected', curId === conv.id);
      btn.setAttribute('aria-pressed', String(curId === conv.id));
      btn.setAttribute('aria-label', conv.title);
      btn.title = conv.workspace_hint || conv.title;
      setMarkup(btn.firstElementChild, (conv.pinned ? uiIcon('pin') : '') + esc(conv.title));
      setText(btn.lastElementChild, conv.stats?.total || 0);
    });
  }

  syncOptions(select, options) {
    syncKeyed(select, options, opt => opt[0], () => this.doc.createElement('option'), (node, [value, label]) => {
      if (node.value !== value) node.value = value;
      setText(node, label);
    });
  }

  renderConvToolbar(visibleConvs, curId) {
    const bar = this.doc.getElementById('convToolbar');
    const conv = visibleConvs.find(c => c.id === curId);
    const others = visibleConvs.filter(c => c.id !== curId && c.kind !== 'verify');
    setText(this.doc.getElementById('convTitle'), conv?.title || '全部对话');
    const route = this.doc.getElementById('toolbarRoute');
    const locked = store.routing.mode === 'locked' && store.routing.target_conv_id === curId;
    setMarkup(route, uiIcon('route') + (locked ? '锁定' : '自动推断'));
    route.setAttribute('aria-pressed', String(locked));
    route.setAttribute('aria-label', locked ? '取消锁定，自动推断对话' : '更正路由，锁定当前对话');
    for (const action of ['pin-conv', 'start-rename', 'start-merge', 'copy-md', 'do-delete', 'confirm-merge']) {
      const btn = bar.querySelector('[data-act="' + action + '"]');
      btn.dataset.cid = curId;
      btn.hidden = (!conv && ['pin-conv', 'start-rename', 'start-merge'].includes(action)) || (action === 'start-merge' && !others.length);
      if (action === 'pin-conv') setText(btn, conv?.pinned ? '取消置顶' : '置顶');
    }
    const rename = this.doc.getElementById('renamePanel');
    const merging = this.doc.getElementById('mergePanel');
    const input = this.doc.getElementById('renameInput');
    const showRename = this.inlineMode === 'rename' && !!conv;
    if (showRename && (rename.hidden || input.dataset.cid !== curId)) {
      input.value = conv.title;
      input.dataset.cid = curId;
    }
    rename.hidden = !showRename;
    merging.hidden = this.inlineMode !== 'merge' || !conv;
    if (!merging.hidden) this.syncOptions(this.doc.getElementById('mergeTargetSelect'), others.map(c => [c.id, c.title]));
    this.doc.getElementById('deletePanel').hidden = this.inlineMode !== 'confirm_delete';
    for (const button of bar.querySelectorAll('[data-act="filter"]')) {
      const active = store.filter === button.dataset.val;
      button.classList.toggle('active', active);
      button.setAttribute('aria-pressed', String(active));
    }
  }

  createTurn(turn) {
    const card = this.doc.createElement('article');
    card.className = 'turn-card';
    card.dataset.turn = turn.key;
    card.innerHTML = `<div class="turn-head"><div class="turn-row1">
      <button class="turn-title ghost" data-act="toggle-turn"></button>
      <select data-act="move-turn" aria-label="移动本轮到对话"></select></div>
      <div class="turn-summary"></div></div><div class="turn-steps"></div>`;
    card.firstElementChild.dataset.tkey = turn.key;
    const move = card.querySelector('select');
    move.dataset.cid = turn.conv_id;
    move.dataset.tidx = turn.index;
    return card;
  }

  createStep(step) {
    const node = this.doc.createElement('details');
    node.className = 'step';
    node.dataset.id = step.id;
    node.innerHTML = '<summary><div class="s-row1"><span class="s-title"></span><span class="badge"></span></div><div class="s-row2"></div></summary>';
    node.open = this.openSteps.has(step.id);
    return node;
  }

  updateStep(node, step) {
    if (node._item !== step) {
      node._item = step;
      node.dataset.status = step.status;
      node.dataset.path = step.target_path || '';
      const icon = {write: 'edit', cmd: 'terminal', read: 'file'}[step.category] || 'feed';
      setMarkup(node.querySelector('.s-title'), uiIcon(icon) + ' ' + esc(step.title));
      const badge = node.querySelector('.badge');
      badge.className = 'badge ' + step.status;
      setText(badge, step.status === 'running' ? '执行中' : fmtMs(step.duration_ms));
      setText(node.querySelector('.s-row2'), [step.subtitle, step.result_summary].filter(Boolean).join(' · '));
    }
    if (node.open) this.fillStep(node);
  }

  fillStep(node) {
    const step = node._item;
    let body = node.querySelector('.step-detail');
    if (!node.open || !step) { body?.remove(); return; }
    if (!body) {
      body = this.doc.createElement('div');
      body.className = 'step-detail';
      node.appendChild(body);
    }
    const checkpoint = checkpointForStep(step);
    const checkpointId = step.checkpoint_id || checkpoint?.checkpoint_id;
    const artifactId = step.artifact_id || artifactForStep(step)?.artifact_id;
    const actions = [];
    if (checkpointId) {
      const id = esc(checkpointId);
      actions.push(`<button data-act="step-diff" data-cid="${id}">查看 Diff</button>
        <button data-act="step-revert" data-cid="${id}">撤回</button>`);
    }
    if (artifactId) actions.push(`<button data-act="step-preview" data-artifact="${esc(artifactId)}">预览</button>`);
    if (step.target_path) {
      for (const [action, label] of [['reveal','定位'], ['open','打开'], ['copy','复制路径']]) {
        actions.push(`<button data-act="path-action" data-action="${action}">${label}</button>`);
      }
      actions.push(`<button data-act="clip-path" data-path="${esc(step.target_path)}">${uiIcon('clip')}引用</button>`);
    }
    setMarkup(body, '<div class="card-meta">' + esc(step.time_str + ' · ' + step.tool) + '</div>' +
      '<div class="path-actions">' + actions.join('') + '</div>' + (step.preview ? '<pre>' + esc(step.preview) + '</pre>' : ''));
  }

  renderFeedOnly(visibleConvs = this.getVisibleConvs(), curId = this.effectiveConvId(visibleConvs)) {
    const feed = this.doc.getElementById('feedPane');
    const visible = new Set(visibleConvs.map(c => c.id));
    const query = this.search.trim().toLowerCase();
    const groups = new Map();
    for (const step of store.items) {
      if (!visible.has(step.conv_id) || (curId !== '__all__' && step.conv_id !== curId)) continue;
      if (store.filter === 'error' ? step.status !== 'error' : store.filter !== 'all' && store.filter !== step.category) continue;
      if (query && ![step.title, step.subtitle, step.result_summary, step.tool, step.preview, step.target_path].join(' ').toLowerCase().includes(query)) continue;
      const index = step.turn_index || 1;
      const key = step.conv_id + '::' + index;
      if (!groups.has(key)) groups.set(key, {key, index, conv_id: step.conv_id, steps: []});
      groups.get(key).steps.push(step);
    }
    const turns = [...groups.values()];
    for (const turn of turns) turn.steps.sort((a,b) => b.id - a.id);
    turns.sort((a,b) => b.steps[0].id - a.steps[0].id);
    feed.dataset.empty = turns.length ? '' : (query ? '没有匹配的活动' : '暂无活动');
    syncKeyed(feed, turns, t => t.key, t => this.createTurn(t), (card, turn) => {
      const collapsed = this.collapsedTurns.has(turn.key);
      card.classList.toggle('running', turn.steps.some(s => s.status === 'running'));
      card.classList.toggle('collapsed', collapsed);
      const title = card.querySelector('.turn-title');
      title.setAttribute('aria-expanded', String(!collapsed));
      const conv = visibleConvs.find(c => c.id === turn.conv_id);
      const turnLabel = (curId === '__all__' ? (conv?.title || '') + ' · ' : '') + '第 ' + turn.index + ' 轮';
      setText(title, turnLabel);
      title.title = turnLabel;
      setText(card.querySelector('.turn-summary'), summarizeTurn(turn.steps.slice().reverse()));
      this.syncOptions(card.querySelector('select'), [['','轮次归类'], ['__new__','拆分为新对话'],
        ...visibleConvs.filter(c => c.id !== turn.conv_id && c.kind !== 'verify').map(c => [c.id, c.title])]);
      if (!collapsed) syncKeyed(card.lastElementChild, turn.steps, s => s.id, s => this.createStep(s), (node,s) => this.updateStep(node,s));
    });
  }
}

let pipWin = null;
let pipPending = false;
let triggerReconnect = null;
let framePending = false;
function requestRender() {
  if (framePending) return;
  framePending = true;
  requestAnimationFrame(() => { framePending = false; renderAllViews(); });
}
function renderAllViews() {
  for (const v of Array.from(store.views)) {
    if (v.isPip && (!pipWin || pipWin.closed)) {
      store.views.delete(v);
      continue;
    }
    v.render();
  }
}

function applyJob(job) {
  const previous = store.jobs.find(entry => entry.job_id === job.job_id);
  if (previous && jobIsActive(job) && (
    !jobIsActive(previous) || (previous.status === 'stopping' && job.status === 'running')
    || (previous.status === job.status && previous.elapsed_seconds > job.elapsed_seconds)
  )) return;
  const ordered = [...store.jobs.filter(entry => entry.job_id !== job.job_id), job].sort(sortJobs);
  store.jobs = [...ordered.filter(jobIsActive), ...ordered.filter(entry => !jobIsActive(entry)).slice(0, 30)];
  if (previous && jobIsActive(previous) && !jobIsActive(job)) signalCompletion(job.status === 'failed');
  requestRender();
}

function applyState(state) {
  store.state_rev = state.state_rev ?? store.state_rev;
  store.instance_id = state.instance_id ?? store.instance_id;
  store.progress_by_conv = state.progress_by_conv || {};
  const previousJobs = new Map(store.jobs.map(job => [job.job_id, job]));
  store.jobs = state.jobs || [];
  for (const job of store.jobs) {
    const prior = previousJobs.get(job.job_id);
    if (prior && jobIsActive(prior) && !jobIsActive(job)) signalCompletion(job.status === 'failed');
  }
  store.conversations = state.conversations || [];
  store.items = state.items || [];
  store.routing = state.routing || store.routing;
  store.settings = state.settings || store.settings;
  if (state.dock) store.dock = state.dock;
  store.progress = state.progress || { focus: '', steps: [], conv_id: null, updated_at: null };
  store.checkpoints = state.checkpoints || [];
  store.artifacts = state.artifacts || [];
  store.plans = state.plans || [];
  store.browser = state.browser || [];
  store.subagents = state.subagents || [];
  if (!store.artifacts.some(item => item.artifact_id === store.selectedArtifactId)) {
    store.selectedArtifactId = store.artifacts[0]?.artifact_id || null;
  }
}

function applyCall(msg) {
  const previous = store.items.find(x => x.id === msg.item.id);
  if (previous) store.items[store.items.indexOf(previous)] = msg.item;
  else store.items.push(msg.item);
  if (msg.conversation) {
    const index = store.conversations.findIndex(conv => conv.id === msg.conversation.id);
    if (index < 0) store.conversations.push(msg.conversation);
    else store.conversations[index] = msg.conversation;
  }
  if (msg.removed_conv_ids?.length) {
    const removed = new Set(msg.removed_conv_ids);
    store.conversations = store.conversations.filter(conv => !removed.has(conv.id));
  }
  if (msg.routing) store.routing = msg.routing;
  trackTurn(msg.item, previous);
  if (msg.removed_item_ids?.length) {
    const removed = new Set(msg.removed_item_ids);
    store.items = store.items.filter(item => {
      if (!removed.has(item.id)) return true;
      if (item.conv_id !== msg.conversation?.id) {
        const stats = store.conversations.find(conv => conv.id === item.conv_id)?.stats;
        if (stats) {
          stats.total--;
          if (item.category === 'write') stats.writes--;
          if (item.category === 'cmd') stats.cmds--;
          if (item.status === 'error') stats.errors--;
        }
      }
      return false;
    });
  }
  store.conversations.sort((a, b) => Number(b.pinned) - Number(a.pinned)
    || ((a.kind === 'verify') - (b.kind === 'verify')) || (b.updated_at - a.updated_at));
}

async function openPipWindow() {
  if (!('documentPictureInPicture' in window)) {
    throw new Error('当前浏览器不支持置顶悬浮窗，请使用 Edge 或 Chrome 打开。');
  }
  if (pipWin && !pipWin.closed) {
    pipWin.focus();
    return;
  }
  if (pipPending) return;
  pipPending = true;
  try {
    pipWin = await window.documentPictureInPicture.requestWindow({ width: 450, height: 560 });
  } catch (error) {
    throw new Error('无法打开置顶悬浮窗：' + (error?.message || '浏览器拒绝了悬浮窗请求'));
  } finally {
    pipPending = false;
  }
  const styleClone = pipWin.document.createElement('style');
  styleClone.textContent = document.getElementById('hudStyles').textContent;
  pipWin.document.head.appendChild(styleClone);
  pipWin.document.head.appendChild(document.querySelector('meta[name="hud-token"]').cloneNode());
  pipWin.document.body.innerHTML = '<div id="appRoot"></div>';
  const pipView = new HudView(pipWin.document, true);
  store.views.add(pipView);
  applyHudTheme(false);
  pipView.render();
  updateTitles();
  pipWin.addEventListener('pagehide', () => store.views.delete(pipView));
}

const mainView = new HudView(document, false);
store.views.add(mainView);

const systemTheme = window.matchMedia('(prefers-color-scheme: dark)');
function applyHudTheme(syncTitlebar = true) {
  const mode = localStorage.getItem('hud-theme') || 'system';
  const dark = mode === 'dark' || (mode === 'system' && systemTheme.matches);
  for (const view of store.views) {
    view.doc.documentElement.dataset.theme = dark ? 'dark' : 'light';
    const select = view.doc.querySelector('[data-act="set-theme"]');
    if (select) select.value = mode;
  }
  if (syncTitlebar) apiPost('/api/dock', { action: 'set_theme', dark }).catch(() => {});
}
systemTheme.addEventListener('change', () => applyHudTheme());
applyHudTheme();

setInterval(() => {
  const running = store.items.some(x => x.status === 'running');
  const activeJobs = store.jobs.some(jobIsActive);
  for (const view of store.views) {
    if (running) view.renderFocusBanner();
    if (activeJobs) view.renderJobTimers();
  }
}, 200);

function bootstrap() {
  let poll = null;
  let stream = null;
  let disconnected = false;
  let polling = false;
  const clearOffline = () => {
    store.online = true;
    disconnected = false;
    if (poll) { clearInterval(poll); poll = null; }
    for (const view of store.views) view.doc.querySelector('[data-error="offline"]')?.remove();
  };
  const fallback = async () => {
    if (polling) return;
    polling = true;
    try {
      await refreshState();
      const shouldReconnect = disconnected || !store.online || !stream || stream.readyState === EventSource.CLOSED;
      clearOffline();
      if (shouldReconnect && window.EventSource) connect();
      requestRender();
    } catch { /* Keep the last snapshot while offline. */ }
    finally { polling = false; }
  };
  triggerReconnect = fallback;
  const offline = () => {
    if (!disconnected) for (const view of store.views) view.showError('实时连接已断开，正在重连。可在偏好中刷新状态。', 'offline');
    disconnected = true;
    store.online = false;
    poll ??= setInterval(fallback, 5000);
    requestRender();
  };
  function connect() {
    try { stream?.close?.(); } catch {}
    stream = new EventSource('/events');
    stream.onerror = offline;
    stream.onmessage = ev => {
      let msg;
      try { msg = JSON.parse(ev.data); } catch { return; }
      if (msg.type === 'state' && msg.state) {
        if (msg.state.instance_id !== store.instance_id || msg.state_rev >= store.state_rev) applyState(msg.state);
        clearOffline();
      } else {
        if (msg.state_rev <= store.state_rev) return;
        store.state_rev = msg.state_rev;
        if (msg.type === 'upsert' && msg.item) applyCall(msg);
        else if (msg.type === 'job' && msg.job) applyJob(msg.job);
        else applyRuntimeEvent(msg);
      }
      requestRender();
    };
  }
  if (window.EventSource) connect();
  else { offline(); fallback(); }
  requestRender();
}

bootstrap();
