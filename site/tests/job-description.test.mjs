import assert from 'node:assert/strict';
import { test } from 'node:test';
import { descriptionBlocks } from '../lib/job-description.ts';

test('flattened descriptions get sections without changing source words', () => {
  const source = 'Who We Are: We build tools. How you will make an impact: Build dashboards. Maintain quality. What we are looking for: SQL experience. Nice to have: Python.';
  const blocks = descriptionBlocks(source);
  assert.equal(blocks.filter(b => b.kind === 'heading').length, 4);
  assert.equal(blocks.map(b => b.text).join(' '), source);
});
test('source line breaks and bullet wording survive', () => {
  assert.deepEqual(descriptionBlocks('Responsibilities:\n• Support customers\n• Investigate incidents\n\nA separate paragraph.'), [
    {kind:'heading',text:'Responsibilities:'}, {kind:'bullet',text:'• Support customers'}, {kind:'bullet',text:'• Investigate incidents'}, {kind:'paragraph',text:'A separate paragraph.'}
  ]);
});
test('long legacy prose splits at sentences without losing decimal or URL text', () => {
 const source = ('We support customers across the UK with clear documentation and reliable tools. ').repeat(20) + 'Revenue is $2.88B. Visit https://example.com/jobs.';
 const blocks = descriptionBlocks(source);
 assert.ok(blocks.length > 2);
 assert.equal(blocks.map(b=>b.text).join(' '),source.trim());
});
