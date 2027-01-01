import subprocess
import tempfile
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
const composer={count:async()=>1,waitFor:async o=>calls.push(['wait',o.state]),isEditable:async()=>true,click:async()=>calls.push(['click']),payload:null,evaluate:async (fn)=>{ if (String(fn).includes('activeElement')) return true; return composer.payload||''; }};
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
 const composer={count:async()=>count,nth:()=>({isVisible:async()=>false}),waitFor:async()=>{throw Error('must not wait')},isEditable:async()=>true,fill:async()=>{throw Error('must not fill')}};
 let submissions=0;
 await assert.rejects(fillPlannerComposer({page:{locator:()=>composer},conversationId:'c-test',text:'no submit',transport:async()=>{submissions++}}),/Expected one composer/);
 assert.equal(submissions,0);
}
console.log('missing/ambiguous guarded');'''
        self.assertIn("missing/ambiguous guarded", self.run_node(script))

    def test_planner_tab_selection_is_health_first_exact_then_visible_and_reports_ambiguity(self):
        script = r'''import assert from 'node:assert/strict';
import {selectPlannerTab} from './chatgpt_composer.mjs';
const id='6b27b110-4eec-83ec-9863-d943f3891217';
const saved=`https://chatgpt.com/g/g-p-6a9d699a8a488191a554385d74bb9422-odarehub/c/${id}`;
const short=`https://chatgpt.com/g/g-p-6a9d699a8a488191a554385d74bb9422/c/${id}`;
const healthy={readyState:'complete',visibilityState:'visible',errorBanner:false,composer:true,messages:2};
const broken={readyState:'complete',visibilityState:'visible',errorBanner:true,composer:false,messages:0};
const make=(url,facts)=>({url:()=>url,evaluate:async()=>facts});
// A broken tab is never eligible, even when its URL is the exact binding.
let r=await selectPlannerTab([make(saved,broken),make(short,healthy)],saved);
assert.equal(r.page&&r.page.url(),short);
// Among healthy tabs the exact saved URL wins over visibility.
r=await selectPlannerTab([make(short,healthy),make(saved,{...healthy,visibilityState:'hidden'})],saved);
assert.equal(r.page&&r.page.url(),saved);
// Equally eligible tabs are ambiguity, never an arbitrary pick.
r=await selectPlannerTab([make(saved,healthy),make(saved,healthy)],saved);
assert.equal(r.page,null);assert.equal(r.ambiguous,true);assert.match(r.reason,/Ambiguous/);
// No healthy tab: reported, never a broken fallback.
r=await selectPlannerTab([make(saved,broken)],saved);
assert.equal(r.page,null);assert.match(r.reason,/No healthy/);
// Identity mismatch is ignored even if the page looks healthy.
r=await selectPlannerTab([make('https://chatgpt.com/c/other',healthy)],saved);
assert.equal(r.page,null);
console.log('planner tab selection passed');'''
        self.assertIn("planner tab selection passed", self.run_node(script))

    def test_planner_tab_cleanup_plan_closes_only_this_conversation(self):
        script = r'''import assert from 'node:assert/strict';
import {planPlannerTabCleanup} from './chatgpt_composer.mjs';
const id='6b27b110-4eec-83ec-9863-d943f3891217';
const saved=`https://chatgpt.com/g/g-p-6a9d699a8a488191a554385d74bb9422-odarehub/c/${id}`;
const short=`https://chatgpt.com/g/g-p-6a9d699a8a488191a554385d74bb9422/c/${id}`;
const otherSlot='https://chatgpt.com/g/g-p-6a9d699a8a488191a554385d74bb9422-odarehub/c/6b241096-e860-83e8-95e5-d3cf947d58d4';
const unrelated='https://example.test/settings';
const pages=[saved,short,otherSlot,unrelated].map(url=>({url:()=>url}));
const plan=planPlannerTabCleanup(pages,saved);
assert.equal(plan.conversationId,id);
assert.deepEqual(plan.close,[saved,short]);
assert.deepEqual(plan.keep,[otherSlot,unrelated]);
assert.equal(plan.open,saved);
console.log('planner tab cleanup plan passed');'''
        self.assertIn("planner tab cleanup plan passed", self.run_node(script))

    def test_close_matching_planner_tabs_preflights_then_closes_all_matches(self):
        script = r'''import assert from 'node:assert/strict';
import {closeMatchingPlannerTabs, plannerTabCloseProbe} from './chatgpt_composer.mjs';
const id='6b27b110-4eec-83ec-9863-d943f3891217';
const saved=`https://chatgpt.com/c/${id}`;
const other='https://chatgpt.com/c/6b241096-e860-83e8-95e5-d3cf947d58d4';
let pages=[];
const make=(url,verdict,opts={})=>{ const p={_url:url,verdict,closeCalls:0,url(){return this._url;},async close(){ this.closeCalls++; if(opts.failClose) throw Error('close failed'); const i=pages.indexOf(p); if(i>=0) pages.splice(i,1); }}; return p; };
const listPages=async()=>pages.slice();
const probeTab=async(page)=>{
  if(page.verdict==='throw') throw Error('probe boom');
  if(page.verdict==='navigate') page._url=other;
  return {streaming:page.verdict==='streaming',hasDraft:page.verdict==='draft',unknown:page.verdict==='unknown',identityMismatch:false};
};
// Ambiguous duplicates: every matching tab closes, other conversation kept.
pages=[make(saved,'ok'),make(saved,'ok'),make(other,'ok')];
let r=await closeMatchingPlannerTabs({listPages,conversationId:id,probeTab});
assert.equal(r.ok,true);assert.equal(r.closed,2);assert.equal(r.remaining,0);
assert.deepEqual(pages.map(p=>p._url),[other]);
// Draft on any candidate refuses before the first close.
pages=[make(saved,'ok'),make(saved,'draft')];
r=await closeMatchingPlannerTabs({listPages,conversationId:id,probeTab});
assert.equal(r.ok,false);assert.equal(r.refused,true);assert.equal(r.closed,0);assert.equal(r.remaining,2);
assert.ok(r.refusals.includes('draft_present'));assert.ok(pages.every(p=>p.closeCalls===0));
// Streaming generation and unknown probe state also refuse everything.
for (const [verdict,code] of [['streaming','generation_active'],['throw','probe_unknown'],['unknown','state_unknown']]) {
  pages=[make(saved,'ok'),make(saved,verdict)];
  r=await closeMatchingPlannerTabs({listPages,conversationId:id,probeTab});
  assert.equal(r.refused,true);assert.ok(r.refusals.includes(code));assert.ok(pages.every(p=>p.closeCalls===0));
}
// Later close failure reports truthful partial counts, one attempt each.
pages=[make(saved,'ok'),make(saved,'ok',{failClose:true})];
r=await closeMatchingPlannerTabs({listPages,conversationId:id,probeTab});
assert.equal(r.ok,false);assert.equal(r.closed,1);assert.equal(r.failed,1);assert.equal(r.remaining,1);
assert.equal(pages.length,1);assert.equal(pages[0].closeCalls,1);
// Identity change before close: skipped, never closed.
pages=[make(saved,'navigate')];
r=await closeMatchingPlannerTabs({listPages,conversationId:id,probeTab});
assert.equal(r.closed,0);assert.equal(r.skipped,1);assert.equal(pages[0].closeCalls,0);
// Zero candidates is a truthful no-op success.
pages=[make(other,'ok')];
r=await closeMatchingPlannerTabs({listPages,conversationId:id,probeTab});
assert.equal(r.ok,true);assert.equal(r.closed,0);assert.equal(r.remaining,0);
// Unreadable page identity refuses before the first close, zero closes.
const unreadable={closeCalls:0,url(){throw Error('url boom');},async close(){this.closeCalls++;}};
pages=[make(saved,'ok'),unreadable];
r=await closeMatchingPlannerTabs({listPages,conversationId:id,probeTab});
assert.equal(r.ok,false);assert.equal(r.refused,true);assert.equal(r.closed,0);
assert.equal(r.unidentified,1);assert.ok(r.refusals.includes('identity_unknown'));
assert.equal(pages[0].closeCalls,0);
// Unreadable-only pages never report a clean zero.
pages=[unreadable];
r=await closeMatchingPlannerTabs({listPages,conversationId:id,probeTab});
assert.equal(r.ok,false);assert.equal(r.unidentified,1);assert.equal(r.closed,0);
// Identity lost by the final recount: closes happened, but never claim zero-ok.
let scanCount=0;
const flaky={closeCalls:0,url(){ if(scanCount>1) throw Error('late boom'); return other; },async close(){this.closeCalls++;}};
const listPagesFlip=async()=>{scanCount++;return pages.slice();};
pages=[make(saved,'ok'),flaky];
r=await closeMatchingPlannerTabs({listPages:listPagesFlip,conversationId:id,probeTab});
assert.equal(r.ok,false);assert.equal(r.closed,1);assert.equal(r.remaining,0);assert.equal(r.unidentified,1);
// Missing/non-boolean RAW snapshot fields refuse via the real probe adapter, zero closes.
const rawSafe={streaming:false,latest_message_is_assistant:true,streaming_raw:false,latest_message_is_assistant_raw:true,composer_has_draft:false,composer_count:1,composer_visible:true};
for (const bad of [
  {...rawSafe,streaming_raw:undefined},
  {...rawSafe,streaming_raw:'false'},
  {...rawSafe,latest_message_is_assistant_raw:undefined},
  {...rawSafe,latest_message_is_assistant_raw:1},
]) {
  const good=make(saved,'ok'); good._readiness={...rawSafe};
  const badPage=make(saved,'ok'); badPage._readiness=bad;
  pages=[good,badPage];
  r=await closeMatchingPlannerTabs({listPages,conversationId:id,probeTab:async(page)=>plannerTabCloseProbe(page._readiness)});
  assert.equal(r.ok,false);assert.equal(r.refused,true);assert.equal(r.closed,0);
  assert.ok(r.refusals.includes('state_unknown'));
  assert.ok(pages.every(p=>p.closeCalls===0));
}
console.log('close matching planner tabs passed');'''
        self.assertIn("close matching planner tabs passed", self.run_node(script))
        send = (ROOT / "send_chatgpt.js").read_text(encoding="utf8")
        self.assertIn("closeMatchingPlannerTabs", send)
        self.assertIn("'close-tabs'", send)

    def test_planner_tab_close_probe_requires_explicit_valid_evidence(self):
        script = r'''import assert from 'node:assert/strict';
