import type {Capabilities} from '../capabilities';

// Focus names curves by optional id (dims the others, no CSS camera zoom since stages control the plot viewport); English layout (LTR plot).
export const capabilities = {continues: false, focus: true, rtl: 'warn'} as const satisfies Capabilities;
