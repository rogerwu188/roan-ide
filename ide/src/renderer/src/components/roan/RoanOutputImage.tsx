import { useEffect, useRef, useState, type ReactNode } from 'react'
import { ExpandableMarkdownImage } from '@/components/comment-markdown/MarkdownImageLightbox'
import type { Scope } from './project-chat'

/** An image output's thumbnail; pressing it opens the shared pan/zoom viewer. */
export function RoanOutputImage({
  scope,
  taskId,
  id,
  name,
  fallback
}: {
  scope: Scope
  taskId: string
  id: string
  name: string
  fallback: ReactNode
}) {
  const { expectedOwner, project } = scope
  const placeholder = useRef<HTMLSpanElement>(null)
  const [src, setSrc] = useState('')
  const [failed, setFailed] = useState(false)
  useEffect(() => {
    const node = placeholder.current
    const preview = window.api.roan.previewChatOutput
    if (!node || !preview) {
      return
    }
    let stopped = false
    let url = ''
    const load = async () => {
      const res = await preview({ expectedOwner, project, taskId, id }).catch(() => null)
      if (stopped) {
        return
      }
      if (!res?.ok || !res.bytes) {
        setFailed(true)
        return
      }
      url = URL.createObjectURL(new Blob([res.bytes], { type: res.mime }))
      setSrc(url)
    }
    const observer = new IntersectionObserver(
      (entries) => {
        if (entries.some((entry) => entry.isIntersecting)) {
          observer.disconnect()
          void load()
        }
      },
      { rootMargin: '200px' }
    )
    observer.observe(node)
    return () => {
      stopped = true
      observer.disconnect()
      if (url) {
        URL.revokeObjectURL(url)
      }
    }
  }, [expectedOwner, project, taskId, id])
  if (failed) {
    return fallback
  }
  if (!src) {
    return (
      <span
        ref={placeholder}
        aria-hidden
        className="h-20 w-28 shrink-0 animate-pulse rounded-md border bg-muted motion-reduce:animate-none"
      />
    )
  }
  return (
    <ExpandableMarkdownImage
      src={src}
      alt={name}
      triggerClassName="my-0 shrink-0 rounded-md"
      className="h-20 w-28 rounded-md border bg-background object-contain"
      onError={() => setFailed(true)}
    />
  )
}