import {plannerTabCloseProbe} from './chatgpt_composer.mjs';
const safe={streaming:false,latest_message_is_assistant:true,streaming_raw:false,latest_message_is_assistant_raw:true,composer_has_draft:false,composer_count:1,composer_visible:true};
assert.deepEqual(plannerTabCloseProbe(safe),{unknown:false,streaming:false,hasDraft:false});
assert.deepEqual(plannerTabCloseProbe({...safe,streaming:true,streaming_raw:true}),{unknown:false,streaming:true,hasDraft:false});
// Raw streaming wins over the coerced readiness field.
assert.equal(plannerTabCloseProbe({...safe,streaming:false,streaming_raw:true}).streaming,true);
assert.deepEqual(plannerTabCloseProbe({...safe,composer_has_draft:true}),{unknown:false,streaming:false,hasDraft:true});
assert.equal(plannerTabCloseProbe(null).unknown,true);
assert.equal(plannerTabCloseProbe({}).unknown,true);
for (const missing of ['streaming_raw','latest_message_is_assistant_raw','composer_has_draft','composer_count','composer_visible']) {
  const partial={...safe}; delete partial[missing];
  assert.equal(plannerTabCloseProbe(partial).unknown,true,missing);
}
// Coerced booleans alone are not evidence: raw fields must be booleans.
assert.equal(plannerTabCloseProbe({...safe,streaming_raw:undefined}).unknown,true);
assert.equal(plannerTabCloseProbe({...safe,streaming_raw:'false'}).unknown,true);
assert.equal(plannerTabCloseProbe({...safe,latest_message_is_assistant_raw:undefined}).unknown,true);
assert.equal(plannerTabCloseProbe({...safe,latest_message_is_assistant_raw:1}).unknown,true);
assert.equal(plannerTabCloseProbe({...safe,composer_count:2}).unknown,true);
assert.equal(plannerTabCloseProbe({...safe,composer_count:0}).unknown,true);
assert.equal(plannerTabCloseProbe({...safe,composer_visible:false}).unknown,true);
assert.equal(plannerTabCloseProbe({...safe,composer_has_draft:undefined}).unknown,true);
assert.equal(plannerTabCloseProbe({reason:'Planner conversation identity mismatch'}).identityMismatch,true);
console.log('planner tab close probe passed');'''
        self.assertIn("planner tab close probe passed", self.run_node(script))

    def test_passive_http_observation_is_conversation_scoped_and_reads_retry_after(self):
        script = r'''import assert from 'node:assert/strict';
import {observePassiveHttp} from './chatgpt_composer.mjs';
const handlers={};
const page={on:(event,fn)=>{handlers[event]=fn;}};
const rows=observePassiveHttp(page,'conv-1');
handlers.response({url:()=>'https://chatgpt.com/backend-api/conversations/conv-1',status:()=>429,headers:async()=>({'retry-after':'120'})});
handlers.response({url:()=>'https://chatgpt.com/backend-api/conversations/other',status:()=>500,headers:async()=>({})});
handlers.console({location:()=>({url:'https://chatgpt.com/backend-api/conversations/conv-1'}),text:()=>'Failed to load resource: the server responded with a status of 429 ()'});
await new Promise(r=>setTimeout(r,0));
assert.equal(rows.length,2);
assert.equal(rows[0].status,429);
assert.equal(rows[0].retry_after,'120');
assert.equal(rows[1].source,'console');
console.log('passive http scoped');'''
        self.assertIn("passive http scoped", self.run_node(script))

    def test_navigation_paths_start_observation_before_navigating(self):
        send = (ROOT / "send_chatgpt.js").read_text(encoding="utf8")
        tabs = (ROOT / "planner_tabs.mjs").read_text(encoding="utf8")
        for source, marker in ((send, "await page.goto(url"), (send, "await page.reload("),
                               (tabs, "await page.goto(url")):
            index = 0
            while True:
                nav = source.find(marker, index)
                if nav < 0:
                    break
                observe = source.rfind("observePassiveHttp(page, expectedId)", 0, nav)
                self.assertGreaterEqual(observe, 0, f"observation must precede {marker}")
                index = nav + 1

    def test_create_planner_tab_background_uses_cdp_without_activation(self):
        script = r'''import assert from 'node:assert/strict';
import {createPlannerTab} from './chatgpt_composer.mjs';
let marker=null;
const targetPage={url:()=>marker};
const unrelated={url:()=>'https://chatgpt.com/c/other'};
let pages=[unrelated];
const closed=[];
const session={
  send:async (method,params)=>{
    if(method==='Target.createTarget'){marker=params.url;pages=[...pages,targetPage];return {targetId:'t1'};}
    if(method==='Target.getTargets')return {targetInfos:[{targetId:'t1',url:marker}]};
    if(method==='Target.closeTarget'){closed.push(params.targetId);return {};}
    return {};
  },
  detach:async()=>{}};
const browser={newBrowserCDPSession:async()=>session};
const context={pages:()=>pages,newPage:async()=>{throw Error('must not open a foreground tab');},newCDPSession:async()=>({send:async (method)=>method==='Target.getTargetInfo'?{targetInfo:{targetId:'t1'}}:{},detach:async()=>{}})};
const result=await createPlannerTab({browser,context,timeoutMs:50});
assert.equal(result.page,targetPage);
assert.equal(result.targetId,'t1');
assert.equal(result.foreground,false);
assert.deepEqual(closed,[]);
console.log('background tab creation passed');'''
        self.assertIn("background tab creation passed", self.run_node(script))

    def test_create_planner_tab_foreground_for_operator(self):
        script = r'''import assert from 'node:assert/strict';
import {createPlannerTab} from './chatgpt_composer.mjs';
const page={url:()=>'https://chatgpt.com/c/conv1'};
const browser={newBrowserCDPSession:async()=>{throw Error('foreground must not use CDP');}};
const context={newPage:async()=>page};
const result=await createPlannerTab({browser,context,foreground:true});
assert.equal(result.page,page);
assert.equal(result.foreground,true);
assert.equal(result.targetId,null);
console.log('operator foreground tab passed');'''
        self.assertIn("operator foreground tab passed", self.run_node(script))

    def test_create_planner_tab_failure_never_falls_back_to_foreground(self):
        script = r'''import assert from 'node:assert/strict';
import {createPlannerTab} from './chatgpt_composer.mjs';
const session={send:async (method)=>{if(method==='Target.createTarget')throw Error('cdp unavailable');return {};},detach:async()=>{}};
const browser={newBrowserCDPSession:async()=>session};
const context={pages:()=>[],newPage:async()=>{throw Error('must not open a foreground tab');}};
await assert.rejects(createPlannerTab({browser,context}),/cdp unavailable/);
console.log('no automatic foreground fallback');'''
        self.assertIn("no automatic foreground fallback", self.run_node(script))

    def test_target_discovery_failure_closes_only_its_target(self):
        script = r'''import assert from 'node:assert/strict';
import {createPlannerTab} from './chatgpt_composer.mjs';
const closed=[];
const session={
  send:async (method,params)=>{
    if(method==='Target.createTarget')return {targetId:'t9'};
    if(method==='Target.getTargets')return {targetInfos:[{targetId:'t9',url:'about:blank#relayx-other'}]};
    if(method==='Target.closeTarget'){closed.push(params.targetId);return {};}
    return {};
  },
  detach:async()=>{}};
