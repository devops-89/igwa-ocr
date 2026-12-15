'use strict';

const assert = require('node:assert/strict');
const { createHash, webcrypto } = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const elements = new Map();
const document = {
  getElementById(id) {
    if (!elements.has(id)) {
      elements.set(id, {
        value: '', textContent: '', disabled: false,
        addEventListener() {}, close() {}, showModal() {}, replaceChildren() {},
        setAttribute(name, value) { this[name] = value; },
        getAttribute(name) { return this[name] ?? null; },
        removeAttribute(name) { delete this[name]; },
      });
    }
    return elements.get(id);
  },
};
const context = vm.createContext({
  document, URL, WebSocket: { OPEN: 1 }, crypto: webcrypto, TextEncoder, window: { addEventListener() {} }, performance: { now: () => 100 },
  requestAnimationFrame() {}, clearTimeout() {}, setTimeout() {},
  fetch: async () => ({ ok: true, status: 200, json: async () => ({}) }),
});
const dashboard = path.join(__dirname, '../../static/voice/dashboard.js');
vm.runInContext(fs.readFileSync(dashboard, 'utf8'), context, { filename: dashboard });

if (process.argv.includes('--approve-diary')) {
  const { review, conversationId, edits } = JSON.parse(fs.readFileSync(0, 'utf8'));
  const sent = [];
  context.reviewSession = {
    ready: true, writes: true, id: conversationId, documentId: review.verified_document_id,
    socket: { readyState: 1, send(message) { sent.push(JSON.parse(message)); } },
  };
  vm.runInContext('session = reviewSession', context);
  vm.runInContext('receive', context)(context.reviewSession, review);
  assert.equal(document.getElementById('approve').disabled, false);
  const editor = document.getElementById('preview');
  editor.value = JSON.stringify({ ...JSON.parse(editor.value), ...edits });
  editor.oninput();
  assert.equal(document.getElementById('approve').disabled, false);
  document.getElementById('approve').onclick();
  assert.equal(sent.length, 1);
  assert.equal(document.getElementById('approve').disabled, true);
  process.stdout.write(JSON.stringify(sent[0]));
  process.exit(0);
}

if (process.argv.includes('--pdf-snapshot')) {
  const { snapshot, case_pdf_url, diary_pdf_url } = JSON.parse(fs.readFileSync(0, 'utf8'));
  vm.runInContext('diary', context)({}, snapshot);
  assert.equal(document.getElementById('pdf').getAttribute('href'), case_pdf_url);
  assert.equal(document.getElementById('individual-pdf').getAttribute('href'), diary_pdf_url);
}

const render = vm.runInContext('renderReview', context);
const permitted = vm.runInContext('authorizedReview', context);
const documentId = 'c6fd99ba-1369-4f2d-89c7-dde1a93252c1';
const conversation = '0123456789abcdef01234567';
const original = '  सेवा में,\n\nशिकायत का मूल पाठ।  ';
const body = {
  fir_document: documentId, conversation_id: conversation, fir_number: '42/2026',
  police_station: 'Station', district: 'District', fir_date: '2026-12-06',
  complainant_name: 'Complainant', case_number: null, application: { found: true, start_page: 2, end_page: 3, text: original },
  legal_sections: ["BNS 303"],
};
const event = {
  operation: 'generate_case_diary', verified_document_id: documentId, deadline: 200, preview: body,
};
const session = { ready: true, writes: true, id: conversation, confirmation: event };

render(session);
assert.equal(document.getElementById('approve').disabled, false);
assert.deepEqual(JSON.parse(document.getElementById('preview').value), body);
assert.equal(permitted({ ...session, writes: false }, event), false);
assert.equal(permitted({ ...session, pendingDocument: documentId }, event), false);
assert.equal(permitted({ ...session, documentId: 'f976759c-bc37-45cd-8e05-98a9f486bb6a' }, event), false);
assert.equal(permitted(session, { ...event, deadline: 99 }), false);
assert.equal(permitted(session, { ...event, verified_document_id: null }), false);
for (const key of ['application', 'fir_date', 'conversation_id']) {
  const { [key]: missing, ...incomplete } = body;
  assert.equal(permitted(session, { ...event, preview: incomplete }), false, key);
}
const { case_number: optionalCaseNumber, ...withoutCaseNumber } = body;
render({ ...session, confirmation: { ...event, preview: withoutCaseNumber } });
assert.equal(document.getElementById('approve').disabled, false);
assert.deepEqual(JSON.parse(document.getElementById('preview').value), withoutCaseNumber);
assert.equal(permitted(session, { ...event, preview: { ...body, case_number: 42 } }), false);
assert.equal(permitted(session, { ...event, preview: { ...body, application: original } }), false);
assert.equal(permitted(session, { ...event, preview: {
  ...body, application: { ...body.application, found: false },
} }), false);
assert.equal(permitted({ ...session, ocrText: 'unrelated text' }, {
  ...event, preview: { ...body, application: { ...body.application, text: '  ' } },
}), false);

