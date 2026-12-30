import { useEffect, useState, type Dispatch, type SetStateAction } from 'react'

export type RoanStarState =
  | 'loading'
  | 'starring'
  | 'starred'
  | 'not-starred'
  | 'web-fallback'
  | 'hidden'

export function useRoanStarState(): [RoanStarState, Dispatch<SetStateAction<RoanStarState>>] {
  const [state, setState] = useState<RoanStarState>('loading')

  useEffect(() => {
    let cancelled = false
    void window.api.gh
      .checkRoanStarred()
      .catch(() => null)
      .then((result) => {
        if (!cancelled) {
          setState(typeof result !== 'boolean' ? 'web-fallback' : result ? 'starred' : 'not-starred')
        }
      })
    return () => {
      cancelled = true
    }
  }, [])

  return [state, setState]
}
