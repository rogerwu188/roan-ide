/**
 * 只接受调度中心响应里签发的直传 / 下载地址：https，无内嵌凭据。
 * 调度中心本身是 http（本机开发）时，仅允许同源。
 */
export function isTransferUrl(raw: unknown, baseUrl: string): raw is string {
  if (typeof raw !== 'string' || raw.length > 8192) {
    return false
  }
  try {
    const url = new URL(raw)
    if (url.username || url.password) {
      return false
    }
    if (url.protocol === 'https:') {
      return true
    }
    return url.protocol === 'http:' && url.origin === new URL(baseUrl).origin
  } catch {
    return false
  }
}