const editor = document.getElementById('preview');
const edits = vm.runInContext('reviewEdits', context);
editor.value = JSON.stringify({ ...body, legal_sections: ['BNS 304'] });
assert.equal(JSON.stringify(edits(event)), '{"legal_sections":["BNS 304"]}');
editor.value = JSON.stringify({ ...body, application: { ...body.application, text: 'modified' } });
assert.equal(edits(event), null);

const receive = vm.runInContext('receive', context);
const evidenceSession = { ready: true, writes: true, id: conversation, documentId, verifiedDocument: documentId };
context.testEvidenceSession = evidenceSession;
vm.runInContext('session = testEvidenceSession', context);
const evidenceCase = 'aaaaaaaaaaaaaaaaaaaaaaaa';
const requestId = 'b55ce045-74b6-4da2-b60d-c90ef25ed730';
receive(evidenceSession, { type: 'upload_required', upload_kind: 'evidence', request_id: requestId,
  conversation_id: conversation, case_id: evidenceCase, method: 'POST',
  path: '/python/api/' + evidenceCase + '/evidence/upload', file_field: 'files', category_field: 'evidence_category' });
assert.equal(document.getElementById('evidence-files').disabled, false);
assert.equal(evidenceSession.evidence.status, 'pending');
assert.equal(evidenceSession.verifiedDocument, documentId);
assert.equal(evidenceSession.uploadRequested, undefined);
receive(evidenceSession, { type: 'evidence.upload.status', request_id: requestId, case_id: evidenceCase,
  status: 'cancelled', verified: false });
assert.equal(document.getElementById('evidence-files').disabled, true);
assert.equal(evidenceSession.documentId, documentId);

const description = document.getElementById('evidence-description');
const category = document.getElementById('evidence-category');
const files = document.getElementById('evidence-files');
const submitted = [];
context.AbortController = AbortController;
context.FormData = class {
  constructor() { this.parts = []; }
  append(key, value) { this.parts.push([key, value]); }
};
context.fetch = (url, options) => {
  submitted.push(options.body.parts);
  return new Promise(() => {});
};
for (const [i, edit] of ['Officer edit', ''].entries()) {
  const request = { type: 'evidence.upload.request', upload_kind: 'evidence',
    request_id: 'b55ce045-74b6-4da2-b60d-c90ef25ed73' + (i + 1),
    conversation_id: conversation, case_id: evidenceCase, method: 'POST',
    path: '/python/api/' + evidenceCase + '/evidence/upload', file_field: 'files',
    category_field: 'evidence_category', description_field: 'description',
    description: 'निरीक्षण की रिपोर्ट', evidence_category: 'PDF_REPORT' };
  receive(evidenceSession, request);
  assert.equal(description.value, request.description);
  assert.equal(category.value, 'PDF_REPORT');
  assert.equal(files.accept, '.pdf');
  description.value = edit;
  receive(evidenceSession, { ...request, type: 'upload_required' });
  assert.equal(description.value, edit);
  files.files = [{ name: 'a.pdf', size: 50 }, { name: 'b.pdf', size: 100 }];
  document.getElementById('evidence-send').onclick();
  document.getElementById('evidence-send').onclick();
  assert.equal(submitted.length, i + 1);
  assert.deepEqual(submitted[i].filter(([key]) => key === 'description'), [['description', edit]]);
  assert.deepEqual(submitted[i].filter(([key]) => key === 'evidence_category'),
    [['evidence_category', 'PDF_REPORT'], ['evidence_category', 'PDF_REPORT']]);
}

const renderDiary = vm.runInContext('diary', context);
const applyPdfSnapshot = vm.runInContext('applyPdfSnapshot', context);
const pdf = document.getElementById('pdf');
const individual = document.getElementById('individual-pdf');
const diarySession = { contextVersion: 0 };
const caseId = 'aaaaaaaaaaaaaaaaaaaaaaaa';
const diaryId = 'bbbbbbbbbbbbbbbbbbbbbbbb';
const nextId = 'cccccccccccccccccccccccc';
const exact = 'https://Example.blob.vercel-storage.com/case_diaries/Diary%2fVersion.pdf';
const cumulative = 'https://Example.invalid/Complete%2fCase.pdf?sig=A%2fB';
renderDiary(diarySession, { case_id: caseId, diary_id: diaryId, diary_pdf_url: exact,
  pdf_status: 'current', case_pdf_url: cumulative, pdf_download_url: 'https://example.invalid/older.pdf' });
