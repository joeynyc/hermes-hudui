import useSWR, { mutate } from 'swr'

// Data requests on their way, with the time they were sent
const inFlight = new Map<AbortController, number>()

/** Ask again for data that has been on its way this long: a dead connection may never report an error. */
export function restartRequests(minAge = 0) {
  const sentBefore = Date.now() - minAge
  for (const [request, sentAt] of inFlight) {
    if (sentAt <= sentBefore) request.abort()
  }
}

const fetcher = async (url: string) => {
  for (;;) {
    const request = new AbortController()
    inFlight.set(request, Date.now())
    try {
      const res = await fetch(url, { signal: request.signal })
      if (!res.ok) {
        const text = await res.text()
        throw new Error(`${res.status}: ${text}`)
      }
      return await res.json()
    } catch (err) {
      if (!request.signal.aborted) throw err
    } finally {
      inFlight.delete(request)
    }
  }
}

export function useApi<T = any>(path: string | null, refreshInterval = 30000) {
  return useSWR<T>(path ? `/api${path}` : null, fetcher, {
    refreshInterval,
    revalidateOnFocus: false,
    dedupingInterval: 5000,
    errorRetryCount: 3,
    errorRetryInterval: 2000,
    keepPreviousData: true, // Keep showing old data while fetching new data
    onError: (err) => {
      console.warn(`[HUD] ${path || 'disabled'}: ${err.message}`)
    },
  })
}

/** Force-revalidate all SWR caches (for manual refresh) */
export function refreshAll() {
  mutate(
    (key) => typeof key === 'string' && key.startsWith('/api'),
    undefined,
    { revalidate: true }
  )
}
