import type { Translate } from '@/i18n/use-translate'
import type { RoanTask } from '../../../../shared/roan/types'
import { serverText } from './server-text'

/** 合并中 / 发布中 / 已发布 0.5.xxx / 未发布：原因. Reasons come from the server as they are. */
export function mergeLabel(merge: RoanTask['merge'], t: Translate): string {
  if (!merge) {
    return ''
  }
  if (merge.release_state === 'published' && merge.version) {
    return t('roan.releasedVersion', 'Released {{version}}', { version: merge.version })
  }
  switch (merge.state_text_en ?? '') {
    case 'Merging':
      return t('roan.mergeActive', 'Merging')
    case 'Releasing':
      return t('roan.releaseActive', 'Releasing')
    case 'Released':
      return t('roan.released', 'Released')
    default:
      return serverText(merge, 'state_text')
  }
}
