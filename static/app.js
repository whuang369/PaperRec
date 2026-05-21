/* Frontend logic for the paper reading system. Plain vanilla JS. */

const PaperRec = (() => {
  const api = {
    listPapers: (status, q) => fetch(`/api/papers?${new URLSearchParams({status: status||'', q: q||''})}`).then(r=>r.json()),
    getPaper: id => fetch(`/api/papers/${id}`).then(r=>r.json()),
    addPaper: data => fetch(`/api/papers`, {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(data)}).then(r=>r.json()),
    importPaper: (id, signal) => fetch(`/api/papers/import_url`, {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({identifier: id}), signal}).then(r=>r.json()),
    updatePaper: (id, data) => fetch(`/api/papers/${id}`, {method:'PATCH', headers:{'Content-Type':'application/json'}, body: JSON.stringify(data)}).then(r=>r.json()),
    deletePaper: id => fetch(`/api/papers/${id}`, {method:'DELETE'}).then(r=>r.json()),
    saveNote: (id, content) => fetch(`/api/papers/${id}/note`, {method:'PUT', headers:{'Content-Type':'application/json'}, body: JSON.stringify({content})}).then(r=>r.json()),
    activity: () => fetch(`/api/activity?limit=30`).then(r=>r.json()),
    stats: () => fetch(`/api/stats`).then(r=>r.json()),
    prefs: () => fetch(`/api/preferences`).then(r=>r.json()),
    savePrefs: data => fetch(`/api/preferences`, {method:'PUT', headers:{'Content-Type':'application/json'}, body: JSON.stringify(data)}).then(r=>r.json()),
    runRecommender: () => fetch(`/api/recommend/run`, {method:'POST'}).then(r=>r.json()),
    recFiles: () => fetch(`/api/recommend/files`).then(r=>r.json()),
    recFile: name => fetch(`/api/recommend/files/${name}`).then(r=>r.json()),
  };

  const fmtTime = ts => ts ? ts.replace('T', ' ').slice(0, 16) : '';
  const esc = s => (s||'').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));

  function renderStats(s) {
    document.getElementById('stats').innerHTML = `
      <div class="stat"><div class="num">${s.total}</div><div class="lbl">Total papers</div></div>
      <div class="stat"><div class="num">${s.to_read}</div><div class="lbl">To read</div></div>
      <div class="stat"><div class="num">${s.reading}</div><div class="lbl">Reading</div></div>
      <div class="stat"><div class="num">${s.read}</div><div class="lbl">Read</div></div>
      <div class="stat"><div class="num">${s.activity_last_7d}</div><div class="lbl">Activity (7d)</div></div>`;
  }

  function renderPapers(papers) {
    const body = document.getElementById('papers-body');
    if (!papers.length) {
      body.innerHTML = `<tr><td colspan="6" class="muted" style="text-align:center; padding:2rem">No papers yet. Add one above or run the recommender.</td></tr>`;
      return;
    }
    body.innerHTML = papers.map(p => `
      <tr>
        <td class="title-cell">
          <a href="/paper/${p.id}">${esc(p.title)}</a>
          <div class="meta">${p.tags ? esc(p.tags) : ''}${p.arxiv_id ? ` · arXiv:${p.arxiv_id}` : ''}</div>
        </td>
        <td class="muted">${esc((p.authors||'').split(',').slice(0,3).join(', '))}${p.authors && p.authors.split(',').length>3?', …':''}</td>
        <td><span class="badge ${p.status}">${p.status.replace('_',' ')}</span></td>
        <td>${p.rating ? '★'.repeat(p.rating) : '<span class="muted">—</span>'}</td>
        <td class="muted">${fmtTime(p.added_date)}</td>
        <td><a href="/paper/${p.id}">Open</a></td>
      </tr>`).join('');
  }

  function renderActivity(items, targetId='activity-list') {
    const ul = document.getElementById(targetId);
    if (!ul) return;
    if (!items.length) { ul.innerHTML = '<li class="muted">No activity yet.</li>'; return; }
    ul.innerHTML = items.map(a => `
      <li>
        <span class="time">${fmtTime(a.timestamp)}</span>
        <span class="act">${esc(a.activity)}</span>
        <span><a href="/paper/${a.paper_id}">${esc(a.title || ('Paper #'+a.paper_id))}</a> <span class="muted">${esc(a.detail||'')}</span></span>
      </li>`).join('');
  }

  // -------- Library page --------
  function initLibraryPage() {
    api.stats().then(renderStats);
    api.activity().then(renderActivity);

    const refresh = () => api.listPapers(document.getElementById('status-filter').value, document.getElementById('search').value).then(renderPapers);
    refresh();

    document.getElementById('status-filter').addEventListener('change', refresh);
    let t; document.getElementById('search').addEventListener('input', () => { clearTimeout(t); t=setTimeout(refresh, 200); });

    document.getElementById('import-arxiv').addEventListener('click', async () => {
      const id = document.getElementById('arxiv-input').value.trim();
      if (!id) return;
      const btn = document.getElementById('import-arxiv');
      const origLabel = btn.textContent;
      btn.disabled = true; btn.textContent = 'Importing…';
      // Show a slow-network hint after 10s so the user knows we're still alive.
      // (SPAs like Notion go through the reader proxy which takes ~5-10s.)
      const slowHint = setTimeout(() => { btn.textContent = 'Still trying… (rendering page)'; }, 10000);
      // Hard cap at 35s — covers the worst case of HTML(8s)+jina(20s)+slack.
      const ctrl = new AbortController();
      const timeoutId = setTimeout(() => ctrl.abort(), 35000);
      try {
        const res = await api.importPaper(id, ctrl.signal);
        if (res.error) alert('Import failed: ' + res.error + (res.retryable ? '\n\nPlease retry in a few seconds.' : ''));
        else { document.getElementById('arxiv-input').value=''; refresh(); api.stats().then(renderStats); api.activity().then(renderActivity); }
      } catch (e) {
        if (e.name === 'AbortError') alert('Import timed out after 35s — the source is slow or unreachable. Please retry.');
        else alert('Import failed: ' + e.message);
      } finally {
        clearTimeout(slowHint); clearTimeout(timeoutId);
        btn.disabled=false; btn.textContent=origLabel;
      }
    });

    document.getElementById('add-manual').addEventListener('click', async () => {
      const data = {
        title: document.getElementById('m-title').value.trim(),
        authors: document.getElementById('m-authors').value.trim(),
        url: document.getElementById('m-url').value.trim(),
        abstract: document.getElementById('m-abstract').value.trim(),
        tags: document.getElementById('m-tags').value.trim(),
        source: 'manual',
        status: 'to_read',
      };
      if (!data.title) { alert('Title required'); return; }
      await api.addPaper(data);
      ['m-title','m-authors','m-url','m-abstract','m-tags'].forEach(id=>document.getElementById(id).value='');
      refresh(); api.stats().then(renderStats); api.activity().then(renderActivity);
    });
  }

  // -------- Paper detail page --------
  function initPaperPage(paperId) {
    const load = async () => {
      const p = await api.getPaper(paperId);
      document.getElementById('p-title').textContent = p.title;
      document.getElementById('p-authors').textContent = p.authors || '';
      const meta = [];
      if (p.arxiv_id) meta.push('arXiv:' + p.arxiv_id);
      if (p.published_date) meta.push('Published ' + p.published_date);
      if (p.categories) meta.push(p.categories);
      if (p.source) meta.push('source: ' + p.source);
      document.getElementById('p-meta').textContent = meta.join('  ·  ');
      const links = [];
      if (p.url) links.push(`<a href="${esc(p.url)}" target="_blank">Open</a>`);
      if (p.pdf_url) links.push(`<a href="${esc(p.pdf_url)}" target="_blank">PDF</a>`);
      document.getElementById('p-links').innerHTML = links.join(' · ');
      document.getElementById('p-abstract').textContent = p.abstract || '';
      document.getElementById('p-status').value = p.status || 'to_read';
      document.getElementById('p-rating').value = p.rating || '';
      document.getElementById('p-tags').value = p.tags || '';
      document.getElementById('note-content').value = (p.note && p.note.content) || '';
      document.getElementById('note-meta').textContent = (p.note && p.note.updated_at) ? `(last edited ${fmtTime(p.note.updated_at)})` : '';
      renderActivity(p.activity || []);
    };
    load();

    document.getElementById('save-meta').addEventListener('click', async () => {
      const data = {
        status: document.getElementById('p-status').value,
        rating: parseInt(document.getElementById('p-rating').value) || null,
        tags: document.getElementById('p-tags').value.trim(),
      };
      await api.updatePaper(paperId, data); load();
    });

    document.getElementById('save-note').addEventListener('click', async () => {
      const c = document.getElementById('note-content').value;
      await api.saveNote(paperId, c);
      document.getElementById('note-status').textContent = 'Saved ' + new Date().toLocaleTimeString();
      load();
    });

    document.getElementById('delete-paper').addEventListener('click', async () => {
      if (!confirm('Delete this paper and all its notes? Cannot be undone.')) return;
      await api.deletePaper(paperId);
      window.location.href = '/';
    });
  }

  // -------- Settings page --------
  function initSettingsPage() {
    api.prefs().then(p => {
      document.getElementById('pref-prompt').value = p.prompt || '';
      document.getElementById('pref-keywords').value = p.keywords || '';
      document.getElementById('pref-cats').value = p.arxiv_categories || '';
      document.getElementById('pref-days').value = p.days_back || 3;
      document.getElementById('pref-max').value = p.max_recommendations || 15;
    });
    document.getElementById('save-prefs').addEventListener('click', async () => {
      const data = {
        prompt: document.getElementById('pref-prompt').value.trim(),
        keywords: document.getElementById('pref-keywords').value.trim(),
        arxiv_categories: document.getElementById('pref-cats').value.trim(),
        days_back: document.getElementById('pref-days').value,
        max_recommendations: document.getElementById('pref-max').value,
      };
      await api.savePrefs(data);
      document.getElementById('prefs-status').textContent = 'Saved.';
      setTimeout(()=> document.getElementById('prefs-status').textContent='', 2000);
    });
  }

  // -------- Recommendations page --------
  function initRecommendationsPage() {
    const refreshList = async () => {
      const files = await api.recFiles();
      const sel = document.getElementById('file-select');
      sel.innerHTML = files.length
        ? files.map(f => `<option>${f}</option>`).join('')
        : '<option disabled>No files yet. Click "Run recommender now".</option>';
      if (files.length) loadFile(files[0]);
      else document.getElementById('md-preview').textContent = 'No recommendation files yet.';
    };
    const loadFile = async name => {
      const data = await api.recFile(name);
      document.getElementById('md-preview').textContent = data.content;
    };
    document.getElementById('file-select').addEventListener('change', e => loadFile(e.target.value));
    document.getElementById('run-now').addEventListener('click', async () => {
      const btn = document.getElementById('run-now');
      btn.disabled = true; btn.textContent = 'Running… (may take 30-60s)';
      document.getElementById('run-status').textContent = 'Fetching from arXiv & scoring…';
      try {
        const r = await api.runRecommender();
        document.getElementById('run-status').textContent = `Wrote ${r.file} (${r.count} recommendations).`;
        await refreshList();
      } catch (e) {
        document.getElementById('run-status').textContent = 'Error: ' + e.message;
      } finally { btn.disabled=false; btn.textContent='Run recommender now'; }
    });
    refreshList();
  }

  return { initLibraryPage, initPaperPage, initSettingsPage, initRecommendationsPage };
})();
