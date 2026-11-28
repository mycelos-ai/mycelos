/* Daily briefing settings: delivery, sections and web sources (feeds, pages, news topics). */
(() => {
  if (customElements.get('mycelos-briefing')) return;
  // Strings come from web.briefing_settings in the locale files (loaded by i18n.js).
  const T = (key, vars) => (typeof globalThis.t === 'function' ? globalThis.t('briefing_settings.' + key, vars) : key);
  const esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const browserZone = () => { try { return Intl.DateTimeFormat().resolvedOptions().timeZone || ''; } catch { return ''; } };
  const day = value => (value ? String(value).slice(0, 16).replace('T', ' ') : '');

  class BriefingSettings extends HTMLElement {
    constructor() {
      super();
      this.attachShadow({mode:'open'});
      this.settings = null;
      this.draft = null;
      this.sources = [];
      this.found = null;
      this.busy = '';
      this.error = '';
      this.notice = '';
      this.shadowRoot.addEventListener('input', event => this.onInput(event));
      this.shadowRoot.addEventListener('change', event => this.onChange(event));
      this.shadowRoot.addEventListener('submit', event => { event.preventDefault(); this.onSubmit(event.target); });
      this.shadowRoot.addEventListener('click', event => this.onClick(event));
    }
    connectedCallback() { this.load(); }

    async request(path, method = 'GET', body) {
      const response = await fetch(path, {
        method, headers:{Accept:'application/json', ...(body ? {'Content-Type':'application/json'} : {})},
        ...(body ? {body:JSON.stringify(body)} : {})
      });
      const result = await response.json().catch(() => ({}));
      if (!response.ok) {
        if (response.status === 401) throw new Error(T('error_login'));
        const detail = typeof result.detail === 'string' ? result.detail : result.error;
        throw new Error(detail || T('error_generic'));
      }
      return result;
    }
    async run(label, fn) {
      if (this.busy) return;
      this.busy = label; this.error = ''; this.notice = ''; this.render();
      try { await fn(); } catch (error) { this.error = error.message || T('error_generic'); }
      finally { this.busy = ''; this.render(); }
    }
    async load() {
      await this.run('load', async () => {
        const [settings, sources] = await Promise.all([
          this.request('/api/briefing/settings'), this.request('/api/web-sources')]);
        this.settings = settings;
        this.sources = sources.sources || [];
        this.draft = {
          enabled: !!settings.enabled, time: settings.time || '07:30',
          timezone: settings.timezone || browserZone(),
          sections: {...settings.sections}, max_items: settings.max_items || 8,
          x_bridge: settings.x_bridge || '',
        };
      });
    }
    async reloadSources() {
      const sources = await this.request('/api/web-sources');
      this.sources = sources.sources || [];
    }

    onInput(event) {
      const field = event.target;
      if (!this.draft) return;
      if (field.name === 'section') this.draft.sections[field.value] = field.checked;
      else if (field.name in this.draft) this.draft[field.name] = field.type === 'checkbox' ? field.checked : field.value;
    }
    onChange(event) {
      const field = event.target;
      const id = field.closest('[data-source]')?.dataset.source;
      if (!id) return;
      if (field.name === 'source-enabled') this.patchSource(id, {enabled: field.checked});
      if (field.name === 'source-mode') this.patchSource(id, {mode: field.value});
    }
    onSubmit(form) {
      if (form.dataset.form === 'settings') this.save();
      if (form.dataset.form === 'find') this.find(form.elements.url.value);
      if (form.dataset.form === 'topic') this.addTopic(form.elements.query.value);
    }
    onClick(event) {
      const button = event.target.closest('button');
      if (!button || button.type === 'submit') return;
      const id = button.closest('[data-source]')?.dataset.source;
      const action = button.dataset.action;
      if (action === 'fetch') this.fetchSource(id);
      if (action === 'remove') this.removeSource(id);
      if (action === 'add-feed') this.addSource({kind:'feed', url: button.dataset.url, name: button.dataset.name, platform: button.dataset.platform});
      if (action === 'add-page') this.addSource({kind:'page', url: this.found.url, name: this.found.title});
      if (action === 'add-query') this.addSource({kind:'search', query: button.dataset.query});
      if (action === 'add-site-search') this.addSource({kind:'search', query: 'site:' + button.dataset.host, name: button.dataset.host});
      if (action === 'rebuild') this.rebuild();
      if (action === 'send') this.sendNow();
      if (action === 'reload') this.load();
    }

    async save() {
      await this.run('save', async () => {
        const body = {enabled: this.draft.enabled, time: this.draft.time, sections: this.draft.sections,
                      max_items: Number(this.draft.max_items), x_bridge: this.draft.x_bridge.trim()};
        if (this.draft.timezone.trim()) body.timezone = this.draft.timezone.trim();
        await this.request('/api/briefing/settings', 'POST', body);
        this.settings = await this.request('/api/briefing/settings');
        this.notice = T('saved');
      });
    }
    async find(url) {
      if (!url.trim()) return;
      await this.run('find', async () => {
        this.found = null;
        this.found = await this.request('/api/web-sources/discover', 'POST', {url: url.trim()});
      });
    }
    async addSource(body) {
      await this.run('add', async () => {
        const source = await this.request('/api/web-sources', 'POST', body);
        this.found = null;
        await this.reloadSources();
        this.notice = source.error ? T('added_with_error', {name: source.name, error: source.error}) : T('added', {name: source.name});
      });
    }
    async addTopic(query) {
      if (!query.trim()) return;
      await this.addSource({kind:'search', query: query.trim()});
    }
    async patchSource(id, body) {
      await this.run('patch', async () => {
        await this.request('/api/web-sources/' + encodeURIComponent(id), 'PATCH', body);
        await this.reloadSources();
      });
    }
    async fetchSource(id) {
      await this.run('fetch', async () => {
        const result = await this.request('/api/web-sources/' + encodeURIComponent(id) + '/fetch', 'POST');
        await this.reloadSources();
        this.notice = result.ok ? T('fetched', {count: result.new}) : T('fetch_failed', {error: result.error || ''});
      });
    }
    async removeSource(id) {
      const source = this.sources.find(s => s.id === id);
      if (!source || !window.confirm(T('remove_confirm', {name: source.name}))) return;
      await this.run('remove', async () => {
        await this.request('/api/web-sources/' + encodeURIComponent(id), 'DELETE');
        await this.reloadSources();
        this.notice = T('removed', {name: source.name});
      });
    }
    async rebuild() {
      await this.run('rebuild', async () => {
        const briefing = await this.request('/api/briefing/rebuild', 'POST');
        const c = briefing.counts || {};
        this.notice = T('rebuilt', {sources: c.web_items || 0, news: c.news_items || 0});
      });
    }
    async sendNow() {
      await this.run('send', async () => {
        await this.request('/api/briefing/send-now', 'POST');
        this.notice = T('sent');
      });
    }

    kindLabel(source) {
      if (source.kind === 'search') return T('kind_search');
      if (source.kind === 'page') return T('kind_page');
      return T('platform_' + (source.platform || 'web'));
    }
    sourceRow(s) {
      const status = s.error ? `<span class="bad">${esc(T('status_error', {error: s.error}))}</span>`
        : s.last_ok ? esc(T('status_ok', {when: day(s.last_ok)})) : esc(T('status_new'));
      const detail = s.kind === 'search' ? s.query : s.url;
      return `<li data-source="${esc(s.id)}" class="${s.enabled ? '' : 'off'}">
        <div class="row-main">
          <strong>${esc(s.name)}</strong> <span class="badge">${esc(this.kindLabel(s))}</span>${s.experimental ? ` <span class="badge warn">${esc(T('experimental'))}</span>` : ''}
          <small class="detail">${esc(detail)}</small>
          <small>${status}</small>
        </div>
        <div class="row-actions">
          <label class="inline"><input type="checkbox" name="source-enabled" ${s.enabled ? 'checked' : ''}> ${esc(T('source_on'))}</label>
          <select name="source-mode" aria-label="${esc(T('mode_label'))}">
            <option value="normal" ${s.mode === 'normal' ? 'selected' : ''}>${esc(T('mode_normal'))}</option>
            <option value="always" ${s.mode === 'always' ? 'selected' : ''}>${esc(T('mode_always'))}</option>
          </select>
          <button type="button" data-action="fetch">${esc(T('fetch_now'))}</button>
          <button type="button" data-action="remove" aria-label="${esc(T('remove_label', {name: s.name}))}">${esc(T('remove'))}</button>
        </div>
      </li>`;
    }
    foundBlock() {
      const f = this.found;
      if (!f) return '';
      let host = '';
      try { host = new URL(f.url).hostname.replace(/^www\./, ''); } catch {}
      if (f.hint === 'x_needs_bridge' || f.hint === 'x_bridge_failed') {
        const handle = (f.url.match(/^https?:\/\/(?:www\.|mobile\.)?(?:x|twitter)\.com\/([A-Za-z0-9_]{1,15})/) || [])[1] || '';
        return `<div class="found" role="status"><p>${esc(T(f.hint))}</p>
          ${handle ? `<button type="button" data-action="add-query" data-query="${esc(handle)}">${esc(T('x_search_instead', {handle}))}</button>` : ''}</div>`;
      }
      if (f.feeds.length) {
        return `<div class="found" role="status"><p>${esc(T('found_feeds', {count: f.feeds.length}))}</p><ul class="feeds">${f.feeds.map(feed => `<li>
            <strong>${esc(feed.title)}</strong> <span class="badge">${esc(T('platform_' + (feed.platform || 'web')))}</span>
            <small class="detail">${esc(feed.url)}</small>
            ${(feed.preview || []).length ? `<ol>${feed.preview.map(p => `<li>${esc(p.title)}</li>`).join('')}</ol>` : `<small>${esc(T('feed_empty'))}</small>`}
            <button type="button" class="primary" data-action="add-feed" data-url="${esc(feed.url)}" data-name="${esc(feed.title)}" data-platform="${esc(feed.platform || '')}">${esc(T('add_feed'))}</button>
          </li>`).join('')}</ul></div>`;
      }
      return `<div class="found" role="status"><p>${esc(T('no_feed'))}</p><div class="actions">
          ${f.page_watch ? `<button type="button" data-action="add-page">${esc(T('add_page'))}</button>` : ''}
          ${host ? `<button type="button" data-action="add-site-search" data-host="${esc(host)}">${esc(T('add_site_search', {host}))}</button>` : ''}
        </div><small>${esc(T('no_feed_hint'))}</small></div>`;
    }

    render() {
      const d = this.draft;
      const s = this.settings;
      const busy = !!this.busy;
      const feeds = this.sources.filter(x => x.kind !== 'search');
      const topics = this.sources.filter(x => x.kind === 'search');
      const sectionKeys = (s && s.section_keys) || [];
      this.shadowRoot.innerHTML = `<style>
        :host{display:block;min-width:0;color:#202c30;font:400 15px/1.6 Inter,-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}
        *{box-sizing:border-box}[hidden]{display:none!important}
        section{margin:0 0 30px}h3{font-size:23px;font-weight:600;margin:0 0 6px;line-height:1.3}h4{font-size:17px;font-weight:600;margin:0 0 6px}
        p{margin:0 0 14px;max-width:68ch}small{display:block;color:#52666b;font-size:13px;overflow-wrap:anywhere}
        fieldset{border:0;padding:0;margin:0;min-width:0}
        label{display:block;font-weight:600;font-size:13px;margin-bottom:14px}
        input[type=text],input[type=time],input[type=number],input[type=url],input:not([type]),select{display:block;width:100%;min-width:0;margin:6px 0 4px;padding:10px 12px;border:1px solid #b9c9cd;border-radius:7px;background:#fcfdfd;color:inherit;font:inherit;font-weight:400;font-size:15px;line-height:1.4}
        .grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(200px,100%),1fr));gap:0 16px}
        .check{display:flex;align-items:flex-start;gap:10px;font-weight:400;font-size:14px;margin-bottom:10px}.check input{width:18px;height:18px;margin:3px 0 0;accent-color:#086573;flex-shrink:0}
        .actions{display:flex;gap:10px;flex-wrap:wrap;margin:8px 0}
        button{min-height:40px;padding:8px 13px;border:1px solid #b9c9cd;border-radius:7px;background:#fff;color:#202c30;font:inherit;font-size:14px;cursor:pointer}
        button.primary{background:#086573;border-color:#086573;color:#fff}button:hover{background:#edf5f5}button.primary:hover{background:#075662}button:disabled,select:disabled,input:disabled{opacity:.55;cursor:default}
        :focus-visible{outline:3px solid #278492;outline-offset:3px}
        ul.sources,ul.feeds{list-style:none;margin:0 0 14px;padding:0;display:grid;gap:10px}
        ul.sources>li,ul.feeds>li{border:1px solid #dce5e6;border-radius:10px;padding:12px 14px;display:flex;gap:12px;justify-content:space-between;flex-wrap:wrap}
        ul.feeds>li{display:block}ul.feeds ol{margin:6px 0 10px;padding-left:20px;font-size:14px;color:#33494c}
        li.off{opacity:.65}.row-main{min-width:0;flex:1 1 260px}.row-actions{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
        .row-actions select{width:auto;margin:0}.inline{display:flex;gap:6px;align-items:center;margin:0;font-weight:400;font-size:14px}
        .badge{display:inline-block;font-size:12px;font-weight:600;color:#17595c;background:#e6f0ed;border-radius:999px;padding:1px 8px;vertical-align:1px}
        .badge.warn{color:#7a4a00;background:#fbefd9}.bad{color:#a62929}
        .detail{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12px}
        .inline-form{display:flex;gap:10px;flex-wrap:wrap;align-items:flex-end}.inline-form label{flex:1 1 260px;margin:0}
        .found{border:1px dashed #9fbcbe;border-radius:10px;padding:12px 14px;margin:12px 0}
        .message{margin:12px 0 0;font-size:14px;overflow-wrap:anywhere}.error{color:#a62929}
        details{margin-top:10px}summary{cursor:pointer;font-weight:600;font-size:14px}
        @media(max-width:480px){.actions button,.inline-form button{width:100%}}
      </style>
      <h3>${esc(T('title'))}</h3>
      <p>${esc(T('intro'))}</p>
      ${!d ? (busy ? `<p role="status">${esc(T('loading'))}</p>` : `<button type="button" data-action="reload">${esc(T('reload'))}</button>`) : `
      <section aria-labelledby="h-delivery"><h4 id="h-delivery">${esc(T('delivery_title'))}</h4>
        <form data-form="settings"><fieldset ${busy ? 'disabled' : ''}>
          <label class="check"><input type="checkbox" name="enabled" ${d.enabled ? 'checked' : ''}><span>${esc(T('enabled'))}<small>${esc(s.telegram_configured ? T('enabled_hint') : T('enabled_no_telegram'))}</small></span></label>
          <div class="grid">
            <label>${esc(T('time'))}<input type="time" name="time" value="${esc(d.time)}" required></label>
            <label>${esc(T('timezone'))}<input name="timezone" value="${esc(d.timezone)}" placeholder="Europe/Berlin" spellcheck="false" autocomplete="off"><small>${esc(T('timezone_hint', {time: s.local_time || ''}))}</small></label>
          </div>
          <h4>${esc(T('sections_title'))}</h4>
          <div class="grid">${sectionKeys.map(key => `<label class="check"><input type="checkbox" name="section" value="${esc(key)}" ${d.sections[key] ? 'checked' : ''}><span>${esc(T('section_' + key))}</span></label>`).join('')}</div>
          <label>${esc(T('max_items'))}<input type="number" name="max_items" min="1" max="${esc(s.max_items_limit || 30)}" value="${esc(d.max_items)}" style="max-width:120px"><small>${esc(T('max_items_hint'))}</small></label>
          <details><summary>${esc(T('x_title'))}</summary>
            <p><small>${esc(T('x_hint'))}</small></p>
            <label>${esc(T('x_bridge'))}<input type="url" name="x_bridge" value="${esc(d.x_bridge)}" placeholder="https://rsshub.example.org" spellcheck="false"></label>
          </details>
          <div class="actions"><button class="primary" type="submit">${esc(this.busy === 'save' ? T('please_wait') : T('save'))}</button>
            <button type="button" data-action="rebuild">${esc(this.busy === 'rebuild' ? T('please_wait') : T('rebuild'))}</button>
            ${s.telegram_configured ? `<button type="button" data-action="send">${esc(this.busy === 'send' ? T('please_wait') : T('send_now'))}</button>` : ''}
          </div>
          <small>${esc(s.last_sent ? T('last_sent', {date: s.last_sent}) : T('never_sent'))}</small>
        </fieldset></form>
      </section>
      <section aria-labelledby="h-sources"><h4 id="h-sources">${esc(T('sources_title'))}</h4>
        <p><small>${esc(T('sources_intro'))}</small></p>
        ${feeds.length ? `<ul class="sources">${feeds.map(x => this.sourceRow(x)).join('')}</ul>` : `<p><small>${esc(T('sources_empty'))}</small></p>`}
        <form data-form="find" class="inline-form"><label>${esc(T('find_label'))}<input name="url" placeholder="heise.de, https://bsky.app/profile/…" spellcheck="false" autocomplete="off" ${busy ? 'disabled' : ''}></label>
          <button class="primary" type="submit" ${busy ? 'disabled' : ''}>${esc(this.busy === 'find' ? T('searching') : T('find'))}</button></form>
        ${this.foundBlock()}
      </section>
      <section aria-labelledby="h-topics"><h4 id="h-topics">${esc(T('topics_title'))}</h4>
        <p><small>${esc(T('topics_intro'))}</small></p>
        ${topics.length ? `<ul class="sources">${topics.map(x => this.sourceRow(x)).join('')}</ul>` : ''}
        <form data-form="topic" class="inline-form"><label>${esc(T('topic_label'))}<input name="query" placeholder="${esc(T('topic_placeholder'))}" autocomplete="off" ${busy ? 'disabled' : ''}></label>
          <button type="submit" ${busy ? 'disabled' : ''}>${esc(T('add_topic'))}</button></form>
      </section>`}
      <p class="message error" role="alert" ${this.error ? '' : 'hidden'}>${esc(this.error)}</p>
      <p class="message" role="status" ${this.notice ? '' : 'hidden'}>${esc(this.notice)}</p>`;
    }
  }
  customElements.define('mycelos-briefing', BriefingSettings);
})();
