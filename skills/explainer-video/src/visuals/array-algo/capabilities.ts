import type {Capabilities} from '../../sdk/pure';

// Focus targets step or item IDs; array indices always render left to right.
export const capabilities = {continues: false, focus: true, rtl: 'warn'} as const satisfies Capabilities;
