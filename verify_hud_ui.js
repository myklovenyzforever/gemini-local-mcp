// Offline browser fixture loaded by verify_wave3.py into a temporary Chromium profile.
(() => {
  const preferences = new Map();
  Object.defineProperty(window, 'localStorage', {value: {
    getItem: key => preferences.get(key) ?? null, setItem: (key, value) => preferences.set(key, String(value)),
  }});
  const fixture = window.hudFixture = {requests: [], copies: [], streams: [], rev: 1};
  fixture.send = message => fixture.streams.at(-1).onmessage({data: JSON.stringify(message)});
  window.EventSource = class {
    static CLOSED = 2;
    constructor(url) { this.url = url; fixture.streams.push(this); }
  };
  Object.defineProperty(navigator, 'clipboard', {value: {writeText: async text => { fixture.copies.push(text); }}});
  window.fetch = async (url, options = {}) => {
    const body = JSON.parse(options.body || '{}');
    fixture.requests.push([url, body]);
    let data = {ok: true};
    if (url === '/api/dock') data.dock = {...store.dock, follow_paused: false};
    if (url === '/api/turns/move' || url === '/api/checkpoints/revert') data.ok = false;
    if (url === '/api/ide/write') data = {ok: false, error: '保存冲突'};
    if (url === '/api/ide/roots') data = {...data, roots: ['project'], workspace_hint: 'project'};
    if (url === '/api/ide/list') data = {...data, entries: [], absolute_path: 'project/empty', parent: 'project'};
    if (url === '/api/ide/read') {
      const page = body.path === 'large.txt';
      const line = body.start_line || 1;
      fixture.readCount = (fixture.readCount || 0) + 1;
      data = {...data, path: body.path, text: page ? '引用行\n下一行\n' : ('编辑草稿#' + fixture.readCount),
        total_lines: page ? 5000 : 1, start_line: line, end_line: line + 1, next_start_line: page ? line + 400 : null,
        read_only: page, truncated: page};
    }
    if (url === '/api/state') {
      data = fixture.statePayload || {instance_id: 'fixture-restarted', state_rev: 1, conversations: [], items: []};
    }
    if (url === '/api/settings') data = {ok: true, settings: {...store.settings, ...body}};
    if (url === '/api/artifacts/preview') {
      data = {ok: true, artifact: {artifact_id: body.artifact_id || 'art', title: '交付报告', path: 'report.md', kind: 'markdown', conv_id: 'a', version: 1, render_mode: body.force ? 'pdf' : 'raw'}};
    }
    if (url === '/api/checkpoints/show') data = {...data, checkpoint: fixture.checkpoint, files: fixture.checkpoint.files};
    return {ok: true, json: async () => data};
  };
})();

