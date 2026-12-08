import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import {computeFrameSchedule, sceneActiveIntervals, sceneLayout} from '../../src/frame-schedule';
import constants from '../../src/constants.json';
import type {Scene, VideoData} from '../../src/types';

// 1. Purity check: frame-schedule.ts must not import react or remotion.
const src = fs.readFileSync(path.resolve(process.cwd(), 'src/frame-schedule.ts'), 'utf8');
assert.ok(!/from\s+['"](react|remotion|@remotion)/.test(src), 'frame-schedule.ts must remain pure');

const makeScene = (id: string, visual: Scene['visual'], overrides: Partial<Scene> = {}): Scene => ({
  id,
  narration: 'First sentence here. Second sentence follows.',
  visual,
  audio: `audio/test/${id}.wav`,
  durationSec: 4.0,
  frames: 150,
  leadFrames: 11,
  ...overrides,
});

// 2b. The whiteboard layout is never deduplicated: stroke timing needs browser text measurement, so no frame is provably static.
{
  const video: VideoData = {
    id: 'vwb',
    title: 'WB',
    fps: 30,
    totalFrames: 150,
    layout: 'whiteboard',
    scenes: [makeScene('s01', {type: 'title', kicker: 'K', headline: 'H', sub: 'S'})],
  };
  const sched = computeFrameSchedule(video);
  assert.equal(sched.uniqueFrames, 150);
  assert.ok(sched.runs.every((r) => r.count === 1));
}

// 2c. No `layout` in the data defaults to slides (deduplicated); explicit `whiteboard` disables dedup.
{
  const base = {id: 'va', title: 'A', fps: 30, totalFrames: 150, scenes: [makeScene('s01', {type: 'title', kicker: 'K', headline: 'H', sub: 'S'})]};
  assert.ok(computeFrameSchedule(base as VideoData).uniqueFrames < 150, 'default layout = slides = dedups static holds');
  assert.ok(computeFrameSchedule({...base, layout: 'slides'} as VideoData).uniqueFrames < 150, 'explicit slides dedups static holds');
  assert.equal(computeFrameSchedule({...base, layout: 'whiteboard'} as VideoData).uniqueFrames, 150, 'explicit whiteboard renders every frame');
  assert.ok(computeFrameSchedule({...base, language: 'ar', dir: 'rtl'} as VideoData).uniqueFrames < 150, 'Arabic is slides');
}

// 3. Continuous 2D types (graph, sequence, animated mermaid) keep all frames active.
for (const visual of [
  {type: 'graph', heading: 'G', nodes: [{id: 'a', label: 'A'}, {id: 'b', label: 'B'}], edges: [{from: 'a', to: 'b'}]},
  {type: 'sequence', heading: 'Q', participants: [{id: 'a', label: 'A'}, {id: 'b', label: 'B'}], messages: [{from: 'a', to: 'b', label: 'hi'}]},
  {type: 'mermaid', heading: 'M', code: 'flowchart LR\nA-->B', build: true},
] as Scene['visual'][]) {
  const res = sceneActiveIntervals(makeScene('s', visual), false, false);
  assert.equal(res, 'continuous', `${visual.type} should be continuous`);
}

// 4. Discrete 2D types produce compact intervals and exact schedule sums.
{
  const scenes: Scene[] = [
    makeScene('s01', {type: 'title', kicker: 'K', headline: 'H', sub: 'S'}, {chapter: 'Part 1'}),
    makeScene('s02', {type: 'bullets', heading: 'B', items: ['One', 'Two', 'Three']}),
    makeScene('s03', {type: 'code', heading: 'C', language: 'ts', code: 'const x = 1;', highlights: [{lines: '1', label: 'x'}]}),
    makeScene('s04', {type: 'equation', heading: 'E', equations: [{latex: 'x + y'}], terms: [{id: 'x', label: 'x', gloss: 'var'}]}),
    makeScene('s05', {type: 'mermaid', heading: 'M', code: 'flowchart LR\nA-->B'}),
    makeScene('s06', {
      type: 'array-algo',
      heading: 'A',
      steps: [
        {label: 'Init', items: [{id: 'x', value: 1}, {id: 'y', value: 2}]},
        {label: 'Swap', items: [{id: 'y', value: 2}, {id: 'x', value: 1}]},
      ],
    }),
    makeScene('s07', {
      type: 'graph-algo',
      heading: 'G',
      nodes: [{id: 'a', label: 'A'}, {id: 'b', label: 'B'}],
      edges: [{from: 'a', to: 'b'}],
      steps: [
        {label: 'Start', nodeStates: {a: 'active'}},
        {label: 'Visit', nodeStates: {a: 'sorted', b: 'active'}, edgeStates: {'a->b': 'active'}},
      ],
    }),
  ];
  // First scene chapter adds chapterFrames (45) - transitionFrames (10) = 35 frames.
  const totalFrames = 35 + scenes.reduce((a, s) => a + s.frames, 0);
  const sched = computeFrameSchedule({id: 'mix', title: 'Mix', fps: 30, totalFrames, scenes});
  const sum = sched.runs.reduce((a, r) => a + r.count, 0);
  assert.equal(sum, totalFrames);
  assert.equal(sched.uniqueFrames, sched.runs.length);
  assert.equal(sched.runs[0].frame, 0);
  for (let i = 1; i < sched.runs.length; i++) {
    assert.ok(sched.runs[i].frame > sched.runs[i - 1].frame);
  }
  // Chapter card + transitions [0..45] must all be active (count === 1).
  for (let f = 0; f <= 45; f++) {
    assert.equal(sched.runs[f].frame, f);
    assert.equal(sched.runs[f].count, 1);
  }
  assert.ok(sched.uniqueFrames < totalFrames * 0.5, `expected >50% savings, got ${sched.uniqueFrames}/${totalFrames}`);
}

// 5. Committed golden corpus data invariants and substantial savings on static-hold 2D videos.
const goldenDir = path.resolve(process.cwd(), 'tests/golden');
for (const [name, maxFrac] of [
  ['example', 0.45],
  ['incident', 0.45],
  ['code', 0.45],
  ['figure', 0.45],
  ['stat', 0.55],
  ['equation', 0.65],
  ['svg', 0.70],
  ['array-algo', 0.50],
  ['graph-algo', 0.55],
] as const) {
  // the dedup ratio is a property of the slide layout; the same data on the whiteboard is never deduplicated (case 2b)
  const data = {...JSON.parse(fs.readFileSync(path.join(goldenDir, name, 'data.json'), 'utf8')), layout: 'slides'} as VideoData;
  const sched = computeFrameSchedule(data);
  const sum = sched.runs.reduce((a, r) => a + r.count, 0);
  assert.equal(sum, data.totalFrames, `${name}: sum of run counts must match totalFrames`);
  assert.equal(sched.runs[0].frame, 0);
  assert.ok(sched.uniqueFrames < data.totalFrames * maxFrac, `${name}: expected <${Math.round(maxFrac * 100)}% unique frames, got ${sched.uniqueFrames}/${data.totalFrames}`);
}

console.log('frame-schedule vector tests ok');

// 6. Scene starts: the layout every consumer (manifest, dedup windows) shares. Chapter cards overlap their neighbours by
// `transitionFrames` on each side (once for the first scene); `continues` scenes never get a card.
{
  const T = constants.transitionFrames;
  const C = constants.chapterFrames;
  const scenes = [
    makeScene('a', {type: 'title', kicker: 'K', headline: 'H', sub: 'S'}, {frames: 100}),
    makeScene('b', {type: 'title', kicker: 'K', headline: 'H', sub: 'S'}, {frames: 80, chapter: 'Two'}),
    makeScene('c', {type: 'title', kicker: 'K', headline: 'H', sub: 'S'}, {frames: 60, continues: true}),
  ];
  const lay = sceneLayout({id: 'v', title: 'V', fps: 30, totalFrames: 1, scenes} as VideoData);
  assert.deepEqual(lay.starts.map((x) => x.start), [0, 100 + C - 2 * T, 100 + C - 2 * T + 80]);
  assert.equal(lay.end, 100 + C - 2 * T + 80 + 60);
  const first = sceneLayout({id: 'v', title: 'V', fps: 30, totalFrames: 1, scenes: [{...scenes[1]}, scenes[0]]} as VideoData);
  assert.deepEqual(first.starts.map((x) => x.start), [C - T, C - T + 80], 'a chapter on the first scene overlaps only once');
  const sched = computeFrameSchedule({id: 'v', title: 'V', fps: 30, totalFrames: lay.end, scenes} as VideoData);
  assert.deepEqual(sched.sceneStarts, [{id: 'a', startFrame: 0}, {id: 'b', startFrame: lay.starts[1].start}, {id: 'c', startFrame: lay.starts[2].start}]);
  assert.equal(sched.layoutFrames, lay.end);
}
