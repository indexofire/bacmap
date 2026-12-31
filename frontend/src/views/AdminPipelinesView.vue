<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import Icon from '../components/Icon.vue'
import { api } from '../api'
import type {
  GsideDatabaseRow,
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

const NODE_WIDTH = 228
const NODE_HEADER_H = 48
const PORT_ROW_H = 26
const PORT_PAD_TOP = 10

const CATEGORY_META: Record<string, { label: string; color: string }> = {
  input: { label: '输入', color: 'var(--chart-5)' },
  preprocess: { label: '质控预处理', color: 'var(--chart-1)' },
  assembly: { label: '基因组组装', color: 'var(--chart-6)' },
  taxonomy: { label: '物种与分类', color: 'var(--st-ok-dot)' },
  qc_gate: { label: '质控门控', color: 'var(--chart-3)' },
  typing: { label: '分型与耐药', color: 'var(--chart-4)' },
  surveillance: { label: '溯源与队列', color: 'var(--accent)' },
  annotation: { label: '基因注释', color: 'var(--st-await-dot)' },
  output: { label: '报告汇总', color: 'var(--st-running-dot)' },
  custom: { label: '本地自定义 .smk', color: 'var(--chart-7)' },
}

const loading = ref(true)
const saving = ref(false)
const validating = ref(false)
const modules = ref<PipelineModuleSpec[]>([])
const gsideDatabases = ref<GsideDatabaseRow[]>([])
const customGsideDbInput = ref('')
const SINGLE_SPECIES_TIERS = ['marker', 'ani', 'mash', 'sourmash', 'gtdbtk'] as const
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
      const active =
        selectedEdgeId.value === e.id ||
        selectedNodeId.value === e.source ||
        selectedNodeId.value === e.target
      return {
        edge: e,
        d: bezierPath(p1.x, p1.y, p2.x, p2.y),
        midX: (p1.x + p2.x) / 2,
        midY: (p1.y + p2.y) / 2,
        active,
        selected: selectedEdgeId.value === e.id,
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
      n.x = 40 + l * 296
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
    const [modRes, listRes, gsideRes] = await Promise.all([
      api.listPipelineModules(),
      api.listPipelines(),
      api.selectionGside().catch(() => null),
    ])
    if (unmounted || !loadAllGuard.isCurrent(token)) return
    modules.value = modRes.items
    gsideDatabases.value = gsideRes?.databases ?? []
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
  if (unmounted) return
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
    if (unmounted || mySeq !== validateSeq) return
    validation.value = res
    if (res.yaml) yamlText.value = res.yaml
  } catch (err) {
    if (!unmounted && mySeq === validateSeq) {
      toast.err(err instanceof Error ? err.message : '校验失败')
    }
  } finally {
    if (!unmounted && mySeq === validateSeq) validating.value = false
  }
}

async function applyYamlToCanvas() {
  if (unmounted) return
  const mySeq = ++validateSeq
  validating.value = true
  try {
    const res = await api.validatePipeline({ yaml_text: yamlText.value })
    if (unmounted || mySeq !== validateSeq) return
    validation.value = res
    if (res.pipeline) {
      draftName.value = res.pipeline.name
      draftTitle.value = res.pipeline.title
      draftDesc.value = res.pipeline.description
      isBuiltin.value = false
      nodes.value = res.pipeline.nodes
      edges.value = res.pipeline.edges
      selectedNodeId.value = null
      selectedEdgeId.value = null
      toast.ok('已将 YAML 同步至可视化画布')
      fitView()
    } else if (!res.valid) {
      toast.err(res.errors[0] || 'YAML 格式无效')
    }
  } catch (err) {
    if (!unmounted && mySeq === validateSeq) {
      toast.err(err instanceof Error ? err.message : 'YAML 解析失败')
    }
  } finally {
    if (!unmounted && mySeq === validateSeq) validating.value = false
  }
}

async function saveDraft(alsoDefault = false) {
  if (saving.value || unmounted) return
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
    if (unmounted) return
    toast.ok(alsoDefault ? `已保存「${slug}」并设为默认流程` : `已保存流程模板「${slug}」`)
    await loadAll(res.pipeline.name)
  } catch (err) {
    if (!unmounted) toast.err(err instanceof Error ? err.message : '保存失败')
  } finally {
    if (!unmounted) saving.value = false
  }
}

