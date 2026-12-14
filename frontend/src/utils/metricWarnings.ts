import { t } from '@/i18n'

export function metricWarning(kind: string) {
  if (kind === 'storage') return t('Metric save failed')
  if (kind === 'non-finite') return t('NaN or infinity saved as a gap')
  if (kind === 'unsupported') return t('Unsupported value saved as a gap')
  return t('Invalid metric values')
}
