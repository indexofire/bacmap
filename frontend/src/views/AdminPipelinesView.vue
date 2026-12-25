<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import Icon from '../components/Icon.vue'
import { api } from '../api'
import type {
  PipelineEdge,
  PipelineModuleSpec,
  PipelineNode,
  PipelinePortSpec,
  PipelineSummaryRow,
  PipelineValidationResult,
} from '../types'
import { useBreadcrumbs } from '../composables/useBreadcrumbs'
import { useLatestRequest } from '../composables/useLatestRequest'
import { useToast } from '../composables/useToast'

const breadcrumbs = useBreadcrumbs()
const toast = useToast()
const loadGuard = useLatestRequest()
const loadAllGuard = useLatestRequest()
let unmounted = false

const NODE_WIDTH = 224
const NODE_HEADER_H = 44
const PORT_ROW_H = 26
const PORT_PAD_TOP = 10

const CATEGORY_META: Record<string, { label: string; color: string }> = {
  input: { label: '输入', color: '#38bdf8' },
  preprocess: { label: '质控预处理', color: '#818cf8' },
  assembly: { label: '基因组组装', color: '#a78bfa' },
  taxonomy: { label: '物种与分类', color: '#2dd4bf' },
  qc_gate: { label: '质控门控', color: '#fbbf24' },
  typing: { label: '分型与耐药', color: '#34d399' },
  surveillance: { label: '溯源与队列', color: '#f472b6' },
  annotation: { label: '基因注释', color: '#fb923c' },
  output: { label: '报告汇总', color: '#60a5fa' },
  custom: { label: '本地自定义 .smk', color: '#e879f9' },
}

const loading = ref(true)
const saving = ref(false)
const validating = ref(false)
const modules = ref<PipelineModuleSpec[]>([])
const customDirHint = ref('workflows/custom_rules/')
const customCount = ref(0)
const templates = ref<PipelineSummaryRow[]>([])
const defaultName = ref('full')

const currentName = ref('full')
const draftName = ref('full')
const draftTitle = ref('')
const draftDesc = ref('')
const isBuiltin = ref(true)
const nodes = ref<PipelineNode[]>([])
const edges = ref<PipelineEdge[]>([])
const validation = ref<PipelineValidationResult | null>(null)
const yamlText = ref('')

const paletteFilter = ref('')
const selectedNodeId = ref<string | null>(null)
const selectedEdgeId = ref<string | null>(null)
const inspectorTab = ref<'node' | 'yaml'>('node')
const yamlImportInput = ref<HTMLInputElement>()

// 画布平移与缩放
const canvasRef = ref<HTMLDivElement>()
const panX = ref(24)
const panY = ref(24)
const zoom = ref(0.88)

// 节点拖拽状态
const draggingNode = ref<{
  id: string
  startClientX: number
  startClientY: number
  origX: number
  origY: number
} | null>(null)

// 画布背景拖拽平移状态
const panning = ref<{
  startClientX: number
  startClientY: number
  origPanX: number
  origPanY: number
} | null>(null)

// 从输出口拖拽拉线连接状态
const connecting = ref<{
  sourceNodeId: string
  sourcePort: string
  portType: string
  curX: number
  curY: number
} | null>(null)

const moduleMap = computed(() => {
  const m = new Map<string, PipelineModuleSpec>()
  for (const item of modules.value) m.set(item.id, item)
  return m
})

const groupedPalette = computed(() => {
  const q = paletteFilter.value.trim().toLowerCase()
  const groups: Array<{ category: string; label: string; color: string; items: PipelineModuleSpec[] }> = []
  const order = Object.keys(CATEGORY_META)
  for (const cat of order) {
    const items = modules.value.filter(
      (m) =>
        m.category === cat &&
        (!q ||
          m.label.toLowerCase().includes(q) ||
          m.id.toLowerCase().includes(q) ||
          m.smk_file.toLowerCase().includes(q)),
    )
    if (items.length) {
      groups.push({
        category: cat,
        label: CATEGORY_META[cat].label,
        color: CATEGORY_META[cat].color,
        items,
      })
    }
  }
  return groups
})

const selectedNode = computed(() => nodes.value.find((n) => n.id === selectedNodeId.value) ?? null)
const selectedModule = computed(() =>
  selectedNode.value ? moduleMap.value.get(selectedNode.value.module) ?? null : null,
)
const selectedNodeEdges = computed(() => {
  if (!selectedNodeId.value) return []
  return edges.value.filter(
    (e) => e.source === selectedNodeId.value || e.target === selectedNodeId.value,
  )
})

function portCompatible(sourceType: string, targetType: string): boolean {
  return targetType === 'any' || sourceType === targetType
}

function nodeHeight(node: PipelineNode): number {
  const spec = moduleMap.value.get(node.module)
  const rows = Math.max(spec?.inputs.length ?? 0, spec?.outputs.length ?? 0, 1)
  return NODE_HEADER_H + PORT_PAD_TOP * 2 + rows * PORT_ROW_H
}

function portCoords(
  nodeId: string,
  portName: string,
  side: 'in' | 'out',
): { x: number; y: number } | null {
  const node = nodes.value.find((n) => n.id === nodeId)
  if (!node) return null
  const spec = moduleMap.value.get(node.module)
  const ports = side === 'in' ? spec?.inputs ?? [] : spec?.outputs ?? []
  const idx = Math.max(0, ports.findIndex((p) => p.name === portName))
  return {
    x: side === 'in' ? node.x : node.x + NODE_WIDTH,
    y: node.y + NODE_HEADER_H + PORT_PAD_TOP + idx * PORT_ROW_H + PORT_ROW_H / 2,
  }
}

function bezierPath(x1: number, y1: number, x2: number, y2: number): string {
  const dx = Math.max(48, Math.abs(x2 - x1) * 0.45)
  return `M ${x1} ${y1} C ${x1 + dx} ${y1}, ${x2 - dx} ${y2}, ${x2} ${y2}`
}

const renderedEdges = computed(() =>
  edges.value
    .map((e) => {
      const p1 = portCoords(e.source, e.source_port, 'out')
      const p2 = portCoords(e.target, e.target_port, 'in')
      if (!p1 || !p2) return null
      const srcNode = nodes.value.find((n) => n.id === e.source)
      const srcSpec = srcNode ? moduleMap.value.get(srcNode.module) : undefined
      const color = CATEGORY_META[srcSpec?.category ?? 'typing']?.color ?? '#38bdf8'
      return {
        edge: e,
        d: bezierPath(p1.x, p1.y, p2.x, p2.y),
        midX: (p1.x + p2.x) / 2,
        midY: (p1.y + p2.y) / 2,
        color,
      }
    })
    .filter((item): item is NonNullable<typeof item> => item !== null),
)

