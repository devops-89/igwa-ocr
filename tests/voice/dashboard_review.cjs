'use strict';

const assert = require('node:assert/strict');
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
      });
    }
    return elements.get(id);
  },
};
const context = vm.createContext({
  document, window: { addEventListener() {} }, performance: { now: () => 100 },
  requestAnimationFrame() {}, clearTimeout() {}, setTimeout() {},
  fetch: async () => ({ ok: true, status: 200, json: async () => ({}) }),
});
const dashboard = path.join(__dirname, '../../static/voice/dashboard.js');
vm.runInContext(fs.readFileSync(dashboard, 'utf8'), context, { filename: dashboard });

const render = vm.runInContext('renderReview', context);
const permitted = vm.runInContext('authorizedReview', context);
const documentId = 'c6fd99ba-1369-4f2d-89c7-dde1a93252c1';
const conversation = '0123456789abcdef01234567';
const original = '  सेवा में,\n\nशिकायत का मूल पाठ।  ';
const body = {
  firDocument: documentId, conversation_id: conversation, firNumber: '42/2026',
  policeStation: 'Station', district: 'District', fIRDate: '2026-12-06',
  complaintName: 'Complainant', caseNumber: null, summary: null, application: original,
};
const event = {
  operation: 'generate_case_diary', verified_document_id: documentId, deadline: 200, preview: body,
};
const session = { ready: true, writes: true, id: conversation, confirmation: event };

render(session);
assert.equal(document.getElementById('approve').disabled, false);
assert.deepEqual(JSON.parse(document.getElementById('preview').textContent), body);
assert.equal(permitted({ ...session, writes: false }, event), false);
assert.equal(permitted({ ...session, pendingDocument: documentId }, event), false);
assert.equal(permitted({ ...session, documentId: 'f976759c-bc37-45cd-8e05-98a9f486bb6a' }, event), false);
assert.equal(permitted(session, { ...event, deadline: 99 }), false);
assert.equal(permitted(session, { ...event, verified_document_id: null }), false);
for (const key of ['application', 'fIRDate', 'conversation_id', 'summary', 'caseNumber']) {
  const { [key]: missing, ...incomplete } = body;
  assert.equal(permitted(session, { ...event, preview: incomplete }), false, key);
}
assert.equal(permitted({ ...session, ocrText: 'unrelated text' }, {
  ...event, preview: { ...body, application: '  ' },
}), false);
