const $ = (s) => document.querySelector(s);
const escape = (x) =>
  String(x ?? '').replace(
    /[&<>"']/g,
    (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]
  );
const label = {
  queued: '待启动',
  api_queued: '等待 API',
  awaiting_result: '等待宿主回传',
  running: 'API 执行中',
  completed: '加工完成，待人工审核',
  stale: '输入或编辑冲突',
  failed: '失败',
  uncertain: '远端结果不确定，请显式重试',
  cancelled: '已取消',
  pending: '待处理',
  claimed: '已建立修订任务',
  dismissed: '人工判定无影响',
  resolved: '已核查',
  checked: '依赖可用',
  needs_review: '依赖待核查',
  blocked: '依赖受限',
  unknown: '尚未核查',
};
const reviewLabel = { approved: '通过', withdrawn: '已撤回', rejected: '退回', draft: '待核对' };

let authorized = false;
let overview = null;
let tab = 'domains';
let current = null;
let currentJob = null;
let dirty = false;
let detailRevision = 0;
let selectedDetail = null;
let searchActive = false;
let listRevision = 0;

// 按对象 ID 记录批量勾选瞬间冻结的版本与基线快照，刷新或切换时绝不跨版本继承。
const batchSelection = new Map();

function resetBatchConfirm() {
  const confirmBox = $('#wiki-batch-confirm');
  if (confirmBox) confirmBox.checked = false;
}

function message(t) {
  $('#wiki-message').textContent = t;
}

async function request(url, body) {
  const r = await fetch(url, {
    cache: 'no-store',
    ...(body === undefined
      ? {}
      : {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(body),
        }),
  });
  const d = await r.json();
  if (!r.ok) throw Error(d.error?.message || d.detail || `请求失败 ${r.status}`);
  return d;
}

function writes() {
  document.querySelectorAll('[data-write]').forEach((b) => {
    b.disabled = !authorized;
  });
}

async function command(operation, args = {}) {
  if (!authorized) throw Error('请通过本机管理入口打开');
  const r = await request('/api/manage/commands', {
    id: crypto.randomUUID().replaceAll('-', ''),
    action: 'knowledge.apply',
    payload: { operation, arguments: args },
  });
  message(`操作已入队 ${r.id}，等待后台实际生效`);
  await operations();
  return r;
}

async function operations() {
  const d = await request('/api/manage/operations');
  $('#wiki-operations').innerHTML = d.items
    .slice(0, 30)
    .map(
      (o) =>
        `<p>${escape(o.action)} · ${escape(o.state)} ${escape(o.result?.code || '')} ${escape(o.result?.message || '')}${o.result?.results ? escape(JSON.stringify(o.result.results)) : ''}</p>`
    )
    .join('');
}

function card(title, subtitle, attrs = '') {
  return `<div class="wiki-card"><button ${attrs}>${escape(title)}</button><small>${escape(subtitle)}</small></div>`;
}

function objectSummaryStatus(o) {
  if (!o.current_version) return '候选待审核';
  if (o.formally_available) return label[o.dependency_state] || '正式版本可用';
  if (o.current_review_state === 'withdrawn') return '正式审核已撤回（当前不可用）';
  if (o.current_review_state === 'rejected') return '正式审核已退回（当前不可用）';
  if (o.current_review_state && o.current_review_state !== 'approved')
    return '正式版本未通过审核（当前不可用）';
  return `${label[o.dependency_state] || '依赖受限'}（当前不可用）`;
}

function candidateDiffSummary(o) {
  if (!o.candidate_version) return '暂无候选版本';
  if (!o.current_version) return '尚无正式版（新建候选）';
  const currentNote = o.formally_available
    ? ''
    : `；当前正式版${o.current_review_state === 'withdrawn' ? '审核已撤回' : '当前不可用'}`;
  if (!o.candidate_differs_from_current) {
    return `与当前正式版相同（版本 ${o.current_version}${currentNote}）`;
  }
  const diffs = [];
  if (o.candidate_title_differs) diffs.push('标题');
  if (o.candidate_content_differs) diffs.push('内容');
  const diffKind = diffs.length ? `${diffs.join('与')}不同` : '新候选版本';
  const formalTitle = o.current_title || o.title;
  return `与正式版不同（${diffKind}；正式版：${formalTitle} · ${o.current_version}${currentNote}）`;
}

function snapshotFromObject(o) {
  return {
    object_id: o.id,
    kind: o.kind,
    version_id: o.candidate_version,
    title: o.candidate_title || o.title,
    expected_current: o.current_version ?? null,
    expected_revision: o.edit_revision,
    expected_review_state: o.candidate_review_state ?? 'draft',
    expected_current_review_state: o.current_version ? (o.current_review_state ?? 'draft') : null,
    candidate_dependency_state: o.candidate_dependency_state ?? 'unknown',
    dependency_state: o.dependency_state ?? 'unknown',
    formally_available: Boolean(o.formally_available),
    diff_summary: candidateDiffSummary(o),
  };
}

function matchesSnapshot(o, snap) {
  const currentReview = o?.current_version ? (o.current_review_state ?? 'draft') : null;
  return (
    Boolean(o && snap && o.candidate_version) &&
    o.id === snap.object_id &&
    o.candidate_version === snap.version_id &&
    (o.candidate_title || o.title) === snap.title &&
    (o.current_version ?? null) === snap.expected_current &&
    o.edit_revision === snap.expected_revision &&
    (o.candidate_review_state ?? 'draft') === snap.expected_review_state &&
    currentReview === snap.expected_current_review_state &&
    (o.candidate_dependency_state ?? 'unknown') === snap.candidate_dependency_state &&
    (o.dependency_state ?? 'unknown') === snap.dependency_state &&
    Boolean(o.formally_available) === snap.formally_available
  );
}

function isBatchSelected(o) {
  const snap = batchSelection.get(o.id);
  return Boolean(snap && matchesSnapshot(o, snap));
}

function renderBatchSummary() {
  const box = $('#wiki-batch-selected');
  if (!box) return;
  if (searchActive) {
    box.innerHTML = batchSelection.size
      ? `<p>当前为筛选检索结果视图，不可直接批量提交；其他列表暂存了 ${batchSelection.size} 项勾选，返回对应列表后请重新核对。</p>`
      : '<p>当前为筛选检索结果视图，无可批选版本。</p>';
    return;
  }
  if (!['items', 'pages'].includes(tab)) {
    box.innerHTML = batchSelection.size
      ? `<p>当前视图无可批选版本；另有 ${batchSelection.size} 项勾选暂存在列表视图，请切换到“知识条目”或“专题 Wiki”重新核对。</p>`
      : '<p>尚未勾选版本。</p>';
    return;
  }
  const visible = [...document.querySelectorAll('#wiki-list [data-batch-version]:checked')];
  const hiddenCount = Math.max(0, batchSelection.size - visible.length);
  const hiddenNote = hiddenCount
    ? `<p>另在其他列表暂存了 ${hiddenCount} 项（不会随本次提交）。</p>`
    : '';
  if (!visible.length) {
    box.innerHTML = `<p>当前列表尚未勾选版本。</p>${hiddenNote}`;
    return;
  }
  const items = visible.map((input) => {
    const snap = batchSelection.get(input.dataset.batchObject);
    const title = snap?.title || input.dataset.batchTitle || '';
    const version = snap?.version_id || input.dataset.batchVersion || '';
    const diff = snap?.diff_summary || '';
    return `<li><strong>${escape(title)}</strong> · 版本 ${escape(version)}${diff ? ` · ${escape(diff)}` : ''}</li>`;
  });
  box.innerHTML = `<p>当前列表已勾选 ${visible.length} 项：</p><ul>${items.join('')}</ul>${hiddenNote}`;
}

function reconcileBatchSelection() {
  if (!overview?.available || !batchSelection.size) {
    renderBatchSummary();
    return;
  }
  const dropped = [];
  for (const [oid, snap] of [...batchSelection.entries()]) {
    const obj = overview.objects.find((item) => item.id === oid);
    if (!matchesSnapshot(obj, snap)) {
      batchSelection.delete(oid);
      dropped.push(`${snap.title}（${snap.version_id}）`);
    }
  }
  if (dropped.length) {
    resetBatchConfirm();
    message(
      `目标版本、审核状态或正式基线已更新，已自动取消勾选，请重新核对：${dropped.join('、')}`
    );
  }
}

function batchRowHtml(o) {
  const cardTitle = o.current_version ? o.current_title || o.title : o.candidate_title || o.title;
  const cardSub = o.current_version
    ? `${objectSummaryStatus(o)} · 正式版本 ${o.current_version}`
    : `候选待审核 · 最新候选 ${o.candidate_version || '无'}`;
  const targetTitle = o.candidate_title || o.title;
  const targetReview =
    reviewLabel[o.candidate_review_state] || o.candidate_review_state || '待核对';
  const diffText = candidateDiffSummary(o);
  const checked = isBatchSelected(o) ? 'checked' : '';
  const batchControl = o.candidate_version
    ? `<label class="wiki-batch-item${o.candidate_differs_from_current ? ' is-diff' : ''}">` +
      `<input type="checkbox" data-batch-version="${escape(o.candidate_version)}" ` +
      `data-batch-object="${escape(o.id)}" ` +
      `data-batch-title="${escape(targetTitle)}" ` +
      `data-batch-current="${escape(o.current_version || '')}" ` +
      `data-batch-revision="${escape(o.edit_revision)}" ` +
      `data-batch-review-state="${escape(o.candidate_review_state || 'draft')}" ` +
      `data-batch-current-review-state="${escape(o.current_version ? o.current_review_state || 'draft' : '')}" ${checked}>` +
      `<span class="wiki-batch-meta">` +
      `<strong>批选目标：${escape(targetTitle)}</strong>` +
      `<small>版本 ${escape(o.candidate_version)} · 审核 ${escape(targetReview)} · ${escape(diffText)}</small>` +
      `</span></label>`
    : '';
  return `<div class="wiki-list-entry">${batchControl}${card(cardTitle, cardSub, `data-object="${escape(o.id)}"`)}</div>`;
}

function lists() {
  listRevision++;
  searchActive = false;
  if (!overview?.available) {
    $('#wiki-list').textContent = overview?.message || '尚无内容';
    renderBatchSummary();
    return;
  }
  const objects = overview.objects;
  if (tab === 'domains') {
    $('#wiki-list').innerHTML =
      overview.domains
        .map(
          (d) =>
            `<h2>${escape(d.data.name)}</h2><p>${escape(d.data.scope)}</p>${overview.domain_topics
              .filter((x) => x.domain_id === d.id)
              .map((rel) => {
                const t = overview.topics.find((item) => item.id === rel.topic_id);
                const os = objects.filter((o) => o.topic_id === rel.topic_id);
                const usable = os.filter((o) => o.formally_available).length;
                const pendingReview = os.filter(
                  (o) => o.current_version && !o.formally_available
                ).length;
                const candidates = os.filter((o) => !o.current_version).length;
                return card(
                  t?.data.name || rel.topic_id,
                  `${usable} 项可用内容 · ${pendingReview} 项待核 · ${candidates} 项候选`,
                  `data-topic="${escape(rel.topic_id)}"`
                );
              })
              .join('')}`
        )
        .join('') || '<p>尚未配置领域。可在加工与维护中建立导航。</p>';
  }
  if (['items', 'pages'].includes(tab)) {
    $('#wiki-list').innerHTML =
      objects
        .filter((o) => o.kind === (tab === 'items' ? 'item' : 'page'))
        .map(batchRowHtml)
        .join('') || '<p>尚无内容。先创建加工任务并回传结果。</p>';
  }
  if (tab === 'jobs') {
    $('#wiki-list').innerHTML =
      overview.jobs
        .map((j) => card(j.job_type, jobSubtitle(j), `data-job="${escape(j.id)}"`))
        .join('') || '<p>尚无加工任务。</p>';
  }
  if (tab === 'impacts') {
    $('#wiki-list').innerHTML =
      overview.impacts
        .map((i) => card(i.reason, label[i.state], `data-impact="${escape(i.id)}"`))
        .join('') || '<p>未发现待处理变化。</p>';
  }
  document
    .querySelectorAll('[data-tab]')
    .forEach((b) => b.classList.toggle('active', b.dataset.tab === tab));
  renderBatchSummary();
}

function citations(content) {
  const ids = content.citations || [];
  return ids
    .map(
      (a) =>
        `<p><button data-segment="${escape(a.segment_id)}">查看${a.source_part === 'attachment' ? '附件' : '正文'}依据${a.page_number ? ' · 第 ' + a.page_number + ' 页' : ''}</button> <q>${escape(a.quote)}</q></p>`
    )
    .join('');
}

function contentView(v) {
  const c = v.content;
  if (c.sections) {
    return `<p>${escape(c.overview)}</p><p>${escape(c.coverage)}</p>${c.sections
      .map(
        (s) =>
          `<h3>${escape(s.title)}${s.human_maintained ? ' · 人工维护' : ''}</h3><p>${escape(s.text)}</p><small>知识版本 ${s.knowledge_versions.map(escape).join('、')}</small>${s.knowledge_versions
            .map((id) => `<button data-knowledge-version="${escape(id)}">阅读知识与依据</button>`)
            .join('')}`
      )
      .join(
        ''
      )}<p class="wiki-warning">证据缺口：${escape(c.limitations.join('；') || '未报告；仍需核查覆盖')}</p>`;
  }
  return `<h3>${escape(c.statement)}</h3><p>性质：${escape(c.nature)}</p><p>条件：${escape(c.conditions.join('；'))}</p><p>例外：${escape(c.exceptions.join('；'))}</p><p>地区：${escape(c.regions?.join('、') || '未知')}；主体：${escape(c.subjects?.join('、') || '未知')}</p><p>适用期间：${escape(c.valid_from || '未知')} 至 ${escape(c.valid_to || (c.valid_to_kind === 'open_ended' ? '未规定终止' : '待核实'))} · 人工核验：${c.applicability_verified ? '是' : '否'}</p><p>${escape(c.reasoning)}</p>${temporalView(c)}${citations(c)}<p class="wiki-warning">证据缺口：${escape(c.limitations.join('；') || '未报告；仍需核查覆盖')}</p>`;
}

function detailStatusLead(o) {
  if (!o.current_version) {
    if (o.review_state === 'rejected') return '候选已退回';
    if (o.review_state === 'withdrawn') return '候选审核已撤回';
    return o.preview_available
      ? '候选来源可用，等待审核'
      : label[o.dependency_state] || o.dependency_state;
  }
  if (o.formally_available) {
    return label[o.dependency_state] || '正式版本可用';
  }
  const reasons = [];
  if (o.review_state === 'withdrawn') reasons.push('正式审核已撤回');
  else if (o.review_state === 'rejected') reasons.push('正式审核已退回');
  else if (o.review_state && o.review_state !== 'approved') reasons.push('正式版本未通过审核');
  if (o.dependency_state && o.dependency_state !== 'checked') {
    reasons.push(label[o.dependency_state] || o.dependency_state);
  }
  return `正式版本不可用（${reasons.join('，') || label[o.dependency_state] || '待核查'}）`;
}

function renderTopicDetail(topicId) {
  const t = overview?.topics?.find((item) => item.id === topicId);
  if (!t) return;
  detailRevision++;
  selectedDetail = { kind: 'topic', id: t.id };
  current = null;
  currentJob = null;
  dirty = false;
  $('#wiki-detail').innerHTML =
    `<h2>${escape(t.data.name)}</h2><p>问题：${escape(t.data.questions?.join('；'))}</p>` +
    `${
      overview.objects
        .filter((o) => o.topic_id === t.id)
        .map((o) =>
          card(
            o.current_version ? o.current_title || o.title : o.candidate_title || o.title,
            o.formally_available ? '正式版本可阅读' : objectSummaryStatus(o),
            `data-object="${escape(o.id)}"`
          )
        )
        .join('') || '<p>覆盖缺口：尚无内容，请选择资料创建加工任务。</p>'
    }`;
  $('#wiki-topic').value = t.id;
}

function renderImpactDetail(impactId) {
  const i = overview?.impacts?.find((item) => item.id === impactId);
  if (!i) return;
  detailRevision++;
  selectedDetail = { kind: 'impact', id: i.id };
  current = null;
  currentJob = null;
  dirty = false;
  const isUnclaimed = i.reason === 'unclaimed_material';
  const closeBtn = isUnclaimed
    ? `<button data-first-published="${escape(i.id)}" data-write>确认首次启用</button>`
    : `<button data-revision-resolved="${escape(i.id)}" data-write>确认修订已发布</button>`;
  const hint =
    isUnclaimed && i.state === 'claimed'
      ? `<p class="wiki-warning">已认领任务 ${escape(i.data?.job_id || '')}：请完成提取与人工审核正式启用后点击“确认首次启用”，不能用无影响替代。</p>`
      : '';
  $('#wiki-detail').innerHTML =
    `<h2>变化核查</h2><p>${escape(i.reason)} · ${escape(label[i.state])}</p>${hint}<pre>${escape(JSON.stringify(i.data, null, 2))}</pre><label>归属专题<select id="wiki-impact-topic">${overview.topics.map((t) => `<option value="${escape(t.id)}">${escape(t.data.name)}</option>`).join('')}</select></label><label>核查理由<textarea id="wiki-impact-reason"></textarea></label><button data-resolve="${escape(i.id)}" data-write>建立加工或修订任务</button><button data-dismiss="${escape(i.id)}" data-write>记录为无内容影响</button>${closeBtn}`;
  writes();
}

async function object(id) {
  const revision = ++detailRevision;
  selectedDetail = { kind: 'object', id };
  history.replaceState(null, '', '#object/' + encodeURIComponent(id));
  const o = await request('/api/knowledge/objects/' + encodeURIComponent(id));
  if (revision !== detailRevision) return;
  current = o;
  currentJob = null;
  dirty = false;
  const published = o.versions.find((v) => v.id === o.current_version);
  const publishedIds = new Set((o.publications || []).map((p) => p.version_id));
  const statusLead = detailStatusLead(o);
  $('#wiki-detail').innerHTML =
    `<h2>${escape(published?.title || o.title)}</h2>` +
    `<p class="wiki-status">${escape(statusLead)} · 人工审核 ${escape(reviewLabel[o.review_state] || o.review_state)} · 编辑修订 ${o.edit_revision}</p>` +
    `<p>${published ? (o.formally_available ? '当前正式版本 ' : '发布历史版本（当前受限） ') + escape(published.id) : '尚无正式版本；以下为候选内容'}</p>` +
    `${published ? contentView(published) : ''}` +
    `<h3>候选与历史版本</h3>` +
    `${o.versions
      .map((v) => {
        const versionTag =
          v.id === o.current_version
            ? o.formally_available
              ? ' · 当前正式版本'
              : ' · 发布历史版本（当前不可用）'
            : publishedIds.has(v.id)
              ? ' · 历史已发布版本'
              : '';
        const versionReview = v.review_state
          ? ` · 审核 ${reviewLabel[v.review_state] || v.review_state}`
          : '';
        const versionDep = v.dependency_state
          ? ` · ${label[v.dependency_state] || v.dependency_state}`
          : '';
        const isPublishedVersion = v.id === o.current_version || publishedIds.has(v.id);
        const canExport =
          isPublishedVersion ||
          (!['withdrawn', 'rejected'].includes(v.review_state) &&
            (o.kind !== 'item' || v.dependency_state === 'checked'));
        const exportLabel =
          isPublishedVersion && (v.id !== o.current_version || !o.formally_available)
            ? '导出历史快照'
            : '导出 Markdown';
        const exportHref = isPublishedVersion
          ? `/api/knowledge/objects/${encodeURIComponent(o.id)}/export?version=${encodeURIComponent(v.id)}`
          : `/api/knowledge/objects/${encodeURIComponent(o.id)}/export?version=${encodeURIComponent(v.id)}&preview=true`;
        return (
          `<section class="wiki-version"><h4>${escape(v.title)}</h4>` +
          `<small>${escape(v.id)} · ${escape(v.created_at)} · ${escape(v.origin)}${escape(versionTag)}${escape(versionReview)}${escape(versionDep)}</small>` +
          `<details ${!published ? 'open' : ''}><summary>阅读版本</summary>${contentView(v)}</details>` +
          `<div class="wiki-actions"><button data-diff="${escape(v.id)}">查看差异</button><button data-edit="${escape(v.id)}" data-write>编辑为新草稿</button><button data-precheck="${escape(v.id)}" data-write>发起 AI 预审</button><button data-review="${escape(v.id)}" data-decision="approved" data-write>人工审核通过</button><button data-review="${escape(v.id)}" data-decision="rejected" data-write>退回</button><button data-review="${escape(v.id)}" data-decision="withdrawn" data-write>撤回审核</button><button data-publish="${escape(v.id)}" data-write>${o.kind === 'page' ? '发布 Wiki' : '启用正式知识'}</button>${canExport ? `<a href="${exportHref}">${exportLabel}</a>` : `<span>预览不可用</span>`}</div></section>`
        );
      })
      .join('')}` +
    `<label>审核理由<textarea id="wiki-review-reason" placeholder="说明条件、例外、适用范围和依据核对情况"></textarea></label>` +
    `<label><input id="wiki-confirm" type="checkbox">我已核对该版本及其全部依据，确认本次操作</label>` +
    `<h3>审核与预审记录</h3>${o.reviews.map((r) => `<p>${escape(r.actor)} · ${escape(r.decision)} · ${escape(r.reason)}</p>`).join('') || '<p>尚无审核记录</p>'}` +
    `<div id="wiki-editor"></div><pre id="wiki-diff" hidden></pre>`;
  writes();
}

async function job(id) {
  const revision = ++detailRevision;
  selectedDetail = { kind: 'job', id };
  history.replaceState(null, '', '#job/' + encodeURIComponent(id));
  const j = await request('/api/knowledge/jobs/' + encodeURIComponent(id));
  if (revision !== detailRevision) return;
  currentJob = j;
  current = null;
  dirty = false;
  $('#wiki-detail').innerHTML =
    `<h2>加工任务 · ${escape(j.job_type)}</h2><p class="wiki-status">${escape(label[j.state])}</p><p>任务 ${escape(j.id)}</p><p>输入摘要 ${escape(j.input_digest)}</p><p class="wiki-warning">${escape(j.error?.code || '')} ${escape(j.error?.message || '候选生成后仍需人工审核与正式启用/发布。')}</p><div class="wiki-actions"><button data-job-start="host" data-write>交给 Codex/Hermes</button><button data-job-start="api" data-write>使用配置的模型 API</button><button data-job-action="retry" data-write>新建尝试 / 更新输入</button><button data-job-action="cancel" data-write>取消任务</button><button id="wiki-package">下载任务包</button></div><label>提交宿主加工结果<input id="wiki-result-file" type="file" accept="application/json,.json" data-write></label><h3>冻结输入</h3><p>资料 ${j.package.sources.length} 份；知识 ${j.package.knowledge_versions.length} 条</p>${j.result?.versions?.map((vid) => `<p>已保存候选 ${escape(vid)}</p>`).join('') || ''}${precheckView(j)}<p>预审问题：${escape(j.result?.findings?.join('；') || '无回传')}</p>`;
  writes();
}

function editVersion(id) {
  detailRevision++;
  const v = current.versions.find((item) => item.id === id);
  let fields = '';
  if (current.kind === 'item') {
    fields = `<label>核心陈述<textarea name="statement">${escape(v.content.statement)}</textarea></label>${[
      'conditions',
      'exceptions',
      'limitations',
    ]
      .map(
        (k) =>
          `<label>${{ conditions: '条件', exceptions: '例外', limitations: '缺口' }[k]}（每行一项）<textarea name="${k}">${escape(v.content[k].join('\n'))}</textarea></label>`
      )
      .join('')}`;
    fields += `<label>适用开始日期<input name="valid_from" type="date" value="${escape(v.content.valid_from || '')}"></label><label>适用结束日期<input name="valid_to" type="date" value="${escape(v.content.valid_to || '')}"></label><label>终止日期状态<select name="valid_to_kind"><option value="unknown">待核实</option><option value="specified" ${v.content.valid_to_kind === 'specified' ? 'selected' : ''}>明确日期</option><option value="open_ended" ${v.content.valid_to_kind === 'open_ended' ? 'selected' : ''}>未规定终止</option></select></label><label><input name="applicability_verified" type="checkbox" ${v.content.applicability_verified ? 'checked' : ''}>我已对照依据核验上述适用期间</label>`;
  } else {
    const formalItems = overview.objects.filter((o) => o.kind === 'item' && o.formally_available);
    fields = v.content.sections
      .map(
        (s, i) =>
          `<label>章节：${escape(s.title)}<textarea name="section-${i}">${escape(s.text)}</textarea></label><label><input name="human-${i}" type="checkbox" ${s.human_maintained ? 'checked' : ''}>人工维护</label><label>本节使用的知识<select name="knowledge-${i}" multiple>${[
            ...new Set([...s.knowledge_versions, ...formalItems.map((o) => o.current_version)]),
          ]
            .map((vid) => {
              const obj = overview.objects.find((o) => o.current_version === vid);
              const displayTitle = obj?.current_title || obj?.title || '历史知识版本';
              return `<option value="${escape(vid)}" ${s.knowledge_versions.includes(vid) ? 'selected' : ''}>${escape(displayTitle)} · ${escape(vid.slice(0, 8))}</option>`;
            })
            .join('')}</select></label>`
      )
      .join('');
  }
  $('#wiki-editor').innerHTML =
    `<form id="wiki-edit-form" data-version="${escape(id)}"><h3>保存新草稿</h3><label>标题<input name="title" value="${escape(v.title || current.title)}"></label>${fields}<p>引用保持原版本，新增实质结论须先形成有依据的知识。</p><button data-write>保存新草稿</button></form>`;
  writes();
  dirty = true;
}

async function refresh() {
  if (document.hidden) return;
  overview = await request('/api/knowledge/overview');
  reconcileBatchSelection();
  lists();
  const index = overview.index?.index ? JSON.parse(overview.index.index) : null;
  $('#wiki-index-status').innerHTML = index
    ? `<p>${index.mode === 'substring' ? '精确子串检索（全文索引不可用）' : '中文全文检索与短词匹配'} · ${index.issues?.length || 0} 项解析缺口</p>${(
        index.issues || []
      )
        .map(
          (i) =>
            `<p>${escape(i.code)} · ${escape(i.message)} <a href="/#reviews/${encodeURIComponent(i.record_id)}">查看资料与原件</a>${i.code === 'EXTRACTION_CHANGED' ? `<button data-refresh-record="${escape(i.record_id)}" data-write>重新解析 PDF 并生成待复核版本</button>` : ''}</p>`
        )
        .join('')}`
    : '<p>尚未建立证据索引。加工前请显式重建索引。</p>';
  if (overview.available) {
    const existing = $('#wiki-topic').value;
    $('#wiki-topic').innerHTML = overview.topics
      .map((t) => `<option value="${escape(t.id)}">${escape(t.data.name)}</option>`)
      .join('');
    if (existing) $('#wiki-topic').value = existing;
    const materials = await request('/api/knowledge/materials');
    $('#wiki-materials').innerHTML =
      materials.items
        .map(
          (r) =>
            `<label><input type="checkbox" name="record" value="${escape(r.id)}">${escape(r.title)}</label>`
        )
        .join('') || '<p>没有可用的已复核资料。请先核对采集内容和资料复核状态。</p>';
    renderKnowledgeChoices();
  }
  for (const [selector, values, all] of [
    ['#wiki-search-domain', overview.domains || [], '全部领域'],
    ['#wiki-search-topic', overview.topics || [], '全部专题'],
  ]) {
    const select = $(selector);
    const old = select.value;
    select.innerHTML =
      `<option value="">${all}</option>` +
      values.map((x) => `<option value="${escape(x.id)}">${escape(x.data.name)}</option>`).join('');
    select.value = old;
  }
  await operations();
  writes();
}

$('#wiki-search').onsubmit = async (e) => {
  e.preventDefault();
  const rev = ++listRevision;
  try {
    const f = new FormData(e.target);
    f.set('include_limited', e.target.elements.include_limited.checked ? 'true' : 'false');
    const q = new URLSearchParams([...f].filter(([, v]) => v));
    const d = await request('/api/knowledge/search?' + q);
    if (rev !== listRevision) return;
    searchActive = true;
    resetBatchConfirm();
    $('#wiki-list').innerHTML =
      d.items.map(searchCard).join('') ||
      '<p>无匹配的可用结果。可检查范围、适用时点或受限资料。</p>';
    renderBatchSummary();
    message(d.limitations?.join('；') || '检索完成');
  } catch (err) {
    if (rev !== listRevision) return;
    message(err.message);
  }
};

$('#wiki-job-form').onsubmit = async (e) => {
  e.preventDefault();
  try {
    const f = e.target;
    const a = {
      job_type: f.elements.job_type.value,
      topic_id: f.elements.topic_id.value,
      records: [...f.querySelectorAll('[name=record]:checked')].map((x) => x.value),
      knowledge_versions: [...f.querySelectorAll('[name=knowledge]:checked')].map((x) => x.value),
      output_mode: ['compile', 'revise'].includes(f.elements.job_type.value)
        ? f.elements.output_mode.value
        : 'candidate',
      max_calls: Number(f.elements.max_calls.value),
    };
    if (f.elements.use_current.checked) {
      if (!current) throw Error('请先选择要修订的对象');
      a.object_id = current.id;
    }
    await command('job.create', a);
  } catch (err) {
    message(err.message);
  }
};

document.addEventListener('click', async (e) => {
  const b = e.target.closest('button');
  if (!b || b.disabled) return;
  try {
    if (b.dataset.tab) {
      tab = b.dataset.tab;
      resetBatchConfirm();
      history.replaceState(null, '', '#tab/' + tab);
      lists();
    }
    if (b.dataset.object) await object(b.dataset.object);
    if (b.dataset.job) await job(b.dataset.job);
    if (b.dataset.material) location.href = '/#policies/' + encodeURIComponent(b.dataset.material);
    if (b.dataset.topic) {
      renderTopicDetail(b.dataset.topic);
    }
    if (b.dataset.operation) await command(b.dataset.operation);
    if (b.dataset.refreshRecord) await command('index.refresh', { id: b.dataset.refreshRecord });
    if (b.dataset.batch) {
      if (!$('#wiki-batch-confirm').checked) throw Error('请先确认所选版本');
      if (searchActive) throw Error('筛选结果视图不可批量提交，请先返回列表视图重新核对');
      const selected = [...document.querySelectorAll('#wiki-list [data-batch-version]:checked')];
      if (!selected.length) throw Error('请先在当前列表勾选版本');
      const reason = $('#wiki-batch-reason').value;
      if (b.dataset.batch === 'review' && !reason.trim()) throw Error('请先填写批量审核理由');
      const ops = selected.map((x) => {
        const oid = x.dataset.batchObject;
        const vid = x.dataset.batchVersion;
        const snap = batchSelection.get(oid);
        const obj = overview?.objects?.find((item) => item.id === oid);
        if (snap && snap.version_id !== vid) {
          throw Error('勾选版本与当前列表不一致，请刷新后重新核对');
        }
        const expectedCurrent = snap
          ? snap.expected_current
          : x.dataset.batchCurrent
            ? x.dataset.batchCurrent
            : null;
        const expectedRevision = snap
          ? snap.expected_revision
          : Number(x.dataset.batchRevision ?? obj?.edit_revision ?? 0);
        const expectedTitle = snap
          ? snap.title
          : x.dataset.batchTitle || obj?.candidate_title || obj?.title;
        const expectedReviewState = snap
          ? snap.expected_review_state
          : x.dataset.batchReviewState || obj?.candidate_review_state || 'draft';
        const expectedCurrentReviewState = snap
          ? snap.expected_current_review_state
          : expectedCurrent
            ? x.dataset.batchCurrentReviewState || obj?.current_review_state || 'draft'
            : null;
        return b.dataset.batch === 'review'
          ? {
              operation: 'review',
              arguments: {
                version_id: vid,
                decision: 'approved',
                reason,
                confirmed: true,
                expected_object_id: oid,
                expected_current: expectedCurrent,
                expected_revision: expectedRevision,
                expected_title: expectedTitle,
                expected_review_state: expectedReviewState,
                expected_current_review_state: expectedCurrentReviewState,
              },
            }
          : {
              operation: 'publish',
              arguments: {
                version_id: vid,
                expected_object_id: oid,
                expected_current: expectedCurrent,
                expected_revision: expectedRevision,
                expected_title: expectedTitle,
                expected_review_state: expectedReviewState,
                expected_current_review_state: expectedCurrentReviewState,
                confirmed: true,
              },
            };
      });
      await command('batch', { operations: ops });
      resetBatchConfirm();
      for (const x of selected) {
        x.checked = false;
        batchSelection.delete(x.dataset.batchObject);
      }
      renderBatchSummary();
    }
    if (b.dataset.segment) {
      const s = await request('/api/knowledge/segments/' + b.dataset.segment);
      $('#wiki-evidence-content').innerHTML =
        `<h2>${s.source_part === 'attachment' ? '附件' : '正文'}依据</h2><p>资料 ${escape(s.record_id)} · 页 ${escape(s.page_number || '不适用')}</p><a href="/api/evidence/${encodeURIComponent(s.evidence_id)}/download" target="_blank" rel="noopener">下载原件</a><pre>${escape(s.text)}</pre>`;
      $('#wiki-evidence').showModal();
    }
    if (b.dataset.knowledgeVersion) {
      const o = overview.objects.find(
        (item) => item.current_version === b.dataset.knowledgeVersion
      );
      if (o) await object(o.id);
      else await openKnowledgeVersion(b.dataset.knowledgeVersion);
    }
    if (b.dataset.jobStart)
      await command('job.start', { id: currentJob.id, executor: b.dataset.jobStart });
    if (b.dataset.jobAction) await command('job.' + b.dataset.jobAction, { id: currentJob.id });
    if (b.id === 'wiki-package') {
      const p = await request('/api/knowledge/jobs/' + currentJob.id + '/package');
      download(JSON.stringify(p, null, 2), 'task-package.json', 'application/json');
    }
    if (b.dataset.precheck) {
      await command('job.create', {
        job_type: 'precheck',
        topic_id: current.topic_id,
        records: [],
        target_version: b.dataset.precheck,
        object_id: current.id,
        output_mode: current.kind === 'page' ? 'preview' : 'candidate',
      });
    }
    if (b.dataset.review) {
      if (!$('#wiki-confirm').checked) throw Error('请先确认已经核对版本与依据');
      await command('review', {
        version_id: b.dataset.review,
        decision: b.dataset.decision,
        reason: $('#wiki-review-reason').value,
        confirmed: true,
      });
    }
    if (b.dataset.publish) {
      if (!$('#wiki-confirm').checked) throw Error('请先确认本次启用或发布');
      await command('publish', {
        version_id: b.dataset.publish,
        expected_revision: current.edit_revision,
        expected_current: current.current_version,
        confirmed: true,
      });
    }
    if (b.dataset.diff) {
      const d = await request(`/api/knowledge/objects/${current.id}/diff/${b.dataset.diff}`);
      $('#wiki-diff').hidden = false;
      $('#wiki-diff').textContent = d.diff || '无内容差异';
    }
    if (b.dataset.edit) editVersion(b.dataset.edit);
    if (b.dataset.impact) {
      renderImpactDetail(b.dataset.impact);
    }
    if (
      b.dataset.resolve ||
      b.dataset.dismiss ||
      b.dataset.revisionResolved ||
      b.dataset.firstPublished
    ) {
      await command('impact.resolve', {
        id:
          b.dataset.resolve ||
          b.dataset.dismiss ||
          b.dataset.revisionResolved ||
          b.dataset.firstPublished,
        topic_id: $('#wiki-impact-topic').value,
        resolution: b.dataset.firstPublished
          ? 'first_published'
          : b.dataset.revisionResolved
            ? 'revision_published'
            : b.dataset.dismiss
              ? 'no_impact'
              : 'create_job',
        reason: $('#wiki-impact-reason').value,
      });
    }
    if (b.id === 'wiki-evidence-close') $('#wiki-evidence').close();
    if (b.id === 'wiki-refresh') {
      const revision = detailRevision;
      const selected = selectedDetail;
      const wasSearching = searchActive;
      await refresh();
      if (wasSearching) resetBatchConfirm();
      if (revision !== detailRevision) return;
      if (!dirty && selected?.kind === 'object') await object(selected.id);
      else if (selected?.kind === 'job') await job(selected.id);
      else if (selected?.kind === 'topic') renderTopicDetail(selected.id);
      else if (selected?.kind === 'impact') renderImpactDetail(selected.id);
    }
  } catch (err) {
    message(err.message);
  }
});

document.addEventListener('change', async (e) => {
  try {
    if (e.target.matches('[data-batch-version]')) {
      const oid = e.target.dataset.batchObject;
      const vid = e.target.dataset.batchVersion;
      if (!e.target.checked) {
        batchSelection.delete(oid);
        renderBatchSummary();
        return;
      }
      const obj = overview?.objects?.find((item) => item.id === oid);
      if (
        !obj ||
        obj.candidate_version !== vid ||
        String(obj.edit_revision) !== String(e.target.dataset.batchRevision) ||
        String(obj.current_version || '') !== String(e.target.dataset.batchCurrent || '') ||
        String(obj.candidate_review_state || 'draft') !==
          String(e.target.dataset.batchReviewState || 'draft') ||
        String(obj.current_version ? obj.current_review_state || 'draft' : '') !==
          String(e.target.dataset.batchCurrentReviewState || '')
      ) {
        e.target.checked = false;
        batchSelection.delete(oid);
        renderBatchSummary();
        message('目标版本或基线已变化，请刷新后重新勾选');
        return;
      }
      batchSelection.set(oid, snapshotFromObject(obj));
      renderBatchSummary();
      return;
    }
    if (e.target.id === 'wiki-domain-file') {
      const f = e.target.files[0];
      if (f) await command('domain.import', JSON.parse(await f.text()));
    }
    if (e.target.id === 'wiki-result-file') {
      const f = e.target.files[0];
      if (!f) return;
      if (f.size > 4 * 1024 * 1024) throw Error('结果超过 4 MiB');
      const r = await fetch('/api/manage/knowledge/upload', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: await f.text(),
      });
      const d = await r.json();
      if (!r.ok) throw Error(d.detail || d.error?.message);
      await command('job.submit', { blob_id: d.blob_id });
    }
  } catch (err) {
    message(err.message);
  }
});

