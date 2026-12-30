import { i18n, translate } from '@/i18n/i18n'
import { serviceText, serviceError } from '../../../../shared/roan/service-copy'

export function serverText(data: unknown, field: string): string {
  return serviceText(data, field, i18n.language)
}

export function serverError(data: unknown, t = translate): string {
  return serviceError(serverText(data, 'error_code'), t) || serverText(data, 'error_msg')
}
