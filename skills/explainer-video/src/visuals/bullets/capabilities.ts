import type {Capabilities} from '../capabilities';

export const capabilities = {continues: false, focus: false, rtl: 'yes', boardContinues: true} as const satisfies Capabilities;