document.addEventListener('submit', async (e) => {
  if (e.target.id !== 'wiki-edit-form') return;
  e.preventDefault();
  try {
    const f = e.target;
    const v = current.versions.find((item) => item.id === f.dataset.version);
    const c = structuredClone(v.content);
    if (current.kind === 'item') {
      c.valid_from = f.elements.valid_from.value || null;
      c.valid_to = f.elements.valid_to.value || null;
      c.valid_to_kind = f.elements.valid_to_kind.value;
      c.applicability_verified = f.elements.applicability_verified.checked;
      c.statement = f.elements.statement.value;
      for (const key of ['conditions', 'exceptions', 'limitations']) {
        c[key] = f.elements[key].value.split('\n').filter((x) => x.trim());
      }
    } else {
      c.sections.forEach((s, i) => {
        s.text = f.elements['section-' + i].value;
        s.human_maintained = f.elements['human-' + i].checked;
        s.knowledge_versions = [...f.elements['knowledge-' + i].selectedOptions].map(
          (o) => o.value
        );
      });
    }
    await command('object.edit', {
      object_id: current.id,
      title: f.elements.title.value,
      content: c,
      expected_revision: current.edit_revision,
    });
    dirty = false;
  } catch (err) {
    message(err.message);
  }
});

function download(text, name, type) {
  const url = URL.createObjectURL(new Blob([text], { type }));
  const a = document.createElement('a');
  a.href = url;
  a.download = name;
  a.click();
  URL.revokeObjectURL(url);
}