async function setCurrentAsDefault() {
  if (saving.value || unmounted) return
  saving.value = true
  try {
    const res = await api.setDefaultPipeline(currentName.value)
    if (unmounted) return
    defaultName.value = res.default
    toast.ok(`已将默认流程切换为「${res.default}」`)
    const listRes = await api.listPipelines()
    if (unmounted) return
    templates.value = listRes.items
  } catch (err) {
    if (!unmounted) toast.err(err instanceof Error ? err.message : '设置默认失败')
  } finally {
    if (!unmounted) saving.value = false
  }
}

async function deleteCurrentTemplate() {
  if (saving.value || unmounted || !canDeleteCurrent.value) return
  const targetName = currentName.value
  saving.value = true
  try {
    await api.deletePipeline(targetName)
    if (unmounted) return
    toast.ok(`已删除模板「${targetName}」`)
    await loadAll(defaultName.value)
  } catch (err) {
    if (!unmounted) toast.err(err instanceof Error ? err.message : '删除失败')
  } finally {
    if (!unmounted) saving.value = false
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
  const input = ev.target as HTMLInputElement
  const file = input.files?.[0]
  if (!file || unmounted) return
  try {
    const content = await file.text()
    if (unmounted) return
    yamlText.value = content
    inspectorTab.value = 'yaml'
    await applyYamlToCanvas()
  } catch (err) {
    if (!unmounted) toast.err(err instanceof Error ? err.message : '读取 YAML 文件失败')
  } finally {
    input.value = ''
  }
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

function selectedSpeciesTiers(raw: unknown): string[] {
  const text = String(raw ?? 'marker').trim()
  if (!text || text === 'all') return []
  return text
    .split('+')
    .map((s) => s.trim())
    .filter((s) => (SINGLE_SPECIES_TIERS as readonly string[]).includes(s))
}

function toggleSpeciesModeTier(tier: string) {
  if (!selectedNode.value) return
  const cur = new Set(selectedSpeciesTiers(selectedNode.value.params.species_mode ?? 'marker'))
  if (cur.has(tier)) {
    cur.delete(tier)
  } else {
    cur.add(tier)
  }
  const ordered = SINGLE_SPECIES_TIERS.filter((t) => cur.has(t))
  updateNodeParam('species_mode', ordered.length ? ordered.join('+') : 'marker')
}

function speciesDbList(raw: unknown): string[] {
  return Array.isArray(raw) ? raw.map((x) => String(x).trim()).filter(Boolean) : []
}

function toggleSpeciesNodeDb(selector: string) {
  if (!selectedNode.value) return
  const cur = speciesDbList(selectedNode.value.params.species_db)
  const next = cur.includes(selector)
    ? cur.filter((item) => item !== selector)
    : [...cur, selector]
  updateNodeParam('species_db', next)
}

function addCustomSpeciesNodeDb() {
  if (!selectedNode.value) return
  const val = customGsideDbInput.value.trim()
  if (!val) return
  const cur = speciesDbList(selectedNode.value.params.species_db)
  if (!cur.includes(val)) {
    updateNodeParam('species_db', [...cur, val])
  }
  customGsideDbInput.value = ''
}

function gsideSelector(row: GsideDatabaseRow): string {
  return row.selector || `${row.mode}:${row.name}`
}

function portColor(portType: string): string {
  const palette: Record<string, string> = {
    reads: 'var(--chart-5)',
    clean_reads: 'var(--chart-1)',
    contigs: 'var(--chart-6)',
    species_id: 'var(--st-ok-dot)',
    checkm2: 'var(--chart-3)',
    taxonomy_validation: 'var(--chart-4)',
    snv_skf: 'var(--accent)',
    cgmlst_profile: 'var(--chart-2)',
    snp_cohort: 'var(--st-await-dot)',
    any: 'var(--st-running-dot)',
  }
  return palette[portType] ?? 'var(--chart-4)'
}

onMounted(() => {
  breadcrumbs.set([{ label: '管理后台' }, { label: '流程编排' }])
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
    <header class="pagehead pipe-head">
      <div>
        <div class="pagehead__overline">
          <span class="pagehead__icon"><Icon name="sliders" :size="14" /></span>
          系统
        </div>
        <h1 class="pagehead__title">流程编排</h1>
        <p class="pagehead__sub">
          拖拽编排 Snakemake 模块与端口连线，完成 DAG 拓扑校验后保存为自定义分析流程模板。
        </p>
      </div>
      <div class="pagehead__actions">
        <span
          v-if="validation"
          class="badge"
          :class="validation.valid ? 'badge--succeeded' : 'badge--failed'"
        >
          <span class="badge__dot" aria-hidden="true" />
          {{ validation.valid ? `DAG 有效 · ${validation.enabled_modules.length} 模块` : `${validation.errors.length} 处校验错误` }}
        </span>
        <button class="btn btn--ghost btn--sm" type="button" :disabled="validating" @click="runValidate">
          <span v-if="validating" class="spinner" />
          <Icon v-else name="shield-check" :size="13" />
          校验
        </button>
        <button
          v-if="!isBuiltin"
          class="btn btn--primary btn--sm"
          type="button"
          :disabled="saving || !validation?.valid"
          @click="saveDraft(false)"
        >
          <Icon name="save" :size="13" />
          保存模板
        </button>
        <button
          class="btn btn--sm"
          :class="currentName === defaultName && isBuiltin ? 'btn--ghost' : 'pipe-btn-accent'"
          type="button"
          :disabled="saving || !validation?.valid"
          @click="isBuiltin ? setCurrentAsDefault() : saveDraft(true)"
        >
          <Icon name="check" :size="13" />
          {{ currentName === defaultName && isBuiltin ? '当前已是默认流程' : '设为默认流程' }}
        </button>
        <button
          v-if="canDeleteCurrent"
          class="btn btn--danger btn--sm"
          type="button"
          :disabled="saving"
          @click="deleteCurrentTemplate"
        >
          <Icon name="trash" :size="13" />
          删除
        </button>
      </div>
    </header>

    <div class="pipe-toolbar">
      <div class="pipe-toolbar__left">
        <select
          class="select pipe-select"
          :value="currentName"
          aria-label="选择分析流程模板"
          @change="loadTemplate(($event.target as HTMLSelectElement).value)"
        >
          <option v-for="tpl in templates" :key="tpl.name" :value="tpl.name">
            {{ tpl.title }} ({{ tpl.name }}){{ tpl.is_default ? ' · 默认' : '' }}{{ tpl.builtin ? ' [内置]' : '' }}
          </option>
        </select>
        <button class="btn btn--ghost btn--sm" type="button" @click="duplicateAsNew">
          <Icon name="copy" :size="13" />
          复制为新模板
        </button>
        <button class="btn btn--ghost btn--sm" type="button" @click="autoLayout">
          <Icon name="grid" :size="13" />
          自动排版
        </button>
        <button class="btn btn--ghost btn--sm" type="button" @click="fitView">
          <Icon name="maximize" :size="13" />
          适应画布
        </button>
      </div>

      <div class="pipe-toolbar__right">
        <button class="btn btn--ghost btn--sm" type="button" @click="yamlImportInput?.click()">
          <Icon name="upload" :size="13" />
          导入 YAML
        </button>
        <input
          ref="yamlImportInput"
          type="file"
          accept=".yaml,.yml"
          style="display: none"
          @change="onImportYamlFile"
        />
        <button class="btn btn--ghost btn--sm" type="button" @click="exportYamlFile">
          <Icon name="download" :size="13" />
          导出 YAML
        </button>
      </div>
    </div>

    <div v-if="loading" class="card card--pad pipe-loading">
      <span class="spinner" />
      <span>正在加载 .smk 模块与分析流程…</span>
    </div>

    <div v-else class="pipe-studio">
      <!-- 左侧 .smk 模块库 -->
      <aside class="pipe-palette">
        <div class="pipe-palette__head">
          <div class="pipe-palette__title">Snakemake 模块库</div>
          <input
            v-model="paletteFilter"
            class="input pipe-search"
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

      <!-- 中间可缩放/拖拽/鼠标连线画布（制图纸底纹） -->
      <main
        ref="canvasRef"
        class="pipe-canvas canvas-paper"
        @dragover.prevent
        @drop.prevent="onCanvasDrop"
        @pointerdown="onCanvasPointerDown"
        @wheel="onWheel"
      >
        <div class="canvas-hud">
          <span class="canvas-hud__hint">
            拖动模块整理位置 · 从右侧输出圆点拉线到目标输入圆点建立路径 · 选中连线按 Delete 删除
          </span>
          <div class="zoom-controls">
            <button
              type="button"
              aria-label="缩小画布"
              @click="zoom = Math.max(0.4, Number((zoom - 0.1).toFixed(2)))"
            >
              −
            </button>
            <span class="mono">{{ Math.round(zoom * 100) }}%</span>
            <button
              type="button"
              aria-label="放大画布"
              @click="zoom = Math.min(1.6, Number((zoom + 0.1).toFixed(2)))"
            >
              +
            </button>
          </div>
        </div>

        <div
          class="canvas-world"
          :style="{ transform: `translate(${panX}px, ${panY}px) scale(${zoom})` }"
        >
          <!-- SVG 连线层（1.5px 墨色贝塞尔曲线，朱红高亮选中态） -->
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
                :class="{
                  'edge-curve--active': item.active,
                  'edge-curve--selected': item.selected,
                }"
                :d="item.d"
                fill="none"
                :stroke="item.active ? 'var(--accent)' : 'var(--text-3)'"
                :stroke-width="item.selected ? 2.25 : item.active ? 1.75 : 1.5"
              />
              <g
                v-if="item.selected"
                class="edge-del"
                :transform="`translate(${item.midX}, ${item.midY})`"
                @click.stop="removeEdge(item.edge.id)"
              >
                <circle r="10" fill="var(--st-fail-dot)" />
                <text
                  text-anchor="middle"
                  dy="4"
                  fill="var(--on-accent)"
                  font-size="12"
                  font-weight="700"
                >
                  ×
                </text>
              </g>
            </g>

            <path
              v-if="connectingPath"
              class="edge-draft"
              :d="connectingPath"
              fill="none"
              stroke="var(--accent)"
              stroke-width="2"
              stroke-dasharray="5 4"
            />
          </svg>

          <!-- 档案索引卡节点层 -->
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
                  CATEGORY_META[moduleMap.get(node.module)?.category ?? 'typing']?.color ?? 'var(--chart-4)',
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
              <input v-model="draftName" class="input" :disabled="isBuiltin" placeholder="my-surveillance" />
            </label>
            <label class="insp-field">
              <span>显示名称</span>
              <input v-model="draftTitle" class="input" :disabled="isBuiltin" placeholder="自定义分析流程" />
            </label>
            <label class="insp-field">
              <span>说明</span>
              <textarea v-model="draftDesc" class="textarea" rows="2" :disabled="isBuiltin" />
            </label>
            <p v-if="isBuiltin" class="insp-hint">
              当前为只读内置模板。拖拽修改或点击「复制为新模板」可另存为自定义模板。
            </p>
          </section>

          <section v-if="selectedNode && selectedModule" class="insp-card">
            <div class="insp-card__title">{{ selectedModule.label }}</div>
            <div class="insp-meta">
              <code>{{ selectedModule.smk_file }}</code>
              <span class="mono">节点 ID：{{ selectedNode.id }}</span>
            </div>
            <p class="insp-hint">{{ selectedModule.description }}</p>

            <div v-if="selectedModule.params_schema.length" class="insp-params">
              <div class="insp-sub">模块参数</div>
              <div
                v-for="field in selectedModule.params_schema"
                :key="field.name"
                class="insp-field"
                :class="{ 'insp-field--bool': field.kind === 'boolean' }"
              >
                <span>{{ field.label || field.name }}</span>
                <input
                  v-if="field.kind === 'boolean'"
                  class="insp-checkbox"
                  type="checkbox"
                  :checked="Boolean(selectedNode.params[field.name] ?? field.default)"
                  @change="updateNodeParam(field.name, ($event.target as HTMLInputElement).checked)"
                />
                <div
                  v-else-if="selectedNode.module === 'species' && field.name === 'species_mode'"
                  class="insp-species-picker"
                >
                  <div class="insp-chip-row">
                    <button
                      v-for="tier in SINGLE_SPECIES_TIERS"
                      :key="tier"
                      type="button"
                      class="insp-chip"
                      :class="{ 'is-active': selectedSpeciesTiers(selectedNode.params[field.name] ?? field.default).includes(tier) }"
                      @click="toggleSpeciesModeTier(tier)"
                    >
                      {{ tier }}
                    </button>
                    <button
                      type="button"
                      class="insp-chip"
                      :class="{ 'is-active': String(selectedNode.params[field.name] ?? field.default) === 'all' }"
                      @click="updateNodeParam('species_mode', 'all')"
                    >
                      all
                    </button>
                  </div>
                  <input
                    class="input mono"
                    type="text"
                    :value="String(selectedNode.params[field.name] ?? field.default ?? 'marker')"
                    placeholder="如 marker+ani 或 all"
                    @change="updateNodeParam(field.name, ($event.target as HTMLInputElement).value.trim() || 'marker')"
                  />
                </div>
                <div
                  v-else-if="selectedNode.module === 'species' && field.name === 'species_db'"
                  class="insp-species-picker"
                >
                  <div v-if="gsideDatabases.length" class="insp-chip-row">
                    <button
                      v-for="row in gsideDatabases"
                      :key="gsideSelector(row)"
                      type="button"
                      class="insp-chip mono"
                      :class="{ 'is-active': speciesDbList(selectedNode.params[field.name]).includes(gsideSelector(row)) }"
                      :title="`${gsideSelector(row)}${row.ready ? '（已就绪）' : '（未就绪）'}${row.description ? ' · ' + row.description : ''}`"
                      @click="toggleSpeciesNodeDb(gsideSelector(row))"
                    >
                      {{ gsideSelector(row) }}<span v-if="!row.ready" class="insp-chip__dim"> 未装</span>
                    </button>
                  </div>
                  <div class="insp-db-add">
                    <input
                      v-model="customGsideDbInput"
                      class="input mono"
                      type="text"
                      placeholder="layer:name 或本地路径，如 marker:cpin"
                      @keydown.enter.prevent="addCustomSpeciesNodeDb"
                    />
                    <button type="button" class="btn btn--ghost btn--sm" @click="addCustomSpeciesNodeDb">
                      添加
                    </button>
                  </div>
                  <div v-if="speciesDbList(selectedNode.params[field.name]).length" class="insp-chip-row">
                    <button
                      v-for="sel in speciesDbList(selectedNode.params[field.name])"
                      :key="`sel-${sel}`"
                      type="button"
                      class="insp-chip is-active mono"
                      title="点击移除"
                      @click="toggleSpeciesNodeDb(sel)"
                    >
                      {{ sel }} ×
                    </button>
                  </div>
                </div>
                <select
                  v-else-if="field.kind === 'enum'"
                  class="select"
                  :value="String(selectedNode.params[field.name] ?? field.default ?? '')"
                  @change="updateNodeParam(field.name, ($event.target as HTMLSelectElement).value)"
                >
                  <option v-for="ch in field.choices" :key="ch" :value="ch">{{ ch }}</option>
                </select>
                <input
                  v-else-if="field.kind === 'number'"
                  class="input"
                  type="number"
                  :min="field.min_value ?? undefined"
                  :max="field.max_value ?? undefined"
                  :value="Number(selectedNode.params[field.name] ?? field.default ?? 0)"
                  @change="updateNumberParam(field.name, ($event.target as HTMLInputElement).value, field.default)"
                />
                <input
                  v-else-if="field.kind === 'string_list'"
                  class="input"
                  type="text"
                  :value="Array.isArray(selectedNode.params[field.name]) ? (selectedNode.params[field.name] as string[]).join(', ') : ''"
                  placeholder="逗号分隔，如 vfdb, card"
                  @change="updateListParam(field.name, ($event.target as HTMLInputElement).value)"
                />
                <input
                  v-else
                  class="input"
                  type="text"
                  :value="String(selectedNode.params[field.name] ?? field.default ?? '')"
                  @change="updateNodeParam(field.name, ($event.target as HTMLInputElement).value)"
                />
              </div>
            </div>

            <div class="insp-sub">关联连线（{{ selectedNodeEdges.length }}）</div>
            <div v-for="e in selectedNodeEdges" :key="e.id" class="insp-edge-row">
              <span>{{ e.source }}.{{ e.source_port }} → {{ e.target }}.{{ e.target_port }}</span>
              <button class="btn btn--danger btn--sm pipe-edge-btn" type="button" @click="removeEdge(e.id)">
                断开
              </button>
            </div>
            <p v-if="!selectedNodeEdges.length" class="insp-hint">该节点暂无连线。</p>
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
              <span class="mono">{{ validation.topological_order.join(' → ') }}</span>
            </div>
          </section>

          <section class="insp-card insp-yaml-card">
            <div class="insp-yaml-head">
              <span>YAML 配置（可同步至 CLI 使用）</span>
              <button class="btn btn--ghost btn--sm" type="button" @click="applyYamlToCanvas">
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
  gap: var(--sp-3);
}

.pipe-head {
  margin-bottom: var(--sp-2);
  padding-bottom: var(--sp-4);
}

.pipe-btn-accent {
  border-color: var(--accent-line);
  background: var(--accent-soft);
  color: var(--accent);
}

.pipe-btn-accent:hover:not(:disabled) {
  background: var(--accent);
  border-color: var(--accent);
  color: var(--on-accent);
}

.pipe-toolbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 10px 14px;
  border: 1px solid var(--border);
  border-radius: var(--r-card);
  background: var(--panel);
}

.pipe-toolbar__left,
.pipe-toolbar__right {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}

.pipe-select {
  width: auto;
  min-width: 240px;
  min-height: 32px;
  padding: 4px 30px 4px 10px;
  font-size: var(--fs-xs);
}

.pipe-loading {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 10px;
  min-height: 220px;
  color: var(--text-3);
  font-size: var(--fs-sm);
}

.pipe-studio {
  display: grid;
  grid-template-columns: 264px minmax(0, 1fr) 316px;
  gap: var(--sp-3);
  height: max(620px, calc(100dvh - 270px));
  min-height: 580px;
}

.pipe-palette,
.pipe-inspector {
  display: flex;
  flex-direction: column;
  overflow: hidden;
  min-height: 0;
  border: 1px solid var(--border);
  border-radius: var(--r-card);
  background: var(--panel);
}

.pipe-palette__head {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 14px;
  border-bottom: 1px solid var(--border-subtle);
}

.pipe-palette__title {
  color: var(--text-1);
  font-family: var(--font-display);
  font-size: 16px;
  font-weight: 520;
}

.pipe-search {
  min-height: 32px;
  padding: 5px 10px;
  font-size: var(--fs-xs);
}

.pipe-palette__hint {
  color: var(--text-3);
  font-size: var(--fs-2xs);
  line-height: 1.45;
}

.pipe-palette__list {
  display: flex;
  flex-direction: column;
  gap: 14px;
  overflow-y: auto;
  padding: 12px;
}

.pal-group__title {
  display: flex;
  align-items: center;
  gap: 7px;
  margin-bottom: 6px;
  color: var(--text-3);
  font-size: var(--fs-2xs);
  font-weight: 600;
  letter-spacing: 0.1em;
  text-transform: uppercase;
}

.pal-dot {
  width: 7px;
  height: 7px;
  border-radius: 999px;
  flex: none;
}

.pal-item {
  padding: 8px 10px;
  margin-bottom: 6px;
  border: 1px solid var(--border);
  border-radius: var(--r-ctl);
  background: var(--surface);
  cursor: grab;
  transition:
    border-color var(--t-micro) var(--ease-out),
    background-color var(--t-micro) var(--ease-out);
}

.pal-item:hover {
  border-color: var(--accent);
  background: var(--surface-raised);
}

.pal-item--used {
  opacity: 0.6;
}

.pal-item__top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
}

