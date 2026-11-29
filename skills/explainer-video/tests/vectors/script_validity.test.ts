// Runs tests/vectors/script_validity.json against the Zod ScriptSchema (src/schema.ts, what `src/cli.ts validate` parses first):
//   node_modules/.bin/tsx tests/vectors/script_validity.test.ts
// The same file is run through validation.py by test_script_validity.py; its `readme` states the contract. Exits non-zero on a mismatch.
import {readFileSync} from 'node:fs';
import {ScriptSchema} from '../../src/schema';

type Vector = {id: string; reason: string; expect: 'valid' | 'invalid'; zod: 'accept' | 'reject'; python: 'accept' | 'reject' | 'n/a'; tags: string[]; divergence?: string; script: unknown};
const file = JSON.parse(readFileSync(new URL('./script_validity.json', import.meta.url), 'utf8')) as {readme: string[]; vectors: Vector[]};

// Same checks as check_contract in test_script_validity.py.
const contract = (v: Vector): string[] => {
  const tags = new Set(v.tags), bad: string[] = [];
  if (v.python === 'accept' && v.zod === 'reject' && !tags.has('zod_only_rejects')) bad.push('Python accepts what Zod rejects: needs tag zod_only_rejects');
  if (v.python === 'reject' && v.zod === 'accept' && !tags.has('python_only_rejects')) bad.push('Python rejects what Zod accepts: needs tag python_only_rejects');
  if (v.python === 'n/a' && v.zod !== 'reject') bad.push('python n/a (it needs a schema-valid script) but Zod accepts');
  if (v.python === 'reject' && v.expect !== 'invalid') bad.push('Python rejects, so the script must be invalid overall');
  if (v.expect === 'valid' && !(v.zod === 'accept' && v.python !== 'reject')) bad.push('expect valid needs zod accept and python not reject');
  if (v.expect === 'invalid' && v.zod === 'accept' && v.python !== 'reject' && !tags.has('post_schema')) bad.push('invalid although Zod and Python accept: needs tag post_schema');
  if (tags.has('known_divergence') !== Boolean(v.divergence)) bad.push('known_divergence and the divergence explanation go together');
  return bad;
};

let bad = 0;
const ids = new Set<string>();
for (const v of file.vectors) {
  const problems = contract(v);
  if (ids.has(v.id)) problems.push('duplicate vector id');
  ids.add(v.id);
  const r = ScriptSchema.safeParse(v.script);
  const got = r.success ? 'accept' : 'reject';
  if (got !== v.zod) problems.push(`Zod ${got}, vector says ${v.zod} (${v.reason})${r.success ? '' : ': ' + r.error.issues.map((i) => i.message).join('; ').slice(0, 160)}`);
  for (const p of problems) { bad++; console.error(`MISMATCH ${v.id}: ${p}`); }
}
console.log(`script validity vectors: ${file.vectors.length} vectors, ${bad} problem(s)`);
if (bad) throw new Error(`${bad} problem(s)`);