assert.equal(pdf.getAttribute('href'), cumulative);
assert.equal(individual.getAttribute('href'), exact);
assert.equal(diarySession.diaryId, diaryId);
const evidenceStatus = { type: 'evidence.upload.status', request_id: evidenceSession.evidence.request_id,
  case_id: evidenceCase, verified: true, status: 'completed', pdf_download_url: cumulative,
  diary: { case_id: evidenceCase, diary_id: diaryId, pdf_revision: 1 } };
receive(evidenceSession, evidenceStatus);
assert.equal(pdf.getAttribute('href'), cumulative);
assert.equal(individual.hidden, true);
receive(evidenceSession, { ...evidenceStatus, pdf_download_url: null,
  diary: { ...evidenceStatus.diary, pdf_revision: 2 } });
assert.equal(pdf.hidden, true);
renderDiary(diarySession, { case_id: caseId, diary_id: nextId, download_url: cumulative, pdf_status: 'current' });
assert.equal(diarySession.diaryId, nextId);
assert.equal(pdf.hidden, true);
assert.equal(pdf.href, undefined);

const expectedHash = createHash('sha256').update(exact).digest('hex');
renderDiary(diarySession, { case_id: caseId, diary_id: nextId, diary_pdf_url: exact, pdf_url_hash: expectedHash });
(async () => {
  for (let tick = 0; tick < 20; tick++) {
    const events = vm.runInContext('logs', context);
    if (events.some(row => row.pdf_url_hash === expectedHash && row.dashboard_pdf_hash === expectedHash)) {
      assert.equal(JSON.stringify(events).includes(exact), false);
      return;
    }
    await new Promise(resolve => setTimeout(resolve, 10));
  }
  assert.fail('Missing dashboard URL hash');
})().catch(error => { console.error(error); process.exitCode = 1; });
renderDiary(diarySession, { case_id: caseId, diary: { diary_id: nextId, download_url: exact, status: 'LOCKED' } });
assert.equal(individual.href, exact);
assert.equal(pdf.href, undefined);
assert.equal(diarySession.diaryStatus, 'LOCKED');
renderDiary(diarySession, { case_id: caseId, diary_id: nextId, diary_pdf_url: exact, pdf_status: 'failed' });
assert.equal(pdf.href, undefined);
assert.equal(individual.href, undefined);
renderDiary(diarySession, { case_id: caseId, diary_id: nextId, latest_diary_url: exact, pdf_status: 'current' });
assert.equal(individual.href, exact);
assert.equal(pdf.href, undefined);
renderDiary(diarySession, { case_id: caseId, diary_id: nextId, diary_pdf_url: null, pdf_url: exact });
assert.equal(individual.href, undefined);

applyPdfSnapshot(diarySession, { case_id: caseId, diary_id: nextId, case_pdf_url: cumulative,
  diary_pdf_url: exact, pdf_revision: 4 });
assert.equal(applyPdfSnapshot(diarySession, { case_id: caseId, diary_id: diaryId, pdf_revision: 3 }), false);
assert.equal(pdf.getAttribute('href'), cumulative);
assert.equal(individual.getAttribute('href'), exact);
applyPdfSnapshot(diarySession, { case_id: nextId, pdf_revision: 5, case_pdf_status: 'failed' });
assert.equal(pdf.href, undefined);
assert.equal(individual.href, undefined);
assert.equal(applyPdfSnapshot(diarySession, { case_id: caseId, case_pdf_url: cumulative, pdf_revision: 4 }, true), false);
assert.equal(pdf.href, undefined);

const refreshContext = vm.runInContext('refreshContext', context);
Object.assign(diarySession, { id: conversation, abort: new AbortController(), uploadRevision: 0 });
context.testDiarySession = diarySession;
vm.runInContext('session = testDiarySession', context);
(async () => {
  let finish;
  context.fetch = () => new Promise(resolve => { finish = resolve; });
  const request = refreshContext(diarySession);
  const refreshed = { case_id: nextId, diary_id: diaryId, case_pdf_url: cumulative,
    diary_pdf_url: exact, pdf_revision: 5 };
  applyPdfSnapshot(diarySession, { ...refreshed, case_pdf_url: null, pdf_revision: 6 });
  finish({ ok: true, status: 200, json: async () => refreshed });
  await request;
  assert.equal(pdf.href, undefined);

  context.fetch = async () => ({ ok: true, status: 200, json: async () => ({ ...refreshed, pdf_revision: 6 }) });
  await refreshContext(diarySession);
  assert.equal(pdf.getAttribute('href'), cumulative);
  assert.equal(individual.getAttribute('href'), exact);
})().catch(error => { console.error(error); process.exitCode = 1; });