const connectingPath = computed(() => {
  if (!connecting.value) return ''
  const p1 = portCoords(connecting.value.sourceNodeId, connecting.value.sourcePort, 'out')
  if (!p1) return ''
  return bezierPath(p1.x, p1.y, connecting.value.curX, connecting.value.curY)
})

function clientToCanvas(clientX: number, clientY: number): { x: number; y: number } {
  const rect = canvasRef.value?.getBoundingClientRect()
  if (!rect) return { x: 100, y: 100 }
  return {
    x: (clientX - rect.left - panX.value) / zoom.value,
    y: (clientY - rect.top - panY.value) / zoom.value,
  }
}

function isModuleOnCanvas(modId: string): boolean {
  return nodes.value.some((n) => n.module === modId)
}

function addModuleNode(mod: PipelineModuleSpec, x?: number, y?: number) {
  if (mod.singleton && isModuleOnCanvas(mod.id)) {
    toast.info(`模块「${mod.label}」已在画布中`)
    const existing = nodes.value.find((n) => n.module === mod.id)
    if (existing) selectedNodeId.value = existing.id
    return
  }
  const baseId = mod.id.replace(/[^A-Za-z0-9_-]/g, '_')
  let id = baseId
  let seq = 2
  while (nodes.value.some((n) => n.id === id)) {
    id = `${baseId}_${seq++}`
  }
  const defaults: Record<string, unknown> = {}
  for (const field of mod.params_schema) {
    if (field.default !== undefined && field.default !== null) {
      defaults[field.name] = Array.isArray(field.default) ? [...field.default] : field.default
    }
  }
  const newNode: PipelineNode = {
    id,
    module: mod.id,
    x: Math.round(x ?? mod.default_x ?? 420),
    y: Math.round(y ?? mod.default_y ?? 220),
    enabled: true,
    params: defaults,
  }
  nodes.value.push(newNode)
  selectedNodeId.value = newNode.id
  selectedEdgeId.value = null
  if (isBuiltin.value) switchToCustomCopyName()
  void runValidate()
}

const canDeleteCurrent = computed(() => {
  const currentMeta = templates.value.find((t) => t.name === currentName.value)
  return Boolean(
    currentMeta &&
      !currentMeta.builtin &&
      draftName.value.trim().toLowerCase() === currentName.value &&
      currentName.value !== defaultName.value,
  )
})

let validateSeq = 0
let fitTimer: ReturnType<typeof setTimeout> | undefined

function switchToCustomCopyName() {
  if (!isBuiltin.value) return
  isBuiltin.value = false
  if (templates.value.some((t) => t.name === draftName.value && t.builtin)) {
    const base = draftName.value.replace(/-custom(-\d+)?$/, '')
    let candidate = `${base}-custom`
    let seq = 2
    while (templates.value.some((t) => t.name === candidate)) {
      candidate = `${base}-custom-${seq++}`
    }
    draftName.value = candidate
    draftTitle.value = `${draftTitle.value || currentName.value}（自定义）`
  }
}

function onPaletteDragStart(ev: DragEvent, mod: PipelineModuleSpec) {
  ev.dataTransfer?.setData('application/x-bacmap-module', mod.id)
  if (ev.dataTransfer) ev.dataTransfer.effectAllowed = 'copy'
}

function onCanvasDrop(ev: DragEvent) {
  const modId = ev.dataTransfer?.getData('application/x-bacmap-module')
  if (!modId) return
  const mod = moduleMap.value.get(modId)
  if (!mod) return
  const pos = clientToCanvas(ev.clientX, ev.clientY)
  addModuleNode(mod, pos.x - NODE_WIDTH / 2, pos.y - 24)
}

function onNodePointerDown(ev: PointerEvent, node: PipelineNode) {
  if ((ev.target as HTMLElement).closest('.port-dot, .node-action')) return
  ev.stopPropagation()
  selectedNodeId.value = node.id
  selectedEdgeId.value = null
  draggingNode.value = {
    id: node.id,
    startClientX: ev.clientX,
    startClientY: ev.clientY,
    origX: node.x,
    origY: node.y,
  }
}

function onCanvasPointerDown(ev: PointerEvent) {
  if ((ev.target as HTMLElement).closest('.pipe-node, .edge-hit, .edge-del')) return
  selectedNodeId.value = null
  selectedEdgeId.value = null
  panning.value = {
    startClientX: ev.clientX,
    startClientY: ev.clientY,
    origPanX: panX.value,
    origPanY: panY.value,
  }
}

function onOutputPortPointerDown(ev: PointerEvent, node: PipelineNode, port: PipelinePortSpec) {
  ev.stopPropagation()
  const pos = clientToCanvas(ev.clientX, ev.clientY)
  connecting.value = {
    sourceNodeId: node.id,
    sourcePort: port.name,
    portType: port.port_type,
    curX: pos.x,
    curY: pos.y,
  }
}

function onInputPortPointerUp(ev: PointerEvent, node: PipelineNode, port: PipelinePortSpec) {
  if (!connecting.value) return
  ev.stopPropagation()
  const src = connecting.value
  connecting.value = null
  if (src.sourceNodeId === node.id) {
    toast.err('不能将节点连接到自身')
    return
  }
  if (!portCompatible(src.portType, port.port_type)) {
    toast.err(`端口不兼容：${src.portType} 无法连接到 ${port.port_type}`)
    return
  }
  const dup = edges.value.some(
    (e) =>
      e.source === src.sourceNodeId &&
      e.source_port === src.sourcePort &&
      e.target === node.id &&
      e.target_port === port.name,
  )
  if (dup) {
    toast.info('该连线已存在')
    return
  }
  if (!port.multiple) {
    edges.value = edges.value.filter(
      (e) => !(e.target === node.id && e.target_port === port.name),
    )
  }
  edges.value.push({
    id: `e_${src.sourceNodeId}_${src.sourcePort}__${node.id}_${port.name}_${Date.now()}`,
    source: src.sourceNodeId,
    source_port: src.sourcePort,
    target: node.id,
    target_port: port.name,
  })
  if (isBuiltin.value) switchToCustomCopyName()
  void runValidate()
}