.pal-item__name {
  color: var(--text-1);
  font-size: var(--fs-xs);
  font-weight: 600;
}

.pal-item__smk {
  color: var(--text-4);
  font-family: var(--font-mono);
  font-size: 10px;
}

.pal-item__desc {
  margin-top: 3px;
  color: var(--text-3);
  font-size: 11px;
  line-height: 1.4;
}

/* Drafting-paper canvas (extends global .canvas-paper) */
.pipe-canvas {
  position: relative;
  overflow: hidden;
  border: 1px solid var(--border);
  border-radius: var(--r-card);
  user-select: none;
  cursor: grab;
}

.pipe-canvas:active {
  cursor: grabbing;
}

.canvas-hud {
  position: absolute;
  top: 12px;
  right: 12px;
  left: 12px;
  z-index: 5;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  pointer-events: none;
  font-size: var(--fs-2xs);
  color: var(--text-3);
}

.canvas-hud__hint {
  padding: 5px 11px;
  border: 1px solid var(--border);
  border-radius: 999px;
  background: var(--surface-raised);
  color: var(--text-3);
}

.zoom-controls {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 2px 6px;
  border: 1px solid var(--border-strong);
  border-radius: var(--r-ctl);
  background: var(--surface-raised);
  color: var(--text-2);
  pointer-events: auto;
}

