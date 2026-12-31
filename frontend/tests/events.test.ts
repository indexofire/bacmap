import { describe, it } from 'node:test'
import assert from 'node:assert/strict'
import { registerHooks } from 'node:module'
import type { TaskEvent } from '../src/types.ts'

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier === './format' && context.parentURL?.endsWith('/lib/events.ts')) {
      return nextResolve('./format.ts', context)
    }
    return nextResolve(specifier, context)
  },
})

const { formatWireEvent, summarizeMessageString } = await import('../src/lib/events.ts')

function mkEvent(partial: Partial<TaskEvent>): TaskEvent {
  return {
    seq: 1,
    event_id: 'ev-1',
    type: 'task.state',
    occurred_at: '2026-12-26T10:00:00Z',
    actor: 'local',
    task_id: 'task-abcdef123456',
    plan_id: null,
    data_class: 'D1',
    payload: {},
    ...partial,
  }
}

describe('LIVE WIRE event formatting (no raw JSON leakage)', () => {
  it('formats per-sample gate JSON maps into human-readable Chinese summaries', () => {
    const raw = JSON.stringify({
      'SAM-KP-001': { gate: 'analysis_claims', verdict: 'pass', details: { verifiable_count: 8, contradicted_count: 0 } },
      'SAM-ECO-003': { gate: 'analysis_claims', verdict: 'pass', details: { verifiable_count: 6, contradicted_count: 0 } },
    })
    const entry = formatWireEvent(
      mkEvent({
        type: 'task.state',
        payload: { state: 'succeeded', task_type: 'analyze', message: raw },
      }),
    )
    assert.equal(entry.label, '任务状态')
    assert.equal(entry.badge, '已完成')
    assert.equal(entry.badgeTone, 'ok')
    assert.equal(entry.summary, '分析结论门：2 个样本全部通过')
    assert.ok(!entry.summary.includes('{') && !entry.summary.includes('"gate"'))
    assert.equal(entry.to, '/tasks/task-abcdef123456')
  })

  it('formats single baseline_release gate JSON with problem list', () => {
    const raw = JSON.stringify({
      gate: 'baseline_release',
      verdict: 'needs_human_review',
      details: { problems: ['missing_metadata'], n_artifacts: 3 },
    })
    const entry = formatWireEvent(
      mkEvent({
        type: 'task.state',
        payload: { state: 'awaiting_approval', task_type: 'curate', message: raw },
      }),
    )
    assert.equal(entry.badge, '待审批')
    assert.equal(entry.badgeTone, 'await')
    assert.equal(entry.summary, '基线发布门：待人工复核（缺少必填元数据）')
    assert.ok(!entry.summary.includes('{'))
  })

  it('never leaks empty JSON {}, [], or truncated JSON strings', () => {
    assert.equal(summarizeMessageString('{}'), '')
    assert.equal(summarizeMessageString('[]'), '')
    assert.equal(summarizeMessageString('{"gate":"analysis_claims","verdict":"reject","details":{"x":'), '分析结论门：拒绝')
    const emptyFallback = formatWireEvent(
      mkEvent({
        type: 'task.state',
        payload: { state: 'succeeded', task_type: 'analyze', message: '{}' },
      }),
    )
    assert.equal(emptyFallback.summary, '分析任务已进入「已完成」状态')
    assert.ok(!emptyFallback.summary.includes('{'))
  })

  it('summarizes arbitrary structured JSON payloads cleanly without braces', () => {
    const raw = JSON.stringify({ released_version: 4, included: 18, excluded: 2 })
    assert.equal(summarizeMessageString(raw), '版本 v4 · 纳入 18 株 · 排除 2 株')

    const unknownJson = JSON.stringify({ alpha: 'beta', nested: { deep: [1, 2, 3] }, count: 7 })
    const text = summarizeMessageString(unknownJson)
    assert.ok(!text.includes('{') && !text.includes('['))
  })

  it('extracts concise single-line failure reasons from Python tracebacks', () => {
    const tb = 'Traceback (most recent call last):\n  File "/app/run.py", line 12, in main\n    raise ValueError("missing reference")\nValueError: missing reference'
    const entry = formatWireEvent(
      mkEvent({
        type: 'task.state',
        payload: { state: 'failed', task_type: 'analyze', message: tb },
      }),
    )
    assert.equal(entry.badge, '已失败')
    assert.equal(entry.badgeTone, 'fail')
    assert.equal(entry.summary, 'ValueError: missing reference')
  })

  it('formats SNV alerts, hotspot matches, steps, and imports with proper routes', () => {
    const snv = formatWireEvent(
      mkEvent({
        type: 'snv.alert',
        task_id: null,
        payload: {
          sample_id: 'SAM-KP-001',
          neighbor_id: 'SAM-KP-009',
          species_code: 'KPN',
          snps: 3,
          threshold: 10,
          snp_address: '1.2.3.4.5.6.7',
        },
      }),
    )
    assert.equal(snv.label, 'SNV 预警')
    assert.equal(snv.badge, '3 SNPs')
    assert.equal(snv.summary, 'SAM-KP-001 与 SAM-KP-009 仅差 3 SNPs（阈值 ≤ 10）')
    assert.equal(snv.to, '/samples/SAM-KP-001')

    const hotspot = formatWireEvent(
      mkEvent({ type: 'hotspot.match', task_id: null, payload: { new_matches: 5 } }),
    )
    assert.equal(hotspot.label, '研究热点')
    assert.equal(hotspot.summary, '研究热点新增 5 条菌株匹配')
    assert.equal(hotspot.to, '/research/hotspots')

    const step = formatWireEvent(
      mkEvent({ type: 'task.step', payload: { step: 'mlst', sample_id: 'SAM-KP-001' } }),
    )
    assert.equal(step.label, '执行步骤')
    assert.equal(step.summary, '推进至「MLST 分型」')
    assert.ok(step.meta.includes('SAM-KP-001'))

    const redQc = formatWireEvent(
      mkEvent({
        type: 'genome.qc_alert',
        payload: {
          sample_id: 'SAM-BAD-01',
          status: 'red',
          completeness: 78.4,
          contamination: 16.2,
          blocked: true,
          reasons: ['基因组污染度 16.20% 超过红线阈值 10.00%（疑似污染外源序列）'],
        },
      }),
    )
    assert.equal(redQc.label, '基因组质控')
    assert.equal(redQc.badge, '红灯阻断')
    assert.equal(redQc.badgeTone, 'fail')
    assert.equal(redQc.to, '/samples/SAM-BAD-01')
    assert.ok(redQc.summary.includes('已阻止后续分析'))
    assert.ok(redQc.meta.includes('完整度 78.4%'))
    assert.ok(redQc.meta.includes('污染度 16.2%'))

    const warnQc = formatWireEvent(
      mkEvent({
        type: 'genome.qc_alert',
        payload: {
          sample_id: 'SAM-WARN-01',
          status: 'yellow',
          completeness: 92.5,
          contamination: 6.1,
          blocked: false,
          reasons: ['基因组污染度 6.10% 处于风险区间'],
        },
      }),
    )
    assert.equal(warnQc.badge, '黄灯风险')
    assert.equal(warnQc.badgeTone, 'await')
    assert.equal(warnQc.to, '/samples/SAM-WARN-01')
  })

  it('formats species.conflict events with red fail tone and sample deep link', () => {
    const conflict = formatWireEvent(
      mkEvent({
        type: 'species.conflict',
        payload: {
          sample_id: 'SAM-CONFLICT-01',
          species: 'Escherichia_coli',
          agreement: '1/2',
          conflict_summary:
            '多档位物种鉴定存在跨种冲突：marker=Salmonella_enterica，ani=Escherichia_coli',
        },
      }),
    )
    assert.equal(conflict.label, '物种冲突')
    assert.equal(conflict.badge, '多法冲突 1/2')
    assert.equal(conflict.badgeTone, 'fail')
    assert.equal(conflict.to, '/samples/SAM-CONFLICT-01')
    assert.ok(conflict.summary.includes('SAM-CONFLICT-01'))
    assert.ok(conflict.summary.includes('跨种冲突'))
  })
})