function onWindowPointerMove(ev: PointerEvent) {
  if (draggingNode.value) {
    const d = draggingNode.value
    const target = nodes.value.find((n) => n.id === d.id)
    if (target) {
      target.x = Math.round(d.origX + (ev.clientX - d.startClientX) / zoom.value)
      target.y = Math.round(d.origY + (ev.clientY - d.startClientY) / zoom.value)
    }
    return
  }
  if (panning.value) {
    panX.value = panning.value.origPanX + (ev.clientX - panning.value.startClientX)
    panY.value = panning.value.origPanY + (ev.clientY - panning.value.startClientY)
    return
  }
  if (connecting.value) {
    const pos = clientToCanvas(ev.clientX, ev.clientY)
    connecting.value.curX = pos.x
    connecting.value.curY = pos.y
  }
}

function onWindowPointerUp() {
  draggingNode.value = null
  panning.value = null
  connecting.value = null
}

function onWheel(ev: WheelEvent) {
  if (!ev.ctrlKey && !ev.metaKey) return
  ev.preventDefault()
  const delta = ev.deltaY > 0 ? -0.08 : 0.08
  zoom.value = Math.max(0.4, Math.min(1.6, Number((zoom.value + delta).toFixed(2))))
}

function onKeyDown(ev: KeyboardEvent) {
  if (ev.key !== 'Delete' && ev.key !== 'Backspace') return
  const active = document.activeElement?.tagName
  if (active === 'INPUT' || active === 'TEXTAREA' || active === 'SELECT') return
  if (selectedEdgeId.value) {
    removeEdge(selectedEdgeId.value)
  } else if (selectedNodeId.value) {
    removeNode(selectedNodeId.value)
  }
}

function removeEdge(edgeId: string) {
  edges.value = edges.value.filter((e) => e.id !== edgeId)
  if (selectedEdgeId.value === edgeId) selectedEdgeId.value = null
  if (isBuiltin.value) switchToCustomCopyName()
  void runValidate()
}

function removeNode(nodeId: string) {
  const node = nodes.value.find((n) => n.id === nodeId)
  if (!node) return
  const spec = moduleMap.value.get(node.module)
  if (spec?.required_in_pipeline) {
    toast.err(`「${spec.label}」是必选核心节点，不能移除`)
    return
  }
  nodes.value = nodes.value.filter((n) => n.id !== nodeId)
  edges.value = edges.value.filter((e) => e.source !== nodeId && e.target !== nodeId)
  if (selectedNodeId.value === nodeId) selectedNodeId.value = null
  if (isBuiltin.value) switchToCustomCopyName()
  void runValidate()
}

function autoLayout() {
  // 按 DAG 拓扑深度分层左→右自动排版
  const indeg = new Map<string, number>()
  const adj = new Map<string, string[]>()
  for (const n of nodes.value) {
    indeg.set(n.id, 0)
    adj.set(n.id, [])
  }
  for (const e of edges.value) {
    if (adj.has(e.source) && indeg.has(e.target)) {
      adj.get(e.source)!.push(e.target)
      indeg.set(e.target, (indeg.get(e.target) ?? 0) + 1)
    }
  }
  const layer = new Map<string, number>()
  const queue = nodes.value.filter((n) => (indeg.get(n.id) ?? 0) === 0).map((n) => n.id)
  for (const id of queue) layer.set(id, 0)
  while (queue.length) {
    const cur = queue.shift()!
    const curL = layer.get(cur) ?? 0
    for (const nxt of adj.get(cur) ?? []) {
      layer.set(nxt, Math.max(layer.get(nxt) ?? 0, curL + 1))
      const d = (indeg.get(nxt) ?? 1) - 1
      indeg.set(nxt, d)
      if (d === 0) queue.push(nxt)
    }
  }
  const buckets = new Map<number, PipelineNode[]>()
  for (const n of nodes.value) {
    const l = layer.get(n.id) ?? 0
    if (!buckets.has(l)) buckets.set(l, [])
    buckets.get(l)!.push(n)
  }
  for (const [l, list] of buckets.entries()) {
    let yCursor = 40
    for (const n of list) {
      n.x = 40 + l * 290
      n.y = yCursor
      yCursor += nodeHeight(n) + 34
    }
  }
  fitView()
}

function fitView() {
  const rect = canvasRef.value?.getBoundingClientRect()
  if (!rect || !nodes.value.length) return
  const minX = Math.min(...nodes.value.map((n) => n.x))
  const minY = Math.min(...nodes.value.map((n) => n.y))
  const maxX = Math.max(...nodes.value.map((n) => n.x + NODE_WIDTH))
  const maxY = Math.max(...nodes.value.map((n) => n.y + nodeHeight(n)))
  const w = Math.max(300, maxX - minX + 80)
  const h = Math.max(200, maxY - minY + 80)
  const nextZoom = Math.max(0.45, Math.min(1.05, Math.min(rect.width / w, rect.height / h)))
  zoom.value = Number(nextZoom.toFixed(2))
  panX.value = Math.round(40 - minX * zoom.value)
  panY.value = Math.round(40 - minY * zoom.value)
}

async function loadAll(selectName?: string) {
  const token = loadAllGuard.next()
  loading.value = true
  try {
    const [modRes, listRes] = await Promise.all([
      api.listPipelineModules(),
      api.listPipelines(),
    ])
    if (unmounted || !loadAllGuard.isCurrent(token)) return
    modules.value = modRes.items
    customDirHint.value = modRes.custom_rules_dir_hint
    customCount.value = modRes.custom_count
    templates.value = listRes.items
    defaultName.value = listRes.default
    const wanted = selectName || listRes.default || 'full'
    await loadTemplate(wanted)
  } catch (err) {
    if (!unmounted && loadAllGuard.isCurrent(token)) {
      toast.err(err instanceof Error ? err.message : '加载流程配置失败')
    }
  } finally {
    if (!unmounted && loadAllGuard.isCurrent(token)) loading.value = false
  }
}

