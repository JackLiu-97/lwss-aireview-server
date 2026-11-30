// 从 WenhengReview（Node 版）导出评审标准、默认提示词、专项审查与学科目录，
// 保证本服务与原系统使用完全相同的评审规则。原项目规则变更后重新执行：
//   node scripts/export_standard.mjs /path/to/WenhengReview
// 生成 app/standard.json 与 tests/golden_prompt.json（提示词一致性测试用）。
import fs from 'node:fs';
import path from 'node:path';
import {fileURLToPath, pathToFileURL} from 'node:url';

const root = process.argv[2];
if (!root) { console.error('用法：node scripts/export_standard.mjs /path/to/WenhengReview'); process.exit(1); }
const here = path.dirname(fileURLToPath(import.meta.url));
const load = name => import(pathToFileURL(path.join(path.resolve(root), 'src', name)).href);
const P = await load('prompts.mjs'), S = await load('standards.mjs'), C = await load('compliance.mjs'), K = await load('catalog.mjs');

const out = {
  _source: '从 WenhengReview Node 项目导出（scripts/export_standard.mjs），请勿手工修改；原项目规则变更后重新导出。',
  prompt_template_version: P.promptTemplateVersion,
  compliance_version: C.complianceVersion,
  dimensions: S.dimensions,
  focus: P.defaultFocus(),
  standard: S.standard,
  compliance_checks: C.complianceChecks,
  compliance_status: C.complianceStatus,
  compliance_section: C.complianceSection(false),
  compliance_output_spec: C.complianceOutputSpec,
  catalog: K.catalogPayload(),
};
fs.writeFileSync(path.join(here, '..', 'app', 'standard.json'), JSON.stringify(out, null, 1));

const metadata = S.validateMetadata({title: '测试论文', degree_level: 'master', degree_category: 'professional', discipline_category: '08', major: '电子信息', completion_month: '2026-06'}, 'x.pdf');
const blocks = [{id: 'b1', type: 'text', text: '第一章 绪论', page: 1, bbox: null}, {id: 'b2', type: 'text', text: '本文研究……', page: null, bbox: null}];
const snapshots = P.defaultPrompts().map(v => v.at(-1));
const request = {metadata, standard: S.standard, snapshots, compliance_version: C.complianceVersion};
fs.writeFileSync(path.join(here, '..', 'tests', 'golden_prompt.json'), JSON.stringify({metadata, blocks, prompt: P.buildPrompt(snapshots, blocks, request)}, null, 1));
console.log('已导出 app/standard.json 与 tests/golden_prompt.json');