function temporalView(content) {
  const times = (content.temporal_basis || []).map(
    (basis) => `<p>时间依据 ${escape(basis.kind)} · ${escape(basis.value)}</p>${citations(basis)}`
  );
  const relations = (content.legal_relations || []).map(
    (relation) =>
      `<p>法律关系 ${escape(relation.kind)} · ${escape(relation.scope)}</p>${citations(relation)}`
  );
  return times.concat(relations).join('');
}

function renderKnowledgeChoices() {
  const preview = $('#wiki-job-form').elements.output_mode.value === 'preview';
  const eligible = overview.objects.filter(
    (item) => item.kind === 'item' && (preview ? item.candidate_usable : item.formally_available)
  );
  $('#wiki-knowledge').innerHTML =
    eligible
      .map((item) => {
        const version = preview ? item.candidate_version : item.current_version;
        const title = preview
          ? item.candidate_title || item.title
          : item.current_title || item.title;
        return `<label><input type="checkbox" name="knowledge" value="${escape(version)}">${escape(title)} · ${preview ? '候选' : '正式'}</label>`;
      })
      .join('') || '<p>当前范围暂无可用知识版本。</p>';
}

function precheckInfo(j) {
  if (j.job_type !== 'precheck' || !j.result) return null;
  if (j.result.precheck) return j.result.precheck;
  const checks = j.result.checks || [];
  const target = j.package?.target_version?.content || {};
  const total = target.sections ? target.sections.length : target.statement ? 1 : 0;
  if (!checks.length) {
    return {
      status: 'uncovered',
      supported: false,
      checked_count: 0,
      covered_statements: 0,
      total_statements: total,
      summary: `空预审：检查覆盖 0/${total} 条陈述（0 项逐项检查），未验证支持，不能视为支持`,
    };
  }
  return {
    status: 'partial',
    supported: false,
    checked_count: checks.length,
    covered_statements: new Set(checks.map((c) => c.statement)).size,
    total_statements: total,
    summary: `预审已回传 ${checks.length} 项检查，仍需人工核对`,
  };
}