async function loadTemplate(name: string) {
  const token = loadGuard.next()
  validateSeq += 1
  validating.value = false
  try {
    const detail = await api.getPipeline(name)
    if (!loadGuard.isCurrent(token)) return
    currentName.value = detail.pipeline.name
    draftName.value = detail.pipeline.name
    draftTitle.value = detail.pipeline.title
    draftDesc.value = detail.pipeline.description
    isBuiltin.value = detail.pipeline.builtin
    nodes.value = detail.pipeline.nodes.map((n) => ({ ...n, params: { ...(n.params || {}) } }))
    edges.value = detail.pipeline.edges.map((e) => ({ ...e }))
    validation.value = detail.validation
    yamlText.value = detail.yaml
    selectedNodeId.value = null
    selectedEdgeId.value = null
    if (fitTimer !== undefined) clearTimeout(fitTimer)
    fitTimer = setTimeout(() => {
      fitTimer = undefined
      fitView()
    }, 30)
  } catch (err) {
    if (!loadGuard.isCurrent(token)) return
    toast.err(err instanceof Error ? err.message : `加载模板「${name}」失败`)
  }
}

async function runValidate() {
  const mySeq = ++validateSeq
  validating.value = true
  try {
    const res = await api.validatePipeline({
      name: draftName.value || 'draft',
      title: draftTitle.value,
      description: draftDesc.value,
      nodes: nodes.value,
      edges: edges.value,
    })
    if (mySeq !== validateSeq) return
    validation.value = res
    if (res.yaml) yamlText.value = res.yaml
  } catch (err) {
    if (mySeq === validateSeq) {
      toast.err(err instanceof Error ? err.message : '校验失败')
    }
  } finally {
    if (mySeq === validateSeq) validating.value = false
  }
}

async function applyYamlToCanvas() {
  const mySeq = ++validateSeq
  validating.value = true
  try {
    const res = await api.validatePipeline({ yaml_text: yamlText.value })
    if (mySeq !== validateSeq) return
    validation.value = res
    if (res.pipeline) {
      draftName.value = res.pipeline.name
      draftTitle.value = res.pipeline.title
      draftDesc.value = res.pipeline.description
      isBuiltin.value = false
      nodes.value = res.pipeline.nodes
      edges.value = res.pipeline.edges
      toast.ok('已将 YAML 同步至可视化画布')
      fitView()
    } else if (!res.valid) {
      toast.err(res.errors[0] || 'YAML 格式无效')
    }
  } catch (err) {
    if (mySeq === validateSeq) {
      toast.err(err instanceof Error ? err.message : 'YAML 解析失败')
    }
  } finally {
    if (mySeq === validateSeq) validating.value = false
  }
}

async function saveDraft(alsoDefault = false) {
  if (isBuiltin.value) {
    switchToCustomCopyName()
  }
  const slug = draftName.value.trim().toLowerCase()
  if (!/^[a-z0-9][a-z0-9_-]{0,63}$/.test(slug)) {
    toast.err('模板标识仅支持小写字母、数字、- 和 _')
    return
  }
  saving.value = true
  try {
    const res = await api.savePipeline(slug, {
      title: draftTitle.value.trim() || slug,
      description: draftDesc.value.trim(),
      nodes: nodes.value,
      edges: edges.value,
      set_default: alsoDefault,
    })
    toast.ok(alsoDefault ? `已保存「${slug}」并设为默认 analyze 流程` : `已保存流程模板「${slug}」`)
    await loadAll(res.pipeline.name)
  } catch (err) {
    toast.err(err instanceof Error ? err.message : '保存失败')
  } finally {
    saving.value = false
  }
}

async function setCurrentAsDefault() {
  saving.value = true
  try {
    const res = await api.setDefaultPipeline(currentName.value)
    defaultName.value = res.default
    toast.ok(`已将默认 analyze 流程切换为「${res.default}」`)
    const listRes = await api.listPipelines()
    templates.value = listRes.items
  } catch (err) {
    toast.err(err instanceof Error ? err.message : '设置默认失败')
  } finally {
    saving.value = false
  }
}

async function deleteCurrentTemplate() {
  if (!canDeleteCurrent.value) return
  saving.value = true
  try {
    await api.deletePipeline(currentName.value)
    toast.ok(`已删除模板「${currentName.value}」`)
    await loadAll(defaultName.value)
  } catch (err) {
    toast.err(err instanceof Error ? err.message : '删除失败')
  } finally {
    saving.value = false
  }
}

function duplicateAsNew() {
  const base = draftName.value.replace(/-custom(-\d+)?$/, '')
  let candidate = `${base}-custom`
  let n = 2
  while (templates.value.some((t) => t.name === candidate)) {
    candidate = `${base}-custom-${n++}`
  }
  isBuiltin.value = false
  draftName.value = candidate
  draftTitle.value = `${draftTitle.value || base} 副本`
  toast.info(`已复制为草稿「${candidate}」，修改后点击「保存模板」`)
}

function exportYamlFile() {
  const blob = new Blob([yamlText.value], { type: 'text/yaml;charset=utf-8' })
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = `${draftName.value || 'pipeline'}.yaml`
  a.click()
  window.setTimeout(() => URL.revokeObjectURL(url), 1000)
}

async function onImportYamlFile(ev: Event) {
  const file = (ev.target as HTMLInputElement).files?.[0]
  if (!file) return
  yamlText.value = await file.text()
  inspectorTab.value = 'yaml'
  await applyYamlToCanvas()
  ;(ev.target as HTMLInputElement).value = ''
}

function updateNodeParam(key: string, value: unknown) {
  if (!selectedNode.value) return
  selectedNode.value.params = { ...selectedNode.value.params, [key]: value }
  if (isBuiltin.value) switchToCustomCopyName()
  void runValidate()
}

function updateNumberParam(key: string, raw: string, fallback: unknown) {
  const trimmed = raw.trim()
  if (!trimmed) {
    if (fallback !== undefined && fallback !== null) {
      updateNodeParam(key, Number(fallback))
    }
    return
  }
  const num = Number(trimmed)
  if (Number.isFinite(num)) updateNodeParam(key, num)
}

function updateListParam(key: string, raw: string) {
  const arr = raw
    .split(',')
    .map((s) => s.trim())
    .filter(Boolean)
  updateNodeParam(key, arr)
}

function portColor(portType: string): string {
  const palette: Record<string, string> = {
    reads: '#38bdf8',
    clean_reads: '#818cf8',
    contigs: '#a78bfa',
    species_id: '#2dd4bf',
    checkm2: '#fbbf24',
    taxonomy_validation: '#14b8a6',
    snv_skf: '#f472b6',
    cgmlst_profile: '#ec4899',
    snp_cohort: '#f97316',
    any: '#60a5fa',
  }
  return palette[portType] ?? '#34d399'
}

