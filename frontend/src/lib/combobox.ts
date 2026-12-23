/** 可搜索下拉（SpeciesCombobox）的共享类型与常量。 */

export interface ComboboxOption {
  value: string
  label: string
  sub?: string
}

/** 调用方用它表示「值不是任何选项，也不等于空」（例如手写的 JSON）；组件显示为 customLabel。 */
export const COMBOBOX_CUSTOM = '__custom__'
