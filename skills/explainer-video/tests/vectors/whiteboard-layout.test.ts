import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import {buildBoard, type Ctx} from '../../src/whiteboard/layouts';
import {resolveLayout, whiteboardBlockers} from '../../src/whiteboard/eligible';
import {GOCHI_RANGES, WHITEBOARD_DRAWN_TYPES, unsupportedGlyph} from '../../src/whiteboard/glyphs';
import {ScriptSchema} from '../../src/schema';
import {BOARD_TAG_EDGE, BOARD_TAG_GAP, BOARD_TAG_MAX_W} from '../../src/speaker-tag-geom';
import type {Visual} from '../../src/types';

/**
 * The whiteboard layouts compute geometry from item counts and measured text widths. Build each one with worst-case
 * content (max item counts, long labels) and assert nothing is placed off the 1920x1080 frame. Node has no canvas, so
 * measure() uses its length-based estimate: this checks the layout arithmetic, not font metrics.
 */
const narration = 'plan first mirror traffic compare results shift slowly then retire the old monolith completely and safely';
const words = narration.split(' ').map((w, i) => ({w, start: 0.3 + i * 0.35, end: 0.6 + i * 0.35}));
const ctx: Ctx = {narration, leadFrames: 11, durationSec: 12, frames: 11 + 360 + 16, words, revealSec: undefined, sentences: undefined};

// Columns this tall cannot be drawn legibly; the layout must hand them back (null) so the normal view draws them.
const tooTall: Visual = {type: 'compare', heading: 'Too tall', columns: [1, 2, 3, 4].map((i) => ({title: `T${i}`, tag: 'tag', items: Array.from({length: 12}, () => 'A line of text that wraps')}))} as Visual;
assert.equal(buildBoard(tooTall, ctx, 1), null, 'compare columns that cannot fit fall back to the normal view');

const long = 'a deliberately long label that keeps going and going';
const cases: Visual[] = [
  {type: 'title', kicker: 'Architecture deep dive', headline: 'Migrating a monolithic billing platform to microservices', sub: 'A careful plan for zero downtime and safe rollbacks and more'},
  {type: 'title', kicker: 'K', headline: 'Short', sub: 'S'},
  {type: 'flow', heading: long, nodes: [1, 2, 3, 4, 5].map((i) => ({label: `Node ${i} ${long}`, sub: `${long} ${long}`}))},
  {type: 'flow', heading: 'One', nodes: [{label: 'Solo'}, {label: 'Duo', sub: 'x'}]},
  {type: 'bullets', heading: 'Eight', items: [1, 2, 3, 4, 5, 6, 7, 8].map((i) => `Bullet ${i}: ${long} ${long}`)},
  {type: 'bullets', heading: 'One', items: ['Just one']},
  {type: 'steps', heading: 'Six', items: [1, 2, 3, 4, 5, 6].map((i) => `Step ${i}: ${long} ${long}`)},
  {type: 'steps', heading: 'Active', active: 1, items: ['a', 'b', 'c']},
  {type: 'fanout', heading: 'Four', source: {label: long}, targets: [1, 2, 3, 4].map((i) => ({label: `Target ${i} ${long}`, sub: `${long} ${long}`}))},
  {type: 'compare', heading: 'Four', columns: [1, 2, 3, 4].map((i) => ({title: `Option ${i} ${long}`, tag: long, items: ['Independent scaling and releases', long, 'Needs strong observability']}))},
  {type: 'compare', heading: 'Two', columns: [1, 2].map((i) => ({title: `T${i}`, tag: 'tag', items: ['one', 'two']}))},
  {type: 'callout', heading: long + long, big: 'Plan first, mirror traffic, compare results, shift slowly', text: long + ' ' + long + ' ' + long + ' ' + long},
  {type: 'callout', heading: 'H', big: 'One big sentence with no commas at all that wraps onto several lines of the board', text: 'Detail.', tone: 'warn'},
  {type: 'duo', question: 'Should we put the login service in front of every single request in the whole system?', quote: 'One missed check is a breach, and a breach costs far more than a few ms.'},
  {type: 'duo', question: 'Short?'},
  {type: 'duo', question: 'word '.repeat(4000), quote: 'y'.repeat(20000)},
  {type: 'notes', heading: long, items: [1, 2, 3, 4, 5, 6, 7, 8].map((i) => ({text: `Note ${i}: ${long} ${long}`, by: i % 2 ? 'a' : 'b'}))},
  {type: 'notes', heading: 'One', items: [{text: 'Just one'}]},
  {type: 'notes', heading: 'x'.repeat(20000), items: [{text: 'word '.repeat(4000), by: 'a'}, {text: 'y'.repeat(20000)}]},
  {type: 'stance', question: long + long, entries: [1, 2, 3, 4, 5, 6, 7, 8].map((i) => ({by: i % 2 ? 'a' : 'b', text: `Entry ${i}: ${long} ${long}`, kind: i === 2 ? 'disagree' : i === 8 ? 'resolve' : 'claim', ...(i === 2 ? {ref: 0} : i === 8 ? {ref: 1} : {})}))},
  {type: 'stance', question: 'Short?', entries: [{by: 'a', text: 'Just one', kind: 'claim'}]},
  {type: 'stance', question: 'x'.repeat(20000), entries: [{by: 'a', text: 'word '.repeat(4000), kind: 'claim'}, {by: 'b', text: 'y'.repeat(20000), kind: 'disagree', ref: 0}]},
  // no length cap in the schema: huge strings must neither hang nor leave the frame
  {type: 'flow', heading: 'x'.repeat(20000), nodes: [{label: 'word '.repeat(4000), sub: 'word '.repeat(4000)}, {label: 'y'.repeat(20000)}]},
  {type: 'callout', heading: 'x'.repeat(20000), big: 'word '.repeat(4000), text: 'word '.repeat(4000)},
  {type: 'steps', heading: 'S', items: ['word '.repeat(4000), 'z'.repeat(20000)]},
  // multi-megabyte strings (security review): measuring work is bounded, not proportional to the input
  {type: 'compare', heading: 'Huge', columns: [1, 2].map(() => ({title: 't', tag: 'g', items: ['w '.repeat(2_500_000)]}))},
] as Visual[];