onMounted(() => {
  breadcrumbs.set([{ label: '管理后台' }, { label: 'Analyze 流程编排' }])
  window.addEventListener('pointermove', onWindowPointerMove)
  window.addEventListener('pointerup', onWindowPointerUp)
  window.addEventListener('pointercancel', onWindowPointerUp)
  window.addEventListener('keydown', onKeyDown)
  void loadAll()
})

onBeforeUnmount(() => {
  unmounted = true
  loadAllGuard.invalidate()
  loadGuard.invalidate()
  validateSeq += 1
  if (fitTimer !== undefined) {
    clearTimeout(fitTimer)
    fitTimer = undefined
  }
  window.removeEventListener('pointermove', onWindowPointerMove)
  window.removeEventListener('pointerup', onWindowPointerUp)
  window.removeEventListener('pointercancel', onWindowPointerUp)
  window.removeEventListener('keydown', onKeyDown)
})
</script>

<template>
  <div class="pipe-page">
    <header class="pipe-toolbar">
      <div class="pipe-toolbar__left">
        <select
          class="pipe-select"
          :value="currentName"
          aria-label="选择分析流程模板"
          @change="loadTemplate(($event.target as HTMLSelectElement).value)"
        >
          <option v-for="tpl in templates" :key="tpl.name" :value="tpl.name">
            {{ tpl.title }} ({{ tpl.name }}){{ tpl.is_default ? ' · 默认' : '' }}{{ tpl.builtin ? ' [内置]' : '' }}
          </option>
        </select>
        <button class="btn-ghost" type="button" @click="duplicateAsNew">复制为新模板</button>
        <button class="btn-ghost" type="button" @click="autoLayout">自动排版</button>
        <button class="btn-ghost" type="button" @click="fitView">适应画布</button>
        <button class="btn-ghost" type="button" @click="yamlImportInput?.click()">导入 YAML</button>
        <input
          ref="yamlImportInput"
          type="file"
          accept=".yaml,.yml"
          style="display: none"
          @change="onImportYamlFile"
        />
        <button class="btn-ghost" type="button" @click="exportYamlFile">导出 YAML</button>
      </div>

      <div class="pipe-toolbar__right">
        <span
          v-if="validation"
          class="val-pill"
          :class="validation.valid ? 'val-pill--ok' : 'val-pill--err'"
        >
          {{ validation.valid ? `DAG 有效 · ${validation.enabled_modules.length} 模块` : `${validation.errors.length} 处校验错误` }}
        </span>
        <button class="btn-ghost" type="button" :disabled="validating" @click="runValidate">
          校验
        </button>
        <button
          v-if="!isBuiltin"
          class="btn-primary"
          type="button"
          :disabled="saving || !validation?.valid"
          @click="saveDraft(false)"
        >
          保存模板
        </button>
        <button
          class="btn-accent"
          type="button"
          :disabled="saving || !validation?.valid"
          @click="isBuiltin ? setCurrentAsDefault() : saveDraft(true)"
        >
          {{ currentName === defaultName && isBuiltin ? '当前已是默认流程' : '设为默认 analyze 流程' }}
        </button>
        <button
          v-if="canDeleteCurrent"
          class="btn-danger"
          type="button"
          :disabled="saving"
          @click="deleteCurrentTemplate"
        >
          删除
        </button>
      </div>
    </header>

    <div v-if="loading" class="pipe-loading">正在加载 .smk 模块与分析流程…</div>

    <div v-else class="pipe-studio">
      <!-- 左侧 .smk 模块库 -->
      <aside class="pipe-palette">
        <div class="pipe-palette__head">
          <div class="pipe-palette__title">Snakemake 模块库</div>
          <input
            v-model="paletteFilter"
            class="pipe-search"
            type="search"
            placeholder="筛选模块或 .smk…"
          />
          <div class="pipe-palette__hint">
            拖拽模块到右侧画布，或点击添加；本地自定义规则放置于
            <code>{{ customDirHint }}</code>（当前 {{ customCount }} 个）
          </div>
        </div>
        <div class="pipe-palette__list">
          <section v-for="group in groupedPalette" :key="group.category" class="pal-group">
            <div class="pal-group__title">
              <span class="pal-dot" :style="{ background: group.color }" />
              {{ group.label }}
            </div>
            <div
              v-for="mod in group.items"
              :key="mod.id"
              class="pal-item"
              :class="{ 'pal-item--used': mod.singleton && isModuleOnCanvas(mod.id) }"
              draggable="true"
              @dragstart="onPaletteDragStart($event, mod)"
              @click="addModuleNode(mod)"
            >
              <div class="pal-item__top">
                <span class="pal-item__name">{{ mod.label }}</span>
                <span class="pal-item__smk">{{ mod.smk_file.split('/').pop() }}</span>
              </div>
              <div class="pal-item__desc">{{ mod.description }}</div>
            </div>
          </section>
        </div>
      </aside>

      <!-- 中间可缩放/拖拽/鼠标连线画布 -->
      <main
        ref="canvasRef"
        class="pipe-canvas"
        @dragover.prevent
        @drop.prevent="onCanvasDrop"
        @pointerdown="onCanvasPointerDown"
        @wheel="onWheel"
      >
        <div class="canvas-hud">
          <span>拖动模块整理位置 · 从右侧输出圆点拉线到目标输入圆点建立路径 · 选中连线按 Delete 删除</span>
          <div class="zoom-controls">
            <button type="button" @click="zoom = Math.max(0.4, Number((zoom - 0.1).toFixed(2)))">−</button>
            <span>{{ Math.round(zoom * 100) }}%</span>
            <button type="button" @click="zoom = Math.min(1.6, Number((zoom + 0.1).toFixed(2)))">+</button>
          </div>
        </div>

        <div
          class="canvas-world"
          :style="{ transform: `translate(${panX}px, ${panY}px) scale(${zoom})` }"
        >
          <!-- SVG 连线层 -->
          <svg class="canvas-svg" width="3600" height="2400">
            <g v-for="item in renderedEdges" :key="item.edge.id">
              <path
                class="edge-hit"
                :d="item.d"
                fill="none"
                stroke="transparent"
                stroke-width="16"
                @click.stop="selectedEdgeId = item.edge.id; selectedNodeId = null"
              />
              <path
                class="edge-curve"
                :class="{ 'edge-curve--selected': selectedEdgeId === item.edge.id }"
                :d="item.d"
                fill="none"
                :stroke="selectedEdgeId === item.edge.id ? '#f8fafc' : item.color"
                :stroke-width="selectedEdgeId === item.edge.id ? 3 : 2"
              />
              <g
                v-if="selectedEdgeId === item.edge.id"
                class="edge-del"
                :transform="`translate(${item.midX}, ${item.midY})`"
                @click.stop="removeEdge(item.edge.id)"
              >
                <circle r="10" fill="#ef4444" />
                <text text-anchor="middle" dy="4" fill="#fff" font-size="12" font-weight="700">×</text>
              </g>
            </g>

            <path
              v-if="connectingPath"
              class="edge-draft"
              :d="connectingPath"
              fill="none"
              :stroke="portColor(connecting?.portType ?? 'any')"
              stroke-width="2.5"
              stroke-dasharray="6 4"
            />
          </svg>

          <!-- 节点层 -->
          <div
            v-for="node in nodes"
            :key="node.id"
            class="pipe-node"
            :class="{
              'pipe-node--selected': selectedNodeId === node.id,
              'pipe-node--disabled': !node.enabled,
            }"
            :style="{
              left: `${node.x}px`,
              top: `${node.y}px`,
              width: `${NODE_WIDTH}px`,
              minHeight: `${nodeHeight(node)}px`,
            }"
            @pointerdown="onNodePointerDown($event, node)"
          >
            <div
              class="pipe-node__head"
              :style="{
                borderTopColor:
                  CATEGORY_META[moduleMap.get(node.module)?.category ?? 'typing']?.color ?? '#38bdf8',
              }"
            >
              <div class="pipe-node__title">
                <strong>{{ moduleMap.get(node.module)?.label ?? node.module }}</strong>
                <span class="pipe-node__smk">
                  {{ moduleMap.get(node.module)?.smk_file.split('/').pop() ?? '' }}
                </span>
              </div>
              <button
                v-if="!moduleMap.get(node.module)?.required_in_pipeline"
                class="node-action"
                type="button"
                title="从画布移除模块"
                @click.stop="removeNode(node.id)"
              >
                <Icon name="x" :size="13" />
              </button>
            </div>

            <div class="pipe-node__ports">
              <div class="port-col port-col--in">
                <div
                  v-for="port in moduleMap.get(node.module)?.inputs ?? []"
                  :key="port.name"
                  class="port-row"
                >
                  <span
                    class="port-dot port-dot--in"
                    :class="{
                      'port-dot--compat':
                        connecting &&
                        connecting.sourceNodeId !== node.id &&
                        portCompatible(connecting.portType, port.port_type),
                      'port-dot--incompat':
                        connecting &&
                        (connecting.sourceNodeId === node.id ||
                          !portCompatible(connecting.portType, port.port_type)),
                    }"
                    :style="{ borderColor: portColor(port.port_type) }"
                    :title="`输入 ${port.name} (${port.port_type})`"
                    @pointerup="onInputPortPointerUp($event, node, port)"
                  />
                  <span class="port-label">{{ port.label || port.name }}</span>
                </div>
              </div>

              <div class="port-col port-col--out">
                <div
                  v-for="port in moduleMap.get(node.module)?.outputs ?? []"
                  :key="port.name"
                  class="port-row port-row--out"
                >
                  <span class="port-label">{{ port.label || port.name }}</span>
                  <span
                    class="port-dot port-dot--out"
                    :style="{ background: portColor(port.port_type) }"
                    :title="`拖拽输出 ${port.name} (${port.port_type}) 到下游输入口`"
                    @pointerdown="onOutputPortPointerDown($event, node, port)"
                  />
                </div>
              </div>
            </div>
          </div>
        </div>
      </main>

      <!-- 右侧属性检查器 & YAML 预览 -->
      <aside class="pipe-inspector">
        <div class="insp-tabs">
          <button
            type="button"
            :class="{ active: inspectorTab === 'node' }"
            @click="inspectorTab = 'node'"
          >
            流程与节点属性
          </button>
          <button
            type="button"
            :class="{ active: inspectorTab === 'yaml' }"
            @click="inspectorTab = 'yaml'"
          >
            校验与 YAML
          </button>
        </div>

        <div v-if="inspectorTab === 'node'" class="insp-body">
          <section class="insp-card">
            <div class="insp-card__title">模板信息</div>
            <label class="insp-field">
              <span>模板标识（slug）</span>
              <input v-model="draftName" :disabled="isBuiltin" placeholder="my-surveillance" />
            </label>
            <label class="insp-field">
              <span>显示名称</span>
              <input v-model="draftTitle" :disabled="isBuiltin" placeholder="自定义分析流程" />
            </label>
            <label class="insp-field">
              <span>说明</span>
              <textarea v-model="draftDesc" rows="2" :disabled="isBuiltin" />
            </label>
            <p v-if="isBuiltin" class="insp-hint">
              当前为只读内置模板。拖拽修改或点击「复制为新模板」可另存为自定义模板。
            </p>
          </section>

          <section v-if="selectedNode && selectedModule" class="insp-card">
            <div class="insp-card__title">{{ selectedModule.label }}</div>
            <div class="insp-meta">
              <code>{{ selectedModule.smk_file }}</code>
              <span>节点 ID：{{ selectedNode.id }}</span>
            </div>
            <p class="insp-hint">{{ selectedModule.description }}</p>

            <div v-if="selectedModule.params_schema.length" class="insp-params">
              <div class="insp-sub">模块参数</div>
              <div
                v-for="field in selectedModule.params_schema"
                :key="field.name"
                class="insp-field"
              >
                <span>{{ field.label || field.name }}</span>
                <input
                  v-if="field.kind === 'boolean'"
                  type="checkbox"
                  :checked="Boolean(selectedNode.params[field.name] ?? field.default)"
                  @change="updateNodeParam(field.name, ($event.target as HTMLInputElement).checked)"
                />
                <select
                  v-else-if="field.kind === 'enum'"
                  :value="String(selectedNode.params[field.name] ?? field.default ?? '')"
                  @change="updateNodeParam(field.name, ($event.target as HTMLSelectElement).value)"
                >
                  <option v-for="ch in field.choices" :key="ch" :value="ch">{{ ch }}</option>
                </select>
                <input
                  v-else-if="field.kind === 'number'"
                  type="number"
                  :min="field.min_value ?? undefined"
                  :max="field.max_value ?? undefined"
                  :value="Number(selectedNode.params[field.name] ?? field.default ?? 0)"
                  @change="updateNumberParam(field.name, ($event.target as HTMLInputElement).value, field.default)"
                />
                <input
                  v-else-if="field.kind === 'string_list'"
                  type="text"
                  :value="Array.isArray(selectedNode.params[field.name]) ? (selectedNode.params[field.name] as string[]).join(', ') : ''"
                  placeholder="逗号分隔，如 vfdb, card"
                  @change="updateListParam(field.name, ($event.target as HTMLInputElement).value)"
                />
                <input
                  v-else
                  type="text"
                  :value="String(selectedNode.params[field.name] ?? field.default ?? '')"
                  @change="updateNodeParam(field.name, ($event.target as HTMLInputElement).value)"
                />
              </div>
            </div>

            <div class="insp-sub">关联连线（{{ selectedNodeEdges.length }}）</div>
            <div v-for="e in selectedNodeEdges" :key="e.id" class="insp-edge-row">
              <span>{{ e.source }}.{{ e.source_port }} → {{ e.target }}.{{ e.target_port }}</span>
              <button type="button" @click="removeEdge(e.id)">断开</button>
            </div>
          </section>

          <section v-else class="insp-card">
            <div class="insp-hint">点击画布中的任意 `.smk` 模块节点以编辑其参数与上下游连线。</div>
          </section>
        </div>

        <div v-else class="insp-body">
          <section v-if="validation" class="insp-card">
            <div class="insp-card__title">DAG 校验结果</div>
            <ul v-if="validation.errors.length" class="insp-err-list">
              <li v-for="(err, i) in validation.errors" :key="i">{{ err }}</li>
            </ul>
            <p v-else class="insp-ok">所有节点、端口契约与无环拓扑校验均通过。</p>
            <div v-if="validation.topological_order.length" class="insp-order">
              <strong>执行顺序：</strong>
              <span>{{ validation.topological_order.join(' → ') }}</span>
            </div>
          </section>

          <section class="insp-card insp-yaml-card">
            <div class="insp-yaml-head">
              <span>YAML 配置（可同步至 CLI 使用）</span>
              <button class="btn-ghost btn-sm" type="button" @click="applyYamlToCanvas">
                从 YAML 同步到画布
              </button>
            </div>
            <textarea v-model="yamlText" class="yaml-editor" spellcheck="false" />
          </section>
        </div>
      </aside>
    </div>
  </div>
