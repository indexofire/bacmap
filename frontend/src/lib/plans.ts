import { displaySpecies, taskTypeLabel } from './format'
import type { PlanRecord, PlanTask } from '../types'

function stringList(value: unknown): string[] {
  return Array.isArray(value)
    ? value.filter((item): item is string => typeof item === 'string')
    : []
}

function lastSegments(path: string, count = 2): string {
  const parts = path.replace(/\/+$/, '').split('/').filter(Boolean)
  return parts.slice(-count).join('/')
}

/** 单个任务的人话意图：`重分析 · 24 个样本` / `分析 · 目录 1639/fna · Escherichia coli`。 */
export function taskIntent(task: PlanTask): string {
  let out = taskTypeLabel(task.task_type)
  const samples = stringList(task.samples)
  if (samples.length) {
    out += ` · ${samples.length} 个样本`
  } else {
    const fasta = typeof task.fasta_dir === 'string' ? task.fasta_dir : ''
    const fastq = typeof task.fastq_dir === 'string' ? task.fastq_dir : ''
    const dir = fasta || fastq
    if (dir) out += ` · 目录 ${lastSegments(dir)}`
  }
  const species = typeof task.species === 'string' ? task.species : ''
  if (species) out += ` · ${displaySpecies(species)}`
  return out
}

/** 计划标题：任务意图用 ` + ` 连接。 */
export function planIntent(plan: PlanRecord): string {
  return plan.tasks.map((task) => taskIntent(task)).join(' + ')
}