.zoom-controls button {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 24px;
  height: 24px;
  border: 0;
  border-radius: var(--r-sm);
  background: transparent;
  color: var(--text-2);
  font-size: 14px;
  cursor: pointer;
  transition: background-color var(--t-micro) var(--ease-out), color var(--t-micro) var(--ease-out);
}

.zoom-controls button:hover {
  background: var(--surface-hover);
  color: var(--text-1);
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

.edge-curve {
  transition: stroke var(--t-micro) var(--ease-out), stroke-width var(--t-micro) var(--ease-out);
}

.edge-hit,
.edge-del {
  pointer-events: auto;
  cursor: pointer;
}

/* Archival index-card pipeline node */
.pipe-node {
  position: absolute;
  border: 1px solid var(--border-strong);
  border-radius: var(--r-card);
  background: var(--surface-raised);
  box-shadow: 0 1px 0 var(--border-subtle);
  cursor: move;
  transition:
    border-color var(--t-micro) var(--ease-out),
    box-shadow var(--t-micro) var(--ease-out);
}

.pipe-node:hover {
  border-color: var(--control-border-hover);
}

.pipe-node--selected {
  border-color: var(--accent);
  box-shadow: 0 0 0 3px var(--focus-ring);
}

.pipe-node--disabled {
  opacity: 0.5;
}

.pipe-node__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
  height: 48px;
  padding: 6px 10px 6px 12px;
  border-top: 3px solid var(--chart-4);
  border-bottom: 1px solid var(--border-subtle);
  border-radius: calc(var(--r-card) - 1px) calc(var(--r-card) - 1px) 0 0;
  background: var(--panel);
}

