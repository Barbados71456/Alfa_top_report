const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

function setup() {
    const elements = new Map();
    const urls = [];
    const context = vm.createContext({
        URLSearchParams, Intl,
        document: {
            addEventListener() {},
            createElement() {
                return {textContent: '', get innerHTML() {
                    return this.textContent.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
                }};
            },
            getElementById(id) {
                if (!elements.has(id)) elements.set(id, {style: {}, textContent: '', innerHTML: ''});
                return elements.get(id);
            },
        },
        bootstrap: {Modal: class {show() {}}},
        fetch(url) {
            urls.push(new URL(url, 'https://test.invalid'));
            return Promise.resolve({json: async () => ({})});
        },
    });
    vm.runInContext(fs.readFileSync(path.join(__dirname, '../static/detail.js'), 'utf8'), context);
    context.renderCellDetail = () => {};
    context.renderDeviationDetail = () => {};
    return {context, elements, urls};
}

test('cell drill-down sends cumulative mode, allocation and project', async () => {
    const {context, urls, elements} = setup();
    context.showCellDetail({label:'Revenue', lines:['line'], year:2026, month:9,
        pf:'факт', mode:'ytd', allocation:'no_alloc', projects:['Project']});
    assert.equal(urls[0].searchParams.get('mode'), 'ytd');
    assert.equal(urls[0].searchParams.get('allocation'), 'no_alloc');
    assert.equal(urls[0].searchParams.get('project'), 'Project');
    assert.match(elements.get('detailModalTitle').textContent, /накопительно/);
});

test('deviation drill-down preserves cumulative mode and allocation', async () => {
    const {context, urls} = setup();
    context.showDeviationDetail({label:'Revenue', lines:['line'], a:'факт:2026:9',
        b:'факт:2025:9', mode:'ytd', allocation:'no_alloc'});
    assert.equal(urls[0].searchParams.get('mode'), 'ytd');
    assert.equal(urls[0].searchParams.get('allocation'), 'no_alloc');
});

test('source strings are escaped in tooltip and deviation HTML', () => {
    const {context, elements} = setup();
    const hostile = '<img src=x onerror=alert(1)>';
    assert.ok(!context.buildTooltipHtml([{stat3:hostile,val:1}]).includes('<img'));
    context.renderPeriodDeviationDetail({label_a:'A',label_b:'B',total_delta:1,
        drivers:[{project:hostile,stat3:hostile,contragent:hostile,a:1,b:2,delta:1}]});
    const html = elements.get('detailModalBody').innerHTML;
    assert.ok(!html.includes('<img'));
    assert.ok(html.includes('&lt;img'));
});

test('dashboard profit totals use a compact group in both detail requests', () => {
    const {context, urls} = setup();
    const common = {label: 'Profit', lineGroup: 'net_profit', mode: 'ytd'};
    context.showCellDetail({...common, year: 2026, month: 10, pf: 'факт'});
    context.showDeviationDetail({...common, a: 'факт:2026:10', b: 'прогноз:2026:10'});
    for (const url of urls) {
        assert.equal(url.searchParams.get('line_group'), 'net_profit');
        assert.equal(url.searchParams.has('line'), false);
    }
});

test('arbitrary-period cash-flow details keep compact groups and all filters', () => {
    const {context, urls} = setup();
    const common = {label: 'Cash flow', lineGroup: 'net_profit', allocation: 'no_alloc', projects: ['Общее']};
    context.showPeriodDetail({...common, start: '2026-10', end: '2026-11', detailUrl: '/api/period_detail'});
    context.showPeriodDeviationDetail({...common, aStart: '2025-01', aEnd: '2025-11',
        bStart: '2026-01', bEnd: '2026-11', deviationUrl: '/api/period_deviation_detail'});
    for (const url of urls) {
        assert.equal(url.searchParams.get('line_group'), 'net_profit');
        assert.equal(url.searchParams.has('line'), false);
        assert.equal(url.searchParams.get('allocation'), 'no_alloc');
        assert.equal(url.searchParams.get('project'), 'Общее');
        assert.ok(url.href.length < 500);
    }
});