const browser={newBrowserCDPSession:async()=>session};
const context={pages:()=>[],newPage:async()=>{throw Error('must not open a foreground tab');}};
await assert.rejects(createPlannerTab({browser,context,timeoutMs:20}),/identity could not be verified/);
assert.deepEqual(closed,['t9']);
console.log('target identity failure closed');'''
        self.assertIn("target identity failure closed", self.run_node(script))

    def test_marker_match_with_wrong_target_identity_fails_closed(self):
        script = r'''import assert from 'node:assert/strict';
import {createPlannerTab} from './chatgpt_composer.mjs';
let marker=null;const closed=[];
const page={url:()=>marker};
const session={
  send:async (method,params)=>{
    if(method==='Target.createTarget'){marker=params.url;return {targetId:'t-created'};}
    if(method==='Target.getTargets')return {targetInfos:[{targetId:'t-created',url:marker}]};
    if(method==='Target.closeTarget'){closed.push(params.targetId);return {};}
    return {};
  },detach:async()=>{}};
const browser={newBrowserCDPSession:async()=>session};
const context={pages:()=>[page],
  newCDPSession:async()=>({send:async (method)=>method==='Target.getTargetInfo'?{targetInfo:{targetId:'t-other'}}:{},detach:async()=>{}}),
  newPage:async()=>{throw Error('must not open a foreground tab');}};
await assert.rejects(createPlannerTab({browser,context,timeoutMs:50}),/does not match created target/);
assert.deepEqual(closed,['t-created']);
console.log('target identity mismatch failed closed');'''
        self.assertIn("target identity mismatch failed closed", self.run_node(script))

    def test_concurrent_unrelated_tab_creation_stays_isolated(self):
        script = r'''import assert from 'node:assert/strict';
import {createPlannerTab} from './chatgpt_composer.mjs';
let pages=[];const markers=new Map();const closed=[];let seq=0;
const makeSession=(id)=>({
  send:async (method,params)=>{
    if(method==='Target.createTarget'){markers.set(id,params.url);pages=[...pages,{url:()=>markers.get(id)}];return {targetId:id};}
    if(method==='Target.getTargets')return {targetInfos:[...markers].map(([targetId,url])=>({targetId,url}))};
    if(method==='Target.closeTarget'){closed.push([id,params.targetId]);return {};}
    return {};
  },detach:async()=>{}});
const browser={newBrowserCDPSession:async()=>makeSession(`t${++seq}`)};
const context={pages:()=>pages,
  newCDPSession:async (page)=>({send:async (method)=>method==='Target.getTargetInfo'
    ? {targetInfo:{targetId:[...markers].find(([,u])=>u===page.url())?.[0]}} : {},detach:async()=>{}}),
  newPage:async()=>{throw Error('no foreground');}};
const [a,b]=await Promise.all([
  createPlannerTab({browser,context,timeoutMs:50}),
  createPlannerTab({browser,context,timeoutMs:50})]);
assert.notEqual(a.page,b.page);
assert.equal(a.page.url(),markers.get(a.targetId));
assert.equal(b.page.url(),markers.get(b.targetId));
assert.deepEqual(closed,[]);
console.log('concurrent background tabs isolated');'''
        self.assertIn("concurrent background tabs isolated", self.run_node(script))

    def test_automated_navigation_paths_stay_background(self):
        send = (ROOT / "send_chatgpt.js").read_text(encoding="utf8")
        tabs = (ROOT / "planner_tabs.mjs").read_text(encoding="utf8")
        self.assertIn("const foreground = process.argv.includes('--foreground');", send)
        # Foreground activation is operator-only.
        self.assertIn("if (foreground) await page.bringToFront();", send)
        # Automated open (when no tab exists) and recovery reopen are background.
        self.assertIn("createPlannerTab({ browser, context, foreground })", send)
        self.assertIn("createPlannerTab({ browser, context, foreground: false })", send)
        self.assertIn("createPlannerTab({ browser, context, foreground: false })", tabs)
        # Title polling is bounded and non-rAF.
        self.assertIn("polling: 500", send)

    def test_background_focus_never_activates_the_tab(self):
        script = r'''import assert from 'node:assert/strict';
import {focusComposer} from './chatgpt_composer.mjs';
const calls=[];
const composer={evaluate:async(fn)=>{ if(String(fn).includes('activeElement')) return true; calls.push('in-page-focus'); },click:async()=>calls.push('click')};
const page={bringToFront:async()=>calls.push('bringToFront')};
await focusComposer(composer,page,{allowActivate:false});
assert.deepEqual(calls,['in-page-focus']);
console.log('background focus passed');'''
        self.assertIn("background focus passed", self.run_node(script))

    def test_incorrect_focus_fails_before_typing_without_activation(self):
        script = r'''import assert from 'node:assert/strict';
import {focusComposer} from './chatgpt_composer.mjs';
const calls=[];
const composer={evaluate:async()=>false,click:async()=>calls.push('click')};
const page={bringToFront:async()=>calls.push('bringToFront')};
await assert.rejects(focusComposer(composer,page,{allowActivate:false}),/focused in-page/);
assert.deepEqual(calls,[]);
console.log('incorrect focus guarded');'''
        self.assertIn("incorrect focus guarded", self.run_node(script))

    def test_foreign_draft_is_preserved_without_activation_or_typing(self):
        script = r'''import assert from 'node:assert/strict';
import {clearComposerIfOurs, composerOwnership} from './chatgpt_composer.mjs';
assert.equal(composerOwnership('operator draft','our payload'),'foreign');
const keys=[];
const composer={evaluate:async()=>'operator draft'};
const page={keyboard:{press:async()=>keys.push('press')},bringToFront:async()=>keys.push('front')};
assert.equal(await clearComposerIfOurs(composer,page,'our payload',{allowActivate:false}),false);
assert.deepEqual(keys,[]);
console.log('foreign draft preserved');'''
        self.assertIn("foreign draft preserved", self.run_node(script))

    def test_payload_mismatch_withholds_send_without_activation(self):
        script = r'''import assert from 'node:assert/strict';
import {verifyComposerBeforeSend} from './chatgpt_composer.mjs';
const keys=[];
const composer={evaluate:async(fn)=>{const s=String(fn);
  if(s.includes('activeElement')) return false;
  if(s.includes('focus')) return undefined;
  return 'our payl';}};
const page={keyboard:{press:async()=>keys.push('press')},bringToFront:async()=>keys.push('front')};
const verdict=await verifyComposerBeforeSend(composer,page,'our payload',{allowActivate:false});
assert.equal(verdict.ok,false);
assert.equal(verdict.cleared,false);
assert.deepEqual(keys,[]);
console.log('payload mismatch withheld');'''
        self.assertIn("payload mismatch withheld", self.run_node(script))

    def test_background_submit_uses_one_independent_method_without_activation(self):
        source = (ROOT / "send_chatgpt.js").read_text(encoding="utf8")
        self.assertIn("readinessIdleUnanswered(readiness)", source)
        self.assertIn("readinessIdleUnanswered(afterFill)", source)
        self.assertIn("const background = process.argv.includes('--background');", source)
        self.assertIn("--background-method", source)
        start = source.index("if (background) {", source.index("const receipt = await fillPlannerComposer"))
        end = source.index("// From this point on a click may have reached", start)
        branch = source[start:end]
        self.assertEqual(branch.count("submitInBackground({ page, send, method: backgroundMethod })"), 1)
        self.assertNotIn("clickPlannerSendButton", branch)
        self.assertNotIn("bringToFront", branch)
        self.assertNotIn("page.keyboard.press('Enter')", branch)
        self.assertNotIn("el.click()", branch)
        # Method validation happens before the attempt boundary.
        self.assertLess(branch.index("Unsupported background submission method"),
                        branch.index("submissionAttempted = true"))
        self.assertLess(branch.index("submissionAttempted = true"),
                        branch.index("submitInBackground("))
        # Identity and Send-actionability are revalidated immediately before
        # the single attempt.
        self.assertLess(branch.index("conversationIdFromUrl(page.url()) !== expectedId"),
                        branch.index("submissionAttempted = true"))
        self.assertLess(branch.index("send.isEnabled()"),
                        branch.index("submissionAttempted = true"))
        source_tail = source[source.index("} catch (error) {"):]
        self.assertIn("submitted: submissionAttempted", source_tail)
        self.assertIn("submission_attempted: submissionAttempted", source_tail)
        # Background branch precedes the click path, and activation is only
        # skipped for background (foreground stays the default). Scope the
        # click search to the submit transport (the create operation above
        # also clicks Send, in its own branch).
        receipt_at = source.index("const receipt = await fillPlannerComposer")
        self.assertLess(start, source.index("await clickPlannerSendButton(", receipt_at))
        self.assertIn("if (!background) {", source)

    def test_background_submit_methods_are_independent(self):
        script = r'''import assert from 'node:assert/strict';