.pipe-node--selected .pipe-node__head {
  background: var(--accent-soft);
}

.pipe-node__title {
  display: flex;
  flex-direction: column;
  min-width: 0;
}

.pipe-node__title strong {
  overflow: hidden;
  color: var(--text-1);
  font-family: var(--font-display);
  font-size: 14px;
  font-weight: 560;
  line-height: 1.2;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.pipe-node__smk {
  overflow: hidden;
  color: var(--text-4);
  font-family: var(--font-mono);
  font-size: 10px;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.node-action {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 22px;
  height: 22px;
  border: 0;
  border-radius: var(--r-sm);
  background: transparent;
  color: var(--text-4);
  cursor: pointer;
  flex-shrink: 0;
  transition: background-color var(--t-micro) var(--ease-out), color var(--t-micro) var(--ease-out);
}

.node-action:hover {
  background: var(--st-fail-bg);
  color: var(--st-fail-text);
}

.pipe-node__ports {
  display: flex;
  justify-content: space-between;
  gap: 8px;
  padding: 10px 0;
}

.port-col {
  display: flex;
  flex-direction: column;
}

.port-row {
  display: flex;
  align-items: center;
  gap: 6px;
  height: 26px;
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
  transition:
    transform var(--t-micro) var(--ease-out),
    box-shadow var(--t-micro) var(--ease-out);
}

.port-dot--in {
  margin-left: -6px;
  background: var(--surface-raised);
  border: 2.5px solid var(--chart-5);
}

.port-dot--out {
  margin-right: -6px;
  border: 2px solid var(--surface-raised);
}

.port-dot:hover,
.port-dot--compat {
  transform: scale(1.3);
  border-color: var(--accent) !important;
  box-shadow: 0 0 0 4px var(--focus-ring);
}

.port-dot--incompat {
  opacity: 0.25;
}

.port-label {
  color: var(--text-3);
  font-family: var(--font-mono);
  font-size: 10px;
  letter-spacing: 0.04em;
  text-transform: uppercase;
  white-space: nowrap;
}

/* Right inspector */
.insp-tabs {
  display: grid;
  grid-template-columns: 1fr 1fr;
  border-bottom: 1px solid var(--border-subtle);
}

.insp-tabs button {
  height: 40px;
  padding: 0 10px;
  border: 0;
  border-bottom: 2px solid transparent;
  background: transparent;
  color: var(--text-3);
  font-size: var(--fs-xs);
  font-weight: 600;
  cursor: pointer;
  transition:
    color var(--t-micro) var(--ease-out),
    border-color var(--t-micro) var(--ease-out);
}

.insp-tabs button:hover {
  color: var(--text-1);
}

.insp-tabs button.active {
  color: var(--accent);
  border-bottom-color: var(--accent);
}

.insp-body {
  display: flex;
  flex: 1;
  flex-direction: column;
  gap: 12px;
  overflow-y: auto;
  padding: 12px;
}

.insp-card {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding: 12px;
  border: 1px solid var(--border);
  border-radius: var(--r-ctl);
  background: var(--surface);
}

.insp-card__title {
  color: var(--text-1);
  font-family: var(--font-display);
  font-size: 15px;
  font-weight: 550;
}

.insp-meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
  color: var(--text-3);
  font-size: var(--fs-2xs);
}

.insp-params {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding-top: 6px;
  border-top: 1px solid var(--border-subtle);
}

.insp-field {
  display: flex;
  flex-direction: column;
  gap: 4px;
  color: var(--text-2);
  font-size: var(--fs-xs);
}

.insp-field--bool {
  flex-direction: row;
  align-items: center;
  justify-content: space-between;
}

.insp-checkbox {
  width: 15px;
  height: 15px;
  accent-color: var(--accent);
  cursor: pointer;
}

.insp-field .input,
.insp-field .select,
.insp-field .textarea {
  min-height: 32px;
  padding: 5px 9px;
  font-size: var(--fs-xs);
}

.insp-field .textarea {
  min-height: 58px;
}

.insp-sub {
  margin-top: 4px;
  color: var(--text-3);
  font-size: var(--fs-2xs);
  font-weight: 600;
  letter-spacing: 0.08em;
  text-transform: uppercase;
}

.insp-hint {
  margin: 0;
  color: var(--text-3);
  font-size: var(--fs-xs);
  line-height: 1.5;
}

.insp-species-picker {
  display: grid;
  gap: 6px;
}

.insp-chip-row {
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
}

.insp-chip {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  height: 26px;
  padding: 0 8px;
  border: 1px solid var(--border);
  background: var(--surface);
  color: var(--text-2);
  font-size: 11px;
  cursor: pointer;
}

.insp-chip:hover {
  border-color: var(--border-strong);
  color: var(--text-1);
}

.insp-chip.is-active {
  border-color: var(--ink);
  background: var(--ink);
  color: var(--on-ink);
}

.insp-chip__dim {
  opacity: 0.6;
  font-size: 10px;
}

.insp-db-add {
  display: flex;
  gap: 6px;
  align-items: center;
}

.insp-db-add .input {
  flex: 1;
  min-width: 0;
}

.insp-edge-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
  padding: 5px 0;
  border-bottom: 1px solid var(--border-subtle);
  color: var(--text-2);
  font-family: var(--font-mono);
  font-size: 11px;
}

