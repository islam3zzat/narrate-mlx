import type {Capabilities} from '../capabilities';

// Dialogue videos (English). Only the whiteboard layout continues a notes list (boardContinues): the leading items shared with the previous scene stay drawn.
export const capabilities = {continues: false, focus: false, rtl: 'warn', boardContinues: true} as const satisfies Capabilities;