function jobSubtitle(j) {
  const base = label[j.state] || j.state;
  const info = precheckInfo(j);
  if (!info) return base;
  if (info.status === 'uncovered')
    return `预审完成 · 检查覆盖 0/${info.total_statements}（不能视为支持）`;
  if (info.status === 'supported')
    return `AI 预审四维覆盖 ${info.covered_statements}/${info.total_statements}（仍需人工核对）`;
  return `预审完成 · 覆盖 ${info.covered_statements}/${info.total_statements}（未全部支持）`;
}

function precheckView(j) {
  const info = precheckInfo(j);
  if (!info) return '';
  const cls = info.supported ? 'wiki-status' : 'wiki-warning';
  const details = (j.result.checks || [])
    .map(
      (c) =>
        `<p>${escape(c.dimension)} · ${escape(c.status)} · ${escape(c.statement)} · ${escape(c.reason)}</p>`
    )
    .join('');
  return `<h3>预审覆盖</h3><p class="${cls}" data-precheck-status="${escape(info.status)}">${escape(info.summary)}</p>${details}`;
}

function searchCard(i) {
  const attrs =
    i.kind === 'material' ? `data-material="${escape(i.id)}"` : `data-object="${escape(i.id)}"`;
  const sections = (i.matched_sections || [])
    .map((s) => `<p>匹配章节：${escape(s.title)} — ${escape((s.reasons || []).join('；'))}</p>`)
    .join('');
  const reasons =
    !sections && i.match_reasons?.length
      ? `<p>命中理由：${escape(i.match_reasons.join('；'))}</p>`
      : '';
  return `<div class="wiki-card"><button ${attrs}>${escape(i.title)}</button><small>${escape(i.kind)} · ${escape(label[i.dependency_state])}</small>${sections}${reasons}</div>`;
}

