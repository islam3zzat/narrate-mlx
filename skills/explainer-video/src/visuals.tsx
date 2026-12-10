import React from 'react';
import constants from './constants.json';
import {useTheme} from './theme';
import type {MermaidRendered, Visual} from './types';
import type {FocusEvent} from './focus';
import {stripTashkeel, useRtl} from './rtl';
import {sentences as splitSentences} from './lint-narration';
import {viewsOf} from './visuals/views';
import {box} from './kit2d';

export const Captions: React.FC<{text: string; frame: number; lead: number; audioFrames: number; aligned?: {text: string; start: number}[]}> = ({text, frame, lead, audioFrames, aligned}) => {
  if (aligned?.length) {
    let cur = aligned[0].text;
    for (const s of aligned) if (frame >= lead + Math.round(s.start * constants.fps)) cur = s.text;
    return <CaptionBox text={cur} />;
  }
  const sents = splitSentences(text);
  const sentences = sents.length ? sents : [text];
  const total = sentences.reduce((a, s) => a + s.length, 0);
  let acc = 0;
  let current = sentences[0];
  for (const s of sentences) {
    const start = lead + (acc / total) * audioFrames;
    if (frame >= start) current = s;
    acc += s.length;
  }
  return <CaptionBox text={current} />;
};

const CaptionBox: React.FC<{text: string}> = ({text}) => {
  const rtl = useRtl();
  const th = useTheme();
  const {C, isAnime, cel, shadow} = th;
  if (isAnime) {
    return (
      <div style={{position: 'absolute', left: 110, right: 110, bottom: 52, minHeight: 130, display: 'flex', alignItems: 'center', justifyContent: 'center'}}>
        <div style={{
          background: cel.captionBg,
          border: `3.5px solid ${C.ink}`,
          borderTop: `5px solid ${C.primary}`,
          borderRadius: 10,
          boxShadow: `${rtl ? -6 : 6}px 6px 0 ${cel.captionShadow}, ${rtl ? -10 : 10}px 10px 0 ${C.ink}`,
          padding: '18px 34px', fontSize: 33, lineHeight: rtl ? 1.6 : 1.35, textAlign: 'center',
          color: cel.captionInk, fontWeight: 600,
        }}>
          {rtl ? stripTashkeel(text) : text}
        </div>
      </div>
    );
  }
  return (
    <div style={{position: 'absolute', left: 110, right: 110, bottom: 56, minHeight: 130, display: 'flex', alignItems: 'center', justifyContent: 'center'}}>
      <div style={{...box({boxShadow: shadow(6, rtl)}, rtl, th), background: C.primary, padding: '18px 30px', fontSize: 33, lineHeight: rtl ? 1.6 : 1.35, textAlign: 'center', color: C.ink, fontWeight: 500}}>
        {rtl ? stripTashkeel(text) : text}
      </div>
    </div>
  );
};

export const SceneBody: React.FC<{visual: Visual; frame: number; lead: number; audioFrames: number; reveal?: number[]; prev?: Visual; focus?: FocusEvent[]; rendered?: MermaidRendered; figureAsset?: string; figureAspect?: number}> = ({visual: v, frame, lead, audioFrames, reveal, prev, focus, rendered, figureAsset, figureAspect}) => {
  const View2D = viewsOf(v);
  return <View2D visual={v} frame={frame} lead={lead} audioFrames={audioFrames} reveal={reveal} prev={prev} focus={focus} rendered={rendered} figureAsset={figureAsset} figureAspect={figureAspect} />;
};
