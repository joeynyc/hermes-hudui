import useSWR, { mutate } from 'swr'

let pending = new AbortController()

/** When the server last answered a data request. */
export let answeredAt = 0

/** Ask again for all data still on its way: a dead connection may never report an error. */
export function restartRequests() {
  const old = pending
  pending = new AbortController()
  old.abort()
}

const fetcher = async (url: string) => {
  for (;;) {
    const { signal } = pending
    try {
      const res = await fetch(url, { signal })
      answeredAt = Date.now()
      if (!res.ok) {
        const text = await res.text()
        throw new Error(`${res.status}: ${text}`)
      }
      return await res.json()
    } catch (err) {
      if (!signal.aborted) throw err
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
