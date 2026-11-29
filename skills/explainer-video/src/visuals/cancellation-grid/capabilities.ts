import type {Capabilities} from '../capabilities';

// Stages with `phase` act as the pointer (so focus is disabled); English layout (LTR diagram).
export const capabilities = {continues: false, focus: false, rtl: 'warn'} as const satisfies Capabilities;
