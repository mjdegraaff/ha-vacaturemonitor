/* Vacature-card — dashboard voor de Vacaturemonitor (AppDaemon-app vacaturemonitor, sensor.vacatures) */
(() => {
  if (customElements.get('vacature-card')) return;
  const VERSIE = '2.0.0';
  const LS = 'vacature-card-filters';
  const LS_BEZOEK = 'vacature-card-bezoek';
  const SS_VORIG = 'vacature-card-vorig';
  const DAG = 86400000;
  const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const minTxt = (m) => (m >= 60 ? `${Math.floor(m / 60)} u ${String(m % 60).padStart(2, '0')}` : `${m} min`);
  const ms = (iso) => (iso ? new Date(iso).getTime() || 0 : 0);
  const geleden = (iso) => {
    if (!iso) return '';
    const s = (Date.now() - ms(iso)) / 1000;
    if (s < 3600) return `${Math.max(1, Math.round(s / 60))} min geleden`;
    if (s < 86400) return `${Math.round(s / 3600)} u geleden`;
    const d = Math.round(s / 86400);
    return d === 1 ? 'gisteren' : `${d} dagen geleden`;
  };
  const kleur = (s) => (s >= 80 ? 'var(--vc-top)' : s >= 60 ? 'var(--vc-goed)' : s >= 40 ? 'var(--vc-mid)' : 'var(--vc-laag)');
  // "Slim" sorteren: score min 2 punten per dag sinds gevonden, maximaal 30 eraf.
  const STRAF_PER_DAG = 2;
  const MAX_STRAF = 30;
  const slim = (v) => v.score - Math.min(MAX_STRAF, STRAF_PER_DAG * Math.max(0, (Date.now() - ms(v.gevonden_op)) / DAG));

  class VacatureCard extends HTMLElement {
    setConfig(config) {
      this.config = { entity: 'sensor.vacatures', script: 'script.vacatures_actie', ...config };
      let f = {};
      try { f = JSON.parse(localStorage.getItem(LS) || '{}'); } catch (e) { f = {}; }
      this.f = { reis: 120, score: null, spoor: 'alle', periode: 'alles', down: false, zoek: '', sort: 'slim', ...f };
      if (this.vorig === undefined) this.vorig = this.leesVorigBezoek();
      this.lokaal = {};
      this.openUit = false;
      this.openFout = false;
      if (!this.shadowRoot) this.attachShadow({ mode: 'open' });
    }

    leesVorigBezoek() {
      const nu = Date.now();
      try {
        let vorig = sessionStorage.getItem(SS_VORIG);
        if (vorig === null) {
          vorig = localStorage.getItem(LS_BEZOEK) || String(nu - 3 * DAG);
          sessionStorage.setItem(SS_VORIG, vorig);
        }
        localStorage.setItem(LS_BEZOEK, String(nu));
        return +vorig || nu - 3 * DAG;
      } catch (e) {
        return nu - DAG;
      }
    }

    isNieuw(v) { return ms(v.gevonden_op) > this.vorig; }

    set hass(hass) {
      this._hass = hass;
      const st = hass.states[this.config.entity];
      const stamp = st ? st.last_updated : 'x';
      if (stamp !== this._stamp) {
        this._stamp = stamp;
        this.lokaal = {};
        this.render();
      }
    }

    getCardSize() { return 12; }

    bewaar() {
      try { localStorage.setItem(LS, JSON.stringify(this.f)); } catch (e) { /* geen opslag */ }
    }

    actie(actie, data) {
      this._hass.callService('script', this.config.script.replace('script.', ''), {
        actie, data: JSON.stringify(data || {}), user_id: this._hass.user ? this._hass.user.id : '',
      });
    }

    basis(a) {
      return (a.vacatures || []).map((v) => ({ ...v, feedback: this.lokaal[v.id] !== undefined ? this.lokaal[v.id] : v.feedback }));
    }

    gefilterd(a, periode) {
      const drempel = this.f.score ?? a.drempel ?? 30;
      const zoek = (this.f.zoek || '').toLowerCase().trim();
      const p = periode ?? this.f.periode;
      const grens = p === 'week' ? Date.now() - 7 * DAG : p === 'vandaag' ? Date.now() - DAG : 0;
      const eerste = ((a.sporen || [])[0] || {}).id;
      const lijst = this.basis(a).filter((v) => {
        if (v.feedback === 'down' && !this.f.down) return false;
        if (v.feedback !== 'up' && v.score < drempel) return false;
        if (v.reistijd && v.reistijd > this.f.reis) return false;
        if (this.f.spoor !== 'alle' && (v.spoor || eerste) !== this.f.spoor) return false;
        if (grens && ms(v.gevonden_op) < grens) return false;
        if (p === 'nieuw' && !this.isNieuw(v)) return false;
        if (zoek && !`${v.titel} ${v.org} ${v.plaats} ${v.ai_uitleg}`.toLowerCase().includes(zoek)) return false;
        return true;
      });
      const recent = (x, y) => (y.gevonden_op || '').localeCompare(x.gevonden_op || '');
      if (this.f.sort === 'nieuw') lijst.sort(recent);
      else if (this.f.sort === 'reis') lijst.sort((x, y) => (x.reistijd ?? 999) - (y.reistijd ?? 999));
      else if (this.f.sort === 'score') lijst.sort((x, y) => y.score - x.score || recent(x, y));
      else lijst.sort((x, y) => slim(y) - slim(x) || recent(x, y));
      return lijst;
    }

    render() {
      if (!this._hass || !this.shadowRoot) return;
      const st = this._hass.states[this.config.entity];
      if (!st) {
        this.shadowRoot.innerHTML = `<ha-card><div style="padding:16px">Wachten op ${esc(this.config.entity)}… (draait de AppDaemon-app vacaturemonitor?)</div></ha-card>`;
        return;
      }
      const a = st.attributes;
      const sporen = a.sporen || [];
      const spoorLabel = Object.fromEntries(sporen.map((s) => [s.id, s.label]));
      if (this.f.spoor !== 'alle' && !spoorLabel[this.f.spoor]) this.f.spoor = 'alle';
      const lijst = this.gefilterd(a);
      const aantalNieuw = this.f.periode === 'nieuw' ? lijst.length : this.gefilterd(a, 'nieuw').length;
      const ai = a.ai || {};
      const pr = a.profiel || {};
      const lr = a.laatste_ronde || {};
      const drempel = this.f.score ?? a.drempel ?? 30;
      const maxReis = a.max_reistijd || 180;
      if (this.f.reis > maxReis) this.f.reis = maxReis;
      const scroll = this.shadowRoot.querySelector('.lijst')?.scrollTop || 0;
      const focusZoek = this.shadowRoot.activeElement?.id === 'zoek';

      const kaart = (v) => {
        const meta = [v.org, (v.plaats || '').split(',')[0], v.reistijd ? `🚗 ${minTxt(v.reistijd)}` : '', v.sal_txt, v.uren ? `${v.uren} u/wk` : '']
          .filter(Boolean).map(esc).join(' · ');
        const label = v.ai_score != null ? 'AI' : (v.status === 'bij_ai' || v.status === 'te_beoordelen' ? 'AI…' : 'regel');
        const spoor = spoorLabel[v.spoor] || (v.spoor === 'anders' ? 'Anders' : '');
        return `
        <div class="vac ${v.feedback === 'down' ? 'dim' : ''}">
          <div class="score" style="background:${kleur(v.score)}"><b>${v.score}</b><small>${label}</small></div>
          <div class="inhoud">
            <a class="titel" href="${esc(v.url)}" target="_blank" rel="noopener">${this.isNieuw(v) ? '<span class="nieuwb">NIEUW</span>' : ''}${esc(v.titel)}</a>
            <div class="meta">${meta}</div>
            ${v.ai_uitleg ? `<div class="uitleg">${esc(v.ai_uitleg)}</div>` : ''}
            <div class="voet">
              ${spoor && sporen.length > 1 ? `<span class="chip">${esc(spoor)}</span>` : ''}
              ${(v.bronnen || []).map((b) => `<span class="chip zacht">${esc(b)}</span>`).join('')}
              <span class="tijd">gevonden ${esc(geleden(v.gevonden_op))}</span>
              <span class="knoppen">
                <button class="fb ${v.feedback === 'up' ? 'aan' : ''}" data-id="${esc(v.id)}" data-o="up" title="Goed">👍</button>
                <button class="fb ${v.feedback === 'down' ? 'aan' : ''}" data-id="${esc(v.id)}" data-o="down" title="Niet goed">👎</button>
              </span>
            </div>
          </div>
        </div>`;
      };

      const chip = (groep, waarde, tekst) => `<button class="fchip ${this.f[groep] === waarde ? 'aan' : ''}" data-g="${groep}" data-v="${esc(waarde)}">${esc(tekst)}</button>`;
      const uit = a.weggefilterd || [];
      const fouten = a.fouten || [];
      const sortUitleg = { slim: 'Slim: score, min 2 punten per dag oud (max. 30)', score: 'op score', nieuw: 'nieuwste eerst', reis: 'kortste reistijd eerst' }[this.f.sort] || '';
      const titel = a.naam ? `Vacatures voor ${a.naam}` : 'Vacatures';

      let profielRegel;
      if (pr.bezig) profielRegel = 'Zoekprofiel wordt gemaakt uit je cv…';
      else if (!pr.aanwezig) profielRegel = `<b>Nog geen zoekprofiel.</b> Zet je cv (pdf, docx of txt) in <code>${esc(pr.map || '')}/cv/</code>${pr.sleutel ? ' en druk op ‘Profiel uit cv’.' : ' — en zet een Claude API-sleutel in apps.yaml. Zie de README.'}`;
      else profielRegel = `Zoekprofiel: ${pr.zoektermen} zoektermen${pr.cv ? ` · uit ${esc(pr.cv)} (${esc(geleden(pr.op))})` : ''}`;

      this.shadowRoot.innerHTML = `
      <style>
        :host{--vc-top:#2e9e5b;--vc-goed:#2a8f9e;--vc-mid:#d39a1d;--vc-laag:#8a8f98;display:block}
        ha-card{padding:14px 14px 8px;max-width:860px;margin:0 auto;font-family:var(--ha-card-header-font-family,inherit)}
        .kop{display:flex;align-items:center;gap:10px}
        .kop h1{font-size:20px;margin:0;font-weight:600;flex:1}
        .status{font-size:12.5px;color:var(--secondary-text-color);margin:2px 0 10px}
        .ikoon{background:none;border:1px solid var(--divider-color);border-radius:18px;padding:6px 12px;color:var(--primary-text-color);font-size:13px;cursor:pointer}
        .filters{display:grid;gap:10px;margin-bottom:10px}
        .rij{display:flex;align-items:center;gap:10px;font-size:13px}
        .rij label{min-width:118px;color:var(--secondary-text-color)}
        .rij input[type=range]{flex:1;accent-color:var(--primary-color)}
        .rij .w{min-width:62px;text-align:right;font-variant-numeric:tabular-nums}
        .chips{display:flex;flex-wrap:wrap;gap:6px;align-items:center}
        .chips .lbl{font-size:12px;color:var(--secondary-text-color);min-width:58px}
        .fchip{border:1px solid var(--divider-color);background:none;color:var(--primary-text-color);border-radius:16px;padding:5px 11px;font-size:12.5px;cursor:pointer}
        .fchip.aan{background:var(--primary-color);border-color:var(--primary-color);color:var(--text-primary-color,#fff)}
        #zoek{width:100%;box-sizing:border-box;padding:8px 10px;border-radius:10px;border:1px solid var(--divider-color);background:var(--card-background-color);color:var(--primary-text-color);font-size:14px}
        .teller{font-size:12.5px;color:var(--secondary-text-color);margin:4px 0 6px}
        .vac{display:flex;gap:12px;padding:12px 0;border-top:1px solid var(--divider-color)}
        .vac.dim{opacity:.5}
        .score{flex:0 0 46px;height:46px;border-radius:12px;color:#fff;display:flex;flex-direction:column;align-items:center;justify-content:center;line-height:1.05}
        .score b{font-size:18px}.score small{font-size:10px;opacity:.9}
        .inhoud{flex:1;min-width:0}
        .titel{font-weight:600;font-size:15px;color:var(--primary-text-color);text-decoration:none;display:block}
        .nieuwb{display:inline-block;font-size:10px;font-weight:700;letter-spacing:.04em;color:#fff;background:#e5533d;border-radius:6px;padding:1px 6px;margin-right:6px;vertical-align:2px}
        .meta{font-size:12.8px;color:var(--secondary-text-color);margin-top:2px}
        .uitleg{font-size:13px;margin-top:5px;line-height:1.35}
        .voet{display:flex;flex-wrap:wrap;align-items:center;gap:6px;margin-top:7px}
        .chip{font-size:11px;padding:2px 8px;border-radius:10px;background:rgba(127,127,127,.16)}
        .chip.zacht{background:none;border:1px solid var(--divider-color)}
        .tijd{font-size:11.5px;color:var(--secondary-text-color)}
        .knoppen{margin-left:auto;display:flex;gap:4px}
        .fb{background:none;border:1px solid var(--divider-color);border-radius:14px;padding:3px 9px;cursor:pointer;font-size:14px;filter:grayscale(1);opacity:.7}
        .fb.aan{filter:none;opacity:1;border-color:var(--primary-color);background:rgba(127,127,127,.12)}
        .leeg{padding:22px 4px;color:var(--secondary-text-color);font-size:14px;text-align:center}
        .info{border-top:1px solid var(--divider-color);margin-top:6px;padding-top:10px;font-size:12.5px;color:var(--secondary-text-color);display:grid;gap:6px}
        .profiel{display:flex;flex-wrap:wrap;align-items:center;gap:8px}
        .profiel span{flex:1;min-width:200px}
        code{font-size:11.5px;background:rgba(127,127,127,.14);padding:1px 4px;border-radius:4px;word-break:break-all}
        .klap{background:none;border:none;color:var(--primary-color);padding:0;font-size:12.5px;cursor:pointer;text-align:left}
        .uitlijst div{padding:5px 0;border-bottom:1px dashed var(--divider-color)}
        .uitlijst a{color:var(--primary-text-color)}
        .waarsch{color:var(--warning-color,#d39a1d)}
      </style>
      <ha-card>
        <div class="kop"><h1>${esc(titel)}</h1>
          <button class="ikoon" id="nu" ${a.bezig || !pr.aanwezig ? 'disabled' : ''}>${a.bezig ? 'Bezig…' : '↻ Nu zoeken'}</button></div>
        <div class="status">${esc(a.status || '')}</div>
        <div class="filters">
          <div class="rij"><label>Max. reistijd 🚗</label><input type="range" id="reis" min="15" max="${maxReis}" step="15" value="${this.f.reis}"><span class="w" id="reisw">${minTxt(this.f.reis)}</span></div>
          <div class="rij"><label>Min. score</label><input type="range" id="score" min="0" max="95" step="5" value="${drempel}"><span class="w" id="scorew">${drempel}</span></div>
          ${sporen.length > 1 ? `<div class="chips">${chip('spoor', 'alle', 'Alle')}${sporen.map((s) => chip('spoor', s.id, s.label)).join('')}</div>` : ''}
          <div class="chips"><span class="lbl">Toon</span>${chip('periode', 'alles', 'Alles')}${chip('periode', 'nieuw', `Nieuw sinds vorig bezoek (${aantalNieuw})`)}${chip('periode', 'vandaag', 'Laatste 24 u')}${chip('periode', 'week', 'Deze week')}
            <button class="fchip ${this.f.down ? 'aan' : ''}" id="down">👎 tonen</button></div>
          <div class="chips"><span class="lbl">Sorteer</span>${chip('sort', 'slim', 'Slim')}${chip('sort', 'nieuw', 'Nieuwste')}${chip('sort', 'score', 'Score')}${chip('sort', 'reis', 'Dichtbij')}</div>
          <input id="zoek" type="search" placeholder="Zoek in titel, organisatie, plaats…" value="${esc(this.f.zoek)}">
        </div>
        <div class="teller">${lijst.length} van ${(a.vacatures || []).length} vacatures · ${esc(sortUitleg)} · zonder bekende plaats altijd zichtbaar</div>
        <div class="lijst">${lijst.length ? lijst.map(kaart).join('') : `<div class="leeg">${!pr.aanwezig ? 'Zodra er een zoekprofiel is, verschijnen hier de vacatures.' : this.f.periode === 'nieuw' ? 'Niets nieuws sinds je vorige bezoek.' : 'Geen vacatures met deze filters.'}</div>`}</div>
        <div class="info">
          <div class="profiel"><span>${profielRegel}</span>${pr.sleutel ? `<button class="ikoon" id="cv" ${pr.bezig ? 'disabled' : ''}>📄 Profiel uit cv</button>` : ''}</div>
          ${pr.melding ? `<div>${esc(pr.melding)}</div>` : ''}
          <div>AI-beoordeling per vacature: ${ai.aan ? `${esc(ai.model || 'budget op — alleen regelscore')} · € ${(ai.kosten_maand || 0).toFixed(2).replace('.', ',')} van € ${ai.budget} deze maand${ai.batch ? ' · beoordeling loopt' : ''}` : 'uit — alleen regelscore'}</div>
          ${ai.fout ? `<div class="waarsch">⚠️ ${esc(ai.fout)}</div>` : ''}
          <div>Laatste ronde: ${lr.eind ? esc(new Date(lr.eind).toLocaleString('nl-NL', { weekday: 'short', hour: '2-digit', minute: '2-digit' })) : '—'} · Indeed ${lr.indeed ?? 0} · LinkedIn ${lr.linkedin ?? 0} · ${lr.nieuw ?? 0} nieuw</div>
          ${fouten.length ? `<button class="klap" id="fout">${this.openFout ? '▾' : '▸'} ${fouten.length} fout(en) bij ophalen</button>${this.openFout ? `<div class="uitlijst">${fouten.map((f) => `<div>${esc(f)}</div>`).join('')}</div>` : ''}` : ''}
          <button class="klap" id="uit">${this.openUit ? '▾' : '▸'} Weggefilterd (${uit.length}) — controleer of er niets gemist wordt</button>
          ${this.openUit ? `<div class="uitlijst">${uit.map((u) => `<div><a href="${esc(u.url)}" target="_blank" rel="noopener">${esc(u.titel)}</a> — ${esc(u.org || '')}<br><small>${esc(u.reden || '')}</small></div>`).join('') || '<div>Niets weggefilterd.</div>'}</div>` : ''}
          <div style="font-size:11px;opacity:.6">vacature-card ${VERSIE}${a.versie ? ` · app ${esc(a.versie)}` : ''}</div>
        </div>
      </ha-card>`;

      const $ = (s) => this.shadowRoot.querySelector(s);
      const lijstEl = $('.lijst');
      if (lijstEl) lijstEl.scrollTop = scroll;
      $('#reis').addEventListener('input', (e) => { $('#reisw').textContent = minTxt(+e.target.value); });
      $('#reis').addEventListener('change', (e) => { this.f.reis = +e.target.value; this.bewaar(); this.render(); });
      $('#score').addEventListener('input', (e) => { $('#scorew').textContent = e.target.value; });
      $('#score').addEventListener('change', (e) => { this.f.score = +e.target.value; this.bewaar(); this.render(); });
      const zoek = $('#zoek');
      zoek.addEventListener('input', (e) => {
        clearTimeout(this._zt);
        this._zt = setTimeout(() => { this.f.zoek = e.target.value; this.bewaar(); this.render(); }, 300);
      });
      if (focusZoek) { zoek.focus(); zoek.setSelectionRange(zoek.value.length, zoek.value.length); }
      this.shadowRoot.querySelectorAll('.fchip[data-g]').forEach((b) => b.addEventListener('click', () => {
        this.f[b.dataset.g] = b.dataset.v; this.bewaar(); this.render();
      }));
      $('#down').addEventListener('click', () => { this.f.down = !this.f.down; this.bewaar(); this.render(); });
      $('#nu').addEventListener('click', () => { this.actie('nu'); });
      const cv = $('#cv');
      if (cv) cv.addEventListener('click', () => { this.actie('cv'); });
      $('#uit').addEventListener('click', () => { this.openUit = !this.openUit; this.render(); });
      const fout = $('#fout');
      if (fout) fout.addEventListener('click', () => { this.openFout = !this.openFout; this.render(); });
      this.shadowRoot.querySelectorAll('.fb').forEach((b) => b.addEventListener('click', () => {
        const id = b.dataset.id;
        const huidig = this.lokaal[id] !== undefined ? this.lokaal[id]
          : ((a.vacatures || []).find((v) => v.id === id) || {}).feedback;
        const nieuw = huidig === b.dataset.o ? 'none' : b.dataset.o;
        this.lokaal[id] = nieuw === 'none' ? null : nieuw;
        this.actie('feedback', { id, oordeel: nieuw });
        this.render();
      }));
    }
  }

  customElements.define('vacature-card', VacatureCard);
  window.customCards = window.customCards || [];
  window.customCards.push({ type: 'vacature-card', name: 'Vacature-card', description: 'Dashboard voor de Vacaturemonitor' });
})();