const t0 = Date.now();
for (const [n, v] of cases.entries()) {
  const items = buildBoard(v, ctx, n + 1);
  assert.ok(items && items.length > 0, `${v.type} #${n}: builds items`);
  for (const it of items!) {
    if (it.kind === 'text') {
      assert.ok(it.x >= -10 && it.x + it.width <= 1930, `${v.type} #${n}: text "${it.str}" x ${it.x.toFixed(0)}..${(it.x + it.width).toFixed(0)} is off the frame`);
      assert.ok(it.y >= 0 && it.y <= 1010, `${v.type} #${n}: text "${it.str}" y ${it.y.toFixed(0)} is off the content area`);
    } else {
      for (const [x, y] of it.pts) assert.ok(x >= -30 && x <= 1950 && y >= -30 && y <= 1110, `${v.type} #${n}: stroke point ${x.toFixed(0)},${y.toFixed(0)} is off the frame`);
    }
    assert.ok(Number.isFinite(it.t0) && it.dur > 0, `${v.type} #${n}: finite timing`);
    assert.ok(it.t0 + it.dur <= ctx.frames - 14 + 1e-9, `${v.type} #${n}: item still drawing at ${it.t0 + it.dur}, after the wipe starts (${ctx.frames - 14})`);
  }
}

// Dialogue videos: the speaker tag sits at the top end edge, at most BOARD_TAG_MAX_W wide, so the tag's left edge is never left of
// 1810 - BOARD_TAG_MAX_W. Whatever heading a script writes (the schema has no length cap), the heading line and its underline must
// end BOARD_TAG_GAP short of that, in the worst case (the longest heading, and a short one).
{
  const people = [{id: 'a', name: 'Dana', role: 'Principal Security Engineer', index: 0}, {id: 'b', name: 'Omar', role: 'Platform Lead', index: 1}];
  const sctx: Ctx = {...ctx, speakers: people, speaker: 'a'};
  const tagLeft = 1920 - BOARD_TAG_EDGE - BOARD_TAG_MAX_W, limit = tagLeft - BOARD_TAG_GAP;
  const heads = ['x'.repeat(20000), 'W'.repeat(300), 'word '.repeat(4000), 'Where the check happens', 'A'];
  const withHeading = (h: string): Visual[] => [
    {type: 'flow', heading: h, nodes: [{label: 'a'}, {label: 'b'}]},
    {type: 'steps', heading: h, items: ['a', 'b']},
    {type: 'bullets', heading: h, items: ['a', 'b']},
    {type: 'fanout', heading: h, source: {label: 's'}, targets: [{label: 'a', sub: 'x'}, {label: 'b', sub: 'y'}]},
    {type: 'compare', heading: h, columns: [1, 2].map((i) => ({title: `T${i}`, tag: 'g', items: ['one', 'two']}))},
    {type: 'notes', heading: h, items: [{text: 'one', by: 'a'}, {text: 'two', by: 'b'}]},
    {type: 'stance', question: h, entries: [{by: 'a', text: 'one', kind: 'claim'}, {by: 'b', text: 'two', kind: 'disagree', ref: 0}]},
  ] as Visual[];
  let checked = 0;
  for (const h of heads) for (const v of withHeading(h)) {
    const items = buildBoard(v, sctx, 3);
    assert.ok(items && items.length > 0, `${v.type}: builds with speakers`);
    for (const it of items!) {
      // the heading band: everything drawn above the first content row (stance heads its columns from y 222)
      if (it.kind === 'text') { if (it.y <= 180) { assert.ok(it.x + it.width <= limit + 1e-6, `${v.type} heading "${it.str.slice(0, 20)}" ends at ${(it.x + it.width).toFixed(0)}, past ${limit}`); checked++; } }
      else if (it.pts.every(([, y]) => y <= 205)) for (const [x] of it.pts) { assert.ok(x <= limit + 12, `${v.type} heading stroke reaches x ${x.toFixed(0)}, past ${limit}`); checked++; }
    }
  }
  assert.ok(checked > 100, 'the heading band was checked');
  // and without speakers a heading keeps its full width (nothing changes for non-dialogue videos)
  const wide = buildBoard({type: 'flow', heading: 'x'.repeat(20000), nodes: [{label: 'a'}, {label: 'b'}]} as Visual, ctx, 3)!;
  assert.ok(Math.max(...wide.filter((it) => it.kind === 'text' && it.y <= 180).map((it) => (it as {x: number; width: number}).x + (it as {width: number}).width)) > limit + 100, 'no speakers: the heading is not capped');
}

