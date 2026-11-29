// Which layout a video gets. `slides` (with the default `cel-sky` theme) is the default; `whiteboard` is opt-in
// via `"layout": "whiteboard"`. Pure (no React, no fonts): schema.ts, frame-schedule.ts, cli.ts and the renderer all
// resolve through here, so they cannot disagree.
import {BOARD_CONTINUES_TYPES} from '../visuals/capabilities';
import {WHITEBOARD_DRAWN_TYPES, stringsOf, unsupportedGlyph} from './glyphs';

export type Layout = 'whiteboard' | 'slides';

/** `setup` blockers follow from choices the author made (language, theme, chapters); `glyph` ones from the text. */
export type Blocker = {kind: 'setup' | 'glyph'; path: (string | number)[]; message: string};

type Shape = {
  language?: string;
  theme?: string;
  scenes: {narration: string; chapter?: string; continues?: boolean; visual: {type: string}}[];
};

export const whiteboardBlockers = (v: Shape): Blocker[] => {
  const out: Blocker[] = [];
  if ((v.language ?? 'en') !== 'en') out.push({kind: 'setup', path: ['layout'], message: 'the whiteboard layout is English only (its handwriting font has no Arabic glyphs and the drawing is left to right)'});
  if (v.theme !== undefined && v.theme !== 'paper' && v.theme !== 'cel-sky') out.push({kind: 'setup', path: ['theme'], message: 'the whiteboard layout always uses the paper board; remove "theme" or set "paper"'});
  v.scenes.forEach((s, i) => {
    // everything the board draws by hand, plus the narration (drawn as the subtitle), must be in the hand font
    const drawn = WHITEBOARD_DRAWN_TYPES.includes(s.visual.type) ? stringsOf(s.visual) : [];
    const hit = [['narration', s.narration] as const, ...drawn.map((x) => ['visual', x] as const)];
    for (const [where, str] of hit) {
      const bad = unsupportedGlyph(str);
      if (bad) out.push({kind: 'glyph', path: ['scenes', i, where], message: `the whiteboard font cannot draw "${bad}" (U+${bad.codePointAt(0)!.toString(16).toUpperCase().padStart(4, '0')}); use plain letters or punctuation (for example "to" instead of an arrow)`});
    }
    if (s.chapter) out.push({kind: 'setup', path: ['scenes', i, 'chapter'], message: 'chapter cards are not supported by the whiteboard layout'});
    // the board continues only the types that opt in (capabilities boardContinues): they draw the carried slots already finished
    if (s.continues && !(BOARD_CONTINUES_TYPES.includes(s.visual.type) && WHITEBOARD_DRAWN_TYPES.includes(s.visual.type))) {
      out.push({kind: 'setup', path: ['scenes', i, 'continues'], message: `continues on "${s.visual.type}" scenes is not supported by the whiteboard layout (the board continues only: ${BOARD_CONTINUES_TYPES.join(', ')})`});
    }
  });
  return out;
};

/**
 * The layout a video renders with. `slides` (paired with the default `cel-sky` theme) is the default whenever
 * `requested` is absent or `'slides'`; `'whiteboard'` is opt-in (schema.ts rejects whiteboard combinations that
 * cannot work, so a valid script never reaches here with blockers).
 */
export const resolveLayout = (_v: Shape, requested?: Layout): Layout =>
  requested === 'whiteboard' ? 'whiteboard' : 'slides';
