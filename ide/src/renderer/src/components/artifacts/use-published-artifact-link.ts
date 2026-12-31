import { useState, useEffect, useRef } from 'react'
import { getPublishedArtifactLink } from './artifact-published-link-client'

type PublishedLinkLookup = {
  key: string
  status: 'loading' | 'loaded' | 'error'
  slug?: string
  shareUrl: string | null
}

export function usePublishedArtifactLink(
  sourceKey: string,
  accountKey: string | null,
  open: boolean
) {
  const [lookupRevision, setLookupRevision] = useState(0)
  const [linkLookup, setLinkLookup] = useState<PublishedLinkLookup | null>(null)
  const lookupSequence = useRef(0)
  const lookupKey = accountKey ? JSON.stringify([accountKey, sourceKey]) : null
  const currentLookup = linkLookup?.key === lookupKey ? linkLookup : null
  useEffect(() => {
    const sequence = ++lookupSequence.current
    if (!open || !lookupKey) {
      setLinkLookup(null)
      return
    }
    setLinkLookup({ key: lookupKey, status: 'loading', shareUrl: null })
    void getPublishedArtifactLink(sourceKey)
      .then((item) => {
        if (lookupSequence.current === sequence) {
          setLinkLookup({
            key: lookupKey,
            status: 'loaded',
            shareUrl: item?.shareUrl ?? null,
            slug: item?.slug
          })
        }
      })
      .catch((error: unknown) => {
        console.error('Failed to check published artifact link:', error)
        if (lookupSequence.current === sequence) {
          setLinkLookup({ key: lookupKey, status: 'error', shareUrl: null })
        }
      })
    return () => {
      lookupSequence.current += 1
    }
  }, [lookupKey, lookupRevision, open, sourceKey])

  return {
    lookupKey,
    currentLookup,
    setLinkLookup,
    retryLookup: () => setLookupRevision((current) => current + 1)
  }
}