async function openKnowledgeVersion(version) {
  const revision = ++detailRevision;
  selectedDetail = null;
  for (const item of overview.objects.filter((entry) => entry.kind === 'item')) {
    const detail = await request('/api/knowledge/objects/' + encodeURIComponent(item.id));
    if (revision !== detailRevision) return;
    if (detail.versions.some((value) => value.id === version)) {
      await object(item.id);
      return;
    }
  }
  message('该知识版本尚未找到，请刷新后重试。');
}

$('#wiki-job-form').elements.output_mode.addEventListener('change', renderKnowledgeChoices);
$('#wiki-policy-refresh').addEventListener('click', async () => {
  try {
    const result = await request('/api/knowledge/policies');
    $('#wiki-policy-groups').innerHTML =
      (result.items || [])
        .map(
          (group) =>
            `<section class="wiki-version"><h3>${escape(group.identity.original_number || group.identity.title)}</h3><p>${escape({ unresolved: '文号待识别', candidate: '政策归组待核对' }[group.identity.identity_status])} · ${escape({ single_source: '单一来源', same_text: '正文一致', different_text: '正文存在差异' }[group.comparison])}</p>${group.sources
              .map(
                (source) =>
                  `<p><a href="/#policies/${encodeURIComponent(source.record_id)}">查看资料</a> · ${escape({ validated: '资料已复核', collected: '资料待复核', quarantined: '资料受限', rejected: '资料已拒绝' }[source.quality_state])} · ${escape(source.limitations.join('、'))}</p>${source.attachments
                    .map(
                      (attachment) =>
                        `<p>${escape(attachment.label)} · ${escape({ saved: '原件已保存', pending: '等待下载', failed: '下载失败', blocked: '访问受限' }[attachment.download])} · ${escape({ text: '文本可读', unsupported: '格式待支持', scanned: '扫描件待解析', failed: '解析失败', pending: '等待解析' }[attachment.extraction])}</p>`
                    )
                    .join('')}`
              )
              .join('')}</section>`
        )
        .join('') || '<p>尚无政策身份记录。</p>';
  } catch (error) {
    message(error.message);
  }
});

