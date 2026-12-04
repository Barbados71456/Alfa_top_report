// Общий JS для подсказки при наведении и модалки-детализации на Свод1/Dashboard2.
// Ячейка суммы помечается классом amount-cell и data-атрибутами:
//   data-lines (JSON-массив "Строка отчета"), data-year, data-month, data-pf,
//   data-label, data-focus (projects|statya)
//   data-projects (JSON-массив, опционально — фильтр по проектам)
//   data-detail (JSON [{stat3, val}, ...], опционально — для подсказки без похода на сервер)

function fmtAmount(v) {
    return new Intl.NumberFormat('ru-RU', { maximumFractionDigits: 1 }).format(v);
}

function escapeDetailText(value) {
    const span = document.createElement('span');
    span.textContent = value == null ? '' : String(value);
    return span.innerHTML;
}

// polarity: +1 (по умолчанию) — рост показателя это хорошо, зелёный при value>0;
// -1 — для показателей вроде остатка долга, где рост это плохо, зелёный при value<0.
function deltaColorClass(value, polarity) {
    const eff = value * (polarity || 1);
    if (eff > 0) return 'val-pos';
    if (eff < 0) return 'val-neg';
    return '';
}

function buildTooltipHtml(detail) {
    if (!detail || !detail.length) return null;
    const rows = detail.slice(0, 8).map(d => `<div class="d-flex justify-content-between gap-3">
        <span>${escapeDetailText(d.stat3)}</span><span>${fmtAmount(d.val)}</span></div>`).join('');
    return `<div class="text-start">${rows}</div>`;
}

function initAmountCells(root) {
    (root || document).querySelectorAll('td.amount-cell').forEach(td => {
        if (td.dataset.tooltipInit) return;
        td.dataset.tooltipInit = '1';

        if (td.dataset.detail) {
            let detail;
            try { detail = JSON.parse(td.dataset.detail); } catch (e) { detail = null; }
            const html = buildTooltipHtml(detail);
            if (html) {
                new bootstrap.Tooltip(td, { title: html, html: true, container: 'body', placement: 'top' });
            }
        }

        td.addEventListener('click', () => {
            showCellDetail({
                lines: td.dataset.lines ? JSON.parse(td.dataset.lines) : [],
                lineGroup: td.dataset.lineGroup,
                year: td.dataset.year,
                month: td.dataset.month,
                pf: td.dataset.pf,
                projects: td.dataset.projects ? JSON.parse(td.dataset.projects) : null,
                employee: td.dataset.employee ? JSON.parse(td.dataset.employee) : null,
                focus: td.dataset.focus || 'statya',
                label: td.dataset.label,
                mode: td.dataset.mode || 'month',
                allocation: td.dataset.allocation || new URLSearchParams(location.search).get('allocation') || 'all',
            });
        });
    });
}

let detailModalInstance = null;

function setDetailLines(params, opts) {
    if (opts.lineGroup) {
        params.set('line_group', opts.lineGroup);
    } else {
        opts.lines.forEach(line => params.append('line', line));
    }
}

function showCellDetail(opts) {
    const modalEl = document.getElementById('detailModal');
    detailModalInstance = detailModalInstance || new bootstrap.Modal(modalEl);
    document.getElementById('detailModalTitle').textContent = `${opts.label} — ${opts.month}.${opts.year} (${opts.pf})${opts.mode === 'ytd' ? ' · накопительно' : ''}`;
    document.getElementById('detailModalSummary').textContent = '';
    document.getElementById('detailModalSummary').className = 'mb-2 fw-bold';
    document.getElementById('detailModalTabs').style.display = '';
    document.getElementById('detailModalBody').innerHTML = '<div class="text-secondary">Загрузка…</div>';
    detailModalInstance.show();

    const params = new URLSearchParams({ year: opts.year, month: opts.month, pf: opts.pf,
        mode: opts.mode || 'month', allocation: opts.allocation || 'all' });
    setDetailLines(params, opts);
    if (opts.projects) opts.projects.forEach(p => params.append('project', p));
    if (opts.employee) opts.employee.forEach(e => params.append('employee', e));

    fetch('/api/cell_detail?' + params.toString())
        .then(r => r.json())
        .then(data => renderCellDetail(data, opts))
        .catch(() => {
            document.getElementById('detailModalBody').innerHTML = '<div class="text-danger">Не удалось загрузить детализацию.</div>';
        });
}