// A very short scene squeezes the late items instead of cutting them off.
{
  const short: Ctx = {...ctx, durationSec: 1.2, frames: 11 + 36 + 16};
  const items = buildBoard(cases[2], short, 1)!;
  assert.ok(items.every((it) => it.t0 + it.dur <= short.frames - 14 && it.dur >= 4), 'short scene: every item finishes before the wipe');
}

// Every hand-drawn type is in WHITEBOARD_DRAWN_TYPES (and the list names nothing buildBoard cannot draw).
for (const type of WHITEBOARD_DRAWN_TYPES) assert.ok(cases.some((v) => v.type === type), `no layout test case for "${type}"`);
for (const v of cases) if (v.type !== 'compare' || v.columns.length < 4) assert.ok(WHITEBOARD_DRAWN_TYPES.includes(v.type), `${v.type} is drawn but not in WHITEBOARD_DRAWN_TYPES`);

// GOCHI_RANGES must be exactly what the bundled font can draw (read its cmap).
{
  const d = fs.readFileSync(path.resolve(process.cwd(), 'src/fonts/GochiHand-Regular.ttf'));
  const tables = new Map<string, number>();
  for (let i = 0; i < d.readUInt16BE(4); i++) tables.set(d.toString('latin1', 12 + 16 * i, 16 + 16 * i), d.readUInt32BE(20 + 16 * i));
  const cmap = tables.get('cmap')!;
  let covered: Set<number> | null = null;
  for (let i = 0; i < d.readUInt16BE(cmap + 2); i++) {
    const pid = d.readUInt16BE(cmap + 4 + 8 * i), eid = d.readUInt16BE(cmap + 6 + 8 * i), off = cmap + d.readUInt32BE(cmap + 8 + 8 * i);
    if (d.readUInt16BE(off) !== 4 || !((pid === 3 && eid === 1) || pid === 0)) continue;
    const segs = d.readUInt16BE(off + 6) / 2;
    covered = new Set();
    for (let k = 0; k < segs; k++) {
      const end = d.readUInt16BE(off + 14 + 2 * k), start = d.readUInt16BE(off + 16 + segs * 2 + 2 * k);
      if (start !== 0xffff) for (let cp = start; cp <= end; cp++) covered.add(cp);
    }
    break;
  }
  assert.ok(covered && covered.size > 100, 'could not read the font cmap');
  const listed = new Set<number>();
  for (const [lo, hi] of GOCHI_RANGES) for (let cp = lo; cp <= hi; cp++) listed.add(cp);
  for (const cp of listed) assert.ok(covered!.has(cp), `GOCHI_RANGES lists U+${cp.toString(16)} but the font has no glyph for it`);
  for (const cp of covered!) assert.ok(listed.has(cp), `the font has U+${cp.toString(16)} but GOCHI_RANGES does not list it`);
}
assert.equal(unsupportedGlyph('Plain text, "quotes" \u2013 caf\u00e9 \u20ac5\nnext line'), null);
assert.equal(unsupportedGlyph('A \u2192 B'), '\u2192');
assert.equal(unsupportedGlyph('done \u2713'), '\u2713');

