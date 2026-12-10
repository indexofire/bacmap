/** GOM 载荷键/对象类型的展示元数据（列表页与详情页共用）。 */

export type PayloadCategory = 'core' | 'typing' | 'genes' | 'summary' | 'meta' | 'other'

export interface PayloadKeyMeta {
  label: string
  hint: string
  icon: string
  category: PayloadCategory
}

const PAYLOAD_KEYS: Record<string, PayloadKeyMeta> = {
  sample_id: { label: '样本', hint: '菌株/样本标识', icon: 'test-tube', category: 'core' },
  run_id: { label: '运行', hint: '本次分析的 run 记录', icon: 'refresh-cw', category: 'core' },
  task_id: { label: '任务', hint: '产生该对象的任务', icon: 'activity', category: 'core' },
  analysis_type: { label: '分析类型', hint: 'sample_analysis 等', icon: 'file-text', category: 'core' },
  species_verdict: { label: '物种判定', hint: 'gside 的物种鉴定结论', icon: 'shield-check', category: 'core' },
  serotype: { label: '血清型', hint: '血清型/血清群与抗原', icon: 'flask-conical', category: 'typing' },
  mlst: { label: 'MLST', hint: '序列型、方案与等位基因', icon: 'git-branch', category: 'typing' },
  dec: { label: 'DEC 致病型', hint: '大肠埃希菌/志贺菌分型', icon: 'alert-triangle', category: 'typing' },
  amr: { label: '耐药/毒力', hint: 'CARD、VFDB、AMRFinderPlus 命中', icon: 'alert-circle', category: 'genes' },
  plasmid: { label: '质粒', hint: 'PlasmidFinder 命中', icon: 'circle-dot', category: 'genes' },
  summary: { label: '汇总', hint: '各步骤的最终结果', icon: 'check-circle', category: 'summary' },
  __gom_pipeline_version: { label: '流水线版本', hint: '生成对象的代码版本', icon: 'settings-2', category: 'meta' },
  __gom_database_versions: { label: '数据库版本', hint: '参考数据库指纹', icon: 'settings-2', category: 'meta' },
  __gom_tool_versions: { label: '工具版本', hint: '外部工具版本', icon: 'settings-2', category: 'meta' },
}

export function payloadKeyMeta(key: string): PayloadKeyMeta {
  const known = PAYLOAD_KEYS[key]
  if (known) return known
  if (key.startsWith('__gom_')) {
    return { label: '内部版本', hint: '流水线/数据库/工具版本', icon: 'settings-2', category: 'meta' }
  }
  return { label: '未分类载荷', hint: '原始键，无内置解释', icon: 'more-horizontal', category: 'other' }
}

export interface ObjectTypeMeta {
  label: string
  icon: string
}

const OBJECT_TYPES: Record<string, ObjectTypeMeta> = {
  analysis: { label: '分析', icon: 'activity' },
  task: { label: '任务', icon: 'circle-dot' },
  report: { label: '报告', icon: 'file-text' },
  sample: { label: '样本', icon: 'test-tube' },
  dataset: { label: '数据集', icon: 'message-square' },
}

export function objectTypeMeta(type: string): ObjectTypeMeta {
  return OBJECT_TYPES[type] ?? { label: type || '对象', icon: 'more-horizontal' }
}