.insp-edge-row:last-of-type {
  border-bottom: 0;
}

.pipe-edge-btn {
  height: 24px;
  padding: 0 7px;
  font-size: 11px;
}

.insp-err-list {
  margin: 0;
  padding: 8px 10px 8px 24px;
  border: 1px solid var(--st-fail-line);
  border-radius: var(--r-sm);
  background: var(--st-fail-bg);
  color: var(--st-fail-text);
  font-size: var(--fs-xs);
  line-height: 1.5;
}

.insp-ok {
  margin: 0;
  padding: 8px 10px;
  border: 1px solid var(--st-ok-line);
  border-radius: var(--r-sm);
  background: var(--st-ok-bg);
  color: var(--st-ok-text);
  font-size: var(--fs-xs);
}

.insp-order {
  color: var(--text-3);
  font-size: var(--fs-xs);
  line-height: 1.55;
  overflow-wrap: anywhere;
}

.insp-yaml-card {
  flex: 1;
  min-height: 280px;
}

.insp-yaml-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  color: var(--text-2);
  font-size: var(--fs-xs);
  font-weight: 600;
}

.yaml-editor {
  flex: 1;
  min-height: 240px;
  width: 100%;
  padding: 10px;
  border: 1px solid var(--border);
  border-radius: var(--r-ctl);
  background: var(--code-bg);
  color: var(--text-1);
  font-family: var(--font-mono);
  font-size: 11.5px;
  line-height: 1.5;
  resize: vertical;
}

.yaml-editor:focus {
  border-color: var(--accent);
  outline: none;
  box-shadow: 0 0 0 3px var(--focus-ring);
}

@media (max-width: 1100px) {
  .pipe-studio {
    grid-template-columns: 1fr;
    height: auto;
  }

  .pipe-canvas {
    min-height: 500px;
  }

  .pipe-palette,
  .pipe-inspector {
    max-height: 440px;
  }

  .canvas-hud__hint {
    display: none;
  }
}
</style>
