import type {Capabilities} from '../capabilities';

// No focus (the highlights are the pointer), no continues; mirrored in Arabic (heading, caption and tag; the code stays left to right)
export const capabilities = {continues: false, focus: false, rtl: 'yes'} as const satisfies Capabilities;
