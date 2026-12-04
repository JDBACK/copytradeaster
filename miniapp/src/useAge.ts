import { useEffect, useState } from 'react'

const TICK_MS = 15_000

function isValidSeconds(value: number | null | undefined): value is number {
  return typeof value === 'number' && Number.isFinite(value) && value >= 0
}

export function useAgeSeconds(
  baseSeconds: number | null | undefined,
  receivedAt: number,
): number | null {
  const valid = isValidSeconds(baseSeconds)
  const [now, setNow] = useState(() => Date.now())
  useEffect(() => {
    if (!valid) return
    const timer = setInterval(() => setNow(Date.now()), TICK_MS)
    return () => clearInterval(timer)
  }, [valid])
  return agedSeconds(baseSeconds, receivedAt, now)
}

export function agedSeconds(
  baseSeconds: number | null | undefined,
  receivedAt: number,
  now: number,
): number | null {
  if (!isValidSeconds(baseSeconds)) return null
  if (!receivedAt) return baseSeconds
  return baseSeconds + Math.max(0, (now - receivedAt) / 1000)
}