function renderCellDetail(data, opts) {
    if (data.error) {
        document.getElementById('detailModalBody').innerHTML = `<div class="text-danger">${escapeDetailText(data.error)}</div>`;
        return;
    }
    document.getElementById('detailModalSummary').textContent =
        `Итого: ${fmtAmount(data.total)} руб. (${data.row_count} операций)`;

    const projectsHtml = `<table class="table table-sm"><thead><tr><th>Проект</th><th class="text-end">Сумма</th></tr></thead><tbody>` +
        data.by_project.map(p => `<tr><td>${escapeDetailText(p.project)}</td><td class="text-end">${fmtAmount(p.total)}</td></tr>`).join('') +
        `</tbody></table>`;

    const statyaHtml = `<div class="accordion" id="statyaAccordion">` + data.by_statya3.map((s, i) => `
        <div class="accordion-item">
            <h2 class="accordion-header">
                <button class="accordion-button collapsed" type="button" data-bs-toggle="collapse" data-bs-target="#stat3-${i}">
                    <span class="flex-grow-1">${escapeDetailText(s.stat3)}</span><span class="me-2">${fmtAmount(s.total)}</span>
                </button>
            </h2>
            <div id="stat3-${i}" class="accordion-collapse collapse" data-bs-parent="#statyaAccordion">
                <div class="accordion-body p-2">
                    <div class="accordion" id="contragentAccordion-${i}">
                    ${s.contragents.map((c, j) => `
                        <div class="accordion-item">
                            <h2 class="accordion-header">
                                <button class="accordion-button collapsed py-1" type="button" data-bs-toggle="collapse" data-bs-target="#c-${i}-${j}">
                                    <span class="flex-grow-1">${escapeDetailText(c.contragent)}</span><span class="me-2">${fmtAmount(c.total)}</span>
                                </button>
                            </h2>
                            <div id="c-${i}-${j}" class="accordion-collapse collapse" data-bs-parent="#contragentAccordion-${i}">
                                <div class="accordion-body p-2">
                                    ${c.comments.length ? `<ul class="list-unstyled mb-0">` +
                                        c.comments.map(cm => `<li class="d-flex justify-content-between gap-2 border-bottom py-1">
                                            <span class="text-secondary">${escapeDetailText(cm.comment || '—')} <span class="badge bg-light text-dark">${escapeDetailText(cm.project)}</span></span>
                                            <span>${fmtAmount(cm.amount)}</span></li>`).join('') + `</ul>`
                                        : '<span class="text-secondary">Без комментариев</span>'}
                                </div>
                            </div>
                        </div>`).join('')}
                    </div>
                </div>
            </div>
        </div>`).join('') + `</div>`;

    const body = document.getElementById('detailModalBody');
    body.innerHTML = `
        <div data-pane="projects">${projectsHtml}</div>
        <div data-pane="statya" style="display:none">${statyaHtml}</div>`;

    const tabs = document.getElementById('detailModalTabs');
    tabs.querySelectorAll('.nav-link').forEach(btn => {
        btn.classList.toggle('active', btn.dataset.tab === opts.focus);
        btn.onclick = () => {
            tabs.querySelectorAll('.nav-link').forEach(b => b.classList.remove('active'));
            btn.classList.add('active');
            body.querySelectorAll('[data-pane]').forEach(p => p.style.display = p.dataset.pane === btn.dataset.tab ? '' : 'none');
        };
    });
    body.querySelectorAll('[data-pane]').forEach(p => p.style.display = p.dataset.pane === opts.focus ? '' : 'none');
}

// Акт-анализ отклонений: ячейка с классом delta-cell и data-атрибутами
//   data-lines (JSON-массив), data-projects (JSON-массив, опционально),
//   data-month, data-a, data-b (каждый "pf:год"), data-label

function initDeltaCells(root) {
    (root || document).querySelectorAll('td.delta-cell').forEach(td => {
        if (td.dataset.deltaInit) return;
        td.dataset.deltaInit = '1';
        td.addEventListener('click', () => {
            showDeviationDetail({
                lines: td.dataset.lines ? JSON.parse(td.dataset.lines) : [],
                lineGroup: td.dataset.lineGroup,
                projects: td.dataset.projects ? JSON.parse(td.dataset.projects) : null,
                a: td.dataset.a,
                b: td.dataset.b,
                label: td.dataset.label,
                polarity: td.dataset.polarity ? parseInt(td.dataset.polarity, 10) : 1,
                mode: td.dataset.mode || 'month',
                allocation: td.dataset.allocation || new URLSearchParams(location.search).get('allocation') || 'all',
            });
        });
    });
}