// 研究报告校验与预览：序号与文件身份贯穿选择、读取、响应、失败、预览状态和下载。
let researchRequestSeq = 0;
let researchActive = null;
let researchPreview = null;

function researchFileIdentity(file) {
  return `${file.name}:${file.size}:${file.lastModified}`;
}

function isCurrentResearch(seq, identity, file) {
  const input = $('#wiki-research-file');
  return (
    seq === researchRequestSeq &&
    researchActive !== null &&
    researchActive.seq === seq &&
    researchActive.identity === identity &&
    researchActive.file === file &&
    input?.files?.[0] === file
  );
}

function clearResearchOutput() {
  const preview = $('#wiki-research-preview');
  const dl = $('#wiki-research-download');
  researchPreview = null;
  preview.textContent = '';
  delete preview.dataset.seq;
  delete preview.dataset.fileIdentity;
  dl.disabled = true;
  delete dl.dataset.seq;
  delete dl.dataset.fileIdentity;
}

function resetResearchSelection(statusText = '') {
  const status = $('#wiki-research-status');
  const clearBtn = $('#wiki-research-clear');
  researchRequestSeq++;
  researchActive = null;
  clearResearchOutput();
  status.textContent = statusText;
  delete status.dataset.state;
  delete status.dataset.seq;
  delete status.dataset.fileIdentity;
  if (clearBtn) clearBtn.disabled = true;
}

