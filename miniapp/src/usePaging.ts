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
