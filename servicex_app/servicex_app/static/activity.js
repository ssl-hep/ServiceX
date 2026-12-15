(() => {
  const byId = id => document.getElementById(id);
  const source = document.querySelector('.activity').dataset.source;
  const stages = {
    lookup: ['Lookup', '#526995'], transfer: ['Transfer to ServiceX', '#2672cf'],
    queued: ['Submitted to queue', '#9caebb'], starting: ['Worker picked up', '#62778a'],
    opening: ['Trying replica', '#148096'], transform: ['Transforming', '#7048bd'],
    retry: ['Attempt failed', '#bd6910'], writing: ['Preparing output', '#9356a8'],
    converting: ['Converting output', '#b1578c'], storing: ['Saving output', '#996435'],
    saving: ['Recording result', '#507f95'], done: ['Complete', '#118366'],
    failed: ['Failed', '#c03742'], error: ['Worker error', '#ac334e'],
    stopped: ['No result', '#728190'], discovered: ['Discovered', '#768893']
  };
  let destination;
  const pie = byId('stage-pie');
  const initial = new URLSearchParams(location.search).get('stage');
  let selected = Object.hasOwn(stages, initial) ? initial : '', page = 1, timer, pending, finished = false;
  const element = (tag, text, cls) => {
    const el = document.createElement(tag);
    if (text !== undefined) el.textContent = text;
    if (cls) el.className = cls;
    return el;
  };
  function dot(key) {
    const marker = element('span', '', 'activity-dot');
    marker.style.setProperty('--tone', stages[key][1]);
    return marker;
  }
  function age(seconds) {
    if (seconds === null) return '—';
    if (seconds < 60) return seconds + 's ago';
    if (seconds < 3600) return Math.floor(seconds / 60) + 'm ago';
    return Math.floor(seconds / 3600) + 'h ago';
  }
  const failureLabels = {
    input: 'Remote input error reported. The source, cache or network may be involved.',
    access: 'Remote input access denied. Check permissions or credentials.',
    missing: 'Remote input reported missing.',
    selection: 'Requested field unavailable in the dataset.',
    conversion: 'Output conversion failed after processing.',
    storage: 'Output could not be saved to object storage.',
    unknown: 'Cause unknown. No confirmed link to a grid transfer.',
  };
  function row(file, expanded) {
    const tr = element('tr');
    const name = element('td', file.name);
    name.append(element('small', 'File ' + file.id));
    const stage = element('td');
    stage.append(dot(file.stage), stages[file.stage][0]);
    if (file.rate !== null) {
      const rate = file.rate >= 1e6 ? (file.rate / 1e6).toFixed(1) + ' MB/s' :
        file.rate >= 1000 ? Math.round(file.rate / 1000) + ' kB/s' : file.rate + ' B/s';
      stage.append(element('small', (file.rate ? 'Receiving ' : 'Idle · ') + rate + ' · TCP ' + file.port, 'rate'));
    }
    if (file.stage === 'transfer') stage.append(element('small', 'Estimated from input connection'));
    if (file.stage === 'storing') stage.append(element('small', 'Writing results to object storage'));
    if (file.stage === 'queued') stage.append(element('small', 'Dispatch submitted · no worker event yet'));
    if (file.stage === 'discovered') stage.append(element('small', 'No dispatch or worker event yet'));
    if (file.stage === 'failed') {
      stage.append(element('small', failureLabels[file.failure] || failureLabels.unknown, 'failure-reason'));
    } else if (file.stage === 'retry') {
      stage.append(element('small', 'The attempt failed. No final file result yet.'));
    } else if (file.stage === 'done' && file.attempts.length > 1) {
      stage.append(element('small', 'Completed after retry', 'rate'));
    }
    if (file.steps.length) {
      const details = element('details');
      details.dataset.file = file.id;
      details.open = expanded.has(String(file.id));
      details.append(element('summary', 'Recorded stages'));
      const list = element('ol');
      for (const step of file.steps) list.append(element('li', stages[step][0]));
      details.append(list);
      stage.append(details);
    }
    const route = element('td');
    const attempts = file.replica_history || [];
    if (attempts.length) {
      attempts.forEach((attempt, index) => {
        const last = index === attempts.length - 1;
        const prefix = attempts.length > 1 ? (index + 1) + '. ' : '';
        const source = prefix + (attempt.host || 'Local / unknown');
        const entry = element('div', source, 'replica-attempt');
        if (attempt.cache) entry.append(element('small', 'via ' + attempt.cache));
        const notes = [];
        if (attempt.traffic) notes.push('Traffic observed');
        if (attempt.outcome === 'retry') notes.push('Attempt failed');
        if (attempt.outcome === 'error') notes.push('Worker error');
        if (attempt.outcome === 'writing') notes.push('Processing succeeded');
        if (!last && !attempt.outcome) notes.push('Retried');
        if (notes.length) entry.append(element('small', notes.join(' · ')));
        route.append(entry);
      });
    } else {
      route.textContent = file.host ? file.host + ' (listed input)' : 'No replica reported';
    }
    if (attempts.length) {
      const label = file.stage === 'transfer' ? 'Receiving at ' : 'Worker site: ';
      route.append(element('small', label + (file.site || destination)));
    }
    const stale = file.age >= 120 && !['done','failed','stopped'].includes(file.stage);
    tr.append(name, stage, route, element('td', age(file.age), stale ? 'warning' : ''));
    return tr;
  }
  function renderPie(data, total) {
    const legend = byId('stage-legend');
    const focused = document.activeElement.dataset.key;
    for (const field of ['status', 'files', 'remaining', 'succeeded', 'failed']) {
      byId('request-' + field).textContent = data[field]?.toLocaleString() ?? '—';
    }
    byId('summary').textContent = 'Files by stage · ' + total.toLocaleString() + ' identified';
    pie.replaceChildren();
    legend.replaceChildren();
    pie.style.display = total ? 'block' : 'none';
    if (!total) {
      legend.textContent = data.finished ? 'No files recorded.' : 'Lookup · finding input files';
      return;
    }
    const svg = tag => document.createElementNS('http://www.w3.org/2000/svg', tag);
    const point = fraction => {
      const angle = 2 * Math.PI * fraction;
      return [Math.sin(angle), -Math.cos(angle)].join(' ');
    };
    let offset = 0;
    for (const [key, [label, color]] of Object.entries(stages)) {
      const count = data.counts[key];
      if (!count) continue;
      const share = count / total;
      const percent = (share * 100).toLocaleString(undefined, {maximumFractionDigits:1}) + '%';
      const url = byId('view-files').href + '?stage=' + key;
      const link = element('a');
      link.href = url;
      link.dataset.key = key;
      link.append(dot(key), element('span', label), element('strong', count.toLocaleString()),
                  element('span', percent));
      legend.append(link);
      if (focused === key) link.focus({preventScroll:true});

      const slice = svg('a');
      slice.setAttribute('href', url);
      slice.setAttribute('tabindex', '-1');
      const shape = svg(share === 1 ? 'circle' : 'path');
      if (share === 1) shape.setAttribute('r', '1');
      else shape.setAttribute('d', 'M0 0 L' + point(offset) + ' A1 1 0 ' +
        (share > .5 ? 1 : 0) + ' 1 ' + point(offset + share) + ' Z');
      shape.setAttribute('fill', color);
      const title = svg('title');
      title.textContent = label + ' · ' + count + ' (' + percent + ')';
      slice.append(title, shape);
      pie.append(slice);
      offset += share;
    }
  }
  function render(data) {
    page = data.page;
    finished = data.finished;
    destination = data.site || 'ServiceX';
    stages.transfer[0] = 'Transfer to ' + destination;
    const counts = data.counts;
    const lookupLabels = {pending:'pending', active:'in progress', complete:'complete',
                          failed:'failed', stopped:'stopped'};
    byId('lookup-state').textContent = 'Lookup ' + (lookupLabels[data.lookup] || 'unknown') +
      (pie && counts.transfer ? ' · Transfer estimated' : '');
    const total = Object.values(counts).reduce((a,b) => a+b, 0);
    if (pie) return renderPie(data, total);
    byId('summary').textContent = data.status + ' · ' + total.toLocaleString() + ' files';
    byId('results').textContent = (counts.done || 0) + ' complete · ' + (counts.failed || 0) + ' failed';
    byId('failure-note').hidden = !(counts.failed || counts.retry);
    const filters = byId('filters');
    const focused = filters.contains(document.activeElement) && document.activeElement.dataset.key;
    filters.replaceChildren();
    byId('distribution').replaceChildren();
    for (const key of ['', ...Object.keys(stages)]) {
      if (key && !counts[key] && selected !== key) continue;
      const button = element('button');
      button.dataset.key = key;
      button.setAttribute('aria-pressed', key === selected);
      if (key) {
        button.append(dot(key), stages[key][0] + ' ' + (counts[key] || 0));
        const segment = element('span');
        segment.style.background = stages[key][1];
        segment.style.flexGrow = counts[key] || 0;
        byId('distribution').append(segment);
      } else button.textContent = 'All files';
      button.onclick = () => {selected = key; page = 1; refresh();};
      filters.append(button);
      if (key === focused) button.focus({preventScroll:true});
    }
    const body = byId('activity-rows');
    const expanded = new Set(Array.from(body.querySelectorAll('details[open]'), el => el.dataset.file));
    body.replaceChildren(...data.files.map(file => row(file, expanded)));
    if (!data.files.length) {
      const cell = element('td', selected ? 'No files in this stage.' :
        finished ? 'No file records available.' : 'Lookup · finding input files');
      cell.colSpan = 4;
      body.insertRow().append(cell);
    }
    byId('pager').hidden = data.pages === 1;
    byId('page-info').textContent = 'Page ' + page + ' of ' + data.pages;
    byId('prev').disabled = page <= 1;
    byId('next').disabled = page >= data.pages;
  }
  let finalRefreshScheduled = false;
  async function refresh() {
    clearTimeout(timer);
    if (pending) pending.abort();
    const controller = pending = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 15000);
    const status = byId('freshness');
    try {
      const params = new URLSearchParams(pie ? {summary:1} : {page, stage:selected});
      const response = await fetch(source + '?' + params, {signal:controller.signal});
      if (!response.ok || response.redirected) throw Error();
      const data = await response.json();
      if (pending !== controller) return;
      render(data);
      status.className = '';
      status.textContent = (finished ? 'Final status' : 'Every 10s') + ' · Updated ' + new Date().toLocaleTimeString();
    } catch {
      if (pending !== controller) return;
      status.className = 'warning';
      status.textContent = 'Refresh failed. Displayed activity may be out of date.';
      document.querySelectorAll('.activity .rate').forEach(el => el.remove());
    } finally {
      clearTimeout(timeout);
      if (pending === controller && !document.hidden) {
        if (!finished) timer = setTimeout(refresh, 10000);
        // Result callbacks can beat both Vector batches to the database.
        else if (!pie && !finalRefreshScheduled) {
          finalRefreshScheduled = true;
          timer = setTimeout(refresh, 15000);
        }
      }
    }
  }
  byId('refresh').onclick = refresh;
  if (!pie) byId('prev').onclick = () => {page--; refresh();};
  if (!pie) byId('next').onclick = () => {page++; refresh();};
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) clearTimeout(timer);
    else if (!finished) refresh();
  });
  refresh();
})();