</template>

<style scoped>
.pipe-page {
  display: flex;
  flex-direction: column;
  height: calc(100vh - 64px);
  gap: 12px;
  padding: 12px 16px 16px;
}
.pipe-toolbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 10px 14px;
  background: var(--bg-surface);
  border: 1px solid var(--border);
  border-radius: 10px;
}
.pipe-toolbar__left,
.pipe-toolbar__right {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}
.pipe-select {
  min-width: 240px;
  padding: 6px 10px;
  background: var(--bg-elevated, var(--bg));
  color: var(--text);
  border: 1px solid var(--border);
  border-radius: 7px;
  font-size: 13px;
}
.btn-ghost,
.btn-primary,
.btn-accent,
.btn-danger {
  padding: 6px 12px;
  border-radius: 7px;
  font-size: 12.5px;
  font-weight: 500;
  cursor: pointer;
  border: 1px solid var(--border);
  background: transparent;
  color: var(--text);
}
.btn-ghost:hover {
  background: var(--bg-hover, rgba(255, 255, 255, 0.06));
}
.btn-primary {
  background: var(--accent);
  color: #071218;
  border-color: transparent;
  font-weight: 600;
}
.btn-accent {
  background: rgba(45, 212, 191, 0.16);
  color: var(--accent);
  border-color: rgba(45, 212, 191, 0.45);
}
.btn-danger {
  color: #f87171;
  border-color: rgba(248, 113, 113, 0.4);
}
.btn-sm {
  padding: 3px 8px;
  font-size: 11.5px;
}
.val-pill {
  padding: 4px 10px;
  border-radius: 999px;
  font-size: 12px;
  font-weight: 600;
}
.val-pill--ok {
  background: rgba(52, 211, 153, 0.15);
  color: #34d399;
}
.val-pill--err {
  background: rgba(248, 113, 113, 0.18);
  color: #f87171;
}
.pipe-loading {
  padding: 48px;
  text-align: center;
  color: var(--text-muted);
}
.pipe-studio {
  display: grid;
  grid-template-columns: 260px 1fr 310px;
  gap: 12px;
  flex: 1;
  min-height: 0;
}
.pipe-palette,
.pipe-inspector {
  display: flex;
  flex-direction: column;
  background: var(--bg-surface);
  border: 1px solid var(--border);
  border-radius: 10px;
  overflow: hidden;
  min-height: 0;
}
.pipe-palette__head {
  padding: 12px;
  border-bottom: 1px solid var(--border);
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.pipe-palette__title {
  font-weight: 600;
  font-size: 13.5px;
}
.pipe-search {
  width: 100%;
  padding: 6px 9px;
  border-radius: 6px;
  border: 1px solid var(--border);
  background: var(--bg);
  color: var(--text);
  font-size: 12.5px;
}
.pipe-palette__hint {
  font-size: 11.5px;
  color: var(--text-muted);
  line-height: 1.4;
}
.pipe-palette__list {
  overflow-y: auto;
  padding: 10px;
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.pal-group__title {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 11.5px;
  font-weight: 600;
  color: var(--text-muted);
  margin-bottom: 6px;
}
.pal-dot {
  width: 8px;
  height: 8px;
  border-radius: 999px;
}
.pal-item {
  padding: 8px 9px;
  border: 1px solid var(--border);
  border-radius: 8px;
  margin-bottom: 6px;
  cursor: grab;
  background: var(--bg);
  transition: border-color 0.15s, transform 0.12s;
}
.pal-item:hover {
  border-color: var(--accent);
}
.pal-item--used {
  opacity: 0.62;
}
.pal-item__top {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 6px;
}
.pal-item__name {
  font-size: 12.5px;
  font-weight: 600;
}
.pal-item__smk {
  font-family: var(--font-mono, monospace);
  font-size: 10.5px;
  color: var(--text-muted);
}
.pal-item__desc {
  margin-top: 3px;
  font-size: 11px;
  color: var(--text-muted);
  line-height: 1.35;
}
.pipe-canvas {
  position: relative;
  overflow: hidden;
  border-radius: 10px;
  border: 1px solid var(--border);
  background-color: var(--bg);
  background-image: radial-gradient(rgba(148, 163, 184, 0.22) 1px, transparent 1px);
  background-size: 20px 20px;
  user-select: none;
  cursor: grab;
}
.canvas-hud {
  position: absolute;
  top: 10px;
  left: 12px;
  right: 12px;
  z-index: 5;
  display: flex;
  justify-content: space-between;
  align-items: center;
  pointer-events: none;
  font-size: 11.5px;
  color: var(--text-muted);
}
.canvas-hud > span {
  background: rgba(10, 16, 26, 0.72);
  padding: 4px 10px;
  border-radius: 999px;
  border: 1px solid var(--border);
}
.zoom-controls {
  display: flex;
  align-items: center;
  gap: 6px;
  pointer-events: auto;
  background: var(--bg-surface);
  border: 1px solid var(--border);
  border-radius: 7px;
  padding: 2px 6px;
}
.zoom-controls button {
  background: transparent;
  border: none;
  color: var(--text);
  cursor: pointer;
  padding: 2px 6px;
  font-size: 14px;
}
.canvas-world {
  position: absolute;
  top: 0;
  left: 0;
  transform-origin: 0 0;
}
.canvas-svg {
  position: absolute;
  top: 0;
  left: 0;
  overflow: visible;
  pointer-events: none;
}
.edge-hit,
.edge-del {
  pointer-events: auto;
  cursor: pointer;
}
.pipe-node {
  position: absolute;
  background: var(--bg-surface);
  border: 1px solid var(--border);
  border-radius: 10px;
  box-shadow: 0 8px 22px rgba(0, 0, 0, 0.25);
  cursor: move;
}
.pipe-node--selected {
  border-color: var(--accent);
  box-shadow: 0 0 0 2px rgba(45, 212, 191, 0.3), 0 10px 24px rgba(0, 0, 0, 0.32);
}
.pipe-node--disabled {
  opacity: 0.5;
}
.pipe-node__head {
  height: 44px;
  padding: 6px 10px;
  border-top: 3px solid #38bdf8;
  border-bottom: 1px solid var(--border);
  border-radius: 9px 9px 0 0;
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 6px;
}
.pipe-node__title {
  display: flex;
  flex-direction: column;
  min-width: 0;
}
.pipe-node__title strong {
  font-size: 12.5px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.pipe-node__smk {
  font-family: var(--font-mono, monospace);
  font-size: 10px;
  color: var(--text-muted);
}
.node-action {
  background: transparent;
  border: none;
  color: var(--text-muted);
  cursor: pointer;
  padding: 2px;
  border-radius: 4px;
}
.node-action:hover {
  color: #f87171;
  background: rgba(248, 113, 113, 0.12);
}
.pipe-node__ports {
  display: flex;
  justify-content: space-between;
  padding: 10px 0;
  gap: 8px;
}
.port-col {
  display: flex;
  flex-direction: column;
}
.port-row {
  height: 26px;
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 11px;
  color: var(--text-muted);
}
.port-row--out {
  justify-content: flex-end;
}
.port-dot {
  width: 12px;
  height: 12px;
  border-radius: 999px;
  flex-shrink: 0;
  cursor: crosshair;
  transition: transform 0.12s, box-shadow 0.12s;
}
.port-dot--in {
  margin-left: -6px;
  background: var(--bg);
  border: 2.5px solid #38bdf8;
}
.port-dot--out {
  margin-right: -6px;
  border: 2px solid var(--bg);
}
.port-dot:hover,
.port-dot--compat {
  transform: scale(1.35);
  box-shadow: 0 0 0 4px rgba(45, 212, 191, 0.35);
}
.port-dot--incompat {
  opacity: 0.25;
}
.port-label {
  white-space: nowrap;
}
.insp-tabs {
  display: grid;
  grid-template-columns: 1fr 1fr;
  border-bottom: 1px solid var(--border);
}
.insp-tabs button {
  padding: 10px;
  background: transparent;
  border: none;
  color: var(--text-muted);
  font-size: 12.5px;
  font-weight: 600;
  cursor: pointer;
}
.insp-tabs button.active {
  color: var(--accent);
  border-bottom: 2px solid var(--accent);
}
.insp-body {
  padding: 12px;
  overflow-y: auto;
  display: flex;
  flex-direction: column;
  gap: 12px;
  flex: 1;
}
.insp-card {
  background: var(--bg);
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 10px;
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.insp-card__title {
  font-weight: 600;
  font-size: 13px;
}
.insp-meta {
  display: flex;
  justify-content: space-between;
  font-size: 11px;
  color: var(--text-muted);
}
.insp-field {
  display: flex;
  flex-direction: column;
  gap: 4px;
  font-size: 12px;
}
.insp-field input[type='text'],
.insp-field input[type='number'],
.insp-field input:not([type]),
.insp-field select,
.insp-field textarea {
  width: 100%;
  padding: 5px 8px;
  border-radius: 6px;
  border: 1px solid var(--border);
  background: var(--bg-surface);
  color: var(--text);
  font-size: 12px;
}
.insp-sub {
  font-size: 11.5px;
  font-weight: 600;
  color: var(--text-muted);
  margin-top: 4px;
}
.insp-hint {
  font-size: 11.5px;
  color: var(--text-muted);
  margin: 0;
  line-height: 1.4;
}
.insp-edge-row {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 6px;
  font-size: 11px;
  font-family: var(--font-mono, monospace);
}
.insp-edge-row button {
  border: 1px solid var(--border);
  background: transparent;
  color: #f87171;
  border-radius: 4px;
  padding: 2px 6px;
  font-size: 11px;
  cursor: pointer;
}
.insp-err-list {
  margin: 0;
  padding-left: 16px;
  color: #f87171;
  font-size: 12px;
}
.insp-ok {
  margin: 0;
  color: #34d399;
  font-size: 12px;
}
.insp-order {
  font-size: 11.5px;
  color: var(--text-muted);
  line-height: 1.5;
}
.insp-yaml-card {
  flex: 1;
  min-height: 280px;
}
.insp-yaml-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  font-size: 12px;
  font-weight: 600;
}
.yaml-editor {
  flex: 1;
  min-height: 240px;
  width: 100%;
  font-family: var(--font-mono, monospace);
  font-size: 11.5px;
  line-height: 1.45;
  padding: 8px;
  border-radius: 6px;
  border: 1px solid var(--border);
  background: var(--bg-surface);
  color: var(--text);
  resize: vertical;
}
</style>