$('#wiki-research-file').addEventListener('change', async (event) => {
  const input = event.target;
  const file = input.files?.[0] || null;
  if (!file) {
    resetResearchSelection('');
    return;
  }
  const seq = ++researchRequestSeq;
  const identity = researchFileIdentity(file);
  researchActive = { seq, identity, file, name: file.name };
  clearResearchOutput();
  const status = $('#wiki-research-status');
  const clearBtn = $('#wiki-research-clear');
  if (clearBtn) clearBtn.disabled = false;
  status.textContent = `正在读取并校验：${file.name}`;
  status.dataset.state = 'loading';
  status.dataset.seq = String(seq);
  status.dataset.fileIdentity = identity;
  try {
    if (file.size > 4 * 1024 * 1024) throw Error('报告超过4 MiB');
    const rawText = await file.text();
    if (!isCurrentResearch(seq, identity, file)) return;
    let payload;
    try {
      payload = JSON.parse(rawText);
    } catch {
      throw Error('研究报告不是有效的 JSON 文件');
    }
    const result = await request('/api/manage/research/preview', payload);
    if (!isCurrentResearch(seq, identity, file)) return;
    if (!result || typeof result.markdown !== 'string' || typeof result.report_state !== 'string') {
      throw Error('研究报告预览返回格式异常');
    }
    researchPreview = {
      seq,
      identity,
      file,
      name: file.name,
      report_state: result.report_state,
      markdown: result.markdown,
    };
    const preview = $('#wiki-research-preview');
    const dl = $('#wiki-research-download');
    status.textContent =
      result.report_state === 'needs_review'
        ? '报告待核实，请查看逐项检查和缺口'
        : 'AI检查完成，供使用者复核';
    status.dataset.state = result.report_state;
    status.dataset.seq = String(seq);
    status.dataset.fileIdentity = identity;
    preview.textContent = result.markdown;
    preview.dataset.seq = String(seq);
    preview.dataset.fileIdentity = identity;
    dl.dataset.seq = String(seq);
    dl.dataset.fileIdentity = identity;
    dl.disabled = false;
  } catch (error) {
    if (!isCurrentResearch(seq, identity, file)) return;
    clearResearchOutput();
    status.textContent = error?.message || '研究报告读取或校验失败';
    status.dataset.state = 'error';
    status.dataset.seq = String(seq);
    status.dataset.fileIdentity = identity;
  }
});

