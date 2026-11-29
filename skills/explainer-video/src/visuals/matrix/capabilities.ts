import type {Capabilities} from '../capabilities';

// Focus dims unfocused cells and lifts matching rows, cols, cells, or named highlight regions; LTR grid layout.
export const capabilities = {continues: false, focus: true, rtl: 'warn'} as const satisfies Capabilities;
