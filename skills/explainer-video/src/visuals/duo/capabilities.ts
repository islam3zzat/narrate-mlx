import type {Capabilities} from '../capabilities';

// Dialogue videos (English; the board is English only). No continues: a duo is a one-off picture.
export const capabilities = {continues: false, focus: false, rtl: 'warn', needsSpeakers: true} as const satisfies Capabilities;