$('#wiki-research-file').addEventListener('cancel', (event) => {
  if (!event.target.files?.length) resetResearchSelection('');
});

$('#wiki-research-clear')?.addEventListener('click', () => {
  const input = $('#wiki-research-file');
  if (input) input.value = '';
  resetResearchSelection('');
});

$('#wiki-research-download').addEventListener('click', () => {
  const dl = $('#wiki-research-download');
  const preview = $('#wiki-research-preview');
  if (
    dl.disabled ||
    !researchPreview ||
    !isCurrentResearch(researchPreview.seq, researchPreview.identity, researchPreview.file) ||
    dl.dataset.seq !== String(researchPreview.seq) ||
    dl.dataset.fileIdentity !== researchPreview.identity ||
    preview.dataset.seq !== String(researchPreview.seq) ||
    preview.dataset.fileIdentity !== researchPreview.identity
  ) {
    clearResearchOutput();
    return;
  }
  download(researchPreview.markdown, 'research-report.md', 'text/markdown');
});

try {
  const s = await request('/api/manage/session');
  authorized = s.authorized;
  $('#wiki-mode').textContent = authorized
    ? '本机管理 · 人工确认正式内容'
    : '只读 · 从政策工作台管理入口进入';
  await refresh();
  const [kind, id] = location.hash.slice(1).split('/');
  if (kind === 'object' && id) await object(decodeURIComponent(id));
  if (kind === 'job' && id) await job(decodeURIComponent(id));
  if (kind === 'tab' && id) {
    tab = id;
    lists();
  }
} catch (e) {
  message(e.message);
}
setInterval(() => {
  if (!document.hidden) operations().catch((e) => message(e.message));
}, 5000);
