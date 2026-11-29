import type {Capabilities} from '../capabilities';

// Focus names the stacked panels ("top", "bottom"); English layout (LTR plot).
export const capabilities = {continues: false, focus: true, rtl: 'warn'} as const satisfies Capabilities;
