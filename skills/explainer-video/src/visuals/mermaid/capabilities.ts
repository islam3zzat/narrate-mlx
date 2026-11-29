import type {Capabilities} from '../capabilities';

export const capabilities = {continues: false, focus: true, rtl: 'warn'} as const satisfies Capabilities;
