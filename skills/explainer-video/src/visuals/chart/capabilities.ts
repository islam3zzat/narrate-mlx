import type {Capabilities} from '../capabilities';

// Focus highlights series or scatter points by optional id (dims unfocused items); LTR chart layout.
export const capabilities = {continues: false, focus: true, rtl: 'warn'} as const satisfies Capabilities;
