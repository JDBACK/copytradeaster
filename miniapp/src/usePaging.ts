/** "Загружаем…" feedback belongs to the tap that caused it.
 *
 * A background re-read (TTL, live invalidation, reconcile) publishes the same
 * `loading` flag as a user action, so bound buttons used to flip their label and
 * dim on their own every few seconds — measured as a healthy screen changing
 * something the user did not touch. Paging runs through this hook instead, so
 * only the control the user pressed reports work.
 */

import { useCallback, useEffect, useRef, useState } from 'react'

export function usePaging(): [boolean, (action: () => Promise<unknown>) => void] {
  const [paging, setPaging] = useState(false)
  const inflightRef = useRef(false)
  const mountedRef = useRef(true)

  useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
    }
  }, [])

  const start = useCallback((action: () => Promise<unknown>) => {
    if (inflightRef.current) return
    inflightRef.current = true
    setPaging(true)
    void Promise.resolve(action()).finally(() => {
      inflightRef.current = false
      if (mountedRef.current) setPaging(false)
    })
  }, [])

  return [paging, start]
}
