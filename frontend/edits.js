/* Text-only diff rendering. The model can create drafts, never confirm them. */
window.DocumentEditor = (() => {
  let target = null, draft = null, busy = false;
  const dialog = document.createElement('dialog');
  dialog.className = 'document-editor';
  dialog.style.cssText = 'width:min(960px,94vw);max-height:90vh;overflow:auto;padding:24px;border:1px solid #94a3b8;border-radius:8px;background:#fff;color:#172033';
  dialog.innerHTML = `<style>
    .document-editor {font:16px/1.6 system-ui,sans-serif}
    .document-editor::backdrop {background:rgba(0,0,0,.55)}
    .document-editor button,.document-editor select {margin:6px 8px 8px 0;padding:7px 12px;border:1px solid #94a3b8;border-radius:6px;background:#f8fafc;color:#172033}
    .document-editor button:disabled {opacity:.5;cursor:default}
    .document-editor #editGenerate,.document-editor #editCommit {background:#087f75;color:white;border-color:#087f75}
    .document-editor textarea {padding:10px;border:1px solid #94a3b8;border-radius:6px;box-sizing:border-box}
    .document-editor summary {cursor:pointer;margin:10px 0}
    .document-editor a {color:#086cbb}
  </style><h2>修改文档</h2>
    <p id="editTitle"></p>
    <label for="editInstruction">修改要求</label>
    <textarea id="editInstruction" rows="3" maxlength="4000" style="width:100%;color:#172033;background:white" placeholder="例如：精简结论，保留引用与关键数字"></textarea>
    <button type="button" id="editGenerate">生成修改草稿</button>
    <button type="button" id="editReload">加载已有草稿</button>
    <select id="editDrafts" aria-label="已有修改草稿"></select>
    <p id="editStatus" role="status"></p>
    <details open><summary>修改差异（− 删除，+ 新增）</summary><pre id="editDiff" style="white-space:pre-wrap;overflow-wrap:anywhere;color:#172033;background:#f1f5f9;padding:12px;max-height:36vh;overflow:auto"></pre></details>
    <details><summary>修改后全文</summary><pre id="editFull" style="white-space:pre-wrap;overflow-wrap:anywhere;max-height:36vh;overflow:auto"></pre></details>
    <button type="button" id="editCommit" disabled>确认保存此草稿</button>
    <a id="editDownload" hidden>下载最新报告 Markdown</a>
    <button type="button" id="editClose">关闭</button>`;
  document.body.append(dialog);
  const el = id => dialog.querySelector('#' + id);
  const base = (window.GPTR_CONFIG?.apiBaseUrl || location.origin).replace(/\/+$/, '');
  async function request(path, data) {
    const response = await fetch(base + path, {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(data)});
    const result = await response.json();
    if (!response.ok) throw new Error(typeof result.detail === 'string' ? result.detail : `请求失败 ${response.status}`);
    return result;
  }
  const status = text => { el('editStatus').textContent = text; };
  function show(value) {
    draft = value;
    el('editTitle').textContent = value.title;
    el('editDiff').textContent = value.diff;
    el('editFull').textContent = value.after;
    el('editCommit').disabled = busy || value.status !== 'pending';
    status(value.status === 'committed' ? '此草稿已保存。' : value.status === 'failed' ? `保存失败，旧版仍有效。${value.error}` : '请检查差异及全文，确认后保存。');
  }
  async function run(action) {
    if (busy) return;
    busy = true;
    ['editGenerate','editReload','editDrafts','editCommit','editClose'].forEach(id => { el(id).disabled = true; });
    try { await action(); } catch (error) { status(error.message); }
    finally {
      busy = false;
      ['editGenerate','editReload','editDrafts','editClose'].forEach(id => { el(id).disabled = false; });
      el('editCommit').disabled = !draft || draft.status !== 'pending';
    }
  }
  async function list() {
    const items = await request('/api/edits/list', target);
    const select = el('editDrafts'); select.replaceChildren();
    const labels = {pending:'待确认',committed:'已保存',failed:'保存失败'};
    select.hidden = !items.length;
    items.forEach(item => select.add(new Option(`${new Date(item.created * 1000).toLocaleString()} · ${labels[item.status] || item.status}`, item.id)));
    select.onchange = () => { const item = items.find(d => d.id === select.value); if (item) show(item); };
    if (items.length) show(items[0]); else status('输入修改要求以生成草稿。');
  }
  el('editGenerate').onclick = () => run(async () => {
    const instruction = el('editInstruction').value.trim();
    if (!instruction) throw new Error('请填写修改要求');
    draft = null; el('editDiff').textContent = ''; el('editFull').textContent = '';
    status('正在读取文档并生成修改草稿…');
    show(await request('/api/edits/drafts', {...target, instruction}));
  });
  el('editReload').onclick = () => run(list);
  el('editCommit').onclick = () => run(async () => {
    const selected = draft;
    status(target.kind === 'knowledge' ? '正在保存并建立新索引，请等待结果…' : '正在保存报告…');
    const result = await request(`/api/edits/${selected.id}/commit`, {confirmed:true});
    show(result);
    if (result.status !== 'committed') return;
    window.dispatchEvent(new CustomEvent('document-edit-saved', {detail:target}));
    if (target.kind === 'report') {
      const link = el('editDownload'); link.href = `${base}/api/reports/${encodeURIComponent(target.document_id)}/markdown`; link.hidden = false;
      await GPTResearcher.refreshEditedReport(target.document_id);
      status('报告已保存，正文已刷新。可下载最新 Markdown；原 Word/PDF 为修改前版本。');
    } else status('新版已保存且索引成功，后续检索使用新内容。');
  });
  dialog.addEventListener('cancel', event => { if (busy) event.preventDefault(); });
  el('editClose').onclick = () => dialog.close();
  document.getElementById('editReportButton').onclick = async () => {
    try { await open(await GPTResearcher.editTarget()); } catch (error) { alert(error.message); }
  };
  async function open(value) {
    if (busy) return;
    target = value; draft = null;
    el('editTitle').textContent = value.kind === 'report' ? '当前报告' : '知识库文档';
    el('editDiff').textContent = ''; el('editFull').textContent = ''; el('editInstruction').value = '';
    el('editDownload').hidden = true;
    if (!dialog.open) dialog.showModal();
    await run(list);
  }
  return {open};
})();