import {submitInBackground} from './chatgpt_composer.mjs';
const calls=[];
const page={keyboard:{press:async (key)=>calls.push(['press',key])}};
const send={evaluate:async (fn)=>calls.push(['click',String(fn).includes('el.click()')])};
assert.deepEqual(await submitInBackground({page,send,method:'enter'}),{method:'enter'});
assert.deepEqual(calls,[['press','Enter']]);
calls.length=0;
assert.deepEqual(await submitInBackground({page,send,method:'dom-click'}),{method:'dom-click'});
assert.deepEqual(calls,[['click',true]]);
calls.length=0;
await assert.rejects(submitInBackground({page,send,method:'both'}),/Unsupported/);
assert.deepEqual(calls,[]);
console.log('background methods independent');'''
        self.assertIn("background methods independent", self.run_node(script))

    def test_chrome_profile_env_precedence(self):
        script = r'''import assert from 'node:assert/strict';
import {resolveChromeProfile} from './chatgpt_composer.mjs';
assert.equal(resolveChromeProfile({}, '/home/u'), '/home/u/.terminalbot/chrome-profile');
assert.equal(resolveChromeProfile({BOT_CHROME_PROFILE:'/legacy'}, '/home/u'), '/legacy');
assert.equal(resolveChromeProfile({BOT_CHROME_PROFILE:'/legacy', RELAYX_CHROME_PROFILE:'/canonical'}, '/home/u'), '/canonical');
console.log('profile env precedence passed');'''
        self.assertIn("profile env precedence passed", self.run_node(script))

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
 click:async()=>{throw Error('locator.click: Timeout 2000ms exceeded.')},
 evaluate:async()=>{calls.push(['eval-click']);return true;}};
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
// A control whose Playwright click times out still expands via the direct
// DOM-click fallback (virtualized/off-screen bubbles).
assert.equal(await expandCollapsedPlannerUserMessages(page),2);
assert.deepEqual(calls,[['scroll',2000],['click',2000],['scroll-blocked',2000],['eval-click']]);
'''
        self.run_node(script)

    def test_truncated_composer_blocks_send_and_clears_own_partial(self):
        script = r'''import assert from 'node:assert/strict';
import {fillPlannerComposer} from './chatgpt_composer.mjs';
const id='probe-truncated';
// Virtual clock: fill waits with 250ms polls up to a 10s+ deadline.
let now=1000000; Date.now=()=>now;
const full='Report line one.\n'+('detailed finding number holds steady.\n'.repeat(60));
assert.ok(full.length > 512);
const shown=full.slice(0,80); // ProseMirror never catches up: prefix only.
const calls=[];
const composer={
  count:async()=>1,
  waitFor:async()=>{},
  isEditable:async()=>true,
  evaluate:async(fn)=>{
    if (String(fn).includes('activeElement')) return true;
    return shown;
  },
  click:async()=>{throw Error('must not click');},
};
const page={
  locator:()=>composer,
  keyboard:{press:async x=>{calls.push(['press',x])},insertText:async x=>{calls.push(['insertText',x])}},
  waitForTimeout:async ms=>{now+=ms;},
  bringToFront:async()=>{calls.push('bringToFront');},
};
let transported=0;
await assert.rejects(
  fillPlannerComposer({page,conversationId:id,text:full,transport:async()=>{transported++}}),
  /incomplete/);
assert.equal(transported,0);
assert.ok(calls.filter(c=>c[0]==='insertText').length>=1,'fill must attempt insertion');
// Own partial content is cleared so the next attempt starts clean.
assert.ok(calls.includes('bringToFront') || calls.some(c=>c[0]==='press'),'composer cleanup attempted');
console.log('truncated fill blocked');'''
        self.assertIn("truncated fill blocked", self.run_node(script))

    def test_complete_long_multiline_payload_passes_once(self):
        script = r'''import assert from 'node:assert/strict';
import {fillPlannerComposer} from './chatgpt_composer.mjs';
const id='probe-complete';
let now=2000000; Date.now=()=>now;
const full='# Status\n\n'+('Row 0${i}: all systems nominal with trailing context.\n'.replace('0${i}','0'))+('Row %d: detail line with unicode \u2014 ok.\n'.replace('%d','1').repeat(30));
const calls=[];let current='';
const composer={
  count:async()=>1,waitFor:async()=>{},isEditable:async()=>true,
  evaluate:async(fn)=>{
    if (String(fn).includes('activeElement')) return true;
    return current;
  },
};
const page={
  locator:()=>composer,
  keyboard:{press:async x=>{calls.push(['press',x]);if(x==='Backspace')current='';},insertText:async x=>{calls.push(['insertText',x]);current=x;}},
  waitForTimeout:async ms=>{now+=ms;},
  bringToFront:async()=>{},
};
let transported=0;
await fillPlannerComposer({page,conversationId:id,text:full,transport:async()=>{transported++;return {ok:true}}});
assert.equal(transported,1);
assert.equal(calls.filter(c=>c[0]==='insertText').length,1);
console.log('complete fill passed');'''
        self.assertIn("complete fill passed", self.run_node(script))

    def test_verify_before_send_blocks_changed_and_foreign_content(self):
        script = r'''import assert from 'node:assert/strict';
import {verifyComposerBeforeSend} from './chatgpt_composer.mjs';
const keys={press:[],brought:0};
const composerFor=(text)=>({
  evaluate:async(fn)=>{
    if (String(fn).includes('activeElement')) return true;
    return text;
  },
});
const pageFor=(sink)=>({
  bringToFront:async()=>{sink.brought++},
  keyboard:{press:async x=>{sink.press.push(x)},insertText:async()=>{}},
  waitForTimeout:async()=>{},
});
// Matching content passes without touching the composer.
let k={press:[],brought:0};
let r=await verifyComposerBeforeSend(composerFor('Ship the report now.'),pageFor(k),'Ship the report now.');
assert.deepEqual(r,{ok:true});
assert.deepEqual(k.press,[]);
// Changed content (own interrupted fill) blocks and is cleared.
const long='Begin the quarterly summary with all section headers intact.\n'+'Body line.\n'.repeat(20);
k={press:[],brought:0};
const shown=long.slice(0,200);
r=await verifyComposerBeforeSend(composerFor(shown),pageFor(k),long);
assert.equal(r.ok,false);
assert.match(r.reason,/changed after fill/);
assert.ok(k.press.includes('ControlOrMeta+a')&&k.press.includes('Backspace'),'own partial must be cleared');
// Foreign drafts block without being cleared.
k={press:[],brought:0};
r=await verifyComposerBeforeSend(composerFor('Operator typed a different draft here.'),pageFor(k),long);
assert.equal(r.ok,false);
assert.deepEqual(k.press,[],'foreign draft must be left intact');
console.log('pre-click verify passed');'''
        self.assertIn("pre-click verify passed", self.run_node(script))

    def test_focus_failure_never_types_or_transports(self):
        script = r'''import assert from 'node:assert/strict';
import {fillPlannerComposer} from './chatgpt_composer.mjs';
let now=3000000; Date.now=()=>now;
const calls=[];
const composer={
  count:async()=>1,waitFor:async()=>{},isEditable:async()=>true,
  evaluate:async()=>false,
  click:async()=>{throw Error('locator.click: Timeout');},
};
const page={
  locator:()=>composer,
  keyboard:{press:async x=>{calls.push(['press',x])},insertText:async x=>{calls.push(['insertText',x])}},
  waitForTimeout:async ms=>{now+=ms;},
  bringToFront:async()=>{calls.push('bringToFront');},
};
let transported=0;
await assert.rejects(
  fillPlannerComposer({page,conversationId:'c-focus',text:'do not type this',transport:async()=>{transported++}}),
  /could not be focused/);
assert.deepEqual(calls.filter(c=>c[0]==='insertText'),[]);
assert.equal(transported,0);
console.log('focus failure never types');'''
        self.assertIn("focus failure never types", self.run_node(script))

    def test_composer_ownership_classification(self):
        script = r'''import assert from 'node:assert/strict';
import {composerOwnership} from './chatgpt_composer.mjs';
assert.equal(composerOwnership('','anything'),'empty');
assert.equal(composerOwnership('  \n ','anything'),'empty');
assert.equal(composerOwnership('Ship it.','Ship it.'),'full');
assert.equal(composerOwnership('Ship   it.','Ship it.'),'full');
const long='Section A: all systems nominal and verified in staging.\n'+'Detail line holds.\n'.repeat(30);
assert.equal(composerOwnership(long.slice(0,120),long),'partial');
assert.equal(composerOwnership(long.slice(0,long.length-50),long),'partial');
assert.equal(composerOwnership('Operator wrote something else entirely.',long),'foreign');
// Whitespace-only differences are cosmetic, never truncation.
assert.equal(composerOwnership(long.replace(/\n/g,'  \n\n '),long),'full');
console.log('ownership classification passed');'''
        self.assertIn("ownership classification passed", self.run_node(script))

    def test_describe_send_evidence_is_bounded_and_honest(self):
        script = r'''import assert from 'node:assert/strict';
import {describeSendEvidence} from './chatgpt_composer.mjs';
const text='Alpha line one.\n'+'x'.repeat(500);
const r1=describeSendEvidence({conversationId:'c-1',composerText:text,expectedText:text,
  buttonVisible:true,buttonEnabled:true,userMessages:[{id:'m-1'}],error:new Error('locator.click: Timeout 15000ms exceeded.')});
assert.equal(r1.evidence.composer_complete,true);
assert.ok(r1.summary.includes('failed after a complete fill'));
assert.ok(r1.evidence.composer_preview.length<=120);
const truncated=text.slice(0,80);
const r2=describeSendEvidence({conversationId:'c-1',composerText:truncated,expectedText:text,
  buttonVisible:true,buttonEnabled:false,userMessages:[],error:'boom'});
assert.equal(r2.evidence.composer_complete,false);
assert.ok(r2.summary.includes('INCOMPLETE'));
assert.ok(!r2.evidence.composer_preview.includes('x'.repeat(200)));
console.log('evidence bounded');'''
        self.assertIn("evidence bounded", self.run_node(script))


    def test_send_button_force_fallback_after_reverify(self):
        script = r"""import assert from 'node:assert/strict';
import {clickPlannerSendButton} from './chatgpt_composer.mjs';
const calls=[];
const text='Payload that must survive intact before send.';
const send={
  scrollIntoViewIfNeeded:async o=>calls.push(['scroll',o.timeout]),
  isVisible:async()=>true,
  isEnabled:async()=>true,
  click:async(opts)=>{
    calls.push(['click',opts||{}]);
    if (opts && opts.force) return;
    throw Error('locator.click: Timeout 15000ms exceeded.');
  },
};
const composer={evaluate:async()=>text};
const page={bringToFront:async()=>calls.push(['front'])};
const result=await clickPlannerSendButton(send,composer,page,text);
assert.deepEqual(result,{forced:true});
assert.deepEqual(calls.map(c=>c[0]),['front','scroll','click','front','click']);
assert.equal(calls[4][1].force,true);
console.log('force fallback after reverify passed');"""
        self.assertIn("force fallback after reverify passed", self.run_node(script))

    def test_send_button_no_force_when_composer_changed_or_disabled(self):
        script = r"""import assert from 'node:assert/strict';
import {clickPlannerSendButton} from './chatgpt_composer.mjs';
const make=(composerText,enabled)=>{
  const calls=[];
  const send={
    scrollIntoViewIfNeeded:async()=>{},
    isVisible:async()=>true,
    isEnabled:async()=>enabled,
    click:async(opts)=>{calls.push(opts||{});throw Error('locator.click: Timeout');},
  };
  return {calls,send,composer:{evaluate:async()=>composerText},page:{bringToFront:async()=>{}}};
};
let s=make('foreign draft changed entirely',true);
await assert.rejects(clickPlannerSendButton(s.send,s.composer,s.page,'original payload'),'Timeout');
assert.equal(s.calls.length,1);
assert.equal(s.calls[0].force,undefined);
s=make('original payload',false);
await assert.rejects(clickPlannerSendButton(s.send,s.composer,s.page,'original payload'),'Timeout');
assert.equal(s.calls.length,1);
console.log('no force on changed/disabled passed');"""
        self.assertIn("no force on changed/disabled passed", self.run_node(script))

    def test_generic_composer_fallback_when_exact_attribute_missing(self):
        script = r"""import assert from 'node:assert/strict';
import {fillPlannerComposer} from './chatgpt_composer.mjs';
const text='Fallback composer payload must arrive complete.';
let current='';
const generic={
  waitFor:async()=>{},
  isEditable:async()=>true,
  evaluate:async(fn)=>{
    if (String(fn).includes('activeElement')) return true;
    return current;
  },
};
const exact={count:async()=>0,waitFor:async()=>{throw Error('exact must not be waited on')}};
const genericLocator={...generic,count:async()=>1};
const page={
  locator:(selector)=>{
    if (selector.includes('data-above-composer-conversation-id')) return exact;
    if (selector.includes('form[data-chatgpt-composer]')) return genericLocator;
    throw Error('unexpected selector '+selector);
  },
  keyboard:{press:async x=>{if(x==='Backspace')current='';},insertText:async x=>{current=x;}},
  waitForTimeout:async()=>{},
  bringToFront:async()=>{},
};
let transported=0;
await fillPlannerComposer({page,conversationId:'c-fallback',text,transport:async()=>{transported++;return {ok:true}}});
assert.equal(transported,1);
console.log('generic fallback passed');"""
        self.assertIn("generic fallback passed", self.run_node(script))

    def test_fieldset_fallback_when_form_attribute_and_aria_drift(self):
        script = r"""import assert from 'node:assert/strict';
import {findPlannerComposer, findPlannerSendButton} from './chatgpt_composer.mjs';
const textbox={isVisible:async()=>true};
const scoped={count:async()=>2,nth:(i)=>i===1?textbox:{isVisible:async()=>false}};
const empty={count:async()=>0};
const sendBtn={};
const pageSend={last:()=>sendBtn};
const page={locator:(selector)=>{
  if (selector.includes('form[data-chatgpt-composer]')) return {count:async()=>0,locator:()=>({count:async()=>0,last:()=>({count:async()=>0})})};
  if (selector.includes('data-above-composer-conversation-id')) return empty;
  if (selector.includes('fieldset')) return scoped;
  if (selector.includes('send-button')) return pageSend;
  throw Error('unexpected '+selector);
}};
assert.equal(await findPlannerComposer(page,'c-drift'), textbox);
assert.equal(await findPlannerSendButton(page,'c-drift'), sendBtn);
console.log('fieldset fallback passed');"""
        self.assertIn("fieldset fallback passed", self.run_node(script))

    def test_wait_for_send_ready_polls_until_enabled(self):
        script = r"""import assert from 'node:assert/strict';
import {waitForPlannerSendReady} from './chatgpt_composer.mjs';
let checks=0;
const send={isVisible:async()=>true,isEnabled:async()=>{checks++;return checks>=3;}};
const r=await waitForPlannerSendReady(send,{timeoutMs:5000,pollMs:1});
assert.deepEqual(r,{visible:true,enabled:true});
assert.equal(checks,3);
const never={isVisible:async()=>true,isEnabled:async()=>false};
assert.deepEqual(await waitForPlannerSendReady(never,{timeoutMs:25,pollMs:5}),{visible:true,enabled:false});
const hidden={isVisible:async()=>false,isEnabled:async()=>true};
assert.deepEqual(await waitForPlannerSendReady(hidden,{timeoutMs:25,pollMs:5}),{visible:false,enabled:false});
console.log('send ready poll passed');"""
        self.assertIn("send ready poll passed", self.run_node(script))

    def test_fill_preserves_foreign_draft_and_skips_exact_refill(self):
        script = r"""import assert from 'node:assert/strict';
import {fillPlannerComposer} from './chatgpt_composer.mjs';
const make=(initial)=>{
  const state={current:initial,calls:[]};
  const composer={count:async()=>1,waitFor:async()=>{},isEditable:async()=>true,
    evaluate:async(fn)=>{ if(String(fn).includes('activeElement')) return true; return state.current; }};
  const page={locator:()=>composer,
    keyboard:{press:async x=>{state.calls.push(['press',x]); if(x==='Backspace') state.current='';},
              insertText:async x=>{state.calls.push(['insertText',x]); state.current=x;}},
    waitForTimeout:async()=>{}, bringToFront:async()=>{}};
  return {state,composer,page};
};
let s=make('Owner private draft, do not touch.');
let transported=0;
await assert.rejects(
  fillPlannerComposer({page:s.page,conversationId:'c-foreign',text:'Worker payload to send.',transport:async()=>{transported++;}}),
  /foreign draft/);
assert.equal(transported,0);
assert.equal(s.state.current,'Owner private draft, do not touch.');
assert.equal(s.state.calls.filter(c=>c[0]==='insertText').length,0);
s=make('Worker payload to send.');
transported=0;
const receipt=await fillPlannerComposer({page:s.page,conversationId:'c-exact',text:'Worker payload to send.',transport:async()=>{transported++;return {ok:true};}});
assert.equal(receipt.ok,true);
assert.equal(transported,1);
assert.equal(s.state.calls.filter(c=>c[0]==='insertText').length,0);
assert.equal(s.state.calls.filter(c=>c[0]==='press').length,0);
console.log('fill draft classification passed');"""
        self.assertIn("fill draft classification passed", self.run_node(script))

    def test_script_click_requires_absence_proof(self):
        script = r"""import assert from 'node:assert/strict';
import {clickPlannerSendButton} from './chatgpt_composer.mjs';
const make=(recheckResult)=>{
  const calls=[];
  const send={
    scrollIntoViewIfNeeded:async()=>{},
    isVisible:async()=>true,isEnabled:async()=>true,
    click:async(opts)=>{calls.push(['click',opts||{}]); throw Error('locator.click: Timeout 15000ms exceeded.');},
    evaluate:async()=>{calls.push(['evaluate']); return '';},
  };
  return {calls,send,composer:{evaluate:async()=>'original payload'},page:{bringToFront:async()=>{}},
          safeguards:{recheck:async()=>recheckResult}};
};
let s=make({ok:true});
const result=await clickPlannerSendButton(s.send,s.composer,s.page,'original payload',s.safeguards);
assert.deepEqual(result,{forced:true,scriptClick:true});
assert.deepEqual(s.calls.map(c=>c[0]),['click','click','evaluate']);
s=make({ok:false,reason:'already-submitted'});
await assert.rejects(clickPlannerSendButton(s.send,s.composer,s.page,'original payload',s.safeguards),'Timeout');
assert.deepEqual(s.calls.map(c=>c[0]),['click']);
// First proof passes (forced rung fires); second proof finds the bubble:
// the script rung must not fire — the first click may have landed.
const calls2=[]; let rechecks=0;
const send2={
  scrollIntoViewIfNeeded:async()=>{},
  isVisible:async()=>true,isEnabled:async()=>true,
  click:async(opts)=>{calls2.push(['click',opts||{}]); throw Error('locator.click: Timeout');},
  evaluate:async()=>{calls2.push(['evaluate']); return '';},
};
await assert.rejects(clickPlannerSendButton(send2,{evaluate:async()=>'original payload'},{bringToFront:async()=>{}},'original payload',{
  recheck:async()=>{rechecks++; return rechecks===1?{ok:true}:{ok:false,reason:'already-submitted'};}
}),'Timeout');
assert.deepEqual(calls2.map(c=>c[0]),['click','click']);
assert.equal(rechecks,2);
console.log('script click safeguard passed');"""
        self.assertIn("script click safeguard passed", self.run_node(script))

    def test_submit_path_wiring_is_ordered_and_evidenced(self):
        # send_chatgpt.js needs a live browser + chatgpt_dom and cannot run
        # here; this pins the wiring contract instead: normal submit performs
        # no page reload, full-text re-verify before click, evidence on
        # click failure.
        source = (ROOT / "send_chatgpt.js").read_text(encoding="utf8")
        focus_section = source.index("// Foreground path (default until background submission is live-verified)")
        submit_section = source[focus_section:source.index("const readiness = await plannerReadiness", focus_section)]
        assert "await page.reload(" not in submit_section, "normal submit must not reload the Planner page"
        assert "if (!background) {" in submit_section
        assert "await page.bringToFront()" in submit_section, "foreground stays the default path"
        assert "verifyComposerBeforeSend(composer, page, text" in source
        assert "describeSendEvidence({" in source
        assert "submissionAttempted = true" in source
        click = source.index("await clickPlannerSendButton(send, composer, page, text, {")
        verify = source.index("verifyComposerBeforeSend(composer, page, text")
        assert verify < click, "re-verification must precede the click"
        assert "selectPlannerTab(pageCandidates, url)" in source
        assert "selectionError.evidence = { tab_selection: selection.probed" in source
        # Click failure carries observed evidence to the outer handler.
        assert "failure.evidence = described.evidence" in source
        assert "error.evidence" in source
        print("submit wiring pinned")

    def test_background_clear_uses_range_without_keyboard_or_activation(self):
        script = r'''import assert from 'node:assert/strict';
import {clearComposerIfOurs} from './chatgpt_composer.mjs';
const calls=[];
let cleared=false;
const composer={evaluate:async (fn)=>{const s=String(fn);
  if(s.includes('execCommand')){cleared=true;return {supported:true,executed:true,empty:true};}
  return cleared ? '' : 'our payload';}};
const page={waitForTimeout:async()=>{},keyboard:{press:async()=>calls.push('key')},bringToFront:async()=>calls.push('front')};
assert.equal(await clearComposerIfOurs(composer,page,'our payload',{allowActivate:false}),true);
assert.deepEqual(calls,[]);
let state={cleared:false};
const failing={evaluate:async (fn)=>{const s=String(fn);
  if(s.includes('execCommand'))return {supported:true,executed:false,empty:false};
  return 'our payload';}};
assert.equal(await clearComposerIfOurs(failing,page,'our payload',{allowActivate:false}),false);
assert.deepEqual(calls,[],'no keyboard fallback in background');
console.log('background range clear passed');'''
        self.assertIn("background range clear passed", self.run_node(script))
    def test_background_range_guards_are_executable_and_scoped(self):
        script = r'''import assert from 'node:assert/strict';
import {clearComposerByRange} from './chatgpt_composer.mjs';
let captured = null;
const composer = { evaluate: async (fn, guard) => { captured = { fn, guard }; return null; } };
await clearComposerByRange(composer, { expectedText: 'original', conversationId: 'conv-1' });
assert.ok(captured, 'evaluate must be invoked');
const deletes = [];
const range = { selected: null, selectNodeContents(node) { this.selected = node; } };
globalThis.location = { href: 'https://chatgpt.com/c/conv-1' };
globalThis.window = { getSelection: () => ({ removed: 0, added: 0,
  removeAllRanges() { this.removed += 1; }, addRange() { this.added += 1; } }) };
globalThis.document = { createRange: () => range, execCommand: (cmd) => { deletes.push(cmd); return true; } };
// 1. A draft modified between attribution and deletion is preserved.
const modified = { innerText: 'original changed', textContent: 'original changed' };
let result = await captured.fn(modified, captured.guard);
assert.match(result.reason, /changed before deletion/);
assert.deepEqual(deletes, []);
// 2. Conversation identity is revalidated at mutation time.
globalThis.location = { href: 'https://chatgpt.com/c/other' };
const unchanged = { innerText: 'original', textContent: 'original' };
result = await captured.fn(unchanged, captured.guard);
assert.match(result.reason, /conversation identity changed/);
assert.deepEqual(deletes, []);
// 3. Selection is scoped to the intended composer element.
globalThis.location = { href: 'https://chatgpt.com/c/conv-1' };
result = await captured.fn(unchanged, captured.guard);
assert.equal(range.selected, unchanged);
assert.deepEqual(deletes, ['delete']);
console.log('range guards executable and scoped');'''
        self.assertIn("range guards executable and scoped", self.run_node(script))

    def test_background_clear_failure_prevents_refill_and_send(self):
        script = r'''import assert from 'node:assert/strict';
import {fillPlannerComposer} from './chatgpt_composer.mjs';
let sent = 0;
const composer = { count: async () => 1, waitFor: async () => {}, isEditable: async () => true,
  evaluate: async (fn) => { const s = String(fn);
    if (s.includes('execCommand')) return { supported: true, executed: false, empty: false };
    return 'our partial'; } };
const page = { locator: () => composer, waitForTimeout: async () => {},
  keyboard: { press: async () => {}, insertText: async () => {} } };
await assert.rejects(fillPlannerComposer({ page, conversationId: 'c-test', text: 'our partial plus more',
  allowActivate: false, transport: async () => { sent += 1; } }), /could not be cleared in background/);
assert.equal(sent, 0, 'no submission after a failed background clear');
console.log('failed clear blocks refill');'''
        self.assertIn("failed clear blocks refill", self.run_node(script))

    def test_planner_dom_detection_supports_legacy_and_current_structures(self):
        script = r'''import assert from 'node:assert/strict';
import {PLANNER_DOM, classifyPlannerTab, collectPlannerUserFacts, selectPlannerTab, userMessageRows} from './chatgpt_composer.mjs';
class Fixture {
  constructor(tag, attrs = {}, children = [], text = '') {
    this.tag = tag; this.attrs = attrs; this.children = children; this.text = text;
    for (const child of children) child.parent = this;
  }
  getAttribute(name) { return name in this.attrs ? this.attrs[name] : null; }
  remove() { if (this.parent) this.parent.children = this.parent.children.filter((child) => child !== this); }
  contains(other) { for (let node = other; node; node = node.parent) if (node === this) return true; return false; }
  get textContent() { return this.text + this.children.map((child) => child.textContent).join(''); }
  get innerText() { return this.textContent; }
  cloneNode() { return new Fixture(this.tag, {...this.attrs}, this.children.map((child) => child.cloneNode()), this.text); }
  *walk() { yield this; for (const child of this.children) yield* child.walk(); }
  matches(selector) { return selector.split(',').map((part) => part.trim()).some((part) => simple(this, part)); }
  querySelectorAll(selector) { return [...this.walk()].slice(1).filter((node) => node.matches(selector)); }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
  closest(selector) { for (let node = this; node; node = node.parent) if (node.matches(selector)) return node; return null; }
}
const simple = (node, selector) => {
  let rest = selector.trim();
  const tag = rest.match(/^([a-z]+)/);
  if (tag) { if (node.tag !== tag[1]) return false; rest = rest.slice(tag[1].length); }
  const idMatch = rest.match(/#([A-Za-z0-9_-]+)/);
  if (idMatch) {
    if (node.getAttribute('id') !== idMatch[1]) return false;
    rest = rest.replace(idMatch[0], '');
  }
  const classPattern = /\.([A-Za-z0-9_-]+)/g;
  let classMatch;
  while ((classMatch = classPattern.exec(rest))) {
    if (!String(node.getAttribute('class') || '').split(/\s+/).includes(classMatch[1])) return false;
  }
  rest = rest.replace(classPattern, '');
  const pattern = /\[([a-zA-Z0-9-]+)(?:(\*|\^|\$)?="([^"]*)")?\]/g;
  let match;
  while ((match = pattern.exec(rest))) {
    const value = node.getAttribute(match[1]);
    if (value === null) return false;
    if (match[3] !== undefined) {
      const op = match[2] || '=';
      const expected = match[3];
      if (op === '*' ? !value.includes(expected) : op === '^' ? !value.startsWith(expected)
        : op === '$' ? !value.endsWith(expected) : value !== expected) return false;
    }
  }
  return rest.replace(pattern, '').trim() === '';
};
const container = (id, children) => new Fixture('div', {'data-chatgpt-search-message-ids': id}, children);
const bubble = (text, children = []) => new Fixture('div', {'data-user-message-bubble': 'true'}, children, text);
const root = new Fixture('div', {}, [
  container('user-1', [new Fixture('div', {'data-conversation-role': 'user'}, [
    bubble('first user text', [new Fixture('button', {}, [], 'Copy')])])]),
  new Fixture('div', {'data-message-author-role': 'user'}, [], 'legacy user text'),
  // Nested wrapper + current bubble must be ONE message.
  new Fixture('div', {'data-message-author-role': 'user'}, [
    container('user-3', [bubble('nested user text')])]),
  // Duplicate elements of one message merge; unit key is never identity.
  container('user-4', [bubble('short'), bubble('the longer text')]),
  new Fixture('div', {'data-conversation-role': 'assistant'}, [], 'assistant text'),
  new Fixture('div', {'data-chatgpt-search-unit-key': 'unit-9'}, [], 'unit key only'),
]);
globalThis.document = {body: root, visibilityState: 'hidden',
  querySelectorAll: (selector) => [...root.walk()].filter((node) => node.matches(selector)),
  querySelector: (selector) => [...root.walk()].find((node) => node.matches(selector)) || null};
const facts = collectPlannerUserFacts(PLANNER_DOM);
assert.equal(facts.length, 5, 'nested wrappers must not count twice');
const rows = userMessageRows(facts);
assert.deepEqual(rows.map((row) => row.id), ['user-1', null, 'user-3', 'user-4']);
assert.equal(rows[0].identity_source, 'container:data-chatgpt-search-message-ids');
assert.equal(rows[0].text, 'first user text');
assert.equal(rows[1].identity_source, null, 'unit key must never become identity');
assert.equal(rows[3].duplicate_elements, 1);
assert.equal(rows[3].text, 'the longer text');
// A delivered watermark in the current DOM is a complete receipt row.
const delivered = userMessageRows([...facts, {text: '[Relay wm-1]\nbody',
  nodeIds: {}, descendantIds: [], containerIds: [{attribute: 'data-chatgpt-search-message-ids', value: 'user-9'}]}]);
assert.equal(delivered.find((row) => row.id === 'user-9').text, '[Relay wm-1]\nbody');
// Classification: hidden/foreground are equal; unknown is not 'unhealthy'.
const base = {readyState: 'complete', visibilityState: 'hidden', errorBanner: false,
  composer: true, messages: 0, appShell: true, login: false, rateLimited: false};
assert.equal(classifyPlannerTab(base).healthy, true);
assert.equal(classifyPlannerTab({...base, visibilityState: 'visible'}).healthy, true);
assert.equal(classifyPlannerTab({...base, composer: false, appShell: false}).hydration, 'unknown');
assert.equal(classifyPlannerTab({...base, composer: false, appShell: true}).hydration, 'unhydrated');
assert.equal(classifyPlannerTab({...base, login: true}).blocking, 'login');
// The account usage window is a load limit too, not a missing reply.
assert.equal(new RegExp(PLANNER_DOM.rateLimitPattern, 'i').test("You're out of usage until 10:29 PM"), true);
assert.equal(classifyPlannerTab({...base, errorBanner: true}).blocking, 'error');
assert.equal(classifyPlannerTab({...base, rateLimited: true}).blocking, 'rate_limited');
assert.equal(classifyPlannerTab({...base, readyState: 'loading'}).healthy, false);
// Recognized turns with a temporarily missing composer: hydrated, not broken.
const turnOnly = {...base, composer: false, messages: 4};
assert.equal(classifyPlannerTab(turnOnly).hydration, 'hydrated');
assert.equal(classifyPlannerTab(turnOnly).healthy, true);
// Positive hydration never overrides auth, error or rate-limit evidence.
assert.equal(classifyPlannerTab({...base, messages: 4, login: true}).healthy, false);
assert.equal(classifyPlannerTab({...base, messages: 4, errorBanner: true}).healthy, false);
assert.equal(classifyPlannerTab({...base, messages: 4, rateLimited: true}).healthy, false);
// Unknown structure is distinct from unhealthy and triggers no recovery.
assert.equal(classifyPlannerTab({...base, composer: false, appShell: false}).healthy, false);
// Selection uses current-mode evidence even when legacy counts are zero.
const id = '6b27b110-4eec-83ec-9863-d943f3891217';
const saved = `https://chatgpt.com/g/g-p-1-project/c/${id}`;
const make = (factsForPage) => ({url: () => saved, evaluate: async () => factsForPage});
let result = await selectPlannerTab([make({...base, composer: false, messages: 0,
  currentMessages: 3, legacyMessages: 0})], saved);
assert.ok(result.page, result.reason);
result = await selectPlannerTab([make({...base, messages: 2})], saved);
assert.ok(result.page, result.reason);
result = await selectPlannerTab([make({...base, composer: false, messages: 0, appShell: false})], saved);
assert.equal(result.page, null);
assert.match(result.reason, /not recognized/);
assert.doesNotMatch(result.reason, /No healthy/);
result = await selectPlannerTab([make({...base, login: true})], saved);
assert.equal(result.page, null);
assert.match(result.reason, /login/);
console.log('planner dom detection passed');'''
        self.assertIn("planner dom detection passed", self.run_node(script))

    def test_generated_runtime_adapter_snapshot_uses_current_dom(self):
        from relayx_dashboard import _prepare_runtime
        with tempfile.TemporaryDirectory() as tmp:
            runtime = Path(tmp)
            # The DOM snapshot is pure JS; skip the network dependency install.
            (runtime / "node_modules" / "playwright").mkdir(parents=True)
            _prepare_runtime(runtime)
            script = r'''import assert from 'node:assert/strict';
import {conversationIdFromUrl, exactConversationMatch, grabSnapshot} from './adapters/chatgpt_dom.js';
assert.equal(conversationIdFromUrl('https://chatgpt.com/c/abc-1'), 'abc-1');
assert.equal(exactConversationMatch('https://chatgpt.com/c/abc-1', 'abc-1'), true);
const roleNode = {getAttribute: (name) => name === 'data-conversation-role' ? 'assistant' : null};
const container = {getAttribute: (name) => name === 'data-chatgpt-search-message-ids' ? 'user-1' : null};
const makeNode = ({attrs = {}, text = '', closest = null, contains = () => false}) => ({
  getAttribute: (name) => attrs[name] ?? null,
  hasAttribute: (name) => name in attrs,
  querySelector: (selector) => selector.includes('data-conversation-role') ? roleNode : null,
  closest: (selector) => selector.includes('data-chatgpt-search-message-ids') ? closest : null,
  contains,
  cloneNode: () => ({style: {}, querySelectorAll: () => [], innerText: text, textContent: text, remove() {}}),
  compareDocumentPosition: () => 4,
  parentElement: null,
});
const assistant1 = makeNode({attrs: {'data-chatgpt-search-message-ids': 'asst-1'}, text: 'assistant one'});
const assistant2 = makeNode({attrs: {'data-chatgpt-search-message-ids': 'asst-2'}, text: 'assistant two'});
const userInner = makeNode({text: 'first user text', closest: container});
const userOuter = makeNode({text: 'first user text', closest: container,
  contains: (other) => other === userInner});
globalThis.Node = {DOCUMENT_POSITION_FOLLOWING: 4};
globalThis.document = {
  body: {appendChild() {}},
  querySelectorAll: (selector) => {
    if (selector === '[data-content-search-unit-key*="assistant"]') return [assistant1, assistant2];
    if (selector.includes('data-user-message-bubble')) return [userOuter, userInner];
    return [];
  },
};
const snapshot = grabSnapshot();
assert.equal(snapshot.selector_used, 'data-content-search-unit-key:data-conversation-role');
assert.deepEqual(snapshot.all_turns.map((turn) => turn.id), ['asst-1', 'asst-2']);
assert.equal(snapshot.user_node_count, 1, 'nested user wrapper counted once');
assert.deepEqual(snapshot.user_turns.map((turn) => turn.id), ['user-1']);
assert.equal(snapshot.user_turns[0].text, 'first user text');
assert.equal(snapshot.latest_user_identifier, 'user-1');
assert.equal(snapshot.latest_message_is_assistant, true);
assert.equal(snapshot.streaming, false);
console.log('generated adapter dom passed');'''
            result = subprocess.run(["node", "--input-type=module", "-e", script],
                                    cwd=runtime, capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
            self.assertIn("generated adapter dom passed", result.stdout)

    def test_message_identity_conflicts_stay_unconfirmed(self):
        script = r'''import assert from 'node:assert/strict';
import {resolveUserMessageId, userMessageRows} from './chatgpt_composer.mjs';
const fact = (text, nodeIds = {}, descendantIds = [], containerIds = []) =>
  ({text, nodeIds, descendantIds, containerIds});
// A container holding several ids never yields positional identity.
let identity = resolveUserMessageId(fact('x', {}, [],
  [{attribute: 'data-chatgpt-search-message-ids', value: 'id-1 id-2'}]));
assert.equal(identity.id, null);
assert.equal(identity.ambiguous, true);
assert.deepEqual(identity.candidate_ids, ['id-1', 'id-2']);
// Conflicting node / descendant / container ids are ambiguous, not priority-picked.
identity = resolveUserMessageId(fact('x', {'data-message-id': 'node-1'},
  [{attribute: 'data-dil-message-id', value: 'desc-1'}],
  [{attribute: 'data-chatgpt-search-message-ids', value: 'cont-1'}]));
assert.equal(identity.id, null);
assert.equal(identity.ambiguous, true);
// Agreeing sources are one identity.
identity = resolveUserMessageId(fact('x', {'data-message-id': 'same-1'},
  [{attribute: 'data-dil-message-id', value: 'same-1'}],
  [{attribute: 'data-chatgpt-search-message-ids', value: 'same-1'}]));
assert.equal(identity.id, 'same-1');
// Nested wrappers exposing the same id merge into one row.
let rows = userMessageRows([
  fact('a', {}, [], [{attribute: 'data-chatgpt-search-message-ids', value: 'dup-1'}]),
  fact('longer text', {}, [], [{attribute: 'data-chatgpt-search-message-ids', value: 'dup-1'}])]);
assert.equal(rows.length, 1);
assert.equal(rows[0].duplicate_elements, 1);
assert.equal(rows[0].text, 'longer text');
// Two different messages with identical text keep distinct identities.
rows = userMessageRows([
  fact('same text', {}, [], [{attribute: 'data-chatgpt-search-message-ids', value: 'm-1'}]),
  fact('same text', {}, [], [{attribute: 'data-chatgpt-search-message-ids', value: 'm-2'}])]);
assert.deepEqual(rows.map((row) => row.id), ['m-1', 'm-2']);
// Missing identity stays explicit; nothing is manufactured from text.
rows = userMessageRows([fact('orphan text')]);
assert.equal(rows[0].id, null);
assert.equal(rows[0].identity_source, null);
// Ambiguous identity is surfaced, never confirmed.
rows = userMessageRows([fact('x', {}, [],
  [{attribute: 'data-chatgpt-search-message-ids', value: 'a b'}])]);
assert.equal(rows[0].id, null);
assert.equal(rows[0].identity_ambiguous, true);
// Remounting in another DOM position does not change identity.
const before = userMessageRows([
  fact('one', {}, [], [{attribute: 'data-chatgpt-search-message-ids', value: 'first'}]),
  fact('two', {}, [], [{attribute: 'data-chatgpt-search-message-ids', value: 'second'}])]);
const after = userMessageRows([
  fact('two', {}, [], [{attribute: 'data-chatgpt-search-message-ids', value: 'second'}]),
  fact('one', {}, [], [{attribute: 'data-chatgpt-search-message-ids', value: 'first'}])]);
assert.deepEqual(before.map((row) => [row.id, row.text]).sort(),
  after.map((row) => [row.id, row.text]).sort());
console.log('message identity safety passed');'''
        self.assertIn("message identity safety passed", self.run_node(script))

    def test_submission_requires_editable_composer_even_when_page_is_hydrated(self):
        script = r'''import assert from 'node:assert/strict';
import {resolvePlannerComposer} from './chatgpt_composer.mjs';
const makeComposer = (count, editable) => ({
  count: async () => count,
  nth: () => ({isVisible: async () => false}),
  waitFor: async () => {},
  isVisible: async () => true,
  isEditable: async () => editable,
});
// Hydrated page, but zero or ambiguous composer: no submission.
for (const count of [0, 2]) {
  const page = {locator: () => makeComposer(count, true)};
  await assert.rejects(resolvePlannerComposer(page, 'c-test'), /Expected one composer/);
}
// Exactly one composer that is not editable: no submission.
const notEditable = {locator: () => makeComposer(1, false)};
await assert.rejects(resolvePlannerComposer(notEditable, 'c-test'), /not editable/);
// Healthy empty conversation with one editable composer remains usable.
const usable = {locator: () => makeComposer(1, true), waitForTimeout: async () => {}};
await resolvePlannerComposer(usable, 'c-test');
console.log('composer send readiness passed');'''
        self.assertIn("composer send readiness passed", self.run_node(script))

    def test_user_message_observer_targets_watermark_and_cleans_up(self):
        script = r'''import assert from 'node:assert/strict';
import {beginUserMessageObservation, readUserMessageObservation} from './chatgpt_composer.mjs';
const bubbles = [];
const observers = [];
globalThis.window = {};
globalThis.document = {body: {}, visibilityState: 'hidden',
  querySelectorAll: (selector) => selector.includes('data-user-message-bubble') ? bubbles : []};
globalThis.MutationObserver = class {
  constructor(callback) { this.callback = callback; observers.push(this); }
  observe() {}
  disconnect() { this.disconnected = true; }
};
const node = (containerId, initial) => {
  const instance = {
    _text: initial,
    closest: (selector) => selector === '[data-chatgpt-search-message-ids]'
      ? {getAttribute: (name) => name === 'data-chatgpt-search-message-ids' ? containerId : null}
      : null,
    getAttribute: () => null,
    querySelector: () => null,
    contains: (other) => other === instance,
    get textContent() { return instance._text; },
  };
  return instance;
};
const page = {evaluate: async (fn, arg) => fn(arg)};
bubbles.push(node('old-1', 'previous'));
const attached = await beginUserMessageObservation(page, '[Relay wm-1]');
assert.equal(attached.attached, true);
assert.equal(attached.baseline_size, 1);
assert.equal(window.__relayxReceiptObservation.expected, '[Relay wm-1]');
const fresh = node('new-1', '');
const unrelated = node('new-2', 'not ours');
bubbles.push(fresh, unrelated);
observers.at(-1).callback();
fresh._text = '[Relay wm-1]\nbody';
observers.at(-1).callback();
observers.at(-1).callback();
const read = await readUserMessageObservation(page, 50);
assert.equal(read.available, true);
assert.deepEqual(read.rows.map((row) => row.id).sort(), ['new-1', 'new-2']);
const matched = read.rows.find((row) => row.id === 'new-1');
assert.equal(matched.text, '[Relay wm-1]\nbody');
assert.equal(matched.identity_source, 'container:data-chatgpt-search-message-ids');
assert.equal(matched.duplicate_elements, 0);
assert.equal(window.__relayxReceiptObservation, undefined);
assert.equal(observers.at(-1).disconnected, true);
// A second attach captures a fresh baseline instead of reusing the first.
const second = await beginUserMessageObservation(page, '[Relay wm-2]');
assert.equal(second.baseline_size, 3);
// Duplicate elements of ONE message merge into one row, keeping full text.
bubbles.push(node('dup-1', 'short'), node('dup-1', 'the longer text'));
observers.at(-1).callback();
const merged = await readUserMessageObservation(page, 5);
assert.equal(merged.rows.filter((row) => row.id === 'dup-1').length, 1);
assert.equal(merged.rows.find((row) => row.id === 'dup-1').duplicate_elements, 1);
assert.equal(merged.rows.find((row) => row.id === 'dup-1').text, 'the longer text');
// An unrelated bubble alone never ends the window early.
const lonely = await beginUserMessageObservation(page, '[Relay wm-3]');
assert.equal(lonely.attached, true);
bubbles.push(node('new-3', 'not ours either'));
observers.at(-1).callback();
const started = Date.now();
const waited = await readUserMessageObservation(page, 120);
assert.ok(Date.now() - started >= 120, 'observation ended before the bounded window');
assert.deepEqual(waited.rows.map((row) => row.id), ['new-3']);
// A dead page is an unavailable tab, not a swallowed rejection.
const failing = {evaluate: async () => { throw new Error('Target page has been closed'); }};
const failed = await readUserMessageObservation(failing, 5);
assert.equal(failed.available, false);
assert.equal(failed.tab_unavailable, true);
console.log('observer harness passed');'''
        self.assertIn("observer harness passed", self.run_node(script))


if __name__ == "__main__": unittest.main()