function showDeviationDetail(opts) {
    const modalEl = document.getElementById('detailModal');
    detailModalInstance = detailModalInstance || new bootstrap.Modal(modalEl);
    document.getElementById('detailModalTitle').textContent = `Акт-анализ: ${opts.label} (${opts.a} − ${opts.b})${opts.mode === 'ytd' ? ' · накопительно' : ''}`;
    document.getElementById('detailModalSummary').textContent = '';
    document.getElementById('detailModalTabs').style.display = 'none';
    document.getElementById('detailModalBody').innerHTML = '<div class="text-secondary">Загрузка…</div>';
    detailModalInstance.show();

    const params = new URLSearchParams({ a: opts.a, b: opts.b,
        mode: opts.mode || 'month', allocation: opts.allocation || 'all' });
    setDetailLines(params, opts);
    if (opts.projects) opts.projects.forEach(p => params.append('project', p));

    fetch('/api/deviation_detail?' + params.toString())
        .then(r => r.json())
        .then(data => renderDeviationDetail(data, opts.polarity || 1))
        .catch(() => {
            document.getElementById('detailModalBody').innerHTML = '<div class="text-danger">Не удалось загрузить акт-анализ.</div>';
        });
}

function renderDeviationDetail(data, polarity) {
    if (data.error) {
        document.getElementById('detailModalBody').innerHTML = `<div class="text-danger">${escapeDetailText(data.error)}</div>`;
        return;
    }
    document.getElementById('detailModalSummary').textContent = `Итого отклонение: ${fmtAmount(data.total_delta)}`;
    document.getElementById('detailModalSummary').className = `mb-2 fw-bold ${deltaColorClass(data.total_delta, polarity)}`;
    const rows = data.drivers.map(d => `<tr>
        <td>${escapeDetailText(d.project)}</td><td>${escapeDetailText(d.stat3)}</td><td>${escapeDetailText(d.contragent)}</td>
        <td class="text-end">${fmtAmount(d.a)}</td><td class="text-end">${fmtAmount(d.b)}</td>
        <td class="text-end fw-bold ${deltaColorClass(d.delta, polarity)}">${fmtAmount(d.delta)}</td>
        </tr>`).join('');
    document.getElementById('detailModalBody').innerHTML = `
        <p class="text-secondary small">Топ-${data.drivers.length} драйверов отклонения по модулю разницы (руб.).</p>
        <table class="table table-sm">
            <thead><tr><th>Проект</th><th>Статья</th><th>Контрагент</th><th class="text-end">Значение A</th><th class="text-end">Значение B</th><th class="text-end">Δ</th></tr></thead>
            <tbody>${rows}</tbody>
        </table>`;
}

// Анализ изменений: диапазоны произвольной длины, всегда только факт.
function initPeriodComparisonCells(root) {
    (root || document).querySelectorAll('.period-amount-cell').forEach(cell => {
        if (cell.dataset.periodAmountInit) return;
        cell.dataset.periodAmountInit = '1';
        cell.addEventListener('click', () => showPeriodDetail({
            lines: cell.dataset.lines ? JSON.parse(cell.dataset.lines) : [],
            lineGroup: cell.dataset.lineGroup,
            projects: cell.dataset.projects ? JSON.parse(cell.dataset.projects) : null,
            start: cell.dataset.start,
            end: cell.dataset.end,
            periodLabel: cell.dataset.periodLabel,
            label: cell.dataset.label,
            focus: cell.dataset.focus || 'statya',
            allocation: cell.dataset.allocation || 'all',
            department: cell.dataset.department || null,
            employee: cell.dataset.employee || null,
            detailUrl: cell.dataset.detailUrl || '/api/period_detail',
        }));
    });

    (root || document).querySelectorAll('.period-delta-cell').forEach(cell => {
        if (cell.dataset.periodDeltaInit) return;
        cell.dataset.periodDeltaInit = '1';
        cell.addEventListener('click', () => showPeriodDeviationDetail({
            lines: cell.dataset.lines ? JSON.parse(cell.dataset.lines) : [],
            lineGroup: cell.dataset.lineGroup,
            projects: cell.dataset.projects ? JSON.parse(cell.dataset.projects) : null,
            aStart: cell.dataset.aStart,
            aEnd: cell.dataset.aEnd,
            bStart: cell.dataset.bStart,
            bEnd: cell.dataset.bEnd,
            label: cell.dataset.label,
            allocation: cell.dataset.allocation || 'all',
            department: cell.dataset.department || null,
            employee: cell.dataset.employee || null,
            deviationUrl: cell.dataset.deviationUrl || '/api/period_deviation_detail',
        }));
    });
}