// Validation: the script schema rejects what the board cannot draw.
{
  const base = (over: Record<string, unknown> = {}, scene: Record<string, unknown> = {}) => ({
    title: 'T', layout: 'whiteboard',
    scenes: [{id: 's01', narration: 'Hello there.', visual: {type: 'title', kicker: 'K', headline: 'H', sub: 'S'}, ...scene}],
    ...over,
  });
  const msgs = (x: unknown) => { const r = ScriptSchema.safeParse(x); return r.success ? [] : r.error.issues.map((i) => i.message); };
  assert.deepEqual(msgs(base()), [], 'a plain whiteboard script is valid');
  assert.deepEqual(msgs(base({theme: 'paper'})), [], 'paper is accepted');
  assert.ok(msgs(base({}, {narration: 'Go \u2192 there.'})).some((m) => m.includes('cannot draw')), 'arrow in narration is rejected');
  assert.ok(msgs(base({}, {visual: {type: 'title', kicker: 'K', headline: 'Done \u2713', sub: 'S'}})).some((m) => m.includes('cannot draw')), 'check mark in a drawn visual is rejected');
  // a fallback type keeps its normal fonts, so its own text is not checked (only the narration is)
  assert.deepEqual(msgs(base({}, {visual: {type: 'table', heading: 'H', headers: ['A', 'B'], rows: [['\u2192', '\u2713']]}})), []);
  assert.ok(!msgs({...base(), layout: undefined, scenes: [{id: 's01', narration: 'Go \u2192 there.', visual: {type: 'title', kicker: 'K', headline: 'H', sub: 'S'}}]}).some((m) => m.includes('cannot draw')), 'slides are unaffected by glyphs');
  assert.ok(msgs(base({language: 'ar'})).some((m) => m.includes('English only')), 'explicit whiteboard + Arabic is rejected');
  assert.deepEqual(msgs({...base(), layout: 'slides', language: 'ar'}).filter((m) => m.includes('English only')), [], 'slides is always allowed');
}

// Layout resolution: `slides` (with `cel-sky`) is the default when `layout` is absent; `whiteboard` is opt-in.
{
  const sc = (over: Record<string, unknown> = {}) => ({narration: 'Hello there.', visual: {type: 'table'}, ...over});
  const v = (over: Record<string, unknown> = {}, scenes = [sc()]) => ({language: 'en', scenes, ...over});
  assert.equal(resolveLayout(v()), 'slides', 'default is slides');
  assert.equal(resolveLayout(v({theme: 'paper'})), 'slides', 'paper theme without layout stays slides');
  assert.equal(resolveLayout(v(), 'slides'), 'slides', 'explicit slides wins');
  assert.equal(resolveLayout(v(), 'whiteboard'), 'whiteboard', 'explicit whiteboard wins');
  assert.equal(resolveLayout(v({language: 'ar'})), 'slides');
  assert.equal(resolveLayout(v({}, [sc({chapter: 'Part'})])), 'slides');
  assert.equal(resolveLayout(v({}, [sc({continues: true})])), 'slides');
  assert.equal(resolveLayout(v({}, [sc({narration: 'Go \u2192 there.'})])), 'slides');
  assert.equal(whiteboardBlockers(v({language: 'ar'}))[0].kind, 'setup');
  assert.equal(whiteboardBlockers(v({}, [sc({narration: 'Go \u2192 there.'})]))[0].kind, 'glyph');
  assert.equal(resolveLayout({scenes: [sc()]}), 'slides', 'older data files without language default to slides');
}

// No content from any example script may be baked into the layouts (emphasis must come from the narration).
const code = fs.readFileSync(path.resolve(process.cwd(), 'src/whiteboard/layouts.ts'), 'utf8');
for (const word of ['gateway', 'Everything', "'request'"]) assert.ok(!code.includes(word), `layouts.ts must not hard-code "${word}"`);

assert.ok(Date.now() - t0 < 5000, `layouts must stay fast on huge input (${Date.now() - t0} ms)`);
console.log(`whiteboard layout tests ok (${cases.length} cases)`);
