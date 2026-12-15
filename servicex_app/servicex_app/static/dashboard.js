(() => {
  const id = (key) => document.getElementById('ov-' + key);
  const params = new URLSearchParams(location.search);
  const group = params.get('group'),
    value = params.get('value');
  const filters = document.getElementById('request-filters');
  const range = document.getElementById('request-range');
  const zone = Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC';
  function dates() {
    range.disabled = range.hidden = filters.elements.date.value !== 'custom';
    const from = filters.elements.from;
    const to = filters.elements.to;
    to.min = from.value;
    from.max = to.value;
  }
  filters.addEventListener('change', dates);
  dates();
  const colors = {
    done: '#10977f',
    transfer: '#2776dc',
    transform: '#7863ca',
    queued: '#9aafc8',
    failed: '#da4c60',
    discovered: '#617f9c',
    storing: '#e2a039',
    Running: '#2776dc',
    Complete: '#10977f',
    Fatal: '#da4c60',
    Canceled: '#a1afc0',
    Lookup: '#e2a039',
  };
  const stages = {
    queued: 'Queued',
    starting: 'Worker picked up',
    opening: 'Trying replica',
    transform: 'Transforming',
    retry: 'Attempt failed',
    writing: 'Preparing output',
    converting: 'Converting',
    storing: 'Saving output',
    saving: 'Recording result',
    done: 'Complete',
    failed: 'Failed',
    error: 'Worker error',
    discovered: 'Discovered',
  };
  const palette = [
    '#2974cb',
    '#11a496',
    '#8264ce',
    '#e69637',
    '#ca598a',
    '#598a40',
    '#66809e',
    '#ae5a43',
    '#3d488e',
    '#a68a23',
  ];
  const number = (n) => (n == null ? '—' : n.toLocaleString());
  function rate(n) {
    if (n == null) return '—';
    const i = Math.min(3, Math.max(0, Math.floor(Math.log10(n || 1) / 3)));
    return +(n / 1000 ** i).toFixed(1) + ' ' + ['B/s', 'kB/s', 'MB/s', 'GB/s'][i];
  }
  function node(parent, tag, text, attrs = {}, svg = false) {
    const el = svg
      ? document.createElementNS('http://www.w3.org/2000/svg', tag)
      : document.createElement(tag);
    if (text != null) el.textContent = text;
    for (const [key, val] of Object.entries(attrs)) el.setAttribute(key, val);
    parent.append(el);
    return el;
  }
  const shape = (parent, tag, attrs, text) => node(parent, tag, text, attrs, true);
  function link(kind, key) {
    const url = new URL(location.href);
    for (const name of ['page', 'group', 'value']) url.searchParams.delete(name);
    if (kind === 'status') url.searchParams.delete('status');
    if (kind && !(kind === group && key === value)) {
      url.searchParams.set('group', kind);
      url.searchParams.set('value', key);
    }
    return url.href;
  }
  function pie(kind, counts, unit, empty) {
    const box = id(kind);
    const focused = box.contains(document.activeElement) && document.activeElement.dataset.key;
    box.replaceChildren();
    const scroll = box.dataset.scroll || 0;
    const rows = Object.entries(counts)
      .filter(([, n]) => n > 0)
      .sort((a, b) => b[1] - a[1]);
    const total = rows.reduce((sum, [, n]) => sum + n, 0);
    if (!total) return node(box, 'div', empty, { class: 'ov-empty' });
    const svg = shape(box, 'svg', {
      viewBox: '0 0 120 120',
      class: 'ov-ring',
      'aria-hidden': 'true',
    });
    const list = node(box, 'div', null, { class: 'ov-keys' });
    let angle = -Math.PI / 2;
    const pt = (a, r) => [60 + r * Math.cos(a), 60 + r * Math.sin(a)].join(' ');
    rows.forEach(([key, n], i) => {
      const label = kind === 'file' ? stages[key] || key : key;
      const color = colors[key] || palette[i % palette.length];
      const end = angle + (2 * Math.PI * n) / total;
      const b = Math.min(end, angle + 2 * Math.PI - 0.00001);
      const arc = b - angle > Math.PI ? 1 : 0;
      const d =
        'M' +
        pt(angle, 58) +
        ' A58 58 0 ' +
        arc +
        ' 1 ' +
        pt(b, 58) +
        ' L' +
        pt(b, 40) +
        ' A40 40 0 ' +
        arc +
        ' 0 ' +
        pt(angle, 40) +
        ' Z';
      const active = group === kind && value === key;
      const a = node(list, 'a', null, {
        href: link(kind, key),
        'data-key': key,
        class: active ? 'active' : '',
      });
      a.title = label + ' · ' + number(n) + ' (' + +((100 * n) / total).toFixed(1) + '%)';
      node(a, 'span', null, { class: 'ov-dot' }).style.background = color;
      node(a, 'span', label);
      node(a, 'b', number(n));
      const slice = shape(svg, 'path', {
        d,
        fill: color,
        class: group === kind && !active ? 'dim' : '',
      });
      shape(slice, 'title', {}, a.title);
      slice.onclick = () => a.click();
      if (focused === key) a.focus({ preventScroll: true });
      angle = end;
    });
    list.scrollTop = Number(scroll);
    list.onscroll = () => (box.dataset.scroll = list.scrollTop);
    const label = number(total);
    const center = shape(svg, 'text', { x: 60, y: 60 }, label);
    center.style.fontSize = Math.min(20, 116 / label.length) + 'px';
    shape(svg, 'text', { x: 60, y: 76 }, unit);
  }
  let series;
  function trend(data) {
    const box = id('history');
    box.replaceChildren();
    series = data;
    const w = box.clientWidth;
    if (!w) return;
    if (data.every((x) => x == null))
      return node(box, 'div', 'No recent transfer samples', { class: 'ov-empty' });
    const peak = Math.max(...data, 1);
    const svg = shape(box, 'svg', {
      viewBox: '0 0 ' + w + ' 92',
      role: 'img',
      'aria-label': 'Estimated throughput, peak ' + rate(Math.max(...data)),
    });
    const x = (i) => 64 + (i * (w - 76)) / (data.length - 1);
    const y = (n) => 68 - (56 * n) / peak;
    const grad = shape(shape(svg, 'defs', {}), 'linearGradient', {
      id: 'ov-fill',
      x1: 0,
      x2: 0,
      y1: 0,
      y2: 1,
    });
    shape(grad, 'stop', { offset: 0, 'stop-color': '#368bfa', 'stop-opacity': 0.28 });
    shape(grad, 'stop', { offset: 1, 'stop-color': '#368bfa', 'stop-opacity': 0.02 });
    for (const f of [0, 0.5, 1]) {
      shape(svg, 'line', {
        x1: 64,
        x2: w - 12,
        y1: y(peak * f),
        y2: y(peak * f),
        stroke: '#dce4ed',
      });
      shape(svg, 'text', { x: 0, y: y(peak * f) + 4 }, f ? rate(peak * f) : '0');
    }
    for (const m of [15, 10, 5, 0])
      shape(
        svg,
        'text',
        {
          x: x(((15 - m) * 89) / 15),
          y: 86,
          'text-anchor': m === 0 ? 'end' : m === 15 ? 'start' : 'middle',
        },
        m ? m + 'm ago' : 'Now',
      );
    let points = [];
    data.forEach((v, i) => {
      if (v == null) return;
      points.push(x(i) + ',' + y(v));
      if (data[i + 1] != null) return;
      shape(svg, 'polygon', {
        points: x(i + 1 - points.length) + ',68 ' + points.join(' ') + ' ' + x(i) + ',68',
        fill: 'url(#ov-fill)',
      });
      shape(svg, 'polyline', {
        points: points.join(' '),
        stroke: '#2172cd',
        'stroke-width': 2,
        fill: 'none',
      });
      shape(svg, 'circle', { cx: x(i), cy: y(v), r: 3, fill: '#2172cd' });
      points = [];
    });
    const tip = node(box, 'output');
    tip.hidden = true;
    svg.onpointermove = (e) => {
      const pos = e.clientX - svg.getBoundingClientRect().left;
      const i = Math.min(89, Math.max(0, Math.round(((pos - 64) * 89) / (w - 76))));
      tip.textContent =
        (89 - i) * 10 + 's ago · ' + (data[i] == null ? 'No sample' : rate(data[i]));
      tip.hidden = false;
      tip.style.left = Math.max(0, Math.min(pos, w - tip.offsetWidth)) + 'px';
    };
    svg.onpointerleave = () => (tip.hidden = true);
  }
  window.addEventListener('resize', () => {
    if (series) trend(series);
  });
  function times() {
    document.querySelectorAll('#request-list .flask-moment').forEach((el) => {
      el.textContent = moment(el.dataset.timestamp).format(el.dataset.format);
      el.style.display = '';
    });
    document.querySelector('#request-list .tz').textContent = moment
      .tz(moment.tz.guess())
      .format('z');
  }
  const cancelAll = document.getElementById('cancel-all');
  let previous,
    busy = false;
  async function refresh() {
    if (document.hidden || busy) return;
    busy = true;
    try {
      const res = await fetch(location.href, {
        headers: { 'X-ServiceX-Overview': '1', 'X-ServiceX-Timezone': zone },
        cache: 'no-store',
      });
      if (!res.ok) throw Error();
      const data = await res.json();
      const table = document.getElementById('request-list');
      if (data.table !== previous && !table.contains(document.activeElement)) {
        const saved = new Map(
          Array.from(table.querySelectorAll('[id^="replicas-"]'), (cell) => [
            cell.id,
            cell.textContent,
          ]),
        );
        table.innerHTML = data.table;
        table
          .querySelectorAll('[data-state="Running"] [id^="replicas-"]')
          .forEach((cell) => (cell.textContent = saved.get(cell.id) || '-'));
        document.getElementById('request-count').textContent = table.firstElementChild.dataset.total;
        times();
        previous = data.table;
      }
      stages.transfer = 'Transfer to ' + data.destination;
      const running = data.statuses.Running || 0;
      id('running').textContent = number(running);
      if (cancelAll) cancelAll.hidden = running === 0;
      id('workers').textContent = number(data.workers);
      id('remaining').textContent = number(data.remaining);
      id('rate').textContent = rate(data.rate);
      id('failed').textContent = number(data.files.failed || 0);
      id('failed').classList.toggle('alerting', !!data.files.failed);
      id('note').hidden = data.enabled;
      pie('file', data.files, 'files', 'No files in running transforms');
      pie('status', data.statuses, 'requests', 'No requests yet');
      pie('site', data.sites, 'transfers', 'No active transfers detected');
      trend(data.history);
      id('sync').textContent = 'Live · ' + new Date().toLocaleTimeString();
      id('sync').className = 'live';
      if (group) {
        id('filter').hidden = false;
        id('filter').firstElementChild.textContent =
          ({ file: 'File activity', status: 'Transform status', site: 'Grid site' }[group] ||
            'Filter') +
          ' · ' +
          (group === 'file' ? stages[value] || value : value) +
          ' · ' +
          table.firstElementChild.dataset.total +
          (table.firstElementChild.dataset.total === '1' ? ' request' : ' requests');
        id('filter').lastElementChild.href = link();
      }
    } catch {
      if (cancelAll) cancelAll.hidden = true;
      id('sync').textContent = 'Update failed · Retrying in 10s';
      id('sync').className = '';
      id('rate').textContent = '—';
    } finally {
      busy = false;
    }
  }
  function collapse(hidden) {
    id('body').hidden = hidden;
    id('toggle').textContent = hidden ? 'Expand' : 'Collapse';
    id('toggle').setAttribute('aria-expanded', String(!hidden));
    if (!hidden && series) trend(series);
  }
  id('toggle').onclick = () => {
    collapse(!id('body').hidden);
    try {
      localStorage.setItem('sx-overview-hidden', String(id('body').hidden));
    } catch {}
  };
  try {
    collapse(localStorage.getItem('sx-overview-hidden') === 'true');
  } catch {}
  times();
  refresh();
  document.addEventListener('visibilitychange', refresh);
  setInterval(refresh, 10000);
})();
