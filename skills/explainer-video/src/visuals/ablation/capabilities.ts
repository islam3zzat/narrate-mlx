import type {Capabilities} from '../capabilities';

// Focus names baseline, step, or total ids; waterfall progression runs left to right.
export const capabilities = {continues: false, focus: true, rtl: 'warn'} as const satisfies Capabilities;
