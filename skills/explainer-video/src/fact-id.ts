// The one shape of a fact id (ledger.json facts, a scene's `facts`): one letter and two or three digits, e.g. e01 or d012.
// A pure leaf so schema.ts and ledger.ts share it without importing each other.
export const FACT_ID = /^[a-z]\d{2,3}$/;