// HUD ASSERTIONS
(async () => {
  const f = window.hudFixture;
  const assert = (value, message) => { if (!value) throw new Error(innerWidth + 'px · ' + message); };
  const frame = () => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
  const el = id => document.getElementById(id);
  const act = action => document.querySelector('[data-act="' + action + '"]');
  const conv = id => ({id, title: '对话' + id, workspace_hint: 'project/' + id, kind: 'gemini', stats: {total: 36}});
  const steps = Array.from({length: 12}, (_, n) => ({id: 's' + n, title: '步骤' + n, status: n < 2 ? 'done' : n === 2 ? 'in_progress' : 'pending'}));
  const item = n => ({id: n, conv_id: 'a', turn_index: 1, title: '活动 ' + n, status: 'done', tool: 'read_text',
    started_at: 1, time_str: '12:00', duration_ms: 3, category: 'read', preview: '预览内容', target_path: 'project/a'});
  f.checkpoint = {checkpoint_id: 'check', conv_id: 'a', recoverable: 'partial', files: [
    {path: 'change.py', recoverable: 'full', added_lines: 1, removed_lines: 1,
     diff: '--- a\n+++ b\n@@ -1 +1 @@\n-before\n+after',
     side_by_side: [{kind: 'modified', left_line: 1, right_line: 1, left: 'before', right: 'after'}]},
    {path: 'lost.py', recoverable: 'none', reason: '早期内容缺失'}, {path: 'half.py', recoverable: 'partial', reason: '缺少冲突检查摘要'}]};
  const items = Array.from({length: 36}, (_, n) => item(n+1));
  items[1].failed_checks = [{name: '构建检查', exit_code: 7, output: 'API_KEY=fixture-value'}];
  const progress = {focus: 'A focus', conv_id: 'a', steps};
  const state = {instance_id: 'fixture', state_rev: 1, conversations: [conv('a'),conv('b')], items, progress, progress_by_conv: {a: progress},
    settings: {tool_profile: 'all', desktop_enabled: false}, routing: {mode: 'auto', target_conv_id: 'a', hide_verify: true},
    plans: [{plan_id: 'p', title: '发布计划', conv_id: 'a', applied: true}], checkpoints: [f.checkpoint],
    artifacts: [{artifact_id: 'art', title: '交付报告', path: 'report.md', kind: 'markdown', conv_id: 'a', version: 1}]};
  f.statePayload = {...state, instance_id: 'fixture-restarted', state_rev: 1};
  const send = (type, body) => f.send({type, ...body, state_rev: ++f.rev});
  assert(f.streams.length === 1 && f.streams[0].url === '/events', 'one initial EventSource');
  assert(!f.requests.some(([url]) => url === '/api/state'), 'no duplicate initial GET');
  f.send({type: 'state', state, state_rev: 1});
  await frame();
  assert(el('projectName').textContent === 'a' && el('projectName').title === 'project/a', 'project path');
  assert(el('workspaceLockTag').hidden && el('workspaceScopeStatus').textContent === '默认授权范围', 'default workspace scope');
  assert([...el('profileSelect').options].some(option => option.value === 'lean_coding' && option.textContent === '极简编程（14 核心）'), 'lean coding option');
  const hints = [...el('workspaceHints').options].map(option => option.value);
  assert(hints.includes('project/a') && hints.includes('project/b'), 'workspace hints from conversations');
  el('profileSelect').value = 'lean_coding';
  el('profileSelect').dispatchEvent(new Event('change', {bubbles: true}));
  await frame();
  assert(f.requests.some(([url, body]) => url === '/api/settings' && body.tool_profile === 'lean_coding'), 'lean coding settings round trip');
  assert(el('profileSelect').value === 'lean_coding', 'lean coding selection retained');
  document.querySelector('.project-menu').open = true;
  el('workspacePathInput').value = 'project/b';
  act('pin-workspace').click();
  await frame();
  assert(f.requests.some(([url, body]) => url === '/api/settings' && body.active_workspace === 'project/b'), 'pin workspace settings round trip');
  assert(!el('workspaceLockTag').hidden && el('workspaceScopeStatus').textContent === '已锁定工作区沙箱', 'locked workspace badge');
  assert(el('projectName').textContent === 'a' && el('projectName').title === 'project/a', 'badge preserves project text and title');
  assert(document.documentElement.scrollWidth <= innerWidth, 'open workspace panel has no overflow');
  act('clear-workspace').click();
  await frame();
  assert(f.requests.some(([url, body]) => url === '/api/settings' && body.active_workspace === null), 'clear workspace settings round trip');
  assert(el('workspaceLockTag').hidden && el('workspaceScopeStatus').textContent === '默认授权范围', 'workspace unlocked UI');
  document.querySelector('.project-menu').open = false;
  assert(!el('progressPanel').querySelector('.progress-steps') && el('progressPanel').textContent.includes('3/12'), 'compact 12-step plan');
  assert(document.querySelectorAll('.mode-tabs button').length === 4, 'four modes');
  assert(document.documentElement.scrollWidth <= innerWidth, 'no horizontal overflow');
  if (innerWidth <= 520) {
    assert(el('activityView').getBoundingClientRect().height > 210, 'feed visible on first screen');
    assert(store.diffMode === 'unified', 'initial unified diff');
  } else assert(store.diffMode === 'side', 'wide initial side by side');
  const slider = el('dockRatioSlider');
  assert(slider.min === '25' && slider.max === '80' && slider.value === '75' && slider.step === '1', 'range');
  const dockBox = slider.closest('.dock-strip').getBoundingClientRect();
  assert(dockBox.height < 45 && el('dockRatioBadge').getBoundingClientRect().right <= innerWidth, 'single-line dock strip');
  send('dock', {dock: {...store.dock, clamped: true, hud_width_px: 360, effective_ratio: .64, follow_paused: true}});
  await frame();
  assert(el('dockRatioBadge').textContent.includes('360 px') && slider.getAttribute('aria-valuetext').includes('64%'), 'clamped ratio');
  el('dockFollowBtn').click();
  await frame();
  assert(f.requests.some(([url, body]) => url === '/api/dock' && body.action === 'resume_follow'), 'resume paused follow');
  const theme = act('set-theme');
  theme.value = 'dark';
  theme.dispatchEvent(new Event('change', {bubbles: true}));
  assert(document.documentElement.dataset.theme === 'dark' && f.requests.at(-1)[1].dark, 'native theme sync');

  const search = el('searchBox'), card = document.querySelector('[data-turn]'), step = document.querySelector('details.step');
  const scroll = el('activityView');
  const flood = async () => {
    for (let i=0; i<60; i++) send('upsert', {item: {...items[0], duration_ms: i}});
    await frame();
  };
  search.focus();
  search.value = '活动';
  search.dispatchEvent(new CompositionEvent('compositionstart', {bubbles:true}));
  search.dispatchEvent(new InputEvent('input', {bubbles:true, isComposing:true}));
  search.setSelectionRange(1,1);
  scroll.scrollTop = 150;
  const position = scroll.scrollTop;
  let renders = 0;
  const original = mainView.render.bind(mainView);
  mainView.render = () => { renders++; original(); };
  await flood();
  assert(renders === 1, 'events batched into one frame');
  assert(search === el('searchBox') && document.activeElement === search && search.selectionStart === 1, 'IME focus and caret');
  assert(card === document.querySelector('[data-turn]') && step === document.querySelector('details.step'), 'keyed turn and item');
  assert(scroll.scrollTop === position && position > 0 && !step.querySelector('.step-detail'), 'scroll and lazy closed details');
  search.dispatchEvent(new CompositionEvent('compositionend', {bubbles:true}));
  step.open = true;
  await frame();
  assert(step.querySelector('.step-detail pre')?.textContent === '预览内容', 'visible details loaded');
  act('start-rename').click();
  const rename = el('renameInput');
  rename.value = '改名草稿';
  rename.setSelectionRange(2,2);
  await flood();
  assert(rename === el('renameInput') && rename.value === '改名草稿' && rename.selectionStart === 2, 'rename draft');
  act('start-merge').click();
  const merge = el('mergeTargetSelect');
  merge.value = 'b';
  await flood();
  assert(merge === el('mergeTargetSelect') && merge.value === 'b', 'merge selection');
  mainView.inlineMode = mainView.editingConv = null;
  const select = card.querySelector('select');
  select.value = 'b';
  select.dispatchEvent(new Event('change', {bubbles:true}));
  await frame();
  assert(el('hudErrors').textContent.includes('移动轮次失败'), 'rejected move persists');
  act('dismiss-error').click();

  const note = el('promptNoteInput');
  el('promptBasket').open = true;
  note.value = '对话 A 备注';
  note.dispatchEvent(new InputEvent('input', {bubbles:true}));
  act('clip-handoff').click();
  await frame();
  const handoff = el('promptPreview').textContent;
  for (const mark of ['对话a','发布计划','已执行','退出码 7','change.py','交付报告']) assert(handoff.includes(mark), 'handoff ' + mark);
  assert(!handoff.includes('fixture-value'), 'export redaction');
  const copy = act('clip-copy');
  copy.focus();
  copy.click();
  await frame();
  assert(f.copies.at(-1) === handoff && document.activeElement === copy, 'exact preview and local clipboard focus');
  assert(el('clipCount').textContent.includes([...handoff].length + ' 字'), 'total character count');
  document.querySelector('.conv-pill[data-cid="b"]').click();
  await frame();
  assert(note.value === '' && !el('promptPreview').textContent && el('progressPanel').hidden, 'conversation B isolation');
  document.querySelector('.conv-pill[data-cid="a"]').click();
  await frame();
  assert(note.value === '对话 A 备注' && el('promptPreview').textContent === handoff, 'restore A basket');
  const failed = {...progress, steps: steps.map((s,i) => i === 3 ? {...s,status:'failed'} : s)};
  send('progress', {progress: failed, progress_by_conv: {a: failed}});
  await frame();
  assert(el('progressPanel').querySelector('.progress-step.failed'), 'failed step expands plan');
  act('toggle-progress').click();
  el('promptBasket').open = false;

  await mainView.changeMode('files');
  assert(el('ideEntries').querySelector('[data-act="ide-parent"]'), 'empty directory parent');
  assert(document.querySelector('[data-act="ide-pin-workspace"]'), 'IDE pin workspace action');
  assert(document.documentElement.scrollWidth <= innerWidth, 'file toolbar has no horizontal overflow');
  await mainView.runWorkbenchAction('ide-pin-workspace');
  await frame();
  assert(f.requests.some(([url, body]) => url === '/api/settings' && body.active_workspace === 'project/empty'), 'IDE pins current directory');
  await mainView.runWorkbenchAction('clear-workspace');
  await frame();
  await mainView.openIdeFile('small.txt');
  const editor = el('ideEditorArea');
  editor.focus();
  editor.value = '编辑中草稿';
  editor.setSelectionRange(2,4);
  editor.dispatchEvent(new InputEvent('input', {bubbles:true}));
  await flood();
  assert(editor === el('ideEditorArea') && document.activeElement === editor && editor.selectionEnd === 4 && editor.value === '编辑中草稿', 'editor identity');
  await mainView.runWorkbenchAction('ide-save');
  assert(el('hudErrors').textContent.includes('保存冲突') && editor.value === '编辑中草稿', 'conflict keeps draft');
  editor.value = mainView.ideFile.baseline;
  await mainView.openIdeFile('large.txt');
  await mainView.runWorkbenchAction('ide-next');
  assert(editor.readOnly && el('ideRange').textContent.includes('401'), 'next page');
  await mainView.runWorkbenchAction('ide-clip-selection');
  assert(el('promptChips').textContent.includes('L401-L402'), 'absolute clip line range');
  await mainView.runWorkbenchAction('ide-prev');
  assert(mainView.ideFile.start_line === 1, 'previous page');
  el('ideLineInput').value = '4500';
  await mainView.runWorkbenchAction('ide-jump');
  assert(mainView.ideFile.start_line === 4500, 'line jump');
  store.inspectorTab = 'checkpoints';
  await mainView.loadCheckpoint('check');
  const files = [...document.querySelectorAll('details.diff-file')];
  assert(files.length === 3 && files[0].open && !files[1].open, 'per-file folding');
  assert(files[0].querySelector('.diff-content').textContent.includes('after'), 'first open diff rendered immediately');
  assert(files[1].querySelector('button').disabled && files[1].textContent.includes('早期内容缺失'), 'unrecoverable reason');
  assert(files[2].textContent.includes('部分可恢复'), 'partial recovery');
  // FE-L2: --aura ambient glow mounted on topbar
  assert(getComputedStyle(document.querySelector('.topbar')).backgroundImage.includes('radial-gradient'), 'AGY aura mounted on topbar');
  // FE-M1: Office/artifact force refresh forwards force: true
  store.inspectorTab = 'artifacts';
  mainView.renderInspector();
  await frame();
  act('refresh-artifact').click();
  await frame();
  assert(f.requests.some(([url, body]) => url === '/api/artifacts/preview' && body.force === true), 'force refresh passes force=true');
  // FE-L1: Explicit reload button reloads open clean file
  await mainView.changeMode('files');
  await mainView.openIdeFile('small.txt');
  const beforeReload = el('ideEditorArea').value;
  el('ideReloadBtn').click();
  await frame();
  assert(el('ideEditorArea').value !== beforeReload, 'reload button refreshes open file');
  // FE-M3: 48-char long conversation title in __all__ never clips turn select at 360/480px
  await mainView.changeMode('feed');
  store.conversations[0].title = '超长对话标题测试用于验证窄栏下绝对不会把轮次归类下拉框挤出卡片右边界四十八字';
  selectConversation('__all__');
  mainView.renderFeedOnly();
  await frame();
  const moveSelect = document.querySelector('.turn-card select[data-act="move-turn"]');
  const selRect = moveSelect.getBoundingClientRect();
  assert(selRect.width >= 48 && selRect.right <= innerWidth + 1, 'long title keeps move-turn select visible');
  // FE-L3: PiP rejection surfaces persistent error bar without unhandled rejection
  window.documentPictureInPicture = {requestWindow: () => Promise.reject(new Error('fixture denied'))};
  act('open-pip').click();
  await frame();
  assert(el('hudErrors').textContent.includes('fixture denied'), 'PiP rejection shows error bar');
  // FE-H1: Offline -> refresh-state heals online status, clears offline bar, and opens fresh EventSource
  const streamsBefore = f.streams.length;
  f.streams.at(-1).onerror();
  await frame();
  assert(document.querySelector('[data-error="offline"]') && el('connDot').classList.contains('offline'), 'persistent offline feedback');
  act('refresh-state').click();
  await frame();
  assert(!document.querySelector('[data-error="offline"]') && !el('connDot').classList.contains('offline') && f.streams.length > streamsBefore, 'SSE self-heals after restart');
  return true;
})();
