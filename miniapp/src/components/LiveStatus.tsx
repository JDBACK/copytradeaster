import { useEffect, useState } from 'react'
import type { LiveHealth } from '../live'
import { liveStatusAge, liveStatusVerdict } from '../liveStatus'
import type { MiniAppResources } from '../resources'
import { useLiveSnapshot } from '../useResource'

export function LiveStatus({ resources }: { resources: MiniAppResources }) {
  const snapshot = useLiveSnapshot(resources)
  const [now, setNow] = useState(0)

  useEffect(() => {
    if (snapshot.health !== 'stale') return
    const initial = setTimeout(() => setNow(Date.now()), 0)
    const timer = setInterval(() => setNow(Date.now()), 1_000)
    return () => {
      clearTimeout(initial)
      clearInterval(timer)
    }
  }, [snapshot.health])

  const health: LiveHealth = snapshot.health
  // The rail exists for exactly one situation: the numbers on screen stopped
  // moving. Only the stale verdict (the channel has been silent past its
  // deadline) is worth the user's attention, and then it carries the age and no button.
  if (health !== 'stale') return null
  return (
    <div className={`live-status live-status-${health}`}>
      <span className="live-status-dot" aria-hidden />
      <span role="status" aria-live="polite">
        {liveStatusVerdict(snapshot)}
      </span>
      <span className="live-status-age">
        {liveStatusAge(snapshot, now || snapshot.lastUpdatedAt)}
      </span>
    </div>
  )
}
