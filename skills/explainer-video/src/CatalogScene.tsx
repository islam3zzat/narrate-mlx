// Interactive Storybook-like Remotion Studio scene wrapper for browsing any visual type without audio or a workdir.
import React from 'react';
import {AbsoluteFill, useCurrentFrame, useVideoConfig} from 'remotion';
import constants from './constants.json';
import {ChromeBackdrop, SceneChrome} from './SceneChrome';
import {RtlContext} from './rtl';
import {ThemeContext, getTheme, useFontGate, useTheme, type ThemeName} from './theme';
import {BoardScene, PaperOverlay, boardTheme} from './whiteboard/Whiteboard';
import {HAND, INK, PAPER} from './sdk/annotate';
import type {Scene} from './types';
import type {MermaidRendered, Visual} from './types';
import type {CatalogFocusCue} from './visuals/catalog-types';
import {SpeakersProvider, useSpeakers} from './speakers';
import {REGISTRY, describe as describeVisual, type VisualType} from './visuals/registry';

export type CatalogSceneProps = {
  type: VisualType;
  variantLabel: string;
  /** Absent = default (`cel-sky` theme when in slides layout). */
  theme?: ThemeName;
  /** Studio-editable: absent or 'slides' shows the slide layout (default, cel-sky), 'whiteboard' shows the board. */
  layout?: 'whiteboard' | 'slides';
  dir: 'ltr' | 'rtl';
  visual: Visual;
  narration: string;
  focus?: readonly CatalogFocusCue[];
  mermaidRendered?: MermaidRendered;
  figureAsset?: string;
  figureAspect?: number;
  prev?: Visual;
  /** Dialogue visuals: the fixture's speakers (id -> name and role, in script order) and who speaks the scene; absent = a video without speakers. */
  speakers?: Record<string, {name: string; role: string}>;
  speaker?: string;
};

const CatalogInner: React.FC<CatalogSceneProps & {board: boolean}> = ({
  board,
  type,
  variantLabel,
  visual,
  narration,
  focus,
  mermaidRendered,
  figureAsset,
  figureAspect,
  prev,
}) => {
  const frame = useCurrentFrame();
  const speakerNow = useSpeakers()?.current;
  const speaker = speakerNow && {name: speakerNow.name, role: speakerNow.role, index: speakerNow.index};
  const {durationInFrames} = useVideoConfig();
  const {C, FONT, MONO, BORDER, shadow} = useTheme();

  const leadFrames = Math.round(constants.leadSec * constants.fps);
  const tailFrames = Math.round(constants.tailSec * constants.fps);
  const audioFrames = Math.max(30, durationInFrames - leadFrames - tailFrames);
  const audioSec = audioFrames / constants.fps;

  // Validate live edited props cleanly against the visual's Zod 4 schema.
  const parsed = REGISTRY[type].schema.safeParse(visual);
  const validVisual = parsed.success ? (parsed.data as Visual) : null;

  const desc = React.useMemo(
    () => (validVisual ? describeVisual(validVisual, prev, mermaidRendered) : {slots: [], carried: []}),
    [validVisual, prev, mermaidRendered],
  );
  const nSlots = desc.slots.length;
  const revealSec = React.useMemo(
    () =>
      desc.slots.map((_, i) =>
        desc.carried[i] ? 0 : Number(((0.08 + (0.72 * i) / Math.max(1, nSlots)) * audioSec).toFixed(3)),
      ),
    [desc, nSlots, audioSec],
  );
  const focusSec = React.useMemo(
    () => (focus ?? []).map((f) => ({t: Number((f.atFrac * audioSec).toFixed(3)), on: f.on})),
    [focus, audioSec],
  );

  if (!parsed.success || !validVisual) {
    return (
      <AbsoluteFill style={{background: C.bg, padding: 80, justifyContent: 'center', fontFamily: FONT, color: C.ink}}>
        <div style={{background: C.panel, border: `${BORDER}px solid ${C.danger}`, padding: 36, borderRadius: 8, boxShadow: shadow(6)}}>
          <div style={{fontFamily: MONO, fontWeight: 900, fontSize: 28, color: C.danger, marginBottom: 16}}>
            Invalid {type} props
          </div>
          <pre style={{fontFamily: MONO, fontSize: 18, whiteSpace: 'pre-wrap', margin: 0}}>
            {parsed.success ? '' : parsed.error.issues.map((i) => `${i.path.join('.') || '(root)'}: ${i.message}`).join('\n')}
          </pre>
        </div>
      </AbsoluteFill>
    );
  }

  if (board) {
    const leadFrames0 = leadFrames;
    const scene: Scene = {
      id: type, narration, visual: validVisual, audio: '', durationSec: audioSec, frames: durationInFrames, leadFrames: leadFrames0,
      revealSec, focusSec, mermaidRendered, figureAsset, figureAspect, sentences: [{text: narration, start: 0.08}],
    };
    return (
      <AbsoluteFill style={{background: PAPER, fontFamily: HAND, color: INK}}>
        <BoardScene scene={scene} index={0} last audio={false} speaker={speaker} />
        <div style={{position: 'absolute', top: 28, right: 40, fontFamily: HAND, fontSize: 26, color: INK, opacity: 0.45}}>{`${type} · whiteboard`}</div>
        <PaperOverlay />
      </AbsoluteFill>
    );
  }

  return (
    <SceneChrome
      scene={{
        visual: validVisual,
        narration,
        frames: durationInFrames,
        leadFrames,
        revealSec,
        focusSec,
        mermaidRendered,
        figureAsset,
        figureAspect,
        sentences: [{text: narration, start: 0.08}],
      }}
      title={`Visual Catalog · ${type}`}
      counterLabel={variantLabel}
      prev={prev}
      frame={frame}
      audioFrames={audioFrames}
      speaker={speaker}
    />
  );
};

/** True when this variant is shown on the whiteboard: opt-in (`layout === 'whiteboard'`), matching scripts. */
export const catalogUsesBoard = (p: Pick<CatalogSceneProps, 'layout'>): boolean =>
  p.layout === 'whiteboard';

export const CatalogScene: React.FC<CatalogSceneProps> = (props) => {
  const rtl = props.dir === 'rtl';
  const board = catalogUsesBoard(props);
  const theme = board ? boardTheme() : getTheme(props.theme);
  // Mount the scene tree only once fonts settle: React Flow measures node handles on mount (useFontGate).
  const fontsReady = useFontGate(rtl, 'catalog-fonts');
  if (!fontsReady) return <AbsoluteFill style={{background: theme.C.bg}} />;

  const video = props.speakers && {speakers: Object.fromEntries(Object.entries(props.speakers).map(([id, s]) => [id, {...s, voice: ''}]))};
  const inner = <CatalogInner {...props} board={board} />;
  const scoped = video ? <SpeakersProvider video={video} scene={{speaker: props.speaker}}>{inner}</SpeakersProvider> : inner;
  return (
    <ThemeContext.Provider value={theme}>
      <RtlContext.Provider value={rtl}>
        {board ? scoped : <ChromeBackdrop>{scoped}</ChromeBackdrop>}
      </RtlContext.Provider>
    </ThemeContext.Provider>
  );
};
