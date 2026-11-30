/** 湿实验元数据字段：中文标签、输入类型与格式校验（记录录入与菌株详情共用）。 */
export const METADATA_FIELD_LABELS: Record<string, string> = {
  sample_id: '样本编号',
  submitting_lab: '送检单位',
  submit_date: '送检日期',
  receiver: '接收人',
  patient_id: '患者编号',
  patient_name: '患者姓名',
  patient_age: '年龄',
  patient_gender: '性别',
  patient_phone: '电话',
  isolation_date: '分离日期',
  province: '省份',
  city: '城市',
  district: '区县',
  facility: '机构',
  sample_source: '样本来源',
  sample_type: '样本类型',
  food_category: '食品类别',
  food_name: '食品名称',
  collection_date: '采集日期',
  symptoms: '症状',
  onset_date: '发病日期',
  diagnosis: '诊断',
  outcome: '转归',
  hospital: '医院',
  outbreak_id: '暴发编号',
  cluster_note: '聚集性备注',
}

export const METADATA_FIELDS = new Set(Object.keys(METADATA_FIELD_LABELS))

export function metadataLabel(key: string): string {
  return METADATA_FIELD_LABELS[key] ?? key
}

export type MetadataFieldKind = 'date' | 'age' | 'phone' | 'gender' | 'text'

export function metadataFieldKind(key: string): MetadataFieldKind {
  if (key === 'submit_date' || key === 'isolation_date' || key === 'collection_date' || key === 'onset_date') {
    return 'date'
  }
  if (key === 'patient_age') return 'age'
  if (key === 'patient_phone') return 'phone'
  if (key === 'patient_gender') return 'gender'
  return 'text'
}

/** 返回 '' 表示通过；否则为给用户看的中文错误。 */
export function validateMetadataValue(key: string, value: string): string {
  // input[type=number] 的 v-model 会给 number；统一先转字符串再校验。
  const text = String(value ?? '')
  if (!text.trim()) return '请填写值或删除该行'
  const kind = metadataFieldKind(key)
  if (kind === 'date') {
    if (!/^\d{4}-\d{2}-\d{2}$/.test(text)) return '日期格式应为 YYYY-MM-DD'
    const date = new Date(`${text}T00:00:00Z`)
    if (Number.isNaN(date.getTime()) || date.toISOString().slice(0, 10) !== text) {
      return '日期格式应为 YYYY-MM-DD'
    }
    return ''
  }
  if (kind === 'age') {
    if (!/^\d+$/.test(text.trim())) return '年龄应为 0–150 的整数'
    const age = Number(text.trim())
    if (!Number.isInteger(age) || age < 0 || age > 150) return '年龄应为 0–150 的整数'
    return ''
  }
  if (kind === 'phone') {
    if (!/^[0-9+\-\s()]{5,20}$/.test(text)) return '电话只能包含数字、空格和 + - ( )'
    return ''
  }
  return ''
}
