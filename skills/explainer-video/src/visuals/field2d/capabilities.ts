import type {Capabilities} from '../capabilities';

// Focus targets optional overlay ids; English layout (LTR plot).
export const capabilities = {continues: false, focus: true, rtl: 'warn'} as const satisfies Capabilities;
