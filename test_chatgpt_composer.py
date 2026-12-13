import subprocess
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parent


class ComposerAdapterTests(unittest.TestCase):
    def run_node(self, script):
        result = subprocess.run(["node", "--input-type=module", "-e", script], cwd=ROOT,
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        return result.stdout

    def test_scoped_composer_and_fake_submit_preserve_full_payload_once(self):
        script = r'''import assert from 'node:assert/strict';
import {fillPlannerComposer} from './chatgpt_composer.mjs';
const id='6ae4d33a-bee0-83ec-9308-7d48b781c915';
const text='Response **as-is**\nsecond line 👋';
const calls=[];
const composer={count:async()=>1,waitFor:async o=>calls.push(['wait',o.state]),isEditable:async()=>true,click:async()=>calls.push(['click']),payload:null,evaluate:async (fn)=>text};
const page={locator:s=>{assert.match(s,/form\[data-chatgpt-composer\]/);assert.match(s,new RegExp(id));assert.match(s,/contenteditable=.*role/);return composer},keyboard:{press:async x=>calls.push(['press',x]),insertText:async x=>{composer.payload=x;calls.push(['insertText',x])}},waitForTimeout:async ms=>calls.push(['waitTimeout',ms])};
let submits=0;
const receipt=await fillPlannerComposer({page,conversationId:id,text,transport:async c=>{submits++;assert.equal(c.payload,text);return {confirmed:true,destination_message_id:'fake-planner-user-1'}}});
assert.equal(receipt.confirmed,true);assert.equal(submits,1);assert.equal(calls.filter(c=>c[0]==='insertText').length,1);
console.log('fake submit passed');'''
        self.assertIn("fake submit passed", self.run_node(script))

    def test_focus_composer_fallback_chain_never_depends_on_stability_click(self):
        script = r'''import assert from 'node:assert/strict';
import {focusComposer} from './chatgpt_composer.mjs';
const make=(behavior)=>{
  const state={focused:false,calls:[]};
  const composer={
    evaluate:async(fn)=>{
      if (String(fn).includes('activeElement')) return state.focused;
      state.calls.push('evalFocus');
      if (behavior.evalFocus) state.focused=true;
    },
    click:async(opts)=>{
      state.calls.push(['click',opts||{}]);
      if (opts && opts.force) { if (behavior.forceClick) state.focused=true; else throw Error('locator.click: Timeout'); }
      else if (behavior.click) state.focused=true;
      else throw Error('locator.click: Timeout 30000ms exceeded.');
    }};
  const page={bringToFront:async()=>{state.calls.push('bringToFront');}};
  return {state,composer,page};
};
// In-page focus works: no click, no tab activation.
let s=make({evalFocus:true});
await focusComposer(s.composer,s.page);
assert.deepEqual(s.state.calls,['evalFocus']);
// Bounded click after bringToFront works; force never needed.
s=make({evalFocus:false,click:true});
await focusComposer(s.composer,s.page);
assert.deepEqual(s.state.calls,['evalFocus','bringToFront',['click',{timeout:5000}]]);
// Only the forced click lands focus.
s=make({evalFocus:false,click:false,forceClick:true});
await focusComposer(s.composer,s.page);
assert.deepEqual(s.state.calls,['evalFocus','bringToFront',['click',{timeout:5000}],['click',{force:true,timeout:5000}]]);
// Nothing focuses: throw before any typing so callers retry unsubmitted.
s=make({});
await assert.rejects(focusComposer(s.composer,s.page),/could not be focused/);
console.log('focus fallback chain passed');'''
        self.assertIn("focus fallback chain passed", self.run_node(script))

    def test_missing_or_ambiguous_composer_never_calls_transport(self):
        script = r'''import assert from 'node:assert/strict';
import {fillPlannerComposer} from './chatgpt_composer.mjs';
for (const count of [0,2]) {
 const composer={count:async()=>count,waitFor:async()=>{throw Error('must not wait')},isEditable:async()=>true,fill:async()=>{throw Error('must not fill')}};
 let submissions=0;
 await assert.rejects(fillPlannerComposer({page:{locator:()=>composer},conversationId:'c-test',text:'no submit',transport:async()=>{submissions++}}),/Expected one composer/);
 assert.equal(submissions,0);
}
console.log('missing/ambiguous guarded');'''
        self.assertIn("missing/ambiguous guarded", self.run_node(script))

    def test_full_payload_comparison_ignores_dom_whitespace_layout_only(self):
        script = r'''import assert from 'node:assert/strict';
import {normalizePlannerText,plannerTextMatches} from './chatgpt_composer.mjs';
const report='Paragraph one.\n\n**Verification:** checks passed.\nLast line.';
const rendered='Paragraph one.\n\n\n**Verification:**   checks passed.\nLast line.\n';
assert.equal(normalizePlannerText(rendered),normalizePlannerText(report));
assert.notEqual(normalizePlannerText(rendered.replace('checks passed','checks failed')),normalizePlannerText(report));
const long='[Run](https://example.test/run) '+('verified result '.repeat(40));
const laidOut='[Run](\nhttps://example.test/run) '+('verified result '.repeat(40));
assert.equal(plannerTextMatches(long,laidOut),true);
assert.equal(plannerTextMatches(long,laidOut.replace('verified result','different result')),false);
assert.equal(plannerTextMatches('hello world','helloworld'),false);
'''
        self.run_node(script)

    def test_expands_visible_show_more_controls_and_survives_unclickable_ones(self):
        script = r'''import assert from 'node:assert/strict';
import {expandCollapsedPlannerUserMessages} from './chatgpt_composer.mjs';
const calls=[];
const clickable={visible:true,
 scrollIntoViewIfNeeded:async options=>calls.push(['scroll',options.timeout]),
 click:async options=>calls.push(['click',options.timeout])};
const hidden={visible:false,
 scrollIntoViewIfNeeded:async()=>{throw Error('hidden control must not be scrolled')},
 click:async()=>{throw Error('hidden control must not be clicked')}};
const unclickable={visible:true,
 scrollIntoViewIfNeeded:async options=>calls.push(['scroll-blocked',options.timeout]),
 click:async()=>{throw Error('locator.click: Timeout 2000ms exceeded.')}};
const controls=[clickable,hidden,unclickable];
const collection=(items)=>({
 count:async()=>items.length,
 nth:index=>items[index],
});
const bubbles=[
 {locator:selector=>{assert.equal(selector,'button');return {filter:options=>{assert.match(String(options.hasText),/Show more/);return collection(controls)}}}},
 {locator:()=>({filter:()=>collection([])})},
];
const page={locator:selector=>{assert.match(selector,/data-user-message-bubble/);return collection(bubbles)}};
for (const control of controls) {
 control.isVisible=async()=>control.visible;
}
// Expansion is presentation-only: an off-screen or unclickable control must
// never abort the receipt snapshot, and only real expansions are counted.
assert.equal(await expandCollapsedPlannerUserMessages(page),1);
assert.deepEqual(calls,[['scroll',2000],['click',2000],['scroll-blocked',2000]]);
'''
        self.run_node(script)


if __name__ == "__main__": unittest.main()
