/* KB management: textContent for document data; never interpolate it as HTML. */
document.addEventListener('DOMContentLoaded', () => {
  const el = id => document.getElementById(id);
  const base = new URL((window.GPTR_CONFIG?.apiBaseUrl || location.origin).replace(/\/+$/, '') + '/');
  const url = path => new URL(path.replace(/^\//, ''), base).href;
  const selection = el('knowledgeBase');
  let timer = null;
  const status = message => { el('knowledgeStatus').textContent = message; };
  async function request(path, options = {}) {
    const response = await fetch(url(path), options);
    const data = await response.json();
    if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : `请求失败：${response.status}`);
    return data;
  }
  const json = data => ({headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data)});
  const needKB = () => { if (!selection.value) throw new Error('请先创建并选择知识库'); return selection.value; };
  async function refresh(selected = selection.value) {
    const kbs = await request('/api/kb');
    selection.replaceChildren(new Option('请选择知识库', ''));
    kbs.forEach(k => selection.add(new Option(k.name, k.id)));
    selection.value = selected;
    if (selection.value) await documents();
  }
  async function documents() {
    clearTimeout(timer);
    const kb = needKB();
    const data = await request(`/api/kb/${kb}/documents`);
    if (selection.value !== kb) return;
    const container = el('knowledgeDocuments'); container.replaceChildren();
    data.documents.forEach(doc => {
      const line = document.createElement('div'); line.style.marginBottom = '8px';
      const label = document.createElement('span');
      label.textContent = `${doc.name} · ${doc.chunk_count} 片段 · 版本 ${doc.version.slice(0, 8)} `;
      const remove = document.createElement('button'); remove.type = 'button'; remove.className = 'btn btn-sm btn-outline-danger'; remove.textContent = '删除';
      remove.onclick = () => run(async () => {
        if (!confirm(`删除“${doc.name}”？新的查询将不再使用这些片段。`)) return;
        await request(`/api/kb/${kb}/documents/${doc.id}`, {method: 'DELETE'}); await documents();
      });
      line.append(label, remove);
      if (/\.(txt|md)$/i.test(doc.name)) {
        const edit = document.createElement('button'); edit.type = 'button';
        edit.className = 'btn btn-sm btn-outline-primary'; edit.textContent = '修改文档';
        edit.onclick = () => window.DocumentEditor.open({kind:'knowledge', document_id:doc.id, knowledge_base_id:kb});
        line.append(edit);
      }
      container.append(line);
    });
    const jobs = data.jobs.slice(0, 6);
    const labels = {queued:'排队', indexing:'解析/向量化中', ready:'完成', failed:'失败', cancelled:'已取消', interrupted:'已中断，可重新上传'};
    jobs.forEach(job => {
      const line = document.createElement('div'); line.textContent = `${job.name}：${labels[job.status] || job.status}${job.error ? ' · ' + job.error : ''}`;
      container.append(line);
    });
    if (data.jobs.some(j => ['queued','indexing'].includes(j.status))) timer = setTimeout(() => run(documents), 3000);
  }
  async function run(fn) {
    try { await fn(); } catch (error) { status(error.message); }
  }
  el('knowledgeCreate').onclick = () => run(async () => {
    const kb = await request('/api/kb', {method:'POST', ...json({name:el('knowledgeName').value})});
    await refresh(kb.id); status('知识库已创建，请上传资料。');
  });
  el('knowledgeRefresh').onclick = () => run(() => refresh());
  selection.onchange = () => run(async () => { el('knowledgeResults').replaceChildren(); if (selection.value) await documents(); });
  el('knowledgeUpload').onclick = () => run(async () => {
    const kb = needKB(), file = el('knowledgeFile').files[0];
    if (!file) throw new Error('请先选择文件');
    if (file.size > 20*1024*1024) throw new Error('文件超过20MB');
    const form = new FormData(); form.append('file', file);
    const job = await request(`/api/kb/${kb}/documents`, {method:'POST', body:form});
    status(`已提交索引任务 ${job.id.slice(0,8)}，完成后即可提问。`); await documents();
  });
  el('knowledgeImport').onclick = () => run(async () => {
    const kb = needKB(); status('正在读取官方文档快照…');
    await request(`/api/kb/${kb}/import-url`, {method:'POST', ...json({url:el('knowledgeURL').value.trim()})});
    status('快照已提交索引。'); await documents();
  });
  el('knowledgeSearch').onclick = () => run(async () => {
    const kb = needKB(); status('正在检索…');
    const data = await request(`/api/kb/${kb}/search`, {method:'POST', ...json({query:el('knowledgeQuery').value, mode:el('knowledgeSearchMode').value})});
    const container = el('knowledgeResults'); container.replaceChildren();
    status(`找到 ${data.hits.length} 个片段，耗时 ${data.elapsed_ms} ms（分数不是置信度）`);
    data.hits.forEach(hit => {
      const block = document.createElement('div'); block.style.cssText = 'padding:10px 0;border-bottom:1px solid #64748b';
      const link = document.createElement('a'); link.textContent = `${hit.source_title || hit.filename} · ${hit.page ? '第'+hit.page+'页' : hit.section || '正文'}`;
      link.href = url(`/api/kb/${kb}/chunks/${hit.id}`); link.target = '_blank'; link.rel = 'noopener';
      const text = document.createElement('p'); text.textContent = hit.text.slice(0, 350);
      block.append(link,text); container.append(block);
    });
  });
  el('report_source').addEventListener('change', () => {
    if (el('report_source').value.startsWith('kb_')) {
      el('knowledgePanel').open = true;
      document.querySelector('[name="report_type"]').value = 'research_report';
    }
  });
  run(() => refresh());
  window.addEventListener('document-edit-saved', event => {
    if (event.detail.kind === 'knowledge' && event.detail.knowledge_base_id === selection.value) run(documents);
  });
});
