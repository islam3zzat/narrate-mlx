import type {Capabilities} from '../capabilities';

// Focus names events by their optional id (dims the others, no camera); mirrored in Arabic
export const capabilities = {continues: false, focus: true, rtl: 'yes'} as const satisfies Capabilities;
