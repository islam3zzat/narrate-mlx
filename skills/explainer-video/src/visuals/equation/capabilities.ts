import type {Capabilities} from '../capabilities';

// Focus targets tagged sub-expression term IDs; formulas render LTR.
export const capabilities = {continues: false, focus: true, rtl: 'warn'} as const satisfies Capabilities;
