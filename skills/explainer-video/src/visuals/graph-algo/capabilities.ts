import type {Capabilities} from '../../sdk/pure';

// Focus targets step, node, or explicit edge IDs; graph coordinates are not mirrored in RTL.
export const capabilities = {continues: false, focus: true, rtl: 'warn'} as const satisfies Capabilities;
