import { ROAN_UPDATE_FEED_URL } from '../../shared/updater/roan-update'

export function getRoanUpdateFeedOptions(): {
  provider: 'generic'
  url: string
  useMultipleRangeRequest: false
} {
  const url = ROAN_UPDATE_FEED_URL
  return {
    provider: 'generic',
    url,
    useMultipleRangeRequest: false
  }
}
