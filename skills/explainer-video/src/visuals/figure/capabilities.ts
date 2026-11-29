import type {Capabilities} from '../capabilities';

// Focus targets callout region IDs; normalized image coordinates are LTR.
export const capabilities = {continues: false, focus: true, rtl: 'warn'} as const satisfies Capabilities;
