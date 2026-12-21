import { ROAN_UPDATE_FEED_URL } from '../../shared/updater/roan-update'

/**
 * ROAN 更新源（generic provider）。默认固定为自有下载目录；
 * 仅开发/验收时可用 ROAN_UPDATE_FEED_URL 覆盖（例如指向本地 mock feed）。
 */
export function getRoanUpdateFeedOptions(): {
  provider: 'generic'
  url: string
  useMultipleRangeRequest: false
} {
  const override = process.env.ROAN_UPDATE_FEED_URL?.trim()
  const url = override ? (override.endsWith('/') ? override : `${override}/`) : ROAN_UPDATE_FEED_URL
  return {
    provider: 'generic',
    url,
    useMultipleRangeRequest: false
  }
}