function showPeriodDetail(opts) {
    const modalEl = document.getElementById('detailModal');
    detailModalInstance = detailModalInstance || new bootstrap.Modal(modalEl);
    document.getElementById('detailModalTitle').textContent = `${opts.label} — ${opts.periodLabel} (факт)`;
    document.getElementById('detailModalSummary').textContent = '';
    document.getElementById('detailModalSummary').className = 'mb-2 fw-bold';
    document.getElementById('detailModalTabs').style.display = '';
    document.getElementById('detailModalBody').innerHTML = '<div class="text-secondary">Загрузка…</div>';
    detailModalInstance.show();

    const params = new URLSearchParams({
        start: opts.start, end: opts.end, allocation: opts.allocation,
    });
    setDetailLines(params, opts);
    if (opts.projects) opts.projects.forEach(project => params.append('project', project));
    if (opts.department) params.set('department', opts.department);
    if (opts.employee) params.set('employee', opts.employee);
    fetch(opts.detailUrl + '?' + params.toString())
        .then(response => response.json())
        .then(data => renderCellDetail(data, opts))
        .catch(() => {
            document.getElementById('detailModalBody').innerHTML = '<div class="text-danger">Не удалось загрузить детализацию периода.</div>';
        });
}

function showPeriodDeviationDetail(opts) {
    const modalEl = document.getElementById('detailModal');
    detailModalInstance = detailModalInstance || new bootstrap.Modal(modalEl);
    document.getElementById('detailModalTitle').textContent = `Анализ отклонения: ${opts.label}`;
    document.getElementById('detailModalSummary').textContent = '';
    document.getElementById('detailModalTabs').style.display = 'none';
    document.getElementById('detailModalBody').innerHTML = '<div class="text-secondary">Загрузка…</div>';
    detailModalInstance.show();

    const params = new URLSearchParams({
        a_start: opts.aStart, a_end: opts.aEnd,
        b_start: opts.bStart, b_end: opts.bEnd,
        allocation: opts.allocation,
    });
    setDetailLines(params, opts);
    if (opts.projects) opts.projects.forEach(project => params.append('project', project));
    if (opts.department) params.set('department', opts.department);
    if (opts.employee) params.set('employee', opts.employee);
    fetch(opts.deviationUrl + '?' + params.toString())
        .then(response => response.json())
        .then(renderPeriodDeviationDetail)
        .catch(() => {
            document.getElementById('detailModalBody').innerHTML = '<div class="text-danger">Не удалось загрузить анализ отклонения.</div>';
        });
}

function renderPeriodDeviationDetail(data) {
    if (data.error) {
        document.getElementById('detailModalBody').innerHTML = `<div class="text-danger">${escapeDetailText(data.error)}</div>`;
        return;
    }
    document.getElementById('detailModalTitle').textContent += ` · ${data.label_b} − ${data.label_a}`;
    document.getElementById('detailModalSummary').textContent = `Итого отклонение B − A: ${fmtAmount(data.total_delta)} руб.`;
    document.getElementById('detailModalSummary').className = `mb-2 fw-bold ${deltaColorClass(data.total_delta, 1)}`;
    const rows = data.drivers.map(driver => `<tr>
        <td>${escapeDetailText(driver.project)}</td><td>${escapeDetailText(driver.stat3)}</td><td>${escapeDetailText(driver.contragent)}</td>
        <td class="text-end">${fmtAmount(driver.a)}</td><td class="text-end">${fmtAmount(driver.b)}</td>
        <td class="text-end fw-bold ${deltaColorClass(driver.delta, 1)}">${fmtAmount(driver.delta)}</td>
        </tr>`).join('');
    document.getElementById('detailModalBody').innerHTML = `
        <p class="text-secondary small">Топ-${data.drivers.length} драйверов по проекту, статье и контрагенту; суммы в рублях.</p>
        <div class="table-responsive"><table class="table table-sm">
            <thead><tr><th>Проект</th><th>Статья</th><th>Контрагент</th><th class="text-end">A</th><th class="text-end">B</th><th class="text-end">Δ B−A</th></tr></thead>
            <tbody>${rows || '<tr><td colspan="6" class="text-center text-secondary">Изменений нет</td></tr>'}</tbody>
        </table></div>`;
}

document.addEventListener('DOMContentLoaded', () => {
    initAmountCells(document);
    initDeltaCells(document);
    initPeriodComparisonCells(document);
});
