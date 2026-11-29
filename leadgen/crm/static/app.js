'use strict';

const TOKEN = new URLSearchParams(location.search).get('token') || '';
const LABELS = {
  discovered: 'Discovered', qualified: 'Qualified', decision_maker_found: 'Decision-maker found',
  contacted: 'Contacted', followup_1: 'Follow-up 1', followup_2: 'Follow-up 2', replied: 'Replied', won: 'Won',
  rejected: 'Rejected', dropped: 'Dropped', lost: 'Lost', abandoned: 'Abandoned', unsubscribed: 'Unsubscribed',
  blocked: 'Blocked',
};
let view = 'pipeline';
let overview = null;

const $ = s => document.querySelector(s);
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const when = ts => ts ? new Date(ts * 1000).toLocaleString() : '';
const link = u => /^https?:\/\//.test(u || '') ? `<a href="${esc(u)}" target="_blank" rel="noopener noreferrer">${esc(u.replace(/^https?:\/\//, '').slice(0, 60))}</a>` : esc(u);

async function api(path, body) {
  const res = await fetch(path, {
    method: body ? 'POST' : 'GET',
    headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${TOKEN}` },
    body: body ? JSON.stringify(body) : undefined,
  });
  if (!res.ok) throw new Error((await res.json().catch(() => ({}))).error || res.statusText);
  return res.json();
}

async function refresh() {
  overview = await api('/api/overview');
  const c = overview.counts;
  const sent = (c.contacted || 0) + (c.followup_1 || 0) + (c.followup_2 || 0) + (c.replied || 0) + (c.won || 0) + (c.lost || 0) + (c.abandoned || 0);
  const kpis = [
    ['Leads', Object.values(c).reduce((a, b) => a + b, 0)],
    ['Qualified', (c.qualified || 0) + (c.decision_maker_found || 0) + sent],
    ['Contacted', sent],
    ['Replies', (c.replied || 0) + (c.won || 0)],
    ['Reply rate', sent ? Math.round(100 * ((c.replied || 0) + (c.won || 0)) / sent) + '%' : '–'],
    ['Won', c.won || 0],
  ];
  $('#kpis').innerHTML = kpis.map(([k, v]) => `<div class="kpi"><span class="muted">${k}</span><b>${v}</b></div>`).join('');
  $('#state').textContent = overview.paused ? 'Paused' : 'Running';
  $('#toggle').textContent = overview.paused ? 'Resume' : 'Pause';
  render();
}

async function render() {
  const el = $('#view');
  if (view === 'pipeline') {
    const rows = await api('/api/companies');
    el.innerHTML = `<div class="board">${overview.stages.map(s => `
      <div class="col"><h3>${LABELS[s]} · ${rows.filter(r => r.status === s).length}</h3>
      ${rows.filter(r => r.status === s).slice(0, 50).map(card).join('')}</div>`).join('')}</div>`;
  } else if (view === 'list') {
    const rows = await api('/api/companies');
    el.innerHTML = `<table><tr><th>Company</th><th>Status</th><th>Pain</th><th>Need</th><th>Updated</th></tr>
      ${rows.map(r => `<tr class="click" data-id="${r.id}"><td><b>${esc(r.name || r.domain)}</b><br><span class="muted">${esc(r.domain)}</span></td>
      <td><span class="pill">${LABELS[r.status] || esc(r.status)}</span></td><td>${r.pain_score}</td>
      <td>${esc(r.pain_summary).slice(0, 140)}</td><td class="muted">${when(r.updated_at)}</td></tr>`).join('')}</table>`;
  } else if (view === 'send') {
    const rows = await api('/api/to-send');
    el.innerHTML = rows.length ? rows.map(m => `<div class="msg"><b>${esc(m.channel)}</b> · ${esc(m.person)} · ${esc(m.company)}
      <span class="pill">${esc(m.status)}</span><br>${link(m.recipient)}<p>${esc(m.body)}</p>
      ${m.status === 'pending_manual' ? `<button class="primary" data-sent="${m.id}">Mark sent</button> <button data-skip="${m.id}">Skip</button>` : ''}</div>`).join('')
      : '<p class="muted">Nothing waiting.</p>';
  } else if (view === 'campaigns') {
    el.innerHTML = `<form class="inline" id="newcamp">
      <input name="name" placeholder="Name" required><input name="industry" placeholder="Industry" required>
      <input name="region" placeholder="City / region" required><input name="country" placeholder="Country (FR)" required maxlength="2">
      <input name="target_count" type="number" value="20" min="1" max="500"><input name="brief" placeholder="Brief (optional)">
      <button class="primary">Create campaign</button></form>
      <table><tr><th>#</th><th>Name</th><th>Segment</th><th>Companies</th><th>Status</th></tr>
      ${overview.campaigns.map(c => `<tr><td>${c.id}</td><td>${esc(c.name)}</td><td>${esc(c.industry)} · ${esc(c.region)} ${esc(c.country)}</td>
      <td>${c.companies} / ${c.target_count}</td><td>${esc(c.status)}</td></tr>`).join('')}</table>`;
    $('#newcamp').onsubmit = async e => {
      e.preventDefault();
      const f = Object.fromEntries(new FormData(e.target));
      f.target_count = Number(f.target_count);
      await api('/api/campaigns', f);
      refresh();
    };
  } else {
    el.innerHTML = `<table>${overview.events.map(e => `<tr><td class="muted">${when(e.ts)}</td><td>${esc(e.actor)}</td>
      <td>${esc(e.kind)}</td><td class="ev">${esc(e.text)}</td></tr>`).join('')}</table>`;
  }
}

function card(r) {
  return `<div class="card" data-id="${r.id}"><b>${esc(r.name || r.domain)}</b>
    <span class="muted">${esc(r.city)} · pain ${r.pain_score}</span><br>${esc(r.pain_summary).slice(0, 90)}</div>`;
}

async function openLead(id) {
  const c = await api(`/api/companies/${id}`);
  $('#detail').innerHTML = `
    <h2>${esc(c.name || c.domain)}</h2>
    <div class="muted">${link(c.website || 'https://' + c.domain)} · ${esc(c.industry)} · ${esc(c.city)} ${esc(c.country)}</div>
    <p><span class="pill">${LABELS[c.status] || esc(c.status)}</span> pain ${c.pain_score} · ladder level ${c.ladder_level}</p>
    <p>${esc(c.pain_summary)}</p>
    <h4>Evidence</h4>${c.signals.map(s => `<div>• ${esc(s.summary)} <span class="muted">(${s.strength}/5)</span> ${link(s.evidence_url)}</div>`).join('') || '<p class="muted">–</p>'}
    <h4>People</h4>${c.people.map(p => `<div class="msg"><b>${esc(p.name)}</b> ${p.is_target ? '<span class="pill">target</span>' : ''}<br>
      <span class="muted">${esc(p.role)} · level ${p.level} · plausibility ${Math.round(p.plausibility * 100)}%</span><br>
      ${p.contacts.map(x => `${esc(x.kind)}: ${link(x.value)} <span class="muted">${esc(x.status)}</span>`).join('<br>')}
      <div class="muted">${p.sources.map(link).join(' · ')}</div></div>`).join('') || '<p class="muted">–</p>'}
    <h4>Messages</h4>${c.messages.map(m => `<div class="msg ${m.direction}"><b>${m.direction === 'in' ? '← reply' : '→ step ' + m.step}</b>
      · ${esc(m.channel)} · ${esc(m.status)} <span class="muted">${when(m.sent_at || m.created_at)}</span>
      ${m.subject ? `<div><b>${esc(m.subject)}</b></div>` : ''}<div>${esc(m.body)}</div></div>`).join('') || '<p class="muted">–</p>'}
    <h4>Outcome</h4>
    <button data-status="replied">Replied</button> <button class="primary" data-status="won">Won</button>
    <button data-status="lost">Lost</button> <button data-status="abandoned">Release</button>
    <h4>History</h4>${c.events.map(e => `<div class="ev"><span class="muted">${when(e.ts)}</span> ${esc(e.actor)} · ${esc(e.text)}</div>`).join('')}`;
  $('#drawer').hidden = false;
  $('#drawer').dataset.id = id;
}

document.addEventListener('click', async e => {
  const t = e.target.closest('[data-view],[data-id],[data-status],[data-sent],[data-skip]');
  if (!t) return;
  if (t.dataset.view) {
    view = t.dataset.view;
    document.querySelectorAll('nav button').forEach(b => b.classList.toggle('on', b === t));
    render();
  } else if (t.dataset.status) {
    await api(`/api/companies/${$('#drawer').dataset.id}/status`, { status: t.dataset.status });
    openLead($('#drawer').dataset.id); refresh();
  } else if (t.dataset.sent || t.dataset.skip) {
    await api(`/api/messages/${t.dataset.sent || t.dataset.skip}/${t.dataset.sent ? 'sent' : 'skip'}`, {});
    render();
  } else if (t.dataset.id) {
    openLead(t.dataset.id);
  }
});
$('#close').onclick = () => { $('#drawer').hidden = true; };
$('#toggle').onclick = async () => { await api(overview.paused ? '/api/resume' : '/api/pause', {}); refresh(); };

refresh();
setInterval(refresh, 15000);
