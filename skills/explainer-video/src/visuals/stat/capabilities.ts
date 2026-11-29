import type {Capabilities} from '../capabilities';

// Focus names stats by their optional id (dims the others, no camera); English only: drawn left to right, not mirrored (the lint says so)
export const capabilities = {continues: false, focus: true, rtl: 'warn'} as const satisfies Capabilities;
