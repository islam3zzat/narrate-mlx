import type {Capabilities} from '../capabilities';

// Focus names the parts (their ids); the geometry is drawn as written, not mirrored in Arabic (lint says so)
export const capabilities = {continues: false, focus: true, rtl: 'warn'} as const satisfies Capabilities;
